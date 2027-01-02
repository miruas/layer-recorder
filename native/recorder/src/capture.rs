// SPDX-License-Identifier: GPL-3.0-only
//! GSR-only producers, bounded RAM replay, durable ordinary-recording spool and project snapshots.
use crate::{
    audio::{self, Monitor},
    buffer_storage::{self, MIN_FREE},
    platform::Platform,
    track::{Track, interval},
    util::{self, atomic_json, now},
};
use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    thread,
    time::Duration,
};
/// A healthy producer emits a closed segment well inside this window (2 s segments).
pub const SEGMENT_STALL_SECONDS: f64 = 10.;
/// True when no new media arrived for the whole stall window. Old segments being pruned
/// or archived is unrelated: only newly written rows move `last_new_segment_at`.
fn segment_stalled(elapsed: f64, last_new_segment_at: f64) -> bool {
    elapsed - last_new_segment_at >= SEGMENT_STALL_SECONDS
}
type DiskBatch = thread::JoinHandle<Vec<(PathBuf, Result<crate::track::WrittenSegment>)>>;

fn marker_offsets(markers: &[f64], spans: &[(f64, f64)]) -> Vec<f64> {
    let mut elapsed = 0.;
    let mut result = Vec::new();
    for &(start, end) in spans {
        let first = markers.partition_point(|&m| m < start);
        for &marker in markers[first..].iter().take_while(|&&m| m < end) {
            result.push(elapsed + (marker - start));
        }
        elapsed += end - start;
    }
    result
}

#[test]
fn markers_exclude_pauses_and_clip_to_replay() {
    let marks = [1., 2., 4., 5., 7., 8.];
    assert_eq!(marker_offsets(&marks, &[(2., 4.), (6., 8.)]), vec![0., 3.]);
    assert_eq!(marker_offsets(&marks, &[(4., 7.)]), vec![0., 1.]);
}

/// Only release buffers started by a profile. A manual stop suppresses
/// further attempts until the user has actually left the application.
#[derive(Default)]
struct FocusReplay {
    owned: bool,
    matched: bool,
    left_at: Option<f64>,
}

impl FocusReplay {
    fn observe(&mut self, focused: bool, time: f64, active: bool) -> Option<bool> {
        if focused {
            self.left_at = None;
            let entering = !self.matched;
            self.matched = true;
            return (entering && !active).then_some(true);
        }
        if self.matched && time - *self.left_at.get_or_insert(time) >= 10. {
            self.matched = false;
            return (std::mem::take(&mut self.owned) && active).then_some(false);
        }
        None
    }
}

#[test]
fn profile_handles_brief_focus_loss_and_manual_control() {
    let mut f = FocusReplay::default();
    assert_eq!(f.observe(true, 0., false), Some(true));
    assert_eq!(f.observe(true, 1., false), None); // no retry loop
    f.owned = true;
    assert_eq!(f.observe(false, 2., true), None);
    assert_eq!(f.observe(true, 9., true), None);
    assert_eq!(f.observe(false, 12., true), None);
    assert_eq!(f.observe(false, 22., true), Some(false));
    assert_eq!(f.observe(true, 23., true), None); // manual buffer
    assert_eq!(f.observe(false, 24., true), None);
    assert_eq!(f.observe(false, 35., true), None);
    assert_eq!(f.observe(true, 36., false), Some(true));
    assert_eq!(f.observe(true, 37., false), None); // manually stopped
}

pub struct Recorder {
    focus: FocusReplay,
    disk_batch: Option<DiskBatch>,
    pub running: bool,
    pub replay: bool,
    game_replay: bool,
    pub record_start: Option<f64>,
    recording_timeline: crate::recording_timeline::RecordingTimeline,
    pub origin: f64,
    pub tracks: Vec<Track>,
    pub errors: Vec<String>,
    pub last_project: Option<String>,
    pub buffer_limit: f64,
    root: Option<PathBuf>,
    archive: Option<PathBuf>,
    archive_lock: Option<fs::File>,
    retired: Vec<(PathBuf, f64)>,
    last_pressure_check: f64,
    replay_floor: f64,
    markers: Vec<f64>,
    low_disk: bool,
    cache: PathBuf,
    platform: Platform,
    monitor: Option<Monitor>,
    audio_mode: String,
    warnings: Vec<String>,
    config: Value,
    program: String,
    revision: u64,
    audio_groups: Vec<audio::Group>,
    audio_candidates: BTreeMap<(String, String), f64>,
    audio_orphans: BTreeMap<String, f64>,
    identity: Value,
    window: Option<crate::active_window::ActiveWindow>,
    last_identity: f64,
    last_spawn: BTreeMap<String, f64>,
    last_video_poll: f64,
    video_retries: BTreeMap<String, (u32, f64)>,
    video_generations: BTreeMap<String, u64>,
    video_inventory_error: String,
    inventory: Option<crate::video_inventory::Inventory>,
    application_root: PathBuf,
    capabilities: Value,
    gsr_mode: &'static str,
    gsr_recording: bool,
}
// Never wait for preview decoding on the recorder loop. The worker serializes
// and coalesces requests across recorder and archive processes.
fn schedule_previews(root: &Path, event: &str, project: &str) {
    use std::process::{Command, Stdio};
    let python = std::env::var_os("LAYER_PYTHON").unwrap_or_else(|| "python3".into());
    let mut worker = Command::new(python);
    worker.args(["-m", "layer_core.previews", event, project])
        .current_dir(root)
        .env("PYTHONPATH", root)
        .stdin(Stdio::null())
        .stdout(Stdio::null());
    let _ = thread::Builder::new().name("preview-queue".into()).spawn(move || {
        if let Err(err) = worker.status() {
            eprintln!("Could not start Layer previews: {err}");
        }
    });
}

impl Recorder {
    pub fn new(root: &Path, cache: PathBuf) -> Result<Self> {
        let mut platform = Platform::new(root)?;
        let config = platform.call("settings")?;
        if config["preview_mode"] != "menu" {
            schedule_previews(root, "startup", "");
        }
        Ok(Self {
            disk_batch: None,
            running: false,
            replay: false,
            game_replay: false,
            focus: FocusReplay::default(),
            record_start: None,
            recording_timeline: Default::default(),
            origin: 0.,
            tracks: vec![],
            errors: vec![],
            last_project: None,
            buffer_limit: 300.,
            root: None,
            archive: None,
            archive_lock: None,
            retired: Vec::new(),
            last_pressure_check: 0.,
            replay_floor: 0.,
            markers: Vec::new(),
            low_disk: false,
            cache,
            platform,
            monitor: None,
            audio_mode: "none".into(),
            warnings: vec![],
            config,
            program: String::new(),
            revision: u64::MAX,
            audio_groups: Vec::new(),
            audio_candidates: BTreeMap::new(),
            audio_orphans: BTreeMap::new(),
            identity: json!({"application":"Desktop","shortcut_error":""}),
            window: crate::active_window::ActiveWindow::new(),
            last_identity: 0.,
            last_spawn: BTreeMap::new(),
            last_video_poll: 0.,
            video_retries: BTreeMap::new(),
            video_generations: BTreeMap::new(),
            video_inventory_error: String::new(),
            inventory: None,
            application_root: root.to_path_buf(),
            capabilities: Value::Null,
            gsr_mode: "unknown",
            gsr_recording: false,
        })
    }
    pub fn autostart(&self) -> bool {
        self.config["auto_replay"] == true
    }
    pub fn status(&mut self) -> Value {
        let elapsed = if self.running {
            now() - self.origin
        } else {
            0.
        };
        let sources: Vec<Value> = self
            .tracks
            .iter_mut()
            .map(|t| {
                let active = !t.stopping && t.alive();
                let mut meta = t.meta.clone();
                if let Some(fields) = meta.as_object_mut() { fields.remove("hotplug_fingerprint"); }
                meta["id"] = json!(t.id);
                meta["active"] = json!(active);
                meta
            })
            .collect();
        json!({"engine":"rust-gsr","protocol_version":1,"gsr_mode":self.gsr_mode,"running":self.running,"replay":self.replay,"recording":self.record_start.is_some(),"buffer_storage":"ram","buffer_directory":self.root,"recording_spool":self.archive,"low_disk":self.low_disk,"buffer_seconds":(elapsed-self.replay_floor).min(self.buffer_limit).max(0.),"paused":self.record_start.is_some() && self.recording_timeline.paused(),"record_seconds":self.record_start.map(|start|self.recording_timeline.duration(start,elapsed)).unwrap_or(0.),"sources":sources,"audio_mode":self.audio_mode,"warnings":self.warnings,"display_inventory_error":self.video_inventory_error,"errors":self.errors.iter().rev().take(10).rev().collect::<Vec<_>>(),"last_project":self.last_project,"cache_bytes":if self.running {self.tracks.iter().map(Track::cache_bytes).sum::<u64>()} else {0},"shortcut_error":self.identity["shortcut_error"],"integrations":self.identity["integrations"]})
    }
    pub(crate) fn error(&mut self, error: String) {
        if self.errors.last() != Some(&error) {
            self.errors.push(error);
        }
        if self.errors.len() > 64 {
            self.errors.drain(..self.errors.len() - 64);
        }
    }
    fn update_identity(&mut self) {
        if now() - self.last_identity >= 1. {
            let class = self.window.as_ref().and_then(|window| window.sample()).unwrap_or(Value::Null);
            match self.platform.call_with("identity", class) {
                Ok(value) => self.identity = value,
                Err(e) => self.error(format!("Application identity: {e}")),
            };
            self.last_identity = now();
        }
    }
    pub fn start(&mut self, mode: &str) -> Result<()> {
        if self.running {
            return Ok(());
        }
        anyhow::ensure!(self.record_start.is_none(), "Save the pending recording before starting another capture.");
        let plan = self.platform.call(if mode == "record" { "plan-record" } else { "plan" })?;
        self.config = plan["config"].clone();
        self.capabilities = plan["capabilities"].clone();
        self.program = plan["program"].as_str().context("GSR program")?.into();
        self.buffer_limit = self.config["buffer"].as_f64().context("Buffer duration")?;
        self.errors.clear();
        self.audio_mode = plan["audio_mode"].as_str().unwrap_or("pipewire").into();
        self.warnings = plan["warnings"].as_array().map(|items| items.iter().filter_map(|v|v.as_str().map(str::to_string)).collect()).unwrap_or_default();
        self.monitor = if self.audio_mode == "pipewire" { Some(Monitor::new()?) } else { None };
        self.tracks.clear();
        self.last_spawn.clear();
        self.video_retries.clear();
        self.video_generations.clear();
        self.video_inventory_error.clear();
        self.audio_groups.clear();
        self.audio_candidates.clear();
        self.audio_orphans.clear();
        self.last_video_poll = now();
        self.root = Some(buffer_storage::create()?);
        self.replay_floor = 0.;
        self.markers.clear();
        self.low_disk = false;
        self.origin = now();
        let result = (|| -> Result<()> {
            for p in plan["tracks"].as_array().context("Capture plan tracks")? {
                let mut command: Vec<String> = p["command"]
                    .as_array()
                    .context("Capture command")?
                    .iter()
                    .map(|v| v.as_str().unwrap_or("").to_string())
                    .collect();
                if p["meta"]["type"] == "audio" { configure_audio(&mut command, &self.config)?; }
                let mut meta = if p["meta"]["type"] == "video" {
                    let spec = crate::hotplug::DisplaySpec::from_value(p)?;
                    self.video_generations.insert(spec.key.clone(), 1);
                    spec.stamped_meta(1)
                } else { p["meta"].clone() };
                if meta["type"] == "audio" { meta["audio_codec"] = json!(self.config["capture_advanced"]["audio_codec"].as_str().unwrap_or("opus")); }
                let mut track = Track::spawn(
                    self.root.as_ref().unwrap(),
                    self.origin,
                    p["key"].as_str().context("Track key")?.into(),
                    meta,
                    &command,
                    p["selector"].as_str().unwrap_or("").into(),
                )?;
                if track.meta["type"] == "audio" {
                    interval(&mut track.activity, true, track.offset);
                    interval(&mut track.presence, true, track.offset);
                }
                self.tracks.push(track);
            }
            if self.tracks.is_empty() {
                bail!("No GSR sources were selected.");
            }
            // Portal selection is interactive; allow time for the user to grant consent.
            let timeout = if self.tracks.iter().any(|t| t.meta["name"].as_str().is_some_and(|v| v.split(';').next() == Some("portal"))) {
                120.
            } else {
                10.
            };
            let deadline = now() + timeout;
            loop {
                for t in self.tracks.iter_mut().filter(|t| t.meta["type"] == "video") {
                    if !t.alive() {
                        bail!("{}", t.error());
                    }
                }
                if self.tracks.iter().filter(|t|t.meta["type"] == "video").all(|t| {
                    t.path.join("%08d.mkv.ts").exists() && t.path.join("00000000.mkv").exists()
                }) {
                    break;
                }
                if now() > deadline {
                    bail!(
                        "GSR display capture did not start in time. Check capture.log or the portal consent dialog."
                    );
                }
                thread::sleep(Duration::from_millis(50));
            }
            self.running = true;
            let is_static=self.config["capture_targets"].as_array().is_some_and(|targets|targets.iter().filter_map(Value::as_str).any(|v|{let base=v.split(';').next().unwrap_or(v); matches!(base,"portal"|"focused"|"region"|"screen"|"screen-direct")||base.starts_with("/dev/video")||base.starts_with("v4l2:")||base.starts_with("window:")||base.starts_with("0x")||base.contains('+')||base.chars().all(|c|c.is_ascii_digit())}));
            self.inventory=if is_static {None}else{Some(crate::video_inventory::Inventory::new(&self.application_root))};
            self.revision = u64::MAX;
            self.discover_audio()?;
            self.update_identity();
            self.write_session()?;
            Ok(())
        })();
        if let Err(error) = result {
            let _ = self.stop(true);
            return Err(error);
        }
        Ok(())
    }
    fn discover_audio(&mut self) -> Result<()> {
        let Some(monitor) = &self.monitor else { return Ok(()); };
        // Read revision and nodes under the same lock. Reconcile even when
        // nothing changed, so a stable selector or a crashed source can retry.
        let error = {
            let graph = monitor.state.lock().unwrap();
            if graph.revision != self.revision {
                self.audio_groups = audio::groups(&graph.nodes);
                self.revision = graph.revision;
            }
            graph.error.clone()
        };
        if !error.is_empty() {
            self.error(error);
        }
        let groups = &self.audio_groups;
        let elapsed = now() - self.origin;
        audio::observe_candidates(&mut self.audio_candidates, groups, elapsed);
        // Retire only our encoders; GSR's passive links never replace speaker routes.
        // A disappearing selector is not retired here: a transient graph change must let
        // the running track survive, and the replacement is spawned before it is closed.
        for index in 0..self.tracks.len() {
            if self.tracks[index].meta["type"] != "audio"
                || self.tracks[index].closed
                || self.tracks[index].stopping
            {
                continue;
            }
            let (key, selector) = {
                let track = &self.tracks[index];
                (track.key.clone(), track.selector.clone())
            };
            let group = groups.iter().find(|g| g.key == key && g.selector == selector);
            let (active, present) = (group.is_some_and(|g| g.active), group.is_some());
            let alive = self.tracks[index].alive();
            {
                let track = &mut self.tracks[index];
                interval(&mut track.activity, active, elapsed);
                interval(&mut track.presence, present, elapsed);
            }
            let id = self.tracks[index].id.clone();
            if !alive {
                // A producer that already exited must be finalized now so the tick's
                // error pass reports it as retired media, not as a live failure.
                self.tracks[index].meta["retired_at"] = json!(elapsed);
                self.tracks[index].request_stop();
                self.tracks[index].reap();
                self.audio_orphans.remove(&id);
            } else if present {
                self.audio_orphans.remove(&id);
            } else {
                self.audio_orphans.entry(id).or_insert(elapsed);
            }
        }
        // Spawn only selectors that stayed stable across the whole window.
        for group in groups {
            if self.tracks.iter().any(|t| {
                t.meta["type"] == "audio"
                    && !t.closed
                    && !t.stopping
                    && t.key == group.key
                    && t.selector == group.selector
            }) {
                continue;
            }
            if !audio::selector_stable(&self.audio_candidates, group, elapsed) {
                continue;
            }
            if self
                .last_spawn
                .get(&group.key)
                .is_some_and(|last| elapsed - last < 3.)
            {
                continue;
            }
            self.last_spawn.insert(group.key.clone(), elapsed);
            let mut command=vec![self.program.clone(),"-a".into(),group.selector.clone(),"-ac".into(),"opus".into(),"-ab".into(),"256".into(),"-c".into(),"segment".into(),"-ffmpeg-opts".into(),"segment_time=2;segment_format=matroska;segment_list={list};reset_timestamps=1;segment_format_options=cluster_time_limit=250:flush_packets=1".into(),"-write-first-frame-ts".into(),"yes".into(),"-o".into(),"{output}".into(),"-v".into(),"no".into()];
            configure_audio(&mut command, &self.config)?;
            let mut meta = group.meta.clone();
            meta["audio_codec"] = json!(self.config["capture_advanced"]["audio_codec"].as_str().unwrap_or("opus"));
            let mut track = Track::spawn(
                self.root.as_ref().unwrap(),
                self.origin,
                group.key.clone(),
                meta,
                &command,
                group.selector.clone(),
            )?;
            interval(&mut track.activity, group.active, elapsed);
            interval(&mut track.presence, true, elapsed);
            self.tracks.push(track);
        }
        // Retire a superseded track only once the change persisted and its replacement has
        // been running long enough, so no audio is lost during a reconfiguration.
        for index in 0..self.tracks.len() {
            if self.tracks[index].meta["type"] != "audio" || self.tracks[index].closed {
                continue;
            }
            let id = self.tracks[index].id.clone();
            let Some(since) = self.audio_orphans.get(&id).copied() else {
                continue;
            };
            let (key, selector) = {
                let track = &self.tracks[index];
                (track.key.clone(), track.selector.clone())
            };
            let successor = self.tracks.iter().any(|other| {
                !other.closed
                    && !other.stopping
                    && other.id != id
                    && other.meta["type"] == "audio"
                    && other.key == key
                    && other.selector != selector
                    && elapsed - other.offset >= audio::SUCCESSOR_GRACE
            });
            let gone = !groups.iter().any(|g| g.key == key);
            if audio::orphan_ready(since, elapsed, successor, gone) {
                self.tracks[index].meta["retired_at"] = json!(elapsed);
                self.tracks[index].request_stop();
                self.audio_orphans.remove(&id);
            }
        }
        Ok(())
    }
    fn discover_video(&mut self) -> Result<()> {
        use crate::hotplug::{self, CurrentTrack, InventorySnapshot};
        let time = now();
        let Some(worker)=&mut self.inventory else {return Ok(());};
        let response=worker.poll();
        if response.is_none() {
            if !worker.pending() && time-self.last_video_poll >= hotplug::POLL_INTERVAL {
                let previous=self.tracks.iter().filter(|t|t.meta["type"]=="video"&&!t.closed).map(|t|t.meta.clone()).collect::<Vec<_>>();
                if let Err(error)=worker.request(json!({"settings":self.config,"capabilities":self.capabilities,"previous":previous})) {
                    self.video_inventory_error=error;self.inventory=Some(crate::video_inventory::Inventory::new(&self.application_root));
                }
                self.last_video_poll=time;
            }
            return Ok(());
        }
        let snapshot = match response.unwrap() {
            Ok(value) => hotplug::snapshot_from_video_plan(&value),
            Err(error) => {
                self.inventory=Some(crate::video_inventory::Inventory::new(&self.application_root));
                InventorySnapshot::Failed { error, transient: true }
            },
        };
        if let InventorySnapshot::Failed { error, .. } = &snapshot {
            self.video_inventory_error = error.clone();
            return Ok(()); // A failed probe is never a disconnect event.
        }
        self.video_inventory_error.clear();
        let mut current = vec![];
        for track in self.tracks.iter_mut().filter(|t| t.meta["type"] == "video") {
            let alive = track.alive();
            if !alive && !track.closed && track.meta["hotplug_dead"] != true {
                track.meta["hotplug_dead"] = json!(true);
                let count=self.video_retries.get(&track.key).map(|v|v.0).unwrap_or(0)+1;
                self.video_retries.insert(track.key.clone(),(count,time+hotplug::retry_delay(count)));
                self.video_inventory_error=track.error();
            }
            let retry=self.video_retries.get(&track.key).copied();
            current.push(CurrentTrack {
                id: track.id.clone(), key: track.key.clone(),
                fingerprint: track.meta["hotplug_fingerprint"].as_str().unwrap_or("").into(),
                generation: track.meta["hotplug_generation"].as_u64().unwrap_or(1),
                alive, closed: track.closed,
                last_attempt: None, failures: retry.map(|v|v.0).unwrap_or(0), retry_at: retry.map(|v|v.1),
            });
        }
        let plan = hotplug::reconcile_snapshot(&snapshot, &current, time);
        let mut changed = false;
        for retirement in &plan.retirements {
            if matches!(retirement.reason,hotplug::RetireReason::Disconnected|hotplug::RetireReason::Superseded) {self.video_retries.remove(&retirement.key);}
            if let Some(track) = self.tracks.iter_mut().find(|t| t.id == retirement.id) {
                track.meta["retired_at"] = json!(time - self.origin);
                track.stop()?; changed = true;
            }
        }
        for addition in &plan.additions {
            let spec = &addition.display;
            if addition.reason == hotplug::SpawnReason::Changed {self.video_retries.remove(&spec.key);}
            if self.video_retries.get(&spec.key).is_some_and(|(_,retry)| time < *retry) { continue; }
            // A retry retires the dead generation while keeping its saved rows.
            for track in self.tracks.iter_mut().filter(|t| t.key == spec.key && !t.closed) {
                track.meta["retired_at"] = json!(time - self.origin);
                track.stop()?;
            }
            let generation = self.video_generations.get(&spec.key).copied().unwrap_or(0) + 1;
            self.video_generations.insert(spec.key.clone(), generation);
            match Track::spawn(self.root.as_ref().context("Replay root")?, self.origin,
                    spec.key.clone(), spec.stamped_meta(generation), &spec.command, String::new()) {
                Ok(track) => { self.tracks.push(track); changed = true; }
                Err(error) => {
                    let count=self.video_retries.get(&spec.key).map(|v|v.0).unwrap_or(0)+1;
                    self.video_retries.insert(spec.key.clone(), (count, time+hotplug::retry_delay(count)));
                    self.video_inventory_error=format!("{}: {error:#}",spec.name);
                }
            }
        }
        // Back off crashing producers, but clear a source's retry budget as soon as new
        // media arrives. Freshness comes from newly observed segments, never from the
        // first file: pruning and archiving old segments must not look like a stall.
        for track in self.tracks.iter_mut().filter(|t| t.meta["type"]=="video" && !t.closed) {
            if track.alive() {
                track.refresh_segments()?;
                let age = time - self.origin - track.offset;
                let stalled = segment_stalled(time - self.origin, track.last_new_segment_at);
                if !stalled && age > 3. { self.video_retries.remove(&track.key); }
                else if stalled && age > SEGMENT_STALL_SECONDS {
                    let count=self.video_retries.get(&track.key).map(|v|v.0).unwrap_or(0)+1;
                    self.video_retries.insert(track.key.clone(),(count,time+hotplug::retry_delay(count)));
                    self.video_inventory_error=format!("{}: no new segments arrived within ten seconds; retrying.",track.meta["name"].as_str().unwrap_or("Display"));
                    track.meta["retired_at"]=json!(time-self.origin);track.stop()?;
                }
            } else if track.meta["hotplug_dead"] != true {
                track.meta["hotplug_dead"] = json!(true);
                self.video_inventory_error = track.error();
                let count=self.video_retries.get(&track.key).map(|v|v.0).unwrap_or(0)+1;
                self.video_retries.insert(track.key.clone(),(count,time+hotplug::retry_delay(count)));
            }
        }
        if changed { self.write_session()?; }
        Ok(())
    }
    fn collect_disk_batch(&mut self, wait: bool) {
        if !wait && self.disk_batch.as_ref().is_some_and(|batch| !batch.is_finished()) {
            return;
        }
        let Some(batch) = self.disk_batch.take() else { return };
        let Ok(results) = batch.join() else {
            self.error("Disk writer stopped. RAM segments retained.".into());
            return;
        };
        for (path, result) in results {
            if let Some(track) = self.tracks.iter_mut().find(|t| t.path == path) {
                if let Err(error) = result.and_then(|ack| ack.commit(track)) {
                    self.error(format!("Recording storage: {error:#}"));
                }
            }
        }
    }

    pub fn tick(&mut self) {
        self.update_identity();
        if let Some(enable) = self.focus.observe(self.identity["focus_replay"] == true, now(), self.replay) {
            match self.toggle_replay() {
                Ok(_) => self.focus.owned = enable,
                Err(e) => self.error(format!("Focus replay: {e:#}")),
            }
        }
        if !self.running {
            return;
        }
        let result = (|| -> Result<()> {
            let count = self.tracks.len();
            for t in &mut self.tracks { t.reap(); }
            // A failing device must not prevent other tracks from being pruned.
            if let Err(e) = self.discover_audio() { self.error(format!("Audio discovery: {e:#}")); }
            if let Err(e) = self.discover_video() { self.error(format!("Display discovery: {e:#}")); }
            if self.record_start.is_some() && count != self.tracks.len() { self.write_session()?; }
            let root = self.root.as_ref().context("RAM root")?;
            let ram = buffer_storage::free_bytes(root)?;
            let disk = match &self.archive {
                Some(dir) => buffer_storage::free_bytes(dir).unwrap_or(0),
                None => u64::MAX,
            };
            if disk >= 9 * MIN_FREE && self.low_disk {
                self.low_disk = false;
                self.warnings.retain(|s| !s.starts_with("Temporary recording storage"));
            }
            if disk < 8 * MIN_FREE && !self.low_disk {
                self.low_disk = true;
                self.warnings.push("Temporary recording storage below 4 GiB. Save soon.".into());
                let _ = thread::Builder::new().name("storage-warning".into()).spawn(|| {
                    let _ = std::process::Command::new("notify-send")
                        .args(["-u", "critical", "Layer", "Less than 4 GiB left for recording. Save soon."]).status();
                });
            }
            if now() - self.last_pressure_check >= 2. {
                self.last_pressure_check = now();
                let elapsed = now() - self.origin;
                if self.replay && self.record_start.is_none() {
                    let available = buffer_storage::available_memory().unwrap_or(u64::MAX).min(ram);
                    self.replay_floor = buffer_storage::pressure_floor(
                        self.replay_floor, elapsed, self.buffer_limit, available);
                }
                self.retired.retain_mut(|(dir, until)| {
                    if elapsed < *until { return true; }
                    *until = elapsed + 60.;
                    // Only remove empty directories. A failed expiry must never delete media.
                    if let Ok(entries) = fs::read_dir(&*dir) {
                        for e in entries.flatten() { let _ = fs::remove_dir(e.path()); }
                    }
                    fs::remove_dir(&*dir).is_err() && dir.exists()
                });
            }
            if ram < MIN_FREE || disk < MIN_FREE {
                self.error("Capture stopped safely because less than 512 MB remains in replay or recording storage.".into());
                self.replay = false;
                if self.record_start.is_some() {
                    self.toggle_record()?;
                } else {
                    self.stop(false)?;
                }
                return Ok(());
            }
            self.collect_disk_batch(false);
            let elapsed = now() - self.origin;
            let replay_cutoff = if self.replay { (elapsed - self.buffer_limit - 6.).max(self.replay_floor - 6.) } else { f64::INFINITY };
            let cutoff = replay_cutoff.min(self.record_start.map_or(f64::INFINITY, |s| s - 3.));
            let archive = self.archive.clone();
            let mut errors = vec![];
            let mut jobs = vec![];
            for t in &mut self.tracks {
                if let Err(e) = t.expire(cutoff) {
                    errors.push(format!("Segment storage ({}): {e:#}", t.id));
                } else if let Some(start) = self.record_start.filter(|_| self.disk_batch.is_none()) {
                    // The muxer publishes a CSV row only after closing the file.
                    // Concurrent replay can read that same segment from disk.
                    t.spool_jobs(start, archive.as_deref().context("Recording spool")?, &mut jobs);
                }
                if !t.closed && !t.stopping && !t.alive() && !t.reported {
                    t.reported = true;
                    errors.push(t.error());
                }
            }
            if !jobs.is_empty() {
                self.disk_batch = Some(thread::Builder::new().name("layer-spool".into()).spawn(move || {
                    jobs.into_iter().map(|job| {
                        let path = job.source.parent().unwrap().to_owned();
                        (path, job.copy_durable())
                    }).collect()
                })?);
            }
            for error in errors {
                self.error(error);
            }
            // Closed, expired generations do not accumulate in long-running replay sessions.
            self.tracks.retain(|t| {
                if !t.closed || !t.rows.is_empty() { return true; }
                let _ = fs::remove_dir_all(&t.path);
                if let Some(dir) = &archive { let _ = fs::remove_dir(dir.join(&t.id)); }
                false
            });
            Ok(())
        })();
        if let Err(error) = result {
            self.error(format!("Source discovery: {error:#}"));
        }
    }
    fn write_session(&self) -> Result<()> {
        let sources: Vec<Value> = self
            .tracks
            .iter()
            .map(|t| {
                let mut v = t.meta.clone();
                v["id"] = json!(t.id);
                v["offset"] = json!(t.offset);
                v
            })
            .collect();
        let session = json!({"created":chrono::Local::now().to_rfc3339(),"sources":sources,
            "recording_spool":self.archive,"recording_start":self.record_start,
            "application":self.identity["application"],"recording_paused":self.recording_timeline.paused(),
            "recording_spans":self.recording_timeline.checkpoint()});
        atomic_json(&self.root.as_ref().context("Session root")?.join("session.json"), &session)?;
        if let Some(dir) = &self.archive {
            atomic_json(&dir.join("pending.json"), &session)?;
            fs::File::open(dir)?.sync_all()?;
        }
        Ok(())
    }
    pub fn gsr_action(&mut self, action: &str, seconds: Option<u64>) -> Result<Value> {
        // GSR owns the parent mode. Its nested ordinary recording is distinct
        // from replay/streaming and must survive a mere overlay UI refresh.
        match action {
            "record-on" | "record-on-replay" | "record-on-stream" => {
                self.gsr_mode=match action {"record-on-replay"=>"replay","record-on-stream"=>"stream",_=>"record"};
                self.set_state("record",true)?;
                self.gsr_recording=true;
            },
            "record-off" => {
                if self.gsr_recording { self.set_state("record",false)?; self.gsr_recording=false; }
                if self.gsr_mode=="record" {self.gsr_mode="idle";}
            },
            "replay-on" => {self.gsr_mode="replay";self.set_state("replay",true)?;},
            "replay-off" => {
                if self.gsr_mode=="replay" && self.gsr_recording {self.set_state("record",false)?;self.gsr_recording=false;}
                self.set_state("replay",false)?;
                if self.gsr_mode=="replay" {self.gsr_mode="idle";}
            },
            "stream-on" => {self.gsr_mode="stream";},
            "stream-off" => {
                if self.gsr_mode=="stream" && self.gsr_recording {self.set_state("record",false)?;self.gsr_recording=false;}
                if self.gsr_mode=="stream" {self.gsr_mode="idle";}
            },
            "pause-on" => {self.set_paused(true)?;},
            "pause-off" => {self.set_paused(false)?;},
            "save-1" | "save-5" => return self.save_replay(seconds.context("Missing replay save duration")?),
            _=>bail!("Unknown GSR integration action."),
        }
        Ok(self.status())
    }
    pub fn set_state(&mut self, kind: &str, enabled: bool) -> Result<Value> {
        let active = match kind {
            "replay" => self.replay,
            "record" => self.record_start.is_some(),
            _ => bail!("Invalid capture state."),
        };
        if kind == "replay" && enabled { self.game_replay = false; self.focus.owned = false; }
        if active == enabled {
            return Ok(self.status());
        }
        match kind {
            "replay" => self.toggle_replay(),
            _ => self.toggle_record(),
        }
    }
    // An automatic stop may only release a buffer this tracker started.
    pub fn game_replay(&mut self, enable: bool) -> Result<Value> {
        if enable && !self.replay {
            self.toggle_replay()?;
            self.game_replay = true;
        } else if !enable && self.game_replay && self.replay {
            self.toggle_replay()?;
        }
        Ok(self.status())
    }
    pub fn toggle_replay(&mut self) -> Result<Value> {
        self.game_replay = false; self.focus.owned = false;
        if self.replay {
            self.replay = false;
            if self.record_start.is_none() {
                self.stop(true)?;
            }
        } else {
            if self.running {
                self.replay_floor = now() - self.origin;
            }
            self.start("replay")?;
            self.replay = true;
        }
        Ok(self.status())
    }
    pub fn set_paused(&mut self, paused: bool) -> Result<Value> {
        if self.record_start.is_none() {
            // Detached GSR pause callbacks can arrive after a saved recording.
            if !paused { return Ok(self.status()); }
            bail!("Start an ordinary recording before pausing. Replay keeps buffering independently.");
        }
        self.recording_timeline.set_paused(paused, now() - self.origin);
        self.write_session()?;
        Ok(self.status())
    }
    pub fn toggle_pause(&mut self) -> Result<Value> {
        self.set_paused(!self.recording_timeline.paused())
    }
    pub fn toggle_record(&mut self) -> Result<Value> {
        if self.record_start.is_none() {
            let cfg = self.platform.call("settings")?;
            let (spool, lock) = buffer_storage::allocate_spool(
                cfg["recording_cache"].as_str().unwrap_or(""), &self.cache)?;
            self.start("record")?;
            self.low_disk = false;
            self.warnings.retain(|s| !s.starts_with("Temporary recording storage"));
            self.archive = Some(spool.keep());
            self.archive_lock = Some(lock);
            let start = now() - self.origin;
            self.record_start = Some(start);
            self.recording_timeline.begin(start);
            if let Err(e) = self.write_session() {
                self.record_start = None;
                self.recording_timeline.clear();
                self.archive_lock = None;
                if let Some(path) = self.archive.take() { let _ = fs::remove_dir_all(path); }
                if !self.replay { self.stop(true)?; }
                return Err(e);
            }
            return Ok(self.status());
        }
        let end = now() - self.origin;
        let start = self.record_start.unwrap();
        if self.recording_timeline.duration(start, end) < 0.5 {
            bail!("The unpaused recording is too short. Resume and record for at least one second before saving.");
        }
        if !self.replay {
            self.stop(false)?;
        }
        // On save failure, retain the recording marker and recoverable media.
        self.collect_disk_batch(true);
        let project = self.snapshot(start, end, "recording")?;
        if let Some(dir) = &self.archive {
            let _ = fs::remove_file(dir.join("pending.json"));
            if let Some(lock) = self.archive_lock.take() { let _ = lock.sync_all(); }
        }
        if let Some(dir) = self.archive.take() {
            self.retired.push((dir, end + self.buffer_limit + 12.));
        }
        self.low_disk = false;
        self.warnings.retain(|s| !s.starts_with("Temporary recording storage"));
        self.record_start = None;
        self.gsr_recording = false;
        self.recording_timeline.clear();
        if !self.running {
            self.cleanup();
        }
        let mut status = self.status();
        status["saved"] = json!(project);
        Ok(status)
    }
    pub fn reload(&mut self) -> Result<Value> {
        if self.record_start.is_some() {
            bail!("Settings saved. Stop the ordinary recording before applying capture changes.");
        }
        let replay = self.replay;
        let saved = if self.running && replay && now() - self.origin >= 0.5 {
            Some(self.snapshot(
                0f64.max(now() - self.origin - self.buffer_limit),
                now() - self.origin,
                "replay",
            )?)
        } else {
            None
        };
        if self.running {
            self.stop(true)?;
            self.replay = false;
        }
        if replay {
            if self.running {
                self.replay_floor = now() - self.origin;
            }
            self.start("replay")?;
            self.replay = true;
        }
        let mut status = self.status();
        status["preserved_project"] = json!(saved);
        Ok(status)
    }
    pub fn mark(&mut self) -> Result<Value> {
        if !self.running || !(self.replay || self.record_start.is_some()) {
            bail!("Start recording or replay before adding a marker.");
        }
        if self.record_start.is_some() && self.recording_timeline.paused() {
            bail!("Resume recording before adding a marker.");
        }
        let elapsed = now() - self.origin;
        let floor = (elapsed - self.buffer_limit).max(self.replay_floor);
        let oldest = self.record_start.map_or(floor, |start| start.min(floor));
        let expired = self.markers.partition_point(|&m| m < oldest);
        self.markers.drain(..expired);
        if self.markers.len() >= 10000 {
            bail!("Too many markers in this session.");
        }
        self.markers.push(elapsed);
        let at = self.record_start.map(|start| self.recording_timeline.duration(start, elapsed));
        Ok(json!({"marked": true, "record_seconds": at}))
    }

    pub fn save_replay(&mut self, seconds: u64) -> Result<Value> {
        if seconds == 0 || seconds as f64 > self.buffer_limit {
            bail!("Replay duration must fit inside the configured RAM buffer.");
        }
        if !self.running || !self.replay {
            bail!("Enable the replay buffer first.");
        }
        let end = now() - self.origin;
        Ok(json!(self.snapshot(
            (end - seconds as f64).max(self.replay_floor),
            end,
            "replay"
        )?))
    }
    fn cleanup(&mut self) {
        self.collect_disk_batch(true);
        if let Some(path) = &self.root {
            let _ = fs::remove_dir_all(path);
        }
        self.archive_lock = None;
        // Only remove known files from previous successful sessions on external disks.
        for (path, _) in self.retired.drain(..) {
            for track in &self.tracks {
                for row in &track.rows {
                    if row.path.starts_with(&path) { let _ = fs::remove_file(&row.path); }
                }
            }
            if let Ok(entries) = fs::read_dir(&path) {
                for entry in entries.flatten() { let _ = fs::remove_dir(entry.path()); }
            }
            let _ = fs::remove_dir(path);
        }
        // A pending session is never recursively removed from user-selected storage.
        self.archive = None;
    }
    pub fn stop(&mut self, clean: bool) -> Result<()> {
        for t in &mut self.tracks {
            t.signal();
        }
        let mut failure = None;
        for t in &mut self.tracks {
            if let Err(e) = t.stop() {
                failure = Some(e);
            }
        }
        self.running = false;
        self.monitor = None;
        self.inventory = None;
        if clean {
            self.cleanup();
        }
        if let Some(e) = failure {
            return Err(e);
        }
        Ok(())
    }
    pub fn shutdown(&mut self) -> Result<()> {
        if self.record_start.is_some() {
            self.replay = false;
            self.toggle_record()?;
        } else if self.running {
            self.stop(true)?;
        }
        Ok(())
    }
    pub fn snapshot(&mut self, start: f64, end: f64, kind: &str) -> Result<String> {
        if end - start < 0.5 {
            bail!("The recording is too short. Wait at least one second.");
        }
        self.update_identity();
        if self.running {
            let deadline = now() + 4.5;
            loop {
                let mut covered = true;
                for t in &mut self.tracks {
                    if !t.alive() || t.offset >= end {
                        continue;
                    }
                    t.refresh_segments()?;
                    if t.rows.back().is_none_or(|r| t.offset + r.end < end) {
                        covered = false;
                    }
                }
                if covered || now() > deadline {
                    break;
                }
                thread::sleep(Duration::from_millis(50));
            }
        }
        let cfg = self.platform.call("settings")?;
        let library = cfg["library"].as_str().context("Recording folder")?;
        let library = if library == "~" || library.starts_with("~/") {
            PathBuf::from(std::env::var("HOME")?)
                .join(library.trim_start_matches('~').trim_start_matches('/'))
        } else {
            PathBuf::from(library)
        };
        let application = audio::label(self.identity["application"].as_str().unwrap_or("Desktop"));
        let application = if application.is_empty() {
            "Desktop".to_string()
        } else {
            application
        };
        // A successful remux temporarily needs room for the complete output,
        // even when staging hard links and media live on the same device.
        if kind == "recording" {
            let bytes = self.tracks.iter().fold(0u64, |sum, t| sum.saturating_add(t.snapshot_bytes(start, end)));
            let device = library.ancestors().find(|dir| dir.is_dir()).context("Missing recording destination")?;
            anyhow::ensure!(buffer_storage::free_bytes(device)? >= bytes.saturating_add(MIN_FREE),
                "Not enough free space in the recording library. Original segments retained. Free space and retry saving.");
        }
        let created = chrono::Local::now();
        let base = recording_directory(&library, &application,
            &created.format("%Y-%m-%d").to_string(), cfg["recording_layout"].as_str().unwrap_or("application"))?;
        let folder = base.join(format!(
            "{}_{}",
            created.format("%Y-%m-%d_%H-%M-%S"),
            &util::id()[..5]
        ));
        fs::create_dir_all(folder.parent().unwrap())?;
        let mut private = fs::DirBuilder::new();
        std::os::unix::fs::DirBuilderExt::mode(&mut private, 0o700);
        private.create(&folder)?;
        private.create(folder.join("media"))?;
        // Stage ordinary saves beside the spool so closed files can be
        // hard-linked even if the library is on a different filesystem.
        let stage_root = if kind == "recording" {
            self.archive.as_ref().context("Missing recording cache")?
        } else {
            &folder
        };
        let scratch = tempfile::Builder::new().prefix(".staging-").tempdir_in(stage_root)?;
        let staging = scratch.path();
        let mut project = json!({"format":"katman","version":1,"id":util::id(),"name":application,"application":application,"kind":kind,"created":created.to_rfc3339(),"duration":end-start,"sources":[],"sections":[],"warnings":self.errors.iter().chain(self.warnings.iter()).collect::<Vec<_>>()});
        for track in &mut self.tracks {
            if !track.active_in(start, end) {
                continue;
            }
            let outcome = save_track(track, start, end, &folder, staging);
            match outcome {
                Ok(Some(item)) => {
                    let coverage = item["timeline_start"].as_f64().unwrap()
                        + item["media_duration"].as_f64().unwrap()
                        - item["trim_in"].as_f64().unwrap();
                    let expected_end = track.meta["retired_at"].as_f64().unwrap_or(end).min(end) - start;
                    if coverage < expected_end - 0.25 {
                        project["warnings"].as_array_mut().unwrap().push(json!(format!("{}: the final {:0.2} seconds could not be saved; missing video holds and missing audio is silent.",track.meta["name"].as_str().unwrap_or("Source"),expected_end-coverage)));
                    }
                    project["sources"].as_array_mut().unwrap().push(item);
                }
                Ok(None) => (),
                Err(e) if kind == "recording" => {
                    atomic_json(&folder.join("recovery.json"), &project)?;
                    bail!("Recording track {} failed. Original segments retained: {e:#}", track.id);
                }
                Err(e) => project["warnings"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!(format!(
                        "{}: the segment could not be saved: {e:#}",
                        track.meta["name"].as_str().unwrap_or("Source")
                    ))),
            }
        }
        let spans = if kind == "recording" {
            self.recording_timeline.spans(start, end)
        } else {
            vec![(start, end)]
        };
        if kind == "recording" {
            let duration: f64 = spans.iter().map(|(a,b)|b-a).sum();
            if duration < 0.5 {
                atomic_json(&folder.join("recovery.json"), &project)?;
                bail!("The unpaused recording is too short. Resume and record for at least one second; recoverable media is retained.");
            }
            let enabled: Vec<Value> = project["sources"].as_array().unwrap().iter().map(|v|v["id"].clone()).collect();
            project["sections"] = json!(spans.iter().map(|(a,b)|json!({"start":a-start,"end":b-start,"enabled_ids":enabled})).collect::<Vec<_>>());
            project["source_duration"] = json!(end-start);
            project["recorded_duration"] = json!(duration);
            project["pause_mode"] = json!("non-destructive-timeline");
        }
        if !self.markers.is_empty() {
            project["markers"] = json!(marker_offsets(&self.markers, &spans));
        }
        let path = folder.join("project.katman");
        if !project["sources"]
            .as_array()
            .unwrap()
            .iter()
            .any(|s| s["type"] == "video")
        {
            atomic_json(&folder.join("recovery.json"), &project)?;
            bail!(
                "No display footage could be saved. Recoverable pieces remain at {}",
                folder.display()
            );
        }
        if let Err(e) = atomic_json(&path, &project) {
            let _ = atomic_json(&folder.join("recovery.json"), &project);
            return Err(e);
        }
        fs::File::open(folder.join("media"))?.sync_all()?;
        fs::File::open(&folder)?.sync_all()?;
        fs::File::open(folder.parent().unwrap())?.sync_all()?;
        drop(scratch);
        let path = path.to_string_lossy().into_owned();
        self.last_project = Some(path.clone());
        if cfg["preview_mode"] != "menu" {
            schedule_previews(&self.application_root, "saved", &path);
        }
        Ok(path)
    }
}
// Python validates the public schema. Keep audio argv construction defensive as
// this function also handles newly discovered application streams after startup.
fn configure_audio(command: &mut Vec<String>, config: &Value) -> Result<()> {
    let advanced = &config["capture_advanced"];
    let codec = advanced["audio_codec"].as_str().unwrap_or("opus");
    if !["opus", "aac", "mp3"].contains(&codec) { bail!("Unsupported GSR audio codec"); }
    let bitrate = advanced["audio_bitrate"].as_u64().unwrap_or(256);
    if bitrate > 50000 { bail!("GSR audio bitrate exceeds 50000 kbps"); }
    for (flag, value) in [("-ac", codec.to_string()), ("-ab", bitrate.to_string())] {
        if let Some(index) = command.iter().position(|v| v == flag) {
            *command.get_mut(index + 1).context("Missing audio flag value")? = value;
        } else { command.extend([flag.into(), value]); }
    }
    for (key, flag) in [("verbose", "-v"), ("exclude_metadata", "-exclude-metadata"), ("gl_debug", "-gl-debug")] {
        if let Some(value) = advanced[key].as_bool() {
            let value = if value { "yes" } else { "no" }.to_string();
            if let Some(index) = command.iter().position(|v| v == flag) {
                *command.get_mut(index + 1).context("Missing audio flag value")? = value;
            } else { command.extend([flag.into(), value]); }
        }
    }
    if let Some(options) = advanced["audio_options"].as_object().filter(|v| !v.is_empty()) {
        let allowed = ["aac_coder", "aac_pce", "compression_level", "application", "frame_duration", "vbr", "cutoff"];
        let mut pairs = vec![];
        for (key, value) in options {
            if !allowed.contains(&key.as_str()) { bail!("Unsupported GSR audio option"); }
            let value = value.as_str().map(str::to_string).unwrap_or_else(|| value.to_string());
            if value.is_empty() || value.len() > 128 || !value.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.+:/-".contains(&c)) {
                bail!("Invalid GSR audio option value");
            }
            pairs.push(format!("{key}={value}"));
        }
        command.extend(["-ffmpeg-audio-opts".into(), pairs.join(";")]);
    }
    Ok(())
}

fn recording_directory(root: &Path, app: &str, date: &str, layout: &str) -> Result<PathBuf> {
    let parts: &[&str] = match layout {
        "flat" => &[],
        "application" => &[app],
        "date" => &[date],
        "application-date" => &[app, date],
        _ => bail!("Unknown recording folder layout"),
    };
    let mut folder = root.to_owned();
    for part in parts {
        anyhow::ensure!(Path::new(part).file_name() == Some(std::ffi::OsStr::new(part)),
                        "Invalid recording folder component");
        folder.push(part);
        anyhow::ensure!(!folder.is_symlink(), "Recording subfolder is a symbolic link");
    }
    Ok(folder)
}

fn save_track(
    t: &mut Track,
    start: f64,
    end: f64,
    folder: &Path,
    staging: &Path,
) -> Result<Option<Value>> {
    let selected = t.snapshot_segments(start, end)?;
    if selected.is_empty() {
        return Ok(None);
    }
    let mut copies = vec![];
    for (i, row) in selected.iter().enumerate() {
        let copied = staging.join(format!("{}-{i}.mkv", t.id));
        let mut input = crate::track::open_segment(&row.path)?;
        if row.path.parent() != Some(t.path.as_path()) && fs::hard_link(&row.path, &copied).is_ok() {
            use std::os::unix::fs::MetadataExt;
            let original = input.metadata()?;
            let linked = fs::symlink_metadata(&copied)?;
            anyhow::ensure!(linked.is_file() && linked.dev() == original.dev()
                && linked.ino() == original.ino(), "Recording segment changed while staging");
        } else {
            let mut output = fs::File::create_new(&copied)?;
            std::io::copy(&mut input, &mut output)?;
        }
        if fs::metadata(&copied)?.len() > 500 {
            copies.push((copied, row.start));
        }
    }
    if copies.is_empty() {
        return Ok(None);
    }
    let listing = staging.join(format!("{}.txt", t.id));
    fs::write(
        &listing,
        copies
            .iter()
            .map(|(p, _)| format!("file '{}'", p.file_name().unwrap().to_string_lossy()))
            .collect::<Vec<_>>()
            .join("\n"),
    )?;
    let relative = format!("media/{}.mkv", t.id);
    let dest = folder.join(&relative);
    util::run(
        &[
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
        ]
        .map(str::to_string)
        .into_iter()
        .chain([listing.to_string_lossy().into_owned()])
        .chain(["-map", "0", "-c", "copy"].map(str::to_string))
        .chain([dest.to_string_lossy().into_owned()])
        .collect::<Vec<_>>(),
        // Allow slow disks enough time to remux long recordings.
        90 + ((end - start).max(0.) / 10.).ceil() as u64,
    )?;
    let info = util::probe(&dest)?;
    if info["streams"].as_array().is_none_or(|v| v.is_empty()) {
        bail!("The media segment is empty.");
    }
    fs::File::open(&dest)?.sync_all()?;
    let first = t.offset + copies[0].1;
    if t.meta["kind"] == "application"
        && !audio_content(&dest, (start - first).max(0.), end - start.max(first))
    {
        fs::remove_file(&dest)?;
        return Ok(None);
    }
    let mut item = t.meta.clone();
    if let Some(meta) = item.as_object_mut() { meta.retain(|key,_| !key.starts_with("hotplug_") && key != "retired_at"); }
    item["id"] = json!(t.id);
    item["file"] = json!(relative);
    item["timeline_start"] = json!((first - start).max(0.));
    item["trim_in"] = json!((start - first).max(0.));
    item["media_duration"] = json!(
        info["format"]["duration"]
            .as_str()
            .and_then(|s| s.parse::<f64>().ok())
            .unwrap_or(0.)
    );
    item["enabled"] = json!(true);
    item["gain"] = json!(1.);
    if item["type"] == "video" {
        let video = info["streams"]
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["codec_type"] == "video")
            .context("Missing video stream")?;
        item["width"] = video["width"].clone();
        item["height"] = video["height"].clone();
        if item["logical_width"] == 0 {
            item["logical_width"] = video["width"].clone();
            item["logical_height"] = video["height"].clone();
        }
    }
    if item["type"] == "audio" {
        if let Some(audio) = info["streams"]
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["codec_type"] == "audio")
        {
            item["audio_codec"] = audio["codec_name"].clone();
        }
    }
    Ok(Some(item))
}
fn audio_content(path: &Path, start: f64, span: f64) -> bool {
    let args = vec![
        "ffmpeg".into(),
        "-v".into(),
        "info".into(),
        "-nostats".into(),
        "-ss".into(),
        start.to_string(),
        "-i".into(),
        path.to_string_lossy().into_owned(),
        "-t".into(),
        span.max(0.01).to_string(),
        "-vn".into(),
        "-af".into(),
        "astats=metadata=0:reset=0:measure_perchannel=none:measure_overall=Peak_level".into(),
        "-f".into(),
        "null".into(),
        "-".into(),
    ];
    match util::output(&args, 30) {
        Ok(o) if o.ok => {
            let peaks: Vec<_> = o
                .stderr
                .lines()
                .filter_map(|l| l.split_once("Peak level dB:").map(|(_, v)| v.trim()))
                .collect();
            peaks.is_empty() || peaks.iter().any(|p| *p != "-inf")
        }
        _ => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn physical_layouts_preserve_a_private_project_directory() {
        let root = tempfile::tempdir().unwrap();
        for (layout, suffix) in [("flat", ""), ("application", "Discord"), ("date", "2027-01-01"),
                                 ("application-date", "Discord/2027-01-01")] {
            assert_eq!(recording_directory(root.path(), "Discord", "2027-01-01", layout).unwrap(),
                       root.path().join(suffix));
        }
        assert!(recording_directory(root.path(), "..", "today", "application").is_err());
        std::os::unix::fs::symlink("/tmp", root.path().join("Discord")).unwrap();
        assert!(recording_directory(root.path(), "Discord", "today", "application").is_err());
    }

    #[test]
    fn advanced_audio_preserves_managed_segment_options() {
        let mut command = vec!["gsr".into(), "-ac".into(), "opus".into(), "-ab".into(), "256".into(), "-c".into(), "segment".into()];
        configure_audio(&mut command, &json!({"capture_advanced":{"audio_codec":"aac","audio_bitrate":192,"audio_options":{"aac_coder":"fast"},"exclude_metadata":true}})).unwrap();
        assert_eq!(command[2], "aac"); assert_eq!(command[4], "192"); assert_eq!(command[6], "segment");
        assert!(command.contains(&"aac_coder=fast".to_string()));
        assert!(configure_audio(&mut command, &json!({"capture_advanced":{"audio_options":{"segment_time":"10"}}})).is_err());
    }
    #[test]
    fn saved_media_combines_ram_and_spool_without_destroying_sources() {
        let ram = buffer_storage::create().unwrap();
        let disk = tempfile::tempdir().unwrap();
        let mut t = Track::spawn(
            &ram,
            now(),
            "qa".into(),
            json!({"type":"video","name":"Synthetic QA","width":64,"height":64}),
            &["sleep".into(), "60".into()],
            String::new(),
        )
        .unwrap();
        t.offset = 0.;
        let mut listing = String::new();
        for (i, color) in ["red", "blue"].iter().enumerate() {
            let path = t.path.join(format!("{i:08}.mkv"));
            let args = vec![
                "ffmpeg".into(),
                "-v".into(),
                "error".into(),
                "-f".into(),
                "lavfi".into(),
                "-i".into(),
                format!("color={color}:s=64x64:r=10:d=2"),
                "-c:v".into(),
                "libx264".into(),
                "-preset".into(),
                "ultrafast".into(),
                path.to_string_lossy().into_owned(),
            ];
            util::run(&args, 20).unwrap();
            listing.push_str(&format!("{},{},{}\n", path.display(), i * 2, i * 2 + 2));
        }
        fs::write(t.path.join("segments.csv"), listing).unwrap();
        t.prune(-1., Some(2.5), disk.path()).unwrap();
        assert_ne!(t.rows[0].path.parent(), t.rows[1].path.parent());
        let folder = disk.path().join("QA project 'quoted'");
        fs::create_dir_all(folder.join("media")).unwrap();
        let staging = folder.join(".staging");
        fs::create_dir(&staging).unwrap();
        let item = save_track(&mut t, 0., 4., &folder, &staging)
            .unwrap()
            .unwrap();
        assert!((item["media_duration"].as_f64().unwrap() - 4.).abs() < 0.1);
        let path = folder.join(item["file"].as_str().unwrap());
        let args = vec![
            "ffmpeg".into(),
            "-v".into(),
            "error".into(),
            "-ss".into(),
            "3".into(),
            "-i".into(),
            path.to_string_lossy().into_owned(),
            "-frames:v".into(),
            "1".into(),
            "-f".into(),
            "rawvideo".into(),
            "-pix_fmt".into(),
            "rgb24".into(),
            "-".into(),
        ];
        let frame = util::run(&args, 20).unwrap();
        assert!(frame[2] > 200 && frame[0] < 30);
        assert!(t.rows.iter().all(|r| r.path.exists()));
        t.stop().unwrap();
        fs::remove_dir_all(ram).unwrap();
    }
    #[test]
    fn watchdog_ignores_pruning_but_fires_on_a_real_stall() {
        let ram = buffer_storage::create().unwrap();
        let mut t = Track::spawn(
            &ram,
            now(),
            "display:QA".into(),
            json!({"type":"video","name":"QA","width":64,"height":64}),
            &["sleep".into(), "60".into()],
            String::new(),
        )
        .unwrap();
        t.offset = 0.;
        t.last_new_segment_at = 0.;
        let mut listing = String::new();
        for i in 0..3 {
            let path = t.path.join(format!("{i:08}.mkv"));
            fs::write(&path, vec![3u8; 2048]).unwrap();
            listing.push_str(&format!("{},{},{}\n", path.display(), i * 2, i * 2 + 2));
        }
        fs::write(t.path.join("segments.csv"), listing).unwrap();
        t.refresh_segments().unwrap();
        assert_eq!(t.rows.len(), 3);
        let fresh = t.last_new_segment_at;
        // The ~300 s ring rotation removes the first segment while the encoder is fine.
        t.prune(4., None, &ram).unwrap();
        assert!(!t.path.join("00000000.mkv").exists());
        assert!(!segment_stalled(now() - t.origin, t.last_new_segment_at));
        assert_eq!(t.last_new_segment_at, fresh);
        // A producer that truly stops emitting media is still reported.
        t.last_new_segment_at = (now() - t.origin) - SEGMENT_STALL_SECONDS - 1.;
        assert!(segment_stalled(now() - t.origin, t.last_new_segment_at));
        t.stop().unwrap();
        fs::remove_dir_all(ram).unwrap();
    }
}
