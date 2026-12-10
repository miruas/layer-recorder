# Quick original-video export

Drag a clip’s left or right edge to shorten it and preview the cut. The
timeline shows the kept duration while dragging. **Trim start** and **Trim end**
cut to the playhead. **In** and **Out** preview the first and last kept frames.
**Link audio** is on by default and applies video trims to synchronized audio
from the same recording. Turn it off for an independent edit. The linked
change is one undo step and preserves source files.

In **Export**, **Smart cut & concat** preserves the original codec, frame rate
and resolution when it can copy the video. A cut on a seekable keyframe
copies the entire selected range. If an in-point falls between keyframes, the
native worker adapts the
[LosslessCut Smart Cut workflow](https://github.com/mifi/lossless-cut/blob/717376cfb3ba172e87a687ee8a29b2f3bd5cca4c/src/renderer/src/smartcut.ts).
It encodes only the frames before the next keyframe, then joins them to the
original video packets. Cuts entirely within one GOP may need to encode all
the selected frames. Selected independent audio clips retain their timing
and gain and are mixed to 48 kHz AAC at 192 kbps.

Quick export accepts a contiguous sequence of unmodified, canvas-sized video
clips starting at zero. FFprobe checks geometry, display metadata, codec
configuration and cut boundaries. Joining or cutting requires compatible
zero-start, video-only streams without reordered frames. Packet-copy supports
H.264, HEVC and AV1. Partial encoding supports progressive, 8-bit SDR H.264
and HEVC when the required boundary segment is at most four seconds. A single
complete video keeps the direct remux path.

The desktop export uses the selected render settings when a source cannot
use either fast path or when the project has timeline gaps, overlaps,
transforms, captions or effects. The editor reports whether it copied,
partially encoded, or rendered the video. MP4, MOV and MKV are available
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

On one 18.33-second 1080p60 HEVC Layer capture with four independent audio
tracks, Smart Cut took 0.76 seconds, HEVC NVENC render took 3.23 seconds, and
libx264 render took 11.25 seconds (median of three runs each). The start fell
between keyframes.
Smart Cut encoded 58 of 1,100 video frames. The remaining 1,042 decoded
frames matched the source pixel for pixel.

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
