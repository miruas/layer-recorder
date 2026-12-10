// SPDX-License-Identifier: GPL-3.0-only
//! Conservative packet-copy video export. Planning is pure; I/O stays on job threads.
use crate::jobs::Control;
use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Read},
    os::unix::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Arc,
};

#[derive(Debug)]
pub struct Input {
    pub file: String,
    pub start: f64,
    pub seek: f64,
    pub length: f64,
    pub gain: f64,
    source_duration: f64,
}
#[derive(Debug)]
pub struct Plan {
    pub video: Vec<Input>,
    pub audio: Vec<Input>,
    pub duration: f64,
}
fn n(v: &Value, k: &str, d: f64) -> f64 {
    v.get(k).map_or(d, |v| v.as_f64().unwrap_or(f64::NAN))
}
fn eq(a: f64, b: f64) -> bool {
    a.is_finite() && b.is_finite() && (a - b).abs() < 0.00001
}
fn neutral(c: &Value, video: bool) -> bool {
    let numeric = if video {
        vec![
            ("speed", 1.),
            ("opacity", 1.),
            ("rotation", 0.),
            ("crop_x", 0.),
            ("crop_y", 0.),
            ("crop_w", 1.),
            ("crop_h", 1.),
            ("brightness", 0.),
            ("contrast", 1.),
            ("saturation", 1.),
            ("gamma", 1.),
            ("temperature", 0.),
            ("tint", 0.),
            ("sharpness", 0.),
            ("border_width", 0.),
            ("fade_in", 0.),
            ("fade_out", 0.),
        ]
    } else {
        vec![("speed", 1.), ("fade_in", 0.), ("fade_out", 0.)]
    };
    numeric.iter().all(|(k, d)| eq(n(c, k, *d), *d))
        && [
            "reverse",
            "freeze",
            "blackout",
            "flip_x",
            "flip_y",
            "denoise",
            "normalize",
        ]
        .iter()
        .all(|k| c[*k].is_null() || c[*k] == false)
        && ["lut", "stabilization"]
            .iter()
            .all(|k| c[*k].as_str().unwrap_or("").is_empty())
        && (c["keys"].is_null() || c["keys"].is_object())
        && (c["speed_keys"].is_null() || c["speed_keys"].is_array())
        && c["keys"].as_object().is_none_or(|o| {
            o.values()
                .all(|v| v.as_array().is_some_and(|a| a.is_empty()))
        })
        && c["speed_keys"].as_array().is_none_or(|a| a.is_empty())
}
pub fn plan(project: &Value, model: &Value) -> Result<Plan> {
    if model["annotations"]
        .as_array()
        .is_some_and(|a| !a.is_empty())
        || model["subtitles"].as_array().is_some_and(|a| !a.is_empty())
    {
        bail!("Captions and drawing/privacy effects require rendering.");
    }
    let mut video = vec![];
    let mut audio = vec![];
    let mut end: f64 = 0.;
    for track in model["tracks"].as_array().context("No timeline tracks")? {
        if track["kind"] != "video" && track["kind"] != "audio" {
            bail!("Unknown track kind requires rendering.");
        }
        let isvideo = track["kind"] == "video";
        if track["mute"] == true || (isvideo && track["visible"] == false) {
            continue;
        }
        for c in track["clips"]
            .as_array()
            .context("Invalid timeline clips")?
        {
            if c["mute"] == true {
                continue;
            }
            if !neutral(c, isvideo) {
                bail!("Clip effects, speed changes or fades require rendering.");
            }
            let source = project["sources"]
                .as_array()
                .and_then(|rows| rows.iter().find(|s| s["id"] == c["source_id"]))
                .context("A clip source is missing")?;
            if (source["type"] == "video") != isvideo {
                bail!("Track and source types do not match.");
            }
            let input = Input {
                file: source["file"]
                    .as_str()
                    .context("Missing media path")?
                    .into(),
                start: n(c, "start", 0.),
                seek: n(c, "in", 0.),
                length: n(c, "length", 0.),
                gain: n(c, "gain", 1.),
                source_duration: n(source, "media_duration", 0.),
            };
            if !input.start.is_finite()
                || input.start < 0.
                || !input.seek.is_finite()
                || input.seek < 0.
                || !input.length.is_finite()
                || input.length <= 0.
                || !input.gain.is_finite()
                || !(0.0..=2.0).contains(&input.gain)
            {
                bail!("Invalid clip timing or audio gain.");
            }
            end = end.max(input.start + input.length);
            if isvideo {
                if !input.source_duration.is_finite()
                    || input.seek + input.length > input.source_duration + 0.00001
                {
                    bail!("The video range or source duration requires rendering.");
                }
                if !eq(n(c, "x", 0.), 0.)
                    || !eq(n(c, "y", 0.), 0.)
                    || !eq(n(c, "w", 0.), n(source, "width", -1.))
                    || !eq(n(c, "h", 0.), n(source, "height", -1.))
                    || !eq(n(model, "width", 0.), n(source, "width", -1.))
                    || !eq(n(model, "height", 0.), n(source, "height", -1.))
                {
                    bail!("Resizing, positioning or multiple screens require rendering.");
                }
                let ext = Path::new(&input.file)
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                if !["mkv", "mp4", "mov", "webm", "ts", "m4v"].contains(&ext.as_str()) {
                    bail!("This source format requires rendering.");
                }
                video.push(input);
            } else {
                audio.push(input);
            }
        }
    }
    if video.is_empty() || video.len() > 64 {
        bail!("Quick export needs between one and 64 video clips.");
    }
    video.sort_by(|a, b| a.start.total_cmp(&b.start));
    let mut duration = 0.;
    for clip in &video {
        if !eq(clip.start, duration) {
            bail!("Video gaps and overlaps require rendering.");
        }
        duration += clip.length;
    }
    if !eq(crate::model::duration(model), duration) || !eq(end, duration) {
        bail!("Timeline length differs from the video sequence; rendering is required.");
    }
    if audio.len() > 64 {
        bail!("Too many audio clips for quick export.");
    }
    Ok(Plan {
        duration,
        video,
        audio,
    })
}
fn media(root: &Path, file: &str) -> Result<PathBuf> {
    let p = Path::new(file);
    if p.is_absolute()
        || p.components()
            .any(|c| matches!(c, std::path::Component::ParentDir))
    {
        bail!("Source media must stay inside the recording folder.");
    }
    let p = root.join(p).canonicalize()?;
    if !p.starts_with(root) || !p.is_file() {
        bail!("Source media is missing or outside the recording folder.");
    }
    Ok(p)
}

fn probe(file: &Path, args: &[&str], control: Arc<Control>) -> Result<Value> {
    use std::{
        io,
        os::fd::AsRawFd,
        thread,
        time::{Duration, Instant},
    };
    const MAX_PROBE_BYTES: usize = 64 * 1024;
    control.check()?;
    let mut child = Command::new("ffprobe")
        .args(["-v", "error", "-of", "json"])
        .args(args)
        .arg(file)
        .process_group(0)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .context("Source validation needs FFprobe.")?;
    control.set_pid(child.id());
    let process = ChildGuard {
        child: &mut child,
        control: control.clone(),
    };
    let mut stdout = process.child.stdout.take().unwrap();
    let fd = stdout.as_raw_fd();
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        bail!("Could not inspect source metadata.");
    }
    let mut bytes = vec![];
    let deadline = Instant::now() + Duration::from_secs(3);
    let status = loop {
        control.check()?;
        if Instant::now() > deadline {
            bail!("Source inspection timed out. Choose Render instead.");
        }
        let mut part = [0u8; 4096];
        loop {
            match stdout.read(&mut part) {
                Ok(0) => break,
                Ok(count) => {
                    bytes.extend_from_slice(&part[..count]);
                    if bytes.len() > MAX_PROBE_BYTES {
                        bail!("Source metadata exceeds inspection limit.");
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e) => return Err(e.into()),
            }
        }
        if let Some(status) = process.child.try_wait()? {
            let _ = stdout
                .by_ref()
                .take(((MAX_PROBE_BYTES + 1).saturating_sub(bytes.len())) as u64)
                .read_to_end(&mut bytes);
            break status;
        }
        thread::sleep(Duration::from_millis(10));
    };
    if !status.success() || bytes.len() > MAX_PROBE_BYTES {
        bail!("Source metadata is unavailable. Choose Render instead.");
    }
    Ok(serde_json::from_slice(&bytes)?)
}

fn inspect_source(
    file: &Path,
    model: &Value,
    expected_duration: f64,
    control: Arc<Control>,
) -> Result<Value> {
    let info = probe(
        file,
        &[
            "-show_data_hash",
            "sha256",
            "-show_entries",
            "stream=codec_type,codec_name,profile,level,width,height,pix_fmt,sample_aspect_ratio,field_order,color_range,color_space,color_transfer,color_primaries,chroma_location,has_b_frames,time_base,start_time,extradata_hash:stream_tags=rotate:stream_side_data=rotation,displaymatrix:format=duration",
        ],
        control,
    )?;

    let stream = info["streams"]
        .as_array()
        .and_then(|streams| {
            streams
                .iter()
                .find(|stream| stream["codec_type"] == "video")
        })
        .context("Source has no video stream.")?;
    if !eq(n(stream, "width", -1.), n(model, "width", 0.))
        || !eq(n(stream, "height", -1.), n(model, "height", 0.))
    {
        bail!("Actual source dimensions differ from the canvas. Choose Render instead.");
    }
    // Unspecified SAR is square-pixel default in GSR sources. Explicit non-square
    // aspect or a display transform must follow the compositor's normalization.
    if !matches!(
        stream["sample_aspect_ratio"].as_str(),
        None | Some("N/A" | "0:1" | "0:0" | "1:1")
    ) {
        bail!("Anamorphic video requires rendering to preserve canvas geometry.");
    }
    if stream["tags"]["rotate"]
        .as_str()
        .is_some_and(|r| r.parse::<f64>().ok() != Some(0.))
        || stream["side_data_list"].as_array().is_some_and(|rows| {
            rows.iter().any(|row| {
                row.get("displaymatrix").is_some()
                    || row["rotation"].as_f64().is_some_and(|r| r != 0.)
            })
        })
    {
        bail!("Video display rotation requires rendering.");
    }
    let actual = info["format"]["duration"]
        .as_str()
        .and_then(|s| s.parse::<f64>().ok())
        .context("Unknown source duration requires rendering.")?;
    if !actual.is_finite() || (actual - expected_duration).abs() > 0.001 {
        bail!("Actual source duration differs from the complete clip. Choose Render instead.");
    }
    Ok(info)
}

#[derive(Debug)]
pub(crate) struct CopyUnavailable(anyhow::Error);

impl std::fmt::Display for CopyUnavailable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.0)
    }
}

impl std::error::Error for CopyUnavailable {}

const CUT_TOLERANCE: f64 = 0.00051;
const MAX_ENCODE_SECONDS: f64 = 4.;

#[derive(Clone, Copy)]
struct Packet {
    pts: f64,
    keyframe: bool,
}

fn packets_near(file: &Path, time: f64, control: &Arc<Control>) -> Result<Vec<Packet>> {
    let interval = format!("{:.6}%+#300", time + CUT_TOLERANCE);
    let info = probe(
        file,
        &[
            "-select_streams",
            "v:0",
            "-read_intervals",
            &interval,
            "-show_entries",
            "packet=pts_time,dts_time,flags",
        ],
        control.clone(),
    )?;
    let mut packets = Vec::new();
    for packet in info["packets"]
        .as_array()
        .context("No video packets at the cut.")?
    {
        let read_time = |key: &str| packet[key].as_str().and_then(|s| s.parse::<f64>().ok());
        let pts = read_time("pts_time").context("Missing video timestamp.")?;
        let flags = packet["flags"]
            .as_str()
            .context("Missing video packet flags.")?;
        if flags.contains('D') {
            continue;
        }
        if !read_time("dts_time").is_some_and(|dts| eq(pts, dts))
            || packets.last().is_some_and(|p: &Packet| pts <= p.pts)
        {
            bail!("This cut has reordered or discontinuous video timestamps.");
        }
        packets.push(Packet {
            pts,
            keyframe: flags.starts_with('K'),
        });
    }
    Ok(packets)
}

struct Cut {
    file: PathBuf,
    length: f64,
    first: f64,
    end: Option<f64>,
    copy_from: Option<f64>,
    encode_frames: usize,
}

impl Cut {
    fn encode_duration(&self) -> f64 {
        self.copy_from
            .or(self.end)
            .unwrap_or(self.first + self.length)
            - self.first
    }
}

fn plan_cut(file: &Path, clip: &Input, control: &Arc<Control>) -> Result<Cut> {
    let packets = packets_near(file, clip.seek, control)?;
    let start_index = packets
        .iter()
        .position(|p| p.pts + CUT_TOLERANCE >= clip.seek)
        .context("The first frame is outside the bounded cut window.")?;
    let first = packets[start_index].pts;
    let requested_end = clip.seek + clip.length;
    let end = if eq(requested_end, clip.source_duration) {
        None
    } else {
        let points = packets_near(file, requested_end, control)?;
        Some(
            points
                .iter()
                .find(|p| p.pts + CUT_TOLERANCE >= requested_end)
                .context("The final frame is outside the bounded cut window.")?
                .pts,
        )
    };
    if end.is_some_and(|t| t <= first) {
        bail!("The video range is shorter than one frame.");
    }
    let last = end.unwrap_or(clip.source_duration);
    let mut encode_frames = 0;
    let mut copy_from = None;
    for p in &packets[start_index..] {
        if p.pts >= last - 0.00001 {
            break;
        }
        if p.keyframe {
            copy_from = Some(p.pts);
            break;
        }
        encode_frames += 1;
    }
    let cut = Cut {
        file: file.to_owned(),
        length: clip.length,
        first,
        end,
        copy_from,
        encode_frames,
    };
    if copy_from.is_none()
        && packets
            .last()
            .is_none_or(|p| end.map_or(packets.len() == 300, |end| p.pts < end - 0.00001))
    {
        bail!("The next keyframe is outside the bounded cut window.");
    }
    if encode_frames > 0 && cut.encode_duration() > MAX_ENCODE_SECONDS {
        bail!("The next keyframe is too far away for a partial encode.");
    }
    Ok(cut)
}

struct Concat {
    recipe: tempfile::NamedTempFile,
    _parts: Option<tempfile::TempDir>,
    smart_codec: Option<&'static str>,
    encoded_frames: usize,
}

fn write_part(
    list: &mut impl std::io::Write,
    file: &Path,
    input: Option<f64>,
    output: Option<f64>,
    length: f64,
) -> Result<()> {
    let file = file
        .to_str()
        .filter(|s| !s.contains(['\n', '\r']))
        .context("This media path cannot be written to a concat list.")?;
    writeln!(list, "file 'file:{}'", file.replace('\'', "'\\''"))?;
    if let Some(input) = input {
        writeln!(list, "inpoint {input:.6}")?;
    }
    if let Some(output) = output {
        writeln!(list, "outpoint {output:.6}")?;
    }
    writeln!(list, "duration {length:.6}")?;
    Ok(())
}

fn prepare_part(cmd: &mut Command, target: &Path, control: &Arc<Control>) -> Result<()> {
    let errors = tempfile::tempfile()?;
    cmd.arg(target)
        .process_group(0)
        .stdout(Stdio::null())
        .stderr(Stdio::from(errors.try_clone()?));
    control.check()?;
    let mut child = cmd.spawn().context("Could not prepare the cut.")?;
    control.set_pid(child.id());
    let guard = ChildGuard {
        child: &mut child,
        control: control.clone(),
    };
    control.check()?;
    let status = guard.child.wait()?;
    control.check()?;
    if !status.success() {
        bail!("Could not prepare the cut: {}", error_tail(errors)?);
    }
    Ok(())
}

fn concat_input(
    root: &Path,
    parent: &Path,
    model: &Value,
    clips: &[Input],
    control: &Arc<Control>,
) -> Result<Concat> {
    use std::{collections::HashMap, io::Write};
    let mut recipe = tempfile::Builder::new()
        .suffix(".ffconcat")
        .tempfile_in(parent)?;
    writeln!(recipe, "ffconcat version 1.0")?;
    let mut inspected = HashMap::<&str, (PathBuf, Value)>::new();
    let mut stream = None;
    let mut cuts = Vec::with_capacity(clips.len());

    for clip in clips {
        let (file, info) = match inspected.entry(&clip.file) {
            std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
            std::collections::hash_map::Entry::Vacant(entry) => {
                let file = media(root, &clip.file)?;
                let info = inspect_source(&file, model, clip.source_duration, control.clone())?;
                entry.insert((file, info))
            }
        };
        let current = &info["streams"][0];
        if info["streams"]
            .as_array()
            .is_none_or(|streams| streams.len() != 1)
            || current["has_b_frames"] != 0
            || !matches!(
                current["codec_name"].as_str(),
                Some("h264" | "hevc" | "av1")
            )
            || current["extradata_hash"].as_str().is_none()
            || !current["start_time"]
                .as_str()
                .and_then(|s| s.parse::<f64>().ok())
                .is_some_and(|t| eq(t, 0.))
        {
            bail!(
                "Joining and cutting require zero-start video-only streams with no reordered frames."
            );
        }
        if stream.as_ref().is_some_and(|first| first != current) {
            bail!("Video streams use different settings.");
        }
        stream.get_or_insert_with(|| current.clone());
        cuts.push(plan_cut(file, clip, control)?);
    }
    let encoded_frames = cuts.iter().map(|cut| cut.encode_frames).sum();
    if encoded_frames == 0 {
        for cut in cuts {
            write_part(&mut recipe, &cut.file, Some(cut.first), cut.end, cut.length)?;
        }
        recipe.flush()?;
        return Ok(Concat {
            recipe,
            _parts: None,
            smart_codec: None,
            encoded_frames,
        });
    }

    // LosslessCut's Smart Cut workflow encodes the head up to the next
    // keyframe and stream-copies the remaining packets. The two encoders can
    // use different parameter sets. Put the correct headers in-band at IDRs
    // before feeding the pieces to the concat demuxer.
    let stream = stream.context("No video stream to cut.")?;
    if stream["pix_fmt"] != "yuv420p"
        || matches!(
            stream["color_transfer"].as_str(),
            Some("smpte2084" | "arib-std-b67")
        )
        || !matches!(
            stream["field_order"].as_str(),
            None | Some("unknown" | "progressive")
        )
    {
        bail!("Partial encoding requires progressive 8-bit SDR video.");
    }
    let (codec, encoder, repeat_headers, annex_b) = match stream["codec_name"].as_str() {
        Some("hevc") => (
            "hevc",
            "libx265",
            [
                "-x265-params",
                "pools=4:frame-threads=2:repeat-headers=1:open-gop=0:log-level=error",
            ],
            "hevc_mp4toannexb",
        ),
        Some("h264") => (
            "h264",
            "libx264",
            ["-x264-params", "repeat-headers=1:open-gop=0"],
            "h264_mp4toannexb",
        ),
        _ => bail!("Partial encoding currently requires H.264 or HEVC."),
    };
    let parts = tempfile::Builder::new()
        .prefix(".layer-cut-")
        .tempdir_in(parent)?;
    for (index, cut) in cuts.into_iter().enumerate() {
        let mut head_length = 0.;
        if cut.encode_frames > 0 {
            let target = parts.path().join(format!("head-{index}.mkv"));
            let mut cmd = Command::new("ffmpeg");
            cmd.args([
                "-v",
                "error",
                "-xerror",
                "-nostdin",
                "-y",
                "-threads",
                "4",
                "-ss",
                &format!("{:.6}", cut.first),
                "-i",
            ])
            .arg(&cut.file)
            .args([
                "-map",
                "0:v:0",
                "-an",
                "-frames:v",
                &cut.encode_frames.to_string(),
                "-fps_mode",
                "passthrough",
                "-c:v",
                encoder,
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "16",
                "-bf",
                "0",
                "-threads",
                "4",
            ])
            .args(repeat_headers);
            prepare_part(&mut cmd, &target, control)?;
            head_length = cut.encode_duration();
            let duration = if cut.copy_from.is_some() {
                head_length
            } else {
                cut.length
            };
            write_part(&mut recipe, &target, None, None, duration)?;
        }
        if let Some(from) = cut.copy_from {
            let target = parts.path().join(format!("copy-{index}.mkv"));
            let mut cmd = Command::new("ffmpeg");
            cmd.args([
                "-v",
                "error",
                "-xerror",
                "-nostdin",
                "-y",
                "-ss",
                &format!("{from:.6}"),
                "-i",
            ])
            .arg(&cut.file)
            .args(["-map", "0:v:0", "-an", "-c:v", "copy", "-bsf:v", annex_b]);
            if let Some(end) = cut.end {
                cmd.args(["-t", &format!("{:.6}", end - from)]);
            }
            prepare_part(&mut cmd, &target, control)?;
            write_part(&mut recipe, &target, None, None, cut.length - head_length)?;
        }
    }
    recipe.flush()?;
    Ok(Concat {
        recipe,
        _parts: Some(parts),
        smart_codec: Some(codec),
        encoded_frames,
    })
}

struct ChildGuard<'a> {
    child: &'a mut std::process::Child,
    control: Arc<Control>,
}

impl Drop for ChildGuard<'_> {
    fn drop(&mut self) {
        if !matches!(self.child.try_wait(), Ok(Some(_))) {
            unsafe {
                libc::kill(-(self.child.id() as i32), libc::SIGKILL);
            }
            let _ = self.child.wait();
        }
        self.control.set_pid(0);
    }
}

fn error_tail(mut file: fs::File) -> Result<String> {
    use std::io::{Seek, SeekFrom};
    let mut result = String::new();
    file.seek(SeekFrom::End(-(file.metadata()?.len().min(3500) as i64)))?;
    file.read_to_string(&mut result)?;
    Ok(result)
}

pub fn run(request: &Value, control: Arc<Control>, progress: impl Fn(f64)) -> Result<Value> {
    let path =
        Path::new(request["path"].as_str().context("Missing project path")?).canonicalize()?;
    let metadata = fs::metadata(&path)?;
    if !metadata.is_file() || metadata.len() > 32 * 1024 * 1024 {
        bail!("Invalid project file.");
    }
    let project: Value = serde_json::from_slice(&fs::read(&path)?)?;
    if project["format"] != "katman" || project["version"] != 1 {
        bail!("Unsupported project format.");
    }
    let model = request.get("model").unwrap_or(&project["studio"]);
    let plan = plan(&project, model)?;
    let root = path.parent().unwrap();
    let first = &plan.video[0];
    let video_file = media(root, &first.file)?;
    let needs_concat =
        plan.video.len() > 1 || !eq(first.seek, 0.) || !eq(first.length, first.source_duration);
    let destination = PathBuf::from(
        request["output"]
            .as_str()
            .context("Choose an export destination")?,
    );
    if !destination.is_absolute() {
        bail!("Export destination must be an absolute path.");
    }
    let parent = destination.parent().context("Missing destination folder")?;
    fs::create_dir_all(parent)?;
    let parent = parent.canonicalize()?;
    let destination = parent.join(destination.file_name().context("Missing filename")?);
    if destination.exists() || destination == path || destination.starts_with(root.join("media")) {
        bail!("Choose a new destination outside the original media folder.");
    }
    let ext = destination
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if !["mp4", "mkv", "mov"].contains(&ext.as_str()) {
        bail!("Original-quality export supports MP4, MOV and MKV.");
    }
    let listing = if needs_concat {
        Some(concat_input(root, &parent, model, &plan.video, &control).map_err(CopyUnavailable)?)
    } else {
        inspect_source(&video_file, model, plan.duration, control.clone())
            .map_err(CopyUnavailable)?;
        None
    };
    let smart_codec = listing.as_ref().and_then(|input| input.smart_codec);
    let encoded_frames = listing.as_ref().map_or(0, |input| input.encoded_frames);
    let temp = tempfile::Builder::new()
        .prefix(".layer-quick-")
        .suffix(&format!(".{ext}"))
        .tempfile_in(&parent)?;
    let errors = tempfile::tempfile()?;
    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-hide_banner", "-v", "error", "-nostdin", "-y"]);
    if let Some(listing) = &listing {
        cmd.args([
            "-f",
            "concat",
            "-safe",
            "0",
            "-protocol_whitelist",
            "file",
            "-auto_convert",
            "0",
            "-i",
        ])
        .arg(listing.recipe.path());
    } else {
        cmd.arg("-i").arg(&video_file);
    }
    for input in &plan.audio {
        cmd.args([
            "-ss",
            &format!("{:.7}", input.seek),
            "-t",
            &format!("{:.7}", input.length),
            "-i",
        ])
        .arg(media(root, &input.file)?);
    }
    cmd.args(["-map", "0:v:0", "-c:v", "copy"]);
    if smart_codec.is_some() {
        cmd.arg("-xerror");
    }
    if ext == "mp4" || ext == "mov" {
        // These sample entries permit new parameter sets in the bitstream.
        match smart_codec {
            Some("hevc") => {
                cmd.args(["-tag:v", "hev1"]);
            }
            Some("h264") => {
                cmd.args(["-tag:v", "avc3"]);
            }
            _ => {}
        }
    }
    if plan.audio.is_empty() {
        cmd.arg("-an");
    } else {
        let mut filters = vec![];
        let mut labels = String::new();
        for (i, input) in plan.audio.iter().enumerate() {
            let idx = i + 1;
            filters.push(format!("[{idx}:a:0]asetpts=PTS-STARTPTS,volume={:.7},adelay={}:all=1,apad,atrim=duration={:.7}[a{idx}]",input.gain,(input.start*1000.).round()as u64,plan.duration));
            labels.push_str(&format!("[a{idx}]"));
        }
        filters.push(format!("{labels}amix=inputs={}:normalize=0:duration=longest,alimiter=limit=0.95:latency=1[aout]",plan.audio.len()));
        cmd.args([
            "-filter_complex_threads",
            "2",
            "-filter_complex",
            &filters.join(";"),
            "-map",
            "[aout]",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
        ]);
    }
    // Do not map container-attached audio: Layer audio tracks are independent and
    // selected explicitly. Concat boundary checks run before the export starts.
    cmd.args([
        "-t",
        &format!("{:.7}", plan.duration),
        "-map_metadata",
        "-1",
    ]);
    if ext == "mp4" || ext == "mov" {
        cmd.args(["-movflags", "+faststart"]);
    }
    cmd.args(["-progress", "pipe:1", "-stats_period", "0.2"])
        .arg(temp.path())
        .process_group(0)
        .stdout(Stdio::piped())
        .stderr(Stdio::from(errors.try_clone()?));
    control.check()?;
    let mut child = cmd.spawn().context("Could not start packet-copy export")?;
    control.set_pid(child.id());
    let guard = ChildGuard {
        child: &mut child,
        control: control.clone(),
    };
    control.check()?;
    for line in BufReader::new(guard.child.stdout.take().unwrap()).lines() {
        let line = line?;
        control.check()?;
        if let Some(v) = line
            .strip_prefix("out_time_us=")
            .and_then(|v| v.parse::<f64>().ok())
        {
            progress((v / 1e6 / plan.duration).clamp(0., 0.995));
        }
    }
    let status = guard.child.wait()?;
    control.check()?;
    if !status.success() {
        let error = error_tail(errors)?;
        return Err(
            CopyUnavailable(anyhow::anyhow!("Original-quality export failed. {error}")).into(),
        );
    }
    if temp.as_file().metadata()?.len() == 0 {
        bail!("Export produced no media.");
    }
    control.check()?;
    fs::hard_link(temp.path(), &destination)
        .context("Destination already exists or cannot be created")?;
    progress(1.);
    Ok(json!({"file":destination,
            "method":if encoded_frames > 0 {"video_smart_cut"} else if needs_concat {"video_concat_copy"} else {"video_stream_copy"},
            "video_reencoded":encoded_frames > 0, "encoded_boundary_frames":encoded_frames,
            "audio_mixed":!plan.audio.is_empty()}))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn fixture() -> (Value, Value) {
        (
            json!({"sources":[{"id":"v","type":"video","file":"media/source.mkv","width":640,"height":360,"media_duration":2}]}),
            json!({"width":640,"height":360,"tracks":[{"kind":"video","clips":[{"source_id":"v","start":0,"in":0,"length":2,"x":0,"y":0,"w":640,"h":360}]}]}),
        )
    }
    #[test]
    fn accepts_only_identity_video() {
        let (p, m) = fixture();
        assert!(plan(&p, &m).is_ok());
        for (k, v) in [
            ("opacity", json!(0.5)),
            ("in", json!(0.1)),
            ("rotation", json!(10)),
            ("blackout", json!(true)),
            ("crop_w", json!(0.8)),
        ] {
            let mut changed = m.clone();
            changed["tracks"][0]["clips"][0][k] = v;
            assert!(plan(&p, &changed).is_err(), "{k}");
        }
        let mut changed = m.clone();
        changed["annotations"] = json!([{"kind":"redact"}]);
        assert!(plan(&p, &changed).is_err());
    }
    #[test]
    fn refuses_compositing_and_changed_canvas() {
        let (p, mut m) = fixture();
        let extra = m["tracks"][0]["clips"][0].clone();
        m["tracks"][0]["clips"].as_array_mut().unwrap().push(extra);
        assert!(plan(&p, &m).is_err());
        let (p, mut m) = fixture();
        m["width"] = json!(1280);
        assert!(plan(&p, &m).is_err());
    }
    #[test]
    fn excludes_hidden_tracks_but_retains_audio_timing() {
        let (mut p, mut m) = fixture();
        p["sources"]
            .as_array_mut()
            .unwrap()
            .push(json!({"id":"a","type":"audio","file":"media/audio.mkv"}));
        m["tracks"].as_array_mut().unwrap().push(json!({"kind":"audio","clips":[{"source_id":"a","start":0.2,"in":0.3,"length":1.5,"gain":0.7}]}));
        let result = plan(&p, &m).unwrap();
        assert_eq!(result.audio.len(), 1);
        assert_eq!(result.audio[0].start, 0.2);
        m["tracks"][1]["mute"] = json!(true);
        assert!(plan(&p, &m).unwrap().audio.is_empty());
    }
    #[test]
    fn hidden_or_muted_tail_still_preserves_canonical_timeline_duration() {
        let (mut p, mut m) = fixture();
        p["sources"]
            .as_array_mut()
            .unwrap()
            .push(json!({"id":"a","type":"audio","file":"media/audio.mkv"}));
        m["tracks"].as_array_mut().unwrap().push(json!({"kind":"audio","mute":true,"clips":[{"source_id":"a","start":0,"in":0,"length":5}]}));
        assert!(
            plan(&p, &m)
                .unwrap_err()
                .to_string()
                .contains("Timeline length")
        );
    }
    fn hashes(path: &Path) -> Vec<String> {
        let r = Command::new("ffprobe")
            .args([
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_packets",
                "-show_data_hash",
                "sha256",
                "-show_entries",
                "packet=data_hash",
                "-of",
                "csv=p=0",
            ])
            .arg(path)
            .output()
            .unwrap();
        assert!(r.status.success());
        String::from_utf8(r.stdout)
            .unwrap()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    fn frame_hashes(path: &Path) -> Vec<String> {
        let result = Command::new("ffmpeg")
            .args(["-v", "error", "-xerror", "-threads", "2", "-i"])
            .arg(path)
            .args(["-map", "0:v:0", "-f", "framemd5", "-"])
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        String::from_utf8(result.stdout)
            .unwrap()
            .lines()
            .filter(|line| !line.starts_with('#'))
            .map(|line| line.rsplit(',').next().unwrap().trim().to_owned())
            .collect()
    }

    #[test]
    fn concat_keeps_the_selected_packets_in_timeline_order() {
        if Command::new("ffmpeg").arg("-version").output().is_err() {
            return;
        }
        let dir = tempfile::tempdir().unwrap();
        let filename = "video 'take'.mkv";
        let source = dir.path().join(filename);
        let status = Command::new("ffmpeg")
            .args([
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=640x360:r=25:d=2",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-bf",
                "0",
                "-g",
                "25",
                "-x264-params",
                "scenecut=0:open-gop=0",
            ])
            .arg(&source)
            .status()
            .unwrap();
        assert!(status.success());
        let (mut project, mut model) = fixture();
        project["format"] = json!("katman");
        project["version"] = json!(1);
        project["sources"][0]["file"] = json!(filename);
        model["fps"] = json!(25);
        let template = model["tracks"][0]["clips"][0].clone();
        let mut tail = template.clone();
        tail["in"] = json!(1.);
        tail["length"] = json!(1.);
        let mut head = template;
        head["start"] = json!(1.);
        head["length"] = json!(0.48);
        model["tracks"][0]["clips"] = json!([head, tail]);
        let path = dir.path().join("project.katman");
        fs::write(&path, serde_json::to_vec(&project).unwrap()).unwrap();
        let output = dir.path().join("output.mp4");
        let mut request = json!({"path":path,"model":model,"output":output});
        let data = run(&request, Control::standalone(), |_| {}).unwrap();
        assert_eq!(data["method"], "video_concat_copy");
        let packets = hashes(&source);
        assert_eq!(hashes(&output), [&packets[25..], &packets[..12]].concat());

        let output = dir.path().join("non-keyframe.mp4");
        request["output"] = json!(output);
        request["model"]["tracks"][0]["clips"][1]["in"] = json!(0.96);
        let result = run(&request, Control::standalone(), |_| {}).unwrap();
        assert_eq!(result["method"], "video_smart_cut");
        assert_eq!(result["encoded_boundary_frames"], 1);
        let decoded = frame_hashes(&output);
        let reference = frame_hashes(&source);
        assert_eq!(decoded.len(), 37);
        assert_eq!(decoded[1..25], reference[25..49]);
        assert_eq!(decoded[25..], reference[..12]);
    }
    #[test]
    fn hevc_smart_cut_keeps_decoded_body_and_frame_count() {
        if Command::new("ffmpeg").arg("-version").output().is_err() {
            return;
        }
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir(dir.path().join("media")).unwrap();
        let source = dir.path().join("media/source.mkv");
        let status = Command::new("ffmpeg")
            .args([
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=640x360:r=60:d=2",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-bf",
                "0",
                "-x265-params",
                "pools=2:frame-threads=2:keyint=60:scenecut=0:open-gop=0:log-level=error",
            ])
            .arg(&source)
            .status()
            .unwrap();
        assert!(status.success());
        let (mut project, mut model) = fixture();
        project["format"] = json!("katman");
        project["version"] = json!(1);
        model["fps"] = json!(60);
        model["tracks"][0]["clips"][0]["in"] = json!(0.032623045);
        model["tracks"][0]["clips"][0]["length"] = json!(1.5);
        let path = dir.path().join("project.katman");
        fs::write(&path, serde_json::to_vec(&project).unwrap()).unwrap();
        let reference = frame_hashes(&source);
        for filename in ["smart.mp4", "smart.mkv", "smart.mov"] {
            let output = dir.path().join(filename);
            let request = json!({"path":path,"model":model,"output":output});
            let result = run(&request, Control::standalone(), |_| {}).unwrap();
            assert_eq!(result["encoded_boundary_frames"], 58);
            let decoded = frame_hashes(&output);
            assert_eq!(decoded.len(), 90, "{filename}");
            assert_eq!(decoded[58..], reference[60..92], "{filename}");
        }
    }

    #[test]
    fn real_packet_copy_keeps_video_samples_and_mixes_audio() {
        if Command::new("ffmpeg").arg("-version").output().is_err() {
            return;
        }
        let dir = tempfile::tempdir().unwrap();
        let media_dir = dir.path().join("media");
        fs::create_dir(&media_dir).unwrap();
        let file = media_dir.join("source.mkv");
        let status = Command::new("ffmpeg")
            .args([
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=640x360:r=25:d=1",
                "-c:v",
                "ffv1",
                "-threads",
                "1",
            ])
            .arg(&file)
            .status()
            .unwrap();
        assert!(status.success());
        let audio = media_dir.join("tone.wav");
        assert!(
            Command::new("ffmpeg")
                .args([
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1"
                ])
                .arg(&audio)
                .status()
                .unwrap()
                .success()
        );
        let (mut p, mut m) = fixture();
        m["fps"] = json!(25);
        m["tracks"][0]["clips"][0]["length"] = json!(1);
        p["sources"][0]["media_duration"] = json!(1);
        p["sources"]
            .as_array_mut()
            .unwrap()
            .push(json!({"id":"a","type":"audio","file":"media/tone.wav"}));
        m["tracks"]
            .as_array_mut()
            .unwrap()
            .push(json!({"kind":"audio","clips":[{"source_id":"a","start":0,"in":0,"length":1}]}));
        p["format"] = json!("katman");
        p["version"] = json!(1);
        p["studio"] = m.clone();
        let path = dir.path().join("project.katman");
        fs::write(&path, serde_json::to_vec(&p).unwrap()).unwrap();
        let dest = dir.path().join("output.mkv");
        let request = json!({"path":path,"model":m,"output":dest});
        let data = run(&request, Control::standalone(), |_| {}).unwrap();
        assert_eq!(data["video_reencoded"], false);
        assert_eq!(data["audio_mixed"], true);
        assert_eq!(hashes(&file), hashes(&dest));
        assert!(run(&request, Control::standalone(), |_| {}).is_err());
        let v: Value = serde_json::from_slice(
            &Command::new("ffprobe")
                .args(["-v", "error", "-show_streams", "-of", "json"])
                .arg(&dest)
                .output()
                .unwrap()
                .stdout,
        )
        .unwrap();
        assert!(
            v["streams"]
                .as_array()
                .unwrap()
                .iter()
                .any(|s| s["codec_name"] == "aac")
        );
        let sar = media_dir.join("sar.mkv");
        assert!(
            Command::new("ffmpeg")
                .args(["-v", "error", "-i"])
                .arg(&file)
                .args(["-vf", "setsar=2", "-c:v", "ffv1", "-threads", "1"])
                .arg(&sar)
                .status()
                .unwrap()
                .success()
        );
        let mut sar_project = p.clone();
        sar_project["sources"][0]["file"] = json!("media/sar.mkv");
        let sar_path = dir.path().join("sar.katman");
        fs::write(&sar_path, serde_json::to_vec(&sar_project).unwrap()).unwrap();
        let sar_output = dir.path().join("sar-output.mkv");
        let mut sar_request = request.clone();
        sar_request["path"] = json!(sar_path);
        sar_request["output"] = json!(sar_output);
        assert!(
            run(&sar_request, Control::standalone(), |_| {})
                .unwrap_err()
                .to_string()
                .contains("Anamorphic")
        );
        assert!(!sar_output.exists());
        let blocked = dir.path().join("blocked.mkv");
        let mut cancelled = request.clone();
        cancelled["output"] = json!(blocked);
        let control = Control::standalone();
        control.cancel_work();
        assert!(run(&cancelled, control, |_| {}).is_err());
        assert!(!blocked.exists());
        assert!(!fs::read_dir(dir.path()).unwrap().any(|e| {
            e.unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".layer-quick-")
        }));
    }
}

/// Headless fast export: no window, Python worker or compositor initialization.
pub fn cli() -> Option<Result<()>> {
    let args: Vec<String> = std::env::args().collect();
    let index = args.iter().position(|s| s == "--quick-export")?;
    Some((|| {
        let path = args
            .get(index + 1)
            .context("--quick-export requires a project path")?;
        let output = args
            .windows(2)
            .find(|a| a[0] == "--output")
            .map(|a| a[1].as_str())
            .context("--output is required")?;
        let doc = crate::model::Document::load(Path::new(path))?;
        let output = if Path::new(output).is_absolute() {
            PathBuf::from(output)
        } else {
            std::env::current_dir()?.join(output)
        };
        static CANCEL: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
        extern "C" fn stop(_: i32) {
            CANCEL.store(true, std::sync::atomic::Ordering::SeqCst);
        }
        unsafe {
            libc::signal(libc::SIGTERM, stop as *const () as libc::sighandler_t);
            libc::signal(libc::SIGINT, stop as *const () as libc::sighandler_t);
        }
        let control = Control::standalone();
        let weak = Arc::downgrade(&control);
        std::thread::spawn(move || {
            while let Some(control) = weak.upgrade() {
                if CANCEL.load(std::sync::atomic::Ordering::SeqCst) {
                    control.cancel_work();
                    break;
                }
                drop(control);
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
        });
        let result = run(
            &json!({"path":doc.path,"model":doc.model,"output":output}),
            control,
            |_| {},
        )?;
        println!("{result}");
        Ok(())
    })())
}
