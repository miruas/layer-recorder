# Quick original-video export

Drag a clip's left or right edge to shorten it and preview the cut while dragging.
The **Edit** menu also offers **Trim start to playhead** and **Trim end to
playhead**. Trim edits are undoable and preserve the source files.

In **Export**, **Copy original video when possible** tries packet-copy first.
It preserves the original codec, frame rate, resolution and encoded video
quality. Selected independent audio clips retain their timing and gain and are
mixed to 48 kHz AAC at 192 kbps.

Quick export accepts a contiguous sequence of unmodified, canvas-sized video
clips starting at zero. The native worker adapts the
[LosslessCut stream-copy concat workflow](https://github.com/mifi/lossless-cut/blob/717376cfb3ba172e87a687ee8a29b2f3bd5cca4c/src/renderer/src/hooks/useFfmpegOperations.ts)
to Layer's existing FFmpeg pipeline. FFprobe checks geometry, display metadata,
codec configuration and cut boundaries before handing the ranges to FFmpeg.
Cuts and joins currently require compatible H.264, HEVC or AV1 video-only
sources with zero start timestamps and no reordered frames. An in-point must
land on a seekable keyframe and an out-point on a frame boundary or the source
end. A single complete video retains the direct remux path.

The desktop export uses the selected render settings when the sources or cuts
cannot be copied safely. Timeline gaps, overlaps, transforms, captions and
effects also use the accurate renderer. MP4, MOV and MKV support packet-copy
when the container accepts the source codec. Outputs publish only after
completion. Cancellation removes temporary media and existing output files are
protected.

The headless command uses the same native worker without opening a window:

```sh
layer export /path/to/project.katman --output /path/to/clip.mp4 --fast
```

An ineligible command reports the reason instead of silently switching methods.
Normal `layer export` retains the accurate compositor.

## Render speed controls

Normal export provides **Fastest**, **Balanced** and **Better compression**.
They choose codec-specific speed presets while preserving the selected quality:
x264/x265 use `ultrafast`/`fast`/`slow`; NVENC uses `p1`/`p4`/`p7`; CPU AV1 uses
`cpu-used` 8/6/4. File sizes and encoding efficiency can differ at the same quality
setting. VA-API speed controls are driver-specific, so the generic selector is
disabled for VA-API. The renderer API accepts explicit `vaapi_quality` levels
when supported by the device.

The renderer also accepts validated `threads` and `filter_threads` values from
0 (automatic) to 64. Defaults remain 4 and 2. More threads are not always faster,
particularly when several high-resolution sources compete for memory bandwidth.
Static transform scales no longer evaluate animated dimensions on every frame;
redundant final scale/pad operations are omitted only when proven equivalent.
Generated-media regressions compare optimized and reference frames byte for byte.

## Example measurements

Joining two cuts into a three-second, 1920 × 1080, 60 FPS H.264 MP4 took a
median of 0.206 seconds through packet-copy concat and 0.984 seconds through
the default libx264 renderer across three generated-media runs without audio.
Source generation was excluded.

One generated-media run on Linux x86-64 used a three-second 1920 × 1080, 60 FPS
H.264 video with two synthetic audio sources. Original-video copying plus AAC mix
took 0.134 seconds; the default libx264 `fast`, quality 20 compositor export took
1.036 seconds. The copied video's encoded packet SHA-256 hashes matched the
source. Outputs were 10.4 MB and 3.9 MB respectively: copying preserves the input
encoding rather than improving its compression. This short warm-system example
is not a general speedup or hardware guarantee. Source creation was excluded.
