# Installation

For Linux distributions beyond Arch/CachyOS, use the [portable Flatpak build/install path](FLATPAK.md). On Wayland with system GSR 6.2.3 or newer, automatic monitor capture uses the system video client to match the KMS broker. Independent audio stays on the Layer fork.

## Supported environment

Layer capture requires Linux, GSR-supported capture sources, PipeWire with its PulseAudio compatibility service and a supported hardware encoder. Hyprland enriches geometry, focus naming and global shortcuts but is not required by the capture core. [Compatibility and unverified sessions](GSR_COMPATIBILITY.md). The native editor and ordinary CPU exports do not require a capture GPU or a running compositor.

Use Python 3.12 or newer. Current capture/helper builds target FFmpeg 8.1 or newer. The editor's filter-file handling also supports older FFmpeg builds used in CI. Distribution packages must include the filters/encoders you use: libass, drawtext, vid.stab, libx264/libx265 and optional AV1/VA-API/NVENC.

## Ready-to-install Arch / CachyOS package

Download the `.pkg.tar.zst` and matching SHA256SUMS from [Releases](https://github.com/miruas/layer-recorder/releases). Version 0.8.6 targets **x86_64 Arch/CachyOS**, with one package for NVIDIA, AMD and Intel. It is not an AppImage or a package for every Linux distribution.

Keep the system fully updated; partial upgrades are unsupported. Install GPU Screen Recorder through your distribution/AUR workflow first: Layer uses its compatible, system-managed KMS broker for privileged display capture. Install the appropriate vendor drivers from [GPU support](GPU_SUPPORT.md). Then:

```sh
sha256sum --check --ignore-missing SHA256SUMS
sudo pacman -U ./layer-recorder-0.8.6-1-x86_64.pkg.tar.zst
layer doctor
layer ui
```

The package contains the compiled Layer GSR engine, patched overlay, Rust capture core and offline subtitle engine. Runtime dependencies are resolved by pacman; subtitle model weights are an optional separate download (`layer-download-model`). Neither installation nor an update replaces user preferences, records the desktop, or enables services automatically. FFmpeg SONAME dependencies prevent loading helpers against an incompatible ABI.

For startup, run `systemctl --user enable --now katman.service` and enable replay startup in Settings, or use the GSR bridge. Set up the optional overlay as described in [Integration](INTEGRATION.md).

If migrating from a source installation, save/stop active captures, disable its service and remove its owned installation links with that checkout's `python install.py --uninstall` before installing the package. Otherwise a user-local launcher/service can shadow the packaged version. Projects and local preferences remain intact. Removal: save/stop captures, disable the service, then `sudo pacman -R layer-recorder`.

[Build from source and build your own installable package](BUILDING.md).

## Arch / CachyOS

Install packages using your normal package manager. A typical runtime/editor set is:

```sh
sudo pacman -S --needed python python-pip python-pillow python-numpy python-opencv \
  ffmpeg pipewire libpulse fontconfig noto-fonts libnotify
```

The recorder source is included as a real source fork. Build it with the command below. A compatible distribution-installed `gsr-kms-server` is required for direct KMS capture, or use the matching broker built from the fork through your normal system packaging workflow. See [UPSTREAM.md](../UPSTREAM.md).

Native helper build dependencies include:

```sh
sudo pacman -S --needed base-devel git meson ninja cmake clang pkgconf rust alsa-lib \
  wayland wayland-protocols libdrm libglvnd libpulse libx11 libxcomposite \
  libxfixes libxext libxi libxcursor libxrandr libxrender libxkbcommon \
  dbus pango freetype2 libdecor vulkan-headers libva libcap libxdamage
```

The relevant development libraries come with Arch packages. On other distributions, install their development-header equivalents. See [GPU_SUPPORT.md](GPU_SUPPORT.md) for vendor drivers.

## Source checkout

```sh
git clone https://github.com/miruas/layer-recorder.git
cd layer-recorder
./install.sh
~/.local/bin/layer ui
```

The first build downloads the pinned editor source and dependencies. The installer creates a `.venv` inside the checkout and records its interpreter in the terminal launcher, desktop menu entry and service. Keep the checkout and virtual environment in place. For desktop use, open **Layer** from the application menu.

For updates, run `git pull --ff-only` followed by `./install.sh` from the same checkout. Save and stop active captures before updating so you can restart the service on the updated code. To use distribution Python packages instead, run `python3 install.py --build` with the installed runtime and build dependencies. Meson, Ninja and CMake must be on PATH.

The installer creates `~/.local/bin/layer`, a compatible `katman` launcher, desktop/MIME entries and `katman.service`. It does not start recording unless you request service startup and enable replay. It does not overwrite an unrelated installation's launchers or rewrite your Hyprland settings.

## Integrated editor

`python tools/build-native.py layer-editor` builds Layer’s single-window editor
from a pinned [Concat v0.2.14 source revision](https://github.com/jub0t/Concat/tree/ef21b1520bb72fd49f6db26191f80784f0ab491f)
and applies the Layer archive and capture integration. The launcher uses
`bin/layer-editor`. The build uses Rust 1.95 or newer, FFmpeg development
libraries (7+), Clang, CMake, a C++ compiler, ALSA, Fontconfig and FreeType
development files. Rust and upstream native dependencies are downloaded at
build time.

Layer opens both `.katman` recordings and saved Concat projects in the same
window. Imported capture tracks keep their individual audio levels and timing.
With Concat’s Linkage control enabled, shortening the main capture clip also
shortens the audio from that capture section. Turn Linkage off to edit those
clips independently. Saved Concat edits from earlier builds are preserved.

The built-in legacy editor can still be built with `python tools/build-native.py
editor` for recordings with older Layer-only effects. From the Flatpak, launch it with
`flatpak run io.github.miruas.Layer ui --legacy-editor`.

## First run

```sh
layer config validate
layer doctor
layer ui
layer replay
```

Use `--profile nvidia`, `amd` or `intel` for a new configuration, or keep `auto`. Existing settings remain intact. Add `~/.local/bin` to the graphical session's PATH for compositor shortcuts and the overlay bridge.

## Automatic startup

`./install.sh --enable` enables the service under `graphical-session.target`. Set `auto_replay` to `true` in settings to begin buffering when it starts. `--start` starts an inactive service now and does not restart an active capture.

The session must activate `graphical-session.target` and supply its Wayland/Hyprland environment to the user service manager. Depending on desktop startup, import these variables using the compositor/session's normal systemd integration. Do not import unrelated secrets into the service.

The optional GSR overlay's replay-autostart bridge can start Layer replay instead; repeated state requests are idempotent.

## Optional offline subtitles

```sh
python tools/build-native.py whisper
python tools/download-model.py
```

These download pinned public source and a checksum-verified public multilingual base model. They do not upload audio. Model/executable paths can instead be supplied with `speech_binary` and `speech_model`. The binary/model stay ignored by Git.

## Optional GSR overlay

```sh
python tools/build-native.py gsr-ui
python install.py --overlay --gsr-service gsr-ui-hyprland.service
```

Use the actual name of your existing user GSR service. The local override points to the additional-menu build. Packaged binaries are preserved. Save/stop active GSR capture before restarting its service to activate the override. See [INTEGRATION.md](INTEGRATION.md).

## Remove

Save/stop recording and run `layer shutdown`, then:

```sh
./install.sh --uninstall
```

Projects, preferences and caches are preserved. Remove manually added compositor include lines/bindings separately. Uninstall refuses unrelated files. If an overlay override was removed, restart GSR after saving/stopping its capture to return to its normal service command.
