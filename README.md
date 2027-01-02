# Layer

Layer is a Linux screen recorder based on [GPU Screen Recorder](UPSTREAM.md) by dec05eba. It records each display, microphone and application audio stream on a separate track.

If the Discord call in a game clip is too loud, open **Audio** and turn Discord down before exporting. The game and your mic stay at the same volume.

There’s one catch. Layer can only separate the streams it gets from PipeWire. If a browser mixes two tabs into one stream, they’ll share a track.

## Installation

Download the [latest release](https://github.com/miruas/layer-recorder/releases/latest). There’s a [package for Arch Linux and Arch-based distributions](docs/INSTALLATION.md) and a [Flatpak bundle](docs/FLATPAK.md), both for x86_64 Linux. You can also [build from source](docs/BUILDING.md).

Open Layer from the application menu. On a native install, `layer ui` opens the archive and `layer status` shows what the recorder is capturing.

## Recording and replay

Press **Alt+Z** to start a recording or turn on **Instant Replay**. The menu and the archive control the same session. You can keep replay running while you record a longer session.

The replay shortcuts save the last minute or five minutes by default. For a shorter clip, try `layer save 45`. It saves up to 45 seconds without stopping replay.

For long sessions, bind `layer mark` to a spare key. Each press adds a marker to the full editor’s timeline.

In **Profiles**, set a game’s FPS and bitrate or start replay automatically when the game gets focus. Save your clip before switching away. After 10 seconds away, Layer discards the replay buffer it started for that profile.

## Editing a clip

The editor is based on [Concat](https://github.com/jub0t/Concat). In **Quick Trim**, move the playhead to where you want the clip to start and press **I**. Move to the end and press **O**. To cut out a wait in the middle, choose **Mark cut**, seek past it and click **Remove**. The audio follows the cut.

Under **Audio**, you can adjust the volume, reduce noise or normalize loudness per track. **Profiles** also lets you set microphone defaults for new edits. The original audio stays untouched.

## Where the files go

Open **Folders…** to pick separate locations for recordings, temporary files and exports. You might keep projects grouped by game and send every exported MP4 to one folder. Sorting clips into virtual folders only updates an index.

Switch to **List with covers** and move the pointer across a cover to skim a recording. Layer prepares these previews after saving, once the system has some headroom. In **Folders…**, you can switch to still images, keep previews in RAM or set a disk limit. If you want Layer to wait until you quit a game, enable **Pause previews while open** in its profile.

A recording folder contains `project.katman` and the media it references. If you back up a recording, copy the whole folder. The [editing guide](docs/USAGE.md) explains where the editor saves its timeline separately.

## Capture details

GPU Screen Recorder encodes video using NVIDIA NVENC or VA-API on AMD and Intel. A Rust service keeps replay footage in RAM and writes normal recordings to disk in the background. After an interruption, **Recover recording** can restore completed segments from the temporary folder.

[Settings](docs/CONFIGURATION.md) · [GPU support](docs/GPU_SUPPORT.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

Layer is a GPL-3.0-only fork of GPU Screen Recorder. See [upstream changes](UPSTREAM.md) and [third-party licenses](NOTICE.md).
