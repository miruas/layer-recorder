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
    // First row still waiting for a disk transfer. Earlier rows may include
    // RAM-only replay history from before the ordinary recording started.
    write_cursor: usize,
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
                // Background launchers may inherit SIG_IGN across exec. Restore
                // SIGINT so normal shutdown and parent death both reach the encoder.
                if libc::signal(libc::SIGINT, libc::SIG_DFL) == libc::SIG_ERR {
                    return Err(std::io::Error::last_os_error());
                }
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
            write_cursor: 0,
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
    pub fn expire(&mut self, cutoff: f64) -> Result<()> {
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
            if row.path.parent() == Some(self.path.as_path()) {
                self.ram_bytes = self.ram_bytes.saturating_sub(row.bytes);
            }
            self.write_cursor = self.write_cursor.saturating_sub(1);
            self.rows.pop_front();
        }
        for intervals in [&mut self.activity, &mut self.presence] {
            intervals.retain(|(_, end)| end.is_none_or(|end| end >= cutoff));
        }
        Ok(())
    }
    pub fn spool_jobs(&mut self, start: f64, archive: &Path, jobs: &mut Vec<SpoolJob>) {
        // Don't write old replay history to SSD when recording starts.
        while self.rows.get(self.write_cursor).is_some_and(|r| self.offset + r.end <= start) {
            self.write_cursor += 1;
        }
        // Queue only paths, never another in-memory copy of encoded video.
        for row in self.rows.range(self.write_cursor..).take(4) {
            jobs.push(SpoolJob {
                source: row.path.clone(),
                // Encode monotonic timing in the atomic rename, without a second
                // journal write or an extra fsync for each closed segment.
                target: archive.join(&self.id).join(format!("{}-{}-{}",
                    ((self.offset + row.start) * 1e6).round() as u64,
                    ((self.offset + row.end) * 1e6).round() as u64,
                    row.path.file_name().unwrap().to_string_lossy())),
                bytes: row.bytes,
            });
        }
    }

    #[cfg(test)]
    pub(crate) fn prune(&mut self, cutoff: f64, before: Option<f64>, archive: &Path) -> Result<()> {
        self.expire(cutoff)?;
        if let Some(before) = before {
            let mut jobs = vec![];
            self.spool_jobs(f64::NEG_INFINITY, archive, &mut jobs);
            jobs.truncate(self.rows.iter().skip(self.write_cursor)
                .take_while(|row| self.offset + row.end < before).count());
            for job in jobs {
                job.copy_durable()?.commit(self)?;
            }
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
    pub fn snapshot_bytes(&self, start: f64, end: f64) -> u64 {
        self.rows.iter().filter(|row| self.offset + row.end > start && self.offset + row.start < end)
            .fold(0u64, |sum, row| sum.saturating_add(row.bytes))
    }
    pub fn cache_bytes(&self) -> u64 {
        // Closed files are immutable. Stat only the file being written.
        let active = self.path.join(format!("{:08}.mkv", self.next_file));
        self.ram_bytes
            .saturating_add(fs::symlink_metadata(active).map_or(0, |m| m.len()))
    }
}

pub struct SpoolJob {
    pub source: PathBuf,
    target: PathBuf,
    bytes: u64,
}

pub struct WrittenSegment {
    job: SpoolJob,
    identity: (u64, u64),
    disk_identity: (u64, u64),
}

impl SpoolJob {
    pub fn copy_durable(self) -> Result<WrittenSegment> {
        use std::os::unix::fs::MetadataExt;
        let mut source = open_segment(&self.source)?;
        let meta = source.metadata()?;
        anyhow::ensure!(self.bytes > 0 && meta.len() == self.bytes, "Segment size changed");
        let parent = self.target.parent().unwrap();
        match fs::create_dir(parent) {
            Ok(()) => File::open(parent.parent().unwrap())?.sync_all()?,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists
                && fs::symlink_metadata(parent)?.is_dir() => (),
            Err(e) => return Err(e.into()),
        }
        let mut file = tempfile::NamedTempFile::new_in(parent)?;
        let copied = std::io::copy(&mut source, file.as_file_mut())?;
        anyhow::ensure!(copied == self.bytes && file.as_file().metadata()?.len() == copied,
                        "Incomplete segment write");
        file.as_file().sync_all()?;
        let saved = file.persist(&self.target)?.metadata()?;
        File::open(parent)?.sync_all()?;
        Ok(WrittenSegment {
            job: self,
            identity: (meta.dev(), meta.ino()),
            disk_identity: (saved.dev(), saved.ino()),
        })
    }
}

impl WrittenSegment {
    pub fn commit(self, track: &mut Track) -> Result<()> {
        use std::os::unix::fs::MetadataExt;
        let job = self.job;
        let row = track.rows.get_mut(track.write_cursor)
            .filter(|row| row.path == job.source)
            .ok_or_else(|| anyhow::anyhow!("Segment is no longer next in the recording"))?;
        let target = fs::symlink_metadata(&job.target)?;
        anyhow::ensure!(target.is_file() && target.len() == job.bytes
            && (target.dev(), target.ino()) == self.disk_identity,
            "Disk segment missing or incomplete");
        let meta = fs::symlink_metadata(&row.path)?;
        anyhow::ensure!((meta.dev(), meta.ino()) == self.identity && meta.len() == job.bytes,
                        "Segment replaced during transfer");
        fs::remove_file(&row.path)?;
        row.path = job.target;
        track.ram_bytes = track.ram_bytes.saturating_sub(row.bytes);
        track.write_cursor += 1;
        Ok(())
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
    fn twelve_hours_of_segments_keep_replay_selection_bounded() {
        let root = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        t.offset = 0.;
        // Two-second tick entries, already acknowledged on disk. No media writes.
        for i in 0..21600 {
            t.rows.push_back(Segment {
                path: root.path().join(format!("{i:08}.mkv")),
                start: (i * 2) as f64, end: (i * 2 + 2) as f64, bytes: 4096,
            });
            t.write_cursor += 1;
            let mut jobs = vec![];
            t.spool_jobs(0., root.path(), &mut jobs);
            assert!(jobs.is_empty());
        }
        let selected = t.snapshot_segments(42900., 43200.).unwrap();
        assert_eq!(selected.len(), 150);
        assert_eq!(t.snapshot_bytes(0., 43200.), 21600 * 4096);
        assert_eq!(t.cache_bytes(), 0);
        t.stop().unwrap();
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
    fn disk_ack_is_required_and_replaced_ram_segments_survive() {
        let root = tempfile::tempdir().unwrap();
        let archive = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        let src = t.path.join("00000000.mkv");
        fs::write(&src, [3; 4096]).unwrap();
        fs::write(t.path.join("segments.csv"), "00000000.mkv,0,2\n").unwrap();
        t.expire(-100.).unwrap();
        let mut jobs = vec![];
        t.spool_jobs(f64::NEG_INFINITY, archive.path(), &mut jobs);
        let ack = jobs.pop().unwrap().copy_durable().unwrap();
        assert!(src.exists());
        assert_eq!(fs::read(&ack.job.target).unwrap(), vec![3; 4096]);
        fs::rename(&src, t.path.join("old")).unwrap();
        fs::write(&src, [4; 4096]).unwrap();
        assert!(ack.commit(&mut t).is_err());
        assert_eq!(fs::read(&src).unwrap(), vec![4; 4096]);
        assert_eq!(t.write_cursor, 0);
    }

    #[test]
    fn lost_disk_copy_never_releases_ram() {
        let root = tempfile::tempdir().unwrap();
        let archive = tempfile::tempdir().unwrap();
        let mut t = track(root.path());
        let src = t.path.join("00000000.mkv");
        fs::write(&src, [7; 2048]).unwrap();
        fs::write(t.path.join("segments.csv"), "00000000.mkv,0,2\n").unwrap();
        t.expire(-100.).unwrap();
        let mut jobs = vec![];
        t.spool_jobs(f64::NEG_INFINITY, archive.path(), &mut jobs);
        let ack = jobs.pop().unwrap().copy_durable().unwrap();
        fs::write(&ack.job.target, [1; 512]).unwrap();
        assert!(ack.commit(&mut t).is_err());
        assert_eq!(fs::read(&src).unwrap(), vec![7; 2048]);
        assert_eq!(t.cache_bytes(), 2048);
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
