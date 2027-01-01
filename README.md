# Layer

Layer is a Linux screen recorder based on [GPU Screen Recorder](UPSTREAM.md) by dec05eba. It saves each display, microphone and application audio stream as a separate track. For example, you can record a game and a voice call together, then mute the call before exporting the clip.

You can start and stop a recording manually or keep a rolling replay in RAM. The default replay shortcuts save the last minute or the last five minutes. During normal recording, Layer writes closed segments to disk in the background.

The bundled **Alt+Z** menu and the recording archive control the same recording session and replay buffer.

The built-in editor uses [Concat](https://github.com/jub0t/Concat). In Quick trim, press **I** to cut everything before the playhead or **O** to cut everything after it. Use **Mark cut** and **Remove** to cut out a section in the middle. Linked audio follows the cut. The original files stay unchanged.

In the archive, **Folders…** lets you set separate locations for recordings and exports. You can also group clips by app or create virtual folders without moving the files.

In **Profiles**, choose an app or game to set its FPS and bitrate or start replay when it gains focus. You can also set microphone filters for new edits and adjust them later under **Audio**. Layer keeps the raw audio.

## How it works

- A Rust service manages capture and keeps track of the recorded segments.
- GPU Screen Recorder handles video capture using NVIDIA NVENC or AMD and Intel VA-API, depending on the hardware and driver.
- PipeWire provides application audio. If an app mixes voice and music into one stream, Layer records them together.
- A `.katman` project stores references to the media files and their timing. Keep the project and its media in the same recording folder.

## Installation

[GitHub Releases](https://github.com/miruas/layer-recorder/releases/latest) contains an [Arch / CachyOS package](docs/INSTALLATION.md) and a [Flatpak bundle](docs/FLATPAK.md) for x86_64 Linux. You can also [build from source](docs/BUILDING.md).

After installation, open Layer from the application menu. For a native install, run `layer ui` to open the editor or `layer status` to check the recorder.

## Documentation

[Recording and editing](docs/USAGE.md) · [Settings](docs/CONFIGURATION.md) · [GPU support](docs/GPU_SUPPORT.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

Layer is a GPL-3.0-only fork of GPU Screen Recorder. See [upstream changes](UPSTREAM.md) and [third-party licenses](NOTICE.md).
