# Recording and editor guide

## Capture and replay

The archive shows the elapsed recording time and the amount of replay available. **Pause** affects the ordinary recording only. **Mark** adds a timeline marker. The replay buttons show your configured save lengths. If the buffer is still filling, the saved clip may be shorter.

**No active video** means Layer sees no running video source. Check your display and capture target before relying on the replay. A display in power-saving mode may temporarily disappear from the recorder.

Open Layer from the desktop launcher, or use:

```sh
layer record   # start/stop ordinary recording
layer replay   # enable/disable replay
layer save-1   # save the configured short replay duration
layer save-5   # save the configured long replay duration
layer save 45  # save up to 45 seconds from the current replay buffer
layer mark     # add a timeline marker to the active capture
layer status
```

Choose a duration within the configured replay buffer. Bind either command in your desktop shortcut settings. Markers appear in the full editor timeline for saved recordings and replays that contain that instant. Pausing a recording also disables marker insertion until you resume.

The compatibility command names do not fix the durations. Defaults are one and five minutes; change the buffer and short/long saves through the bundled normal GSR settings. Layer's Recording preferences opens that settings page and separately lets you choose its recording library. Capture-format changes apply to a newly started capture; stop/save an ordinary recording before reloading capture configuration.

Replay and ordinary recording can run together. Saving does not stop replay or show a Layer success notification. Errors remain visible. Application folders use class/app identity, never browser-tab or conversation titles; native Wayland desktops without an identity provider use `Desktop`.

Displays and available audio sources are captured independently for selection afterward. PipeWire application/role streams are discovered dynamically. New saves omit application sources outside their saved time window and genuinely silent application tracks; microphones remain selectable. Voice/media separation requires the application to expose separate streams. PulseAudio fallback captures separate devices, with a warning that per-application selection is unavailable; restart capture to refresh that device inventory.

### Alt+Z settings

Press **Alt+Z** to open Layer controls. **Record** starts or stops an editable project. **Instant Replay** controls the same buffer as the archive. **Save** takes all available history up to the configured duration. **Save short** and **Save long** use the two presets.

Open the gear menu and choose **Layer** to set the recording folder, replay startup and shortcut handling. Click **Save Layer settings**. Enable **Start replay with the Layer service** for automatic replay at login. Startup changes take effect the next time the service starts.

Open **Record** or **Instant Replay** and scroll to **Video**. The duration in Record is a calculator input, not a recording limit. For constant bitrate, the estimate in decimal MB is kbps × seconds / 8000. Quality presets show a rough range based on resolution, frame rate and codec. Actual sizes depend on scene motion. Estimates cover video for one display and exclude audio, container overhead and application memory.

### Replay memory and recording storage

Replay by itself keeps recent segments in RAM. The estimate includes a six-second margin. Ordinary recording sends each closed segment (normally two seconds) to the Layer disk cache in the background. When replay is also active, both modes can read the same saved segments. Earlier replay history stays in RAM until it expires.

The recorder checks the bytes written and syncs the file and directory before removing the RAM copy. Slow storage may temporarily increase RAM usage. Keep enough space for the recording cache and the final project. The active segment is still in memory until it closes.

### Temporary storage and recovery

In **Recordings → Folders…**, choose **Temporary** to set an existing writable directory on a mounted drive. **Use default** restores the Layer cache. The next ordinary recording takes the new path, including when replay is already running. Changing this setting never migrates active files. A missing folder prevents recording until the drive is available or you choose another location. Keep room for both the temporary segments and the completed project when using the same disk.

Layer requests a desktop warning below 4 GiB of temporary space. The emergency threshold is 512 MiB. If available memory or shared memory falls below 1.5 GiB during replay alone, Layer progressively discards older history. Check `layer status` for the current buffer duration.

After an interruption, open the archive and click **Recover recording**. Layer looks for unlocked sessions in the configured temporary folder and default cache. Select the original temporary folder again if you have changed drives. Recovery copies completed disk segments into a new project and keeps the originals in the hidden session directory. Verify the result before manually removing the corresponding directory marked with `recovered.json`. RAM-only footage, including the unfinished tail, cannot be recovered this way.

## Recording folders, exports and covers

Choose **Folders…** in the recording archive. The two **Choose…** buttons set the recording library and the default export directory separately. The layout menus apply to future files. Changing the library switches which projects are shown without moving existing files.

| Layout | New recording | Default export |
| --- | --- | --- |
| One folder | `<session>/project.katman` | `<clip>.mp4` |
| By app | `Discord/<session>/project.katman` | `Discord/<clip>.mp4` |
| By date | `2026-12-31/<session>/project.katman` | `2026-12-31/<clip>.mp4` |
| App / date | `Discord/2026-12-31/<session>/project.katman` | `Discord/2026-12-31/<clip>.mp4` |

Each recording keeps its project and media together. The editor suggests a name and destination when you open a project. **Browse** overrides the folder for that session. The command `layer export /path/to/project.katman` also uses the configured destination. Pass `--output` for an explicit filename.

**Group by app** filters existing projects by the application stored at capture, independently of disk layout. **Desktop** is the fallback when the desktop cannot identify the application.

To create a virtual folder, open **Folders…**, enter a name and click **Create**. Choose a folder on the left to see its projects. **All recordings** shows recordings outside the trash.

- Tick the boxes or Ctrl-click rows to select recordings. Shift-click a row to select a range. **Select all** applies to the current search and group. Changing either clears the selection.
- Drag a recording or a selected group onto a folder. You can also select a destination under **Move to** and click **Move**. Use **No folder** to clear assignments.
- To rename or delete a virtual folder, select it and open **Folders…**. Edit the name and click **Rename**, or choose **Delete folder…** and confirm. Deleting a folder keeps every recording in **All recordings**.

Layer stores the references in `settings.json.folders.json` beside the settings file. These actions never move, copy or delete media.

**List with covers** loads previews for visible rows. Choose **First frame** or **Last frame** under **Folders…**. Layer stores small JPEGs in its cache, separate from the original media.

## Edit in the Layer window

Search the archive by name or date. For example, `ranked 2026-12` finds matching recordings from December 2026. Choose **List with covers** for thumbnails or **Compact list** to fit more rows on screen.

Choose a recording in the **Layer recordings** screen, or run
`layer ui /path/to/project.katman`. The same Layer window opens the
Concat-based editor with the original display and audio sources on their own
tracks. **Recordings** returns to the archive after saving the edit.

### Profiles

In the recording archive, open **Profiles** and select a recorded app or enter its name. Run `layer app-name` to check the name. Enter FPS (1 to 240) or bitrate (1000 to 200000 kbps). Empty fields keep the capture defaults. Choose **Save profile**. Changes to encoder settings take effect on the next capture session.

**Start replay when focused** uses the active window on Hyprland, Sway and X11. Leaving the app for ten seconds stops and discards the replay started by that profile. Save highlights before leaving. A manually started replay or ordinary recording continues. For focus-only replay, turn off automatic replay at service startup and stop any existing replay first.

**Test level (3 s)** measures peak and average levels on the default input without saving audio. **Save defaults** applies the selected microphone filters when a recording first opens in the editor. Existing edits keep their own settings.

### Quick trim

For a single picture with linked audio, drag either edge of the filmstrip to keep the highlighted part. Press **Space** to play or pause. Click or drag to seek, or skip five seconds in either direction.

Press **I** to remove everything before the playhead or **O** to remove everything after it. Both cuts take effect immediately. Linked audio stays in sync. Use **Undo** to restore a cut and **Export** to save the result.

To cut out a section, seek to one end, click **Mark cut**, then seek to the other end. The red area will be removed. Check the duration on **Remove** and click it to close the gap. You can select in either direction. Repeat to keep several parts of the same recording. **Cancel** clears the selection. **Undo** restores the removed section, including audio and timeline markers.

Choose **Vertical 9:16** to fill a 1080 × 1920 frame with a centered crop. Check the edges in the preview. **Source size** fits the picture back into the original resolution. Use **Undo** to recover a previous custom framing. Audio controls apply to all pieces of the same track in Quick Trim.

Open **Audio** to toggle **Denoise** and **Normalize** independently for each track. Use **Undo** to revert a change. Filters leave the original audio intact.

### Advanced editor

Choose **Advanced editor** for individual track edits, splits or effects. Projects with multiple picture sources, unlinked or locked tracks, or audio extending beyond the picture open here automatically.

To cut synchronized tracks together, select the clips crossing the playhead
and use **Delete Left** or **Delete Right** (default **Q** and **W**).
**Ctrl+A** selects all clips when the timeline is focused. Drag an edge to
trim an individual clip.

Layer reopens the existing edit on the next click. Editor documents live in
`${XDG_DATA_HOME:-~/.local/share}/katman/concat-projects`. Keep the original
`project.katman` and media at their paths, because the edit references the
original media directly.

## Legacy Layer projects

Launch `layer ui /path/to/project.katman --legacy-editor` to continue a Layer
project with effects the bridge cannot translate, including Layer-only
captions, privacy effects and animated clip properties. The instructions
below apply to that legacy editor. Edits from the integrated editor stay in its own project.

## Timeline and composition

- Drag clips to move them. Use the numeric Clip fields to trim source ranges and set precise timing/placement.
- Control-click selects multiple clips. Split, remove, duplicate, copy/paste, snapping and timeline zoom are available. Drag the timeline ruler to seek.
- Source checkboxes omit tracks. Blackout keeps a selected video clip's occupied region opaque instead of revealing its content.
- Video inspector fields control position, size, source crop, rotation, flip, opacity, borders and layout presets. Use these fields to reposition a recorded monitor or place sources side by side/overlapping.
- Canvas controls change output dimensions and optionally scale contents. Removing a display does not automatically promise a tight fit of all remaining bounds; adjust canvas size/layout for the intended result.
- Import appends media; Overlay imports at the playhead. Layer projects retain independent sources and edits. Ordinary video, audio and still images are supported.

## Animation and time

Keyframes interpolate clip/object position, size, rotation, opacity and audio gain. Keyframe times are relative to the clip/object. Split/trim operations preserve evaluated animation boundaries.

Clip controls include playback speed, reverse and a freeze at the playhead with adjustable hold duration. Variable-speed segments assign discrete rates at source offsets, not an eased continuous speed curve. Audio pitch is preserved.

Select two clips of the same kind, then use Tools → Crossfade selected clips. The overlap duration and fades remain editable.

## Drawings and privacy

Choose Pen, Line, Arrow, Rectangle, Blackout, Blur or Pixelate, then draw on the composition. Objects lists timed drawings, text and privacy regions. Use its numeric geometry, time, color and keyframe controls to refine an object; Delete selected object removes it. Direct canvas manipulation of existing video layers/objects is not required for these inspector operations.

Motion tracking is available for a selected privacy region. Review the affected frames before sharing: tracking estimates can drift or fail. A failed analysis reports an error instead of applying partial tracking. Manual keyframes remain available.

## Titles, captions and audio

Objects → Add text creates a title. Captions supports subtitle-row editing, SRT import/export and optional local speech recognition. The speech model is a separate optional download (`layer download-model`); it is not bundled with the application or uploaded with recordings. Review automatic text before export.

Independent audio clips expose timing, gain/keyframes, fades, denoise, normalization and mute. Tools → Record voiceover records a microphone through GSR, then imports it at the playhead as an independent source. Stop and add the recording, or cancel to discard it.

## Preview and processing

Video controls include brightness, contrast, saturation, gamma, warmth, tint, sharpness, 3D LUT and stabilization analysis. Missing LUT/analysis files produce an error. Paused seeking renders the edited composition; Play prepares an audiovisual preview using the export compositor. Source proxies can reduce preview work while export uses original media. Left/Right step by timeline frames.

HDR/10-bit capture choices follow GSR capabilities. The current editor is not certified as an HDR color-managed workflow; do not assume an HDR capture preference guarantees HDR preview/export parity.

## Export

Choose Export to set resolution, FPS, encoder and quality. GPU options depend on the available hardware/FFmpeg build and may still fail if a GPU lacks that codec. Audio-only WAV, MP3 and M4A and edited-frame PNG are separate outputs. For batch export, check recordings in the library and choose Batch export. Existing output files and original media are not overwritten.

## Editor keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| Space | Play/pause |
| Left / Right | Previous/next frame |
| Ctrl+B | Split selected clips |
| Delete | Remove selected clips |
| Ctrl+C / Ctrl+V | Copy/paste clips |
| Ctrl+D | Duplicate selected clips |
| Ctrl+Z / Ctrl+Shift+Z | Undo/redo |
| Ctrl+E | Export |

Global recording/overlay shortcuts are configured through GSR or the desktop's own bindings; see [Integration](INTEGRATION.md).

## Finding and organizing clips

Hover over a cover to sample the recording without audio. Move across it to seek. These samples use nearby keyframes. Layer keeps only the small static covers on disk. The sort menu supports date, application, duration, size and name. **Largest** checks media file sizes when you refresh.

Right-click a row or choose **Edit…** to save a title, save searchable notes or mark a favorite. Use the group menu to open **Favorites** or **Trash**. Select items in **Trash** and click **Restore** to return them to the library. Trash hides references and leaves media on disk, so it frees no disk space.

Select a virtual folder, open **Folders…**, enter a name and choose **Create inside**. Renaming a parent updates its child paths. Removing a parent leaves child folders and recordings accessible.

## Audio and export

In Quick Trim open **Audio** to see the linked tracks. Mute a track or adjust its level. In the export dialog, **Target size** estimates a video bitrate for the current duration. Enter a size in MB and click **Apply**. This calculation reserves 192 kbps for audio and 5% for overhead. The actual size depends on the encoder. This option requires a bitrate-controlled encode.

To export multiple recordings, save any edits first. Select the rows and choose **Export selected**. Layer renders one saved project at a time in a low-priority process using the export folder and layout. You can continue editing. The archive updates progress and shows the result automatically. A failed item does not stop the remaining jobs. Existing files are preserved.
