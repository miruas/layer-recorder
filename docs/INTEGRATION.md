# Desktop and GPU Screen Recorder integration

## Shared settings and shortcuts

The bundled, patched GSR UI retains the normal Alt+Z menu and its recording/replay shortcuts. Its regular settings expose the Layer editor shortcut (default Super+Alt+Z), replay buffer, and configurable short/long save durations. Defaults are 60 and 300 seconds; these are preferences rather than fixed command semantics.

Layer's Recording preferences opens the normal GSR replay/settings page. The shared GSR `config_ui` is the default capture source for codec, quality, FPS, bitrate and replay lengths; Layer reads it without rewriting unrelated options. Library and export preferences stay separate. Exact `auto`, HEVC/AV1 10-bit and HDR codec names are retained, subject to hardware support and the editor's documented color-management limits.

An explicit `LAYER_GSR_CONFIG` selects a file; Layer's advanced `gsr_config` can also select its reader's source. Otherwise the canonical reader prefers an existing native XDG GSR file, then an existing original GSR Flatpak file. The Layer Flatpak launcher selects a shared existing file for both components. See [Configuration](CONFIGURATION.md) and [Flatpak](FLATPAK.md). Capture-format changes take effect on the next capture/reload; an active ordinary recording must be saved/stopped first.

## Shared recording controls

The Layer overlay, desktop shortcuts and archive use one capture service. Alt+Z reads its cached status when the menu is visible. Normal recording, pause and replay commands go to that service. Each save produces one editable project. Use Export to create a mixed video file.

A single session can have multiple worker processes named `gpu-screen-recorder`. Each handles a video or audio source. On Wayland the video worker may use the installed system client for compatibility with the KMS broker. Keep those dependencies installed. At startup the overlay ignores worker processes parented by `layer-recorderd` when checking for a separate recorder.

The game tracker can stop only replay it started. Pausing an ordinary recording leaves replay running. The editable timeline omits paused intervals but the original media can still contain them. Pause does not erase source material.

Explicit region or window recording, screenshots and live streaming still use dedicated capture helpers. These commands do not start a second full-display Layer recording. The legacy `layer bridge` command remains available to older integrations.

## Portable standalone bindings

Any desktop can bind these commands through its normal shortcut tool:

| Command | Action |
| --- | --- |
| `layer ui` | Open the single archive/editor window |
| `layer gsr <action>` | Send a normal GSR capture/stream/screenshot action through its overlay |
| `layer record` | Toggle ordinary recording |
| `layer replay` | Toggle replay |
| `layer save-1` | Save configured short duration |
| `layer save-5` | Save configured long duration |

Layer's additional shortcut watcher manages owned bindings only on Hyprland. Sway/X11/other desktops can use external bindings; this is separate from GSR's own global shortcut implementation. Layer has no independent GlobalShortcuts portal client. The installer does not rewrite compositor configuration; [the Hyprland example](../examples/hyprland.conf) is optional. Resolve key conflicts through the owning desktop/GSR settings.

## Login startup

The source installer supports a systemd user service and an XDG autostart entry:

```sh
python3 install.py --enable
```

`layer autostart` ensures the capture service is available and falls back to a detached daemon if no usable user service manager exists. It does not open the editor. The desktop session must provide the relevant display/audio environment. `auto_replay` enables standalone replay at service startup; the Alt+Z startup option can request that same buffer. Save actions need an active ring, and a partly filled ring saves only available footage.

The optional GSR service override has Wants/After for `katman.service`. It uses the actual GSR user service selected during installation; the default source-installer name is `gsr-ui.service`. No installation forcibly restarts active GSR capture. Save/stop it before activating a newly built overlay.

## Native packaged overlay

A native package places the patched overlay at `/usr/lib/layer-recorder/overlay/bin/gsr-ui`. To use it with an existing user GSR service, add an override to that real service after saving/stopping capture:

```ini
[Unit]
Wants=katman.service
After=katman.service

[Service]
ExecStart=
ExecStart=/usr/lib/layer-recorder/overlay/bin/gsr-ui launch-daemon
```

Keep the installed `layer` command on PATH. Reload the user service manager and restart the selected GSR service through the normal desktop workflow. Remove the override to return to the distribution overlay. Layer does not replace the system GSR binary.

## Flatpak overlay

Use the bundled overlay rather than a stock GSR UI that lacks the Layer bridge:

```sh
flatpak run io.github.miruas.Layer overlay
```

Host KMS/global helper paths use a system Flatpak installation; a user-only editor installation does not provide those host paths. Desktop authorization and drivers remain host responsibilities. See [Flatpak installation](FLATPAK.md) for permissions and portal alternatives.

## Desktop metadata

GSR owns source inventory on every session. Hyprland, Sway and EWMH/X11 adapters optionally supply geometry and application classes. Native GNOME/KWin Wayland fall back to `Desktop` naming and synthetic placement rather than installing shell extensions or reading window titles. This limits metadata convenience, not GSR capture availability. See [Desktop providers](desktop-providers.md) for exact detection and fallback rules.

## GSR action examples

```sh
layer gsr status
layer gsr toggle-record
layer gsr toggle-pause
layer gsr replay-save-1-min
layer gsr replay-save-10-min
layer gsr toggle-record-region
layer gsr take-screenshot
layer gsr take-screenshot-region
layer gsr take-screenshot-window
layer gsr show-recording-settings
# Uses your existing GSR streaming configuration:
layer gsr start-stream
layer gsr stop-stream
```

The overlay must be running (`layer overlay`). Its RPC is fire-and-forget; CLI JSON reports dispatch and scope only. `status` reports overlay availability, not broadcast completion. The editor shows the independent-track mirror's recording/replay state and does not infer a live-broadcast state from it. Streaming account setup remains in GSR.
