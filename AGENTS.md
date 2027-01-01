# Working on Layer

Layer is a native Linux GPU Screen Recorder fork. The normal desktop launcher opens the Layer archive and Concat timeline in the same window.

## Where to make changes

- `layer_core/` contains capture orchestration, settings, desktop launchers and the bridge between the archive and editor.
- `native/recorder/` contains the Rust capture core. `native/editor/` is the legacy editor for older projects.
- `patches/concat-layer.patch` contains integration changes for the pinned upstream editor. `packaging/native-lock.json` defines its revision. Work on a prepared Concat checkout, regenerate the patch against that revision, and verify the resulting patch against a fresh checkout. `build/` is generated and is ignored by Git.
- `upstream/gpu-screen-recorder/` preserves Layer's GSR fork. Keep upstream notices and maintain source provenance when updating dependencies or packaging binaries.

## Behavior to preserve

- Keep editing in the Layer window. Maintain archive reopening, compact and cover list preferences, and access to existing `.layer_core` and Concat projects.
- Preserve source media and capture timing. Keep audio tracks independent and in sync when trimming. Verify non-keyframe exports at the cut boundaries and confirm that eligible interior video packets are copied.
- Keep capture, editor and package checks distinct. Save active recordings before stopping or restarting a capture service. Use isolated XDG directories for install and smoke tests.
- Preserve installed user preferences, existing shortcut ownership and the documented single-window launcher. Use the pinned build recipes and keep personal recordings, generated binaries, credentials and absolute machine paths out of commits.

## Verify changes

```sh
python -m unittest discover -s tests
python tools/check-public-tree.py
python tools/build-native.py layer-editor
```

For installer changes, verify `./install.sh` from a clean checkout and test the CLI and desktop menu launch paths. For UI changes, open a real recording, scrub its timeline and return to the archive. For packaging changes, use the [Arch](docs/BUILDING.md) and [Flatpak](docs/FLATPAK.md) recipes. Report the environments and behavior actually tested.

Follow [CONTRIBUTING.md](CONTRIBUTING.md) and document user-facing changes in the applicable guide.
