# Layer — GPU Screen Recorder fork

A **GPL-3.0-only source fork of GPU Screen Recorder**, with independent-track capture and Concat editing. The original recorder is developed by dec05eba; its source, copyright notices and Git history are preserved here. See [upstream provenance and fork changes](UPSTREAM.md).

Layer is a native Linux recorder with a recording library and a Concat editor integration. Capture displays and application audio separately, keep the last minute or five minutes in RAM, then decide which screens and sounds belong in the final video.

Layer supports NVIDIA NVENC and AMD/Intel VA-API paths. The Layer desktop hosts its recording library and the Concat editing engine in one native window. A **Rust GSR-only core** supervises capture. GSR discovers sources; Hyprland, Sway and X11 metadata are optional adapters. Other desktop/session paths have explicit verification limits in the [compatibility matrix](docs/GSR_COMPATIBILITY.md).

[GSR features, Layer gaps and Hyprland separation](docs/GSR_COMPATIBILITY.md)

## Install from GitHub

On Arch or CachyOS, install the [system prerequisites](docs/INSTALLATION.md#arch--cachyos), then run:

```sh
git clone https://github.com/miruas/layer-recorder.git
cd layer-recorder
./install.sh
~/.local/bin/layer ui
```

The first run builds the recorder and Concat editor from source. It installs a user-local launcher and adds **Layer** to your desktop application menu. Keep the checkout in place. To update, run `git pull --ff-only` and `./install.sh` again. Use `./install.sh --enable` to opt into service startup at graphical login.

Other Linux distributions can use the [Flatpak installation guide](docs/FLATPAK.md). See [installation](docs/INSTALLATION.md) for capture permissions and troubleshooting.

## GPU support

| GPU | Display capture | Virtual / permission-based capture | Export | Verification |
| --- | --- | --- | --- | --- |
| NVIDIA | GPU Screen Recorder, native GPU encoder | GSR portal, when available | H.264, HEVC, AV1 through NVENC | Real capture and hardware exports tested |
| AMD | GPU Screen Recorder, native GPU encoder | GSR portal, when available | H.264, HEVC, AV1 when supported by the GPU/driver | Real VA-API capture and H.264/HEVC exports tested |
| Intel | GPU Screen Recorder, native GPU encoder | GSR portal, when available | H.264, HEVC, AV1 when supported by the GPU/driver | Command/configuration paths tested; physical Intel verification remains open |

Codec availability depends on the GPU generation, driver and FFmpeg build. A compiled encoder is not proof that the installed GPU supports it. Layer reports unsupported selections rather than silently changing capture to CPU encoding. CPU H.264, HEVC and AV1 exports are also available.

See [GPU support and driver setup](docs/GPU_SUPPORT.md) for profiles, limitations and hardware checks.

## Features

- Independent display, microphone and application-audio capture, including sources that appear after recording starts.
- GSR-owned capture controls: live broadcast, region recording and full-screen/region/window screenshots use the normal GSR settings and output destinations. The overlay has a single Recordings entry for the native editor.
- Dynamic display hotplug keeps previous source generations and reconciles reconnects or resolution changes without resetting the RAM ring.
- Ordinary-recording pause/resume is mirrored into the editable timeline while replay remains continuous; source media stays non-destructive.
- Configurable **RAM replay ring**, with separate short/long save presets (60 and 300 seconds by default). Normal recording and replay can run together.
- Time-window source filtering: retired or genuinely silent application streams are omitted from new saves; microphone tracks remain available.
- Readable audio roles such as **Discord — Voice chat**, **Discord — Media** and **Notifications**, when exposed separately by PipeWire.
- A single Layer window for the recording library and the [Concat](https://github.com/jub0t/Concat)-based editor. Preview, trim, split, effects and export are handled by its upstream engine.
- Explicit access to the legacy Layer editor for older projects with Layer-only effects and captions.
- Optional GSR Alt+Z integration with mirrored record/replay shortcuts. Normal save successes remain silent; errors stay visible.

## Capture memory and replay ownership

With replay off, Layer transfers closed recording segments to the private disk cache after a six-second safety margin. Allow space for both the recording and the export. With replay on, Layer keeps the configured replay window in RAM, including during an ordinary recording. The buffer size in bytes depends on the actual encoded bitrate.

To use only Layer for automatic replay, disable automatic replay in the GSR overlay, enable `auto_replay` in Layer, and create an empty `independent-replay` file beside the default Layer settings in `$XDG_CONFIG_HOME/katman` (normally `~/.config/katman`). The overlay's replay switch then controls only its own recorder. Use Layer's replay buttons or shortcuts to save the independent tracks. Manually enabling both recorders still runs two encoders. Remove the marker to restore mirrored replay switching.

## Find a recording

Type part of a name or a date in the archive search box. Combine words with a date such as `ranked 2026-12` to narrow the results. Clear the search with the × button. Click anywhere on a row to open it, or use the keyboard-accessible **Open** button. Choose **List with covers** for thumbnails or **Compact list** for more rows.

## Quick trim

Open a single linked Layer recording and drag either bright edge of the filmstrip. Release to keep the highlighted part. Each drag is one undo step. The original recording stays intact, and separate audio tracks follow the cut with their timing preserved.

Click the picture or press **Space** to play or pause. Hover over the strip to read the time without seeking. Click or drag to scrub, use **−5 s** and **+5 s** to skip, or step a frame at a time for precision. Press **I** to remove everything before the playhead or **O** to remove everything from the playhead onward. Both shortcuts apply immediately. Use **Undo** to restore a cut and **Export** to save the result.

Choose **Advanced editor** for individual track edits, splits or effects. **Quick trim** returns to the simple view while the timeline is still compatible. Multi-picture projects, unlinked or locked tracks, and recordings with audio outside the picture open in the full editor.

## Download and install

For the portable 0.8 packaging path, use the [Flatpak build and installation guide](docs/FLATPAK.md). It bundles one Freedesktop runtime for Debian, Ubuntu, Fedora, openSUSE, Arch and other Flatpak-capable Linux distributions, rather than sharing distribution-specific Python/FFmpeg ABIs. Physical capture still follows GSR's driver and permission requirements. See the [portability audit](docs/PORTABILITY_AUDIT.md) for tested and pending coverage.

The 0.8 portable preview is published separately from the latest stable 0.7 Arch/CachyOS package. See [all releases](https://github.com/miruas/layer-recorder/releases) and the validation limits before choosing a preview.


[**Download the ready-to-install release**](https://github.com/miruas/layer-recorder/releases/latest) for **Arch / CachyOS x86_64**. One package supports NVIDIA, AMD and Intel, subject to GPU/driver capabilities. It includes compiled capture helpers, the patched GSR overlay and offline subtitle engine. No compilation is required for the package; install the required vendor drivers and system GSR KMS broker first.

```sh
sudo pacman -U ./layer-recorder-0.7.0-1-x86_64.pkg.tar.zst
layer ui
```

[Package installation and checksum verification](docs/INSTALLATION.md) · [Build from source](docs/BUILDING.md) · [Release history](https://github.com/miruas/layer-recorder/releases)

The **Recording settings** button opens the bundled normal GSR replay settings. GSR owns codec, capture quality, frame rate, replay durations and shared shortcuts. The patched GSR global settings also provide **Open Layer editor**, default Meta+Alt+Z. Unrelated GSR preferences are preserved.

## Configuration

Preferences live in `${XDG_CONFIG_HOME:-~/.config}/katman/settings.json`. The compatible internal name and `.katman` project extension are retained.

- [Automatic profile](examples/config.auto.json)
- [NVIDIA profile](examples/config.nvidia.json)
- [AMD profile](examples/config.amd.json)
- [Intel profile](examples/config.intel.json)
- [JSON schema](examples/settings.schema.json)
- [Every setting explained](docs/CONFIGURATION.md)
- [Advanced GSR CLI compatibility](docs/GSR_CLI.md)
- [Legacy Layer export and encoding speed](docs/FAST_EXPORT.md)

```sh
layer config show
layer config validate
# Create a fresh configuration only; an existing file is never replaced.
layer config init --profile amd
```

`LAYER_CONFIG` selects an alternate settings file. Use normal GSR settings for common capture preferences; `LAYER_GSR_CONFIG` selects its shared configuration file and `gsr_preferences: false` opts out. Changes apply when the capture engine next starts; save active captures before restarting it.

## Recording, editing and shortcuts

Enable replay, record normally, or use the optional desktop bindings. Select a recording to open the timeline in the same Layer window with its original source timing and separate audio tracks. Use **Recordings** to return to the library.

[Recording and editor guide](docs/USAGE.md) · [Optional GSR menu and hotkey integration](docs/INTEGRATION.md) · [Suggested Hyprland bindings](examples/hyprland.conf)

To start replay automatically at graphical login, enable the service **and** set `auto_replay` to `true`. The optional GSR integration can instead mirror GSR's replay autostart. Installing Layer does not rewrite your compositor configuration or replace packaged GSR binaries.

## Privacy and storage

The rolling capture lives in a private memory-backed directory under `/dev/shm/layer-<uid>/`. Saved projects are written to the selected recording folder. During long normal recordings, older closed segments spill to disk so the RAM ring stays bounded. Preview/proxy caches remain disk caches.

Window titles are not used for application folder names. Speech recognition runs locally when its optional engine/model is installed. Independent audio separation follows the streams supplied by PipeWire; a single mixed upstream stream cannot be reconstructed into separate voice/media sources.

[Storage, project format and architecture](docs/ARCHITECTURE.md) · [Troubleshooting](docs/TROUBLESHOOTING.md)

## Development and validation

```sh
python -m unittest discover -s tests -v
xvfb-run -a python tools/smoke-ui.py
python tools/check-public-tree.py
```

Hardware tests are opt-in. CI exercises Python versions, portable media tests, GPU profile validation, native settings and package builds. [Testing details and verification boundaries](docs/TESTING.md) distinguish real hardware checks from command-planning tests.

[Contributing](CONTRIBUTING.md) · [Agent instructions](AGENTS.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md) · [Licenses and upstream components](NOTICE.md)
