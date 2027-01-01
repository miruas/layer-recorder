// SPDX-License-Identifier: GPL-3.0-only
use crate::util::{id, log_tail, now};
use anyhow::Result;
use serde_json::Value;
use std::{
    collections::VecDeque,
    fs::{self, File, OpenOptions},
    io::{Read, Seek, SeekFrom},
    os::unix::process::CommandExt,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};
#[derive(Clone, Debug)]
pub struct Segment {
    pub path: PathBuf,
    pub start: f64,
    pub end: f64,
    bytes: u64,
}
pub struct Track {
    pub id: String,
    pub key: String,
    pub meta: Value,
    pub path: PathBuf,
    pub offset: f64,
    pub origin: f64,
    pub producer: Child,
    pub closed: bool,
    pub stopping: bool,
    stop_deadline: Option<Instant>,
    /// Elapsed (`now() - origin`) of the last newly observed closed segment. Pruning or
    /// archiving old files never touches this clock; only real new media advances it.
    pub last_new_segment_at: f64,
    pub reported: bool,
    pub rows: VecDeque<Segment>,
    // Closed segments are chronological: disk prefix, then RAM suffix.
    spooled: usize,
    ram_bytes: u64,
    next_file: u64,
    csv_offset: u64,
    pending: String,
    pub activity: Vec<(f64, Option<f64>)>,
    pub presence: Vec<(f64, Option<f64>)>,
    pub selector: String,
}
impl Track {
    pub fn spawn(
        root: &Path,
        origin: f64,
        key: String,
        meta: Value,
        args: &[String],
        selector: String,
    ) -> Result<Self> {
        let id = id()[..12].to_string();
        let path = root.join(&id);
        fs::create_dir(&path)?;
        let argv: Vec<String> = args
            .iter()
            .map(|a| {
                a.replace("{output}", &path.join("%08d.mkv").to_string_lossy())
                    .replace("{list}", &path.join("segments.csv").to_string_lossy())
            })
            .collect();
        let log = OpenOptions::new()
            .create(true)
            .append(true)
            .open(path.join("capture.log"))?;
        let Some(program) = argv.first().filter(|p| !p.is_empty()) else {
            anyhow::bail!("Capture source has no producer");
        };
        let mut cmd = Command::new(program);
        cmd.args(&argv[1..])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::from(log))
            .process_group(0);
        // Stop orphaned encoders if the daemon crashes; no privilege changes.
        unsafe {
            cmd.pre_exec(|| {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGINT) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let offset = now() - origin;
        let producer = cmd.spawn()?;
        Ok(Self {
            id,
            key,
            meta,
            path,
            offset,
            origin,
            producer,
            closed: false,
            stopping: false,
            stop_deadline: None,
            last_new_segment_at: offset,
            reported: false,
            rows: VecDeque::new(),
            spooled: 0,
            ram_bytes: 0,
            next_file: 0,
            csv_offset: 0,
            pending: String::new(),
            activity: Vec::new(),
            presence: Vec::new(),
            selector,
        })
    }
    pub fn alive(&mut self) -> bool {
        !self.closed && self.producer.try_wait().ok().flatten().is_none()
    }
    pub fn signal(&mut self) {
        if self.alive() {
            unsafe {
                libc::kill(self.producer.id() as i32, libc::SIGINT);
            }
        }
    }
    pub fn stop(&mut self) -> Result<()> {
        if self.closed {
            return Ok(());
        }
        self.signal();
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if self.producer.try_wait()?.is_some() {
                break;
            }
            if Instant::now() > deadline {
                self.producer.kill()?;
                self.producer.wait()?;
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        self.closed = true;
        self.stopping = false;
        self.stop_deadline = None;
        self.refresh_segments()?;
        Ok(())
    }
    /// Ask the producer to exit without blocking the caller. `reap` finalizes it later,
    /// so a slow encoder can never stall the daemon tick.
    pub fn request_stop(&mut self) {
        if self.closed || self.stopping {
            return;
        }
        self.stopping = true;
        self.stop_deadline = Some(Instant::now() + Duration::from_secs(10));
        if self.producer.try_wait().ok().flatten().is_none() {
            unsafe {
                libc::kill(self.producer.id() as i32, libc::SIGINT);
            }
        }
    }
    /// Finalize an asynchronous stop; true once the track is closed.
    pub fn reap(&mut self) -> bool {
        if self.closed {
            return true;
        }
        if !self.stopping {
            return false;
        }
        let exited = matches!(self.producer.try_wait(), Ok(Some(_)));
        if !exited {
            if !self
                .stop_deadline
                .is_some_and(|deadline| Instant::now() > deadline)
            {
                return false;
            }
            let _ = self.producer.kill();
            let _ = self.producer.wait();
        }
        self.closed = true;
        self.stopping = false;
        self.stop_deadline = None;
        let _ = self.refresh_segments();
        true
    }
    pub fn refresh_segments(&mut self) -> Result<()> {
        if let Ok(s) = fs::read_to_string(self.path.join("%08d.mkv.ts")) {
            if let Some(t) = s
                .lines()
                .nth(1)
                .and_then(|l| l.split_whitespace().next())
                .and_then(|x| x.parse::<f64>().ok())
            {
                self.offset = t / 1e6 - self.origin;
            }
        }
        if let Ok(mut f) = File::open(self.path.join("segments.csv")) {
            f.seek(SeekFrom::Start(self.csv_offset))?;
            let mut appended = String::new();
            f.read_to_string(&mut appended)?;
            self.csv_offset = f.stream_position()?;
            self.pending.push_str(&appended);
            if let Some(i) = self.pending.rfind('\n') {
                let complete = self.pending[..=i].to_string();
                self.pending = self.pending[i + 1..].to_string();
                for record in csv::ReaderBuilder::new()
                    .has_headers(false)
                    .from_reader(complete.as_bytes())
                    .records()
                {
                    let r = record?;
                    if r.len() != 3 {
                        continue;
                    }
                    let Some(name) = Path::new(&r[0]).file_name().and_then(|n| n.to_str()) else {
                        continue;
                    };
                    let Some(number) = segment_number(name) else {
                        continue;
                    };
                    if number < self.next_file {
                        continue;
                    }
                    if let (Ok(start), Ok(end)) = (r[1].parse::<f64>(), r[2].parse::<f64>()) {
                        if start.is_finite() && end.is_finite() && end >= start {
                            let path = self.path.join(name);
                            let bytes = fs::symlink_metadata(&path).map_or(0, |m| m.len());
                            self.ram_bytes = self.ram_bytes.saturating_add(bytes);
                            self.last_new_segment_at = now() - self.origin;
                            self.next_file = number + 1;
                            self.rows.push_back(Segment {
                                path,
                                bytes,
                                start,
                                end,
                            });
                        }
                    }
                }
            }
        }
        Ok(())
    }

    // Only copy the requested time range. A replay during a long recording
    // should not allocate paths for the whole disk spool.
    pub fn snapshot_segments(&mut self, start: f64, end: f64) -> Result<Vec<Segment>> {
        self.refresh_segments()?;
        let first = self
            .rows
            .partition_point(|row| self.offset + row.end <= start);
        let mut rows: Vec<_> = self
            .rows
            .range(first..)
            .take_while(|row| self.offset + row.start < end)
            .cloned()
            .collect();
        let mut next = self.rows.back().map(|row| row.end);
        if next.is_some_and(|t| self.offset + t >= end) {
            return Ok(rows);
        }
        // The index is written on close. Only a newer numbered file can be live.
        let mut extras: Vec<_> = fs::read_dir(&self.path)?
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_ok_and(|kind| kind.is_file()))
            .filter_map(|e| Some((segment_number(e.file_name().to_str()?)?, e.path())))
            .filter(|(n, _)| *n >= self.next_file)
            .collect();
        extras.sort_unstable();
        for (n, path) in extras {
            let start = next.take().unwrap_or(n as f64 * 2.);
            if self.offset + start < end {
                rows.push(Segment {
                    path,
                    start,
                    end: f64::INFINITY,
                    bytes: 0,
                });
            }
        }
        Ok(rows)
    }
    pub fn prune(
        &mut self,
        cutoff: f64,
        archive_before: Option<f64>,
        archive: &Path,
    ) -> Result<()> {
        self.refresh_segments()?;
        // Never drain the index before fallible I/O. A full disk must
        // leave the current row and all remaining media available for retry.
        while let Some(row) = self.rows.front() {
            if self.offset + row.end >= cutoff {
                break;
            }
            match fs::remove_file(&row.path) {
                Ok(()) => (),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
            }
            if self.spooled == 0 {
                self.ram_bytes = self.ram_bytes.saturating_sub(row.bytes);
            } else {
                self.spooled -= 1;
            }
            self.rows.pop_front();
        }
        if let Some(before) = archive_before {
            while let Some(row) = self.rows.get_mut(self.spooled) {
                if self.offset + row.end >= before {
                    break;
                }
                let parent = archive.join(&self.id);
                fs::create_dir_all(&parent)?;
                let target = parent.join(row.path.file_name().unwrap());
                let mut file = tempfile::NamedTempFile::new_in(&parent)?;
                let mut source = open_segment(&row.path)?;
                std::io::copy(&mut source, file.as_file_mut())?;
                file.persist(&target)?;
                fs::remove_file(&row.path)?;
                row.path = target;
                self.ram_bytes = self.ram_bytes.saturating_sub(row.bytes);
                self.spooled += 1;
            }
        }
        for intervals in [&mut self.activity, &mut self.presence] {
            intervals.retain(|(_, end)| end.is_none_or(|end| end >= cutoff));
        }
        Ok(())
    }
    pub fn active_in(&self, start: f64, end: f64) -> bool {
        self.meta["type"] != "audio"
            || self.meta["kind"] == "microphone"
            || self
                .activity
                .iter()
                .chain(self.presence.iter())
                .any(|(a, b)| start.max(*a) < end.min(b.unwrap_or(end)) - 0.001)
    }
    pub fn error(&self) -> String {
        format!(
            "{}: the capture source stopped. {}",
            self.meta["name"].as_str().unwrap_or("Source"),
            log_tail(&self.path.join("capture.log"))
        )
    }
    pub fn cache_bytes(&self) -> u64 {
        // Closed files are immutable. Stat only the file being written.
        let active = self.path.join(format!("{:08}.mkv", self.next_file));
        self.ram_bytes
            .saturating_add(fs::symlink_metadata(active).map_or(0, |m| m.len()))
    }
}

fn segment_number(name: &str) -> Option<u64> {
    let stem = name.strip_suffix(".mkv")?;
    if !(8..=16).contains(&stem.len()) || !stem.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    stem.parse().ok()
}

pub fn open_segment(path: &Path) -> Result<File> {
    use std::os::unix::fs::OpenOptionsExt;
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    if !f.metadata()?.is_file() {
        anyhow::bail!("Expected a regular capture segment");
    }
    Ok(f)
}
impl Drop for Track {
    fn drop(&mut self) {
        if !self.closed {
            let _ = self.stop();
        }
    }
}
pub fn interval(intervals: &mut Vec<(f64, Option<f64>)>, enabled: bool, now: f64) {
    let open = intervals.last().is_some_and(|(_, end)| end.is_none());
    if enabled && !open {
        intervals.push((now, None));
    } else if !enabled && open {
        intervals.last_mut().unwrap().1 = Some(now);
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn presence_closes_and_reopens() {
        let mut a = vec![];
        interval(&mut a, true, 1.);
        interval(&mut a, true, 2.);
        interval(&mut a, false, 3.);
        interval(&mut a, true, 4.);
        assert_eq!(a, vec![(1., Some(3.)), (4., None)]);
    }
}

#[cfg(test)]
mod storage_tests {
    use super::*;
    fn track(root: &Path) -> Track {
        Track::spawn(
            root,
            now(),
            "qa".into(),
            serde_json::json!({"type":"video","name":"Synthetic QA"}),
            &["sleep".into(), "60".into()],
            String::new(),
        )
        .unwrap()
    }
    #[test]
    fn spool_moves_only_closed_segments_and_pruning_removes_expired_media() {
        let root = tempfile::tempdir().unwrap();
        let archive = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        t.offset = 0.;
        let mut csv = String::new();
        for (i, (start, end)) in [(0, 2), (302, 304), (308, 310)].iter().enumerate() {
            let p = t.path.join(format!("{i:08}.mkv"));
            fs::write(&p, vec![i as u8; 100]).unwrap();
            csv.push_str(&format!("{}, {}, {}\n", p.display(), start, end).replace(", ", ","));
        }
        fs::write(t.path.join("segments.csv"), csv).unwrap();
        t.prune(-3., Some(306.), archive.path()).unwrap();
        assert_eq!(t.rows.len(), 3);
        assert!(t.rows[0].path.starts_with(archive.path()));
        assert!(t.rows[1].path.starts_with(archive.path()));
        assert!(t.rows[2].path.starts_with(&t.path));
        assert_eq!(fs::read(&t.rows[1].path).unwrap(), vec![1; 100]);
        t.prune(306., None, archive.path()).unwrap();
        assert_eq!(t.rows.len(), 1);
        assert_eq!(t.rows[0].start, 308.);
        assert!(!archive.path().join(&t.id).join("00000000.mkv").exists());
    }
    #[test]
    fn incomplete_csv_is_not_duplicated_and_retired_app_expires() {
        use std::io::Write;
        let root = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        t.offset = 0.;
        let p = t.path.join("segments.csv");
        fs::write(&p, "00000000.mkv,0,2\n00000001.mkv,2,").unwrap();
        t.refresh_segments().unwrap();
        assert_eq!(t.rows.len(), 1);
        OpenOptions::new()
            .append(true)
            .open(p)
            .unwrap()
            .write_all(b"4\n")
            .unwrap();
        t.refresh_segments().unwrap();
        assert_eq!(t.rows.len(), 2);
        t.refresh_segments().unwrap();
        assert_eq!(t.rows.len(), 2);
        t.meta = serde_json::json!({"type":"audio","kind":"application"});
        interval(&mut t.presence, true, 0.);
        interval(&mut t.presence, false, 10.);
        assert!(t.active_in(0., 20.));
        assert!(!t.active_in(60., 120.));
    }
    #[test]
    fn failing_spool_preserves_queue_and_cache_accounting() {
        let root = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        t.offset = 0.;
        for i in 0..3 {
            fs::write(t.path.join(format!("{i:08}.mkv")), [0; 100]).unwrap();
        }
        fs::write(
            t.path.join("segments.csv"),
            "00000000.mkv,0,2\n00000001.mkv,2,4\n",
        )
        .unwrap();
        let conflict = root.path().join("not-a-dir");
        fs::write(&conflict, "keep").unwrap();
        assert!(t.prune(-1., Some(3.), &conflict).is_err());
        assert_eq!(t.rows.len(), 2);
        assert_eq!(t.cache_bytes(), 300);
        assert!(t.rows.iter().all(|r| r.path.is_file()));
        let spool = tempfile::tempdir().unwrap();
        t.prune(-1., Some(3.), spool.path()).unwrap();
        assert_eq!(t.cache_bytes(), 200);
        let selection = t.snapshot_segments(2., 5.).unwrap();
        assert_eq!(selection.len(), 2);
        assert_eq!(selection[0].start, 2.);
        assert_eq!(selection[1].start, 4.);
        t.prune(5., None, spool.path()).unwrap();
        assert_eq!(t.cache_bytes(), 100);
    }

    #[test]
    fn ignores_unrelated_files_and_refuses_symlink_media() {
        let root = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        let note = t.path.join("note.mkv");
        fs::write(&note, "keep").unwrap();
        let link = t.path.join("00000000.mkv");
        std::os::unix::fs::symlink(&note, &link).unwrap();
        assert!(open_segment(&link).is_err());
        assert!(t.snapshot_segments(0., 10.).unwrap().is_empty());
        assert!(segment_number("note.mkv").is_none());
    }

    #[test]
    fn asynchronous_stop_is_reaped_without_blocking_the_caller() {
        let root = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        t.request_stop();
        assert!(!t.closed);
        let deadline = Instant::now() + Duration::from_secs(5);
        while !t.reap() {
            assert!(Instant::now() < deadline, "producer did not exit in time");
            thread::sleep(Duration::from_millis(10));
        }
        assert!(t.closed);
        assert!(!t.stopping);
    }
}
