#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Build the in-tree recorder and pinned optional helpers locally. Never replaces system binaries."""
import argparse,json,shutil,subprocess,os,shlex,hashlib,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent


def run(*args,cwd=None,env=None):subprocess.run([str(a) for a in args],cwd=cwd,env=env,check=True)


def upgrade_cached_patch(source, patch):
    """Recognize an older released patch and keep any unrelated local edits."""
    known = {
        "concat-layer.patch": [
            ("f4118747ca27db6dfd581b1d064c2c47ce6290ab", "f940428dfe3aeb9525707a111b6cdfea8b3919c0f249168f73e6842448acc44a"),
            ("78dc026570dee9b5deb7be2f1bcf8842376aa9a3", "4abf57da92cdced035c35f477c6e600388257fb002ee44a7b7b721ae476fa8d1"),
            ("v0.8.6", "96692b62ca0a05c22b1da1570c2fc39c57485f7e777a26dcb90c3831d48e909f"),
            ("12ccca739515c539c6ab4464463e2184889faf1e", "8a36dea84011ff55ce747518f91d208c47aa7e5b17cc801f76a10f29aff7a6cc"),
            ("dfeca16fc0f2659dbed5a58a1172414b84ad3816", "467dd5f856077efd0af82b21a24e89b96be619c84f34995e6425fe09c7f657f1"),
            ("a5c51d54fb917f949ba3156fd00171ed45dec21f", "b24d7c328daff7d1e41955d94bab9879d5623c8491ecd68333db3403a544e469"),
            ("v0.8.3", "6cce5dd27484f6e3bb8de37ae158efbb28c52bafe5f3c0b917e289c3c77cd715"),
            ("v0.8.2", "e0641759571da3671c6e1a4830d47dc533298471287f3a5832832f6b904e39aa"),
            ("v0.8.1", "d887d89ee8c719ee1b5fc1b2a36a6b7bb57e66d1a9c197c510d87077181cff59"),
            ("v0.8.0", "7d9253492e292a0598fc0e63c9559f5f45be7589320c49c6f670e53949bcd248"),
        ],
        "gsr-ui-layer.patch": [
            ("v0.8.6", "db8a6e2fb63f4d8efcaa48ddf684006894b990585509b3ca3f3b9d1717079f68"),
            ("6161ff18061ca219924e9bd70502919a402a1a83", "60af7f4a1e679fe4dbfad9e400c5db8dd0601c5ca82c2c33735ff0a4c3815bcd"),
            ("v0.8.3", "1e99dfe5878c33d95155205a2e68c1367d756a217dde8c107fb488da4bec46a8"),
            ("v0.8.1", "1b5ba420fc9c200595627cb103f4484834147e8e552fb2313b9dfd55538e71bc"),
        ],
    }
    for tag, digest in known.get(patch.name, []):
        previous = subprocess.run(["git", "show", f"{tag}:patches/{patch.name}"],
                                  cwd=ROOT, capture_output=True)
        if hashlib.sha256(previous.stdout).hexdigest() == digest and subprocess.run(
                ["git", "apply", "--reverse", "--check", "-"], input=previous.stdout,
                cwd=source, capture_output=True).returncode == 0:
            break
    else:
        raise SystemExit(f"Unknown cached patch. Preserve local changes and prepare a fresh checkout: {source}")
    # Build the transition in a private index. Git applies it atomically and
    # leaves conflicting local changes and the real index untouched.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp)/"index"))
        def patched_tree(data):
            run("git", "read-tree", "HEAD", cwd=source, env=env)
            subprocess.run(["git", "apply", "--cached", "-"], input=data, check=True, cwd=source, env=env)
            return subprocess.check_output(["git", "write-tree"], cwd=source, env=env, text=True).strip()
        old, new = patched_tree(previous.stdout), patched_tree(patch.read_bytes())
        delta = subprocess.check_output(["git", "diff", "--binary", "--no-ext-diff", old, new], cwd=source)
        subprocess.run(["git", "apply", "-"], input=delta, check=True, cwd=source)
    run("git", "apply", "--reverse", "--check", patch, cwd=source)


def layer_editor(prepare_only):
    spec = json.loads((ROOT / "packaging/native-lock.json").read_text())["concat"]
    patch = ROOT / spec["patch"]
    source = Path(os.environ.get("LAYER_CONCAT_SOURCE", ROOT / "build/native/concat/source")).resolve()
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--depth", "1", "--branch", spec["tag"], spec["url"], source)
    if (source / ".git").exists():
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        if revision != spec["revision"]:
            raise SystemExit(f"Concat checkout is not the pinned revision: {source}")
    else:
        manifest = source / ".layer-source.json"
        metadata = json.loads(manifest.read_text()) if manifest.is_file() else {}
        if metadata.get("revision") != spec["revision"] or metadata.get("patch_sha256") != hashlib.sha256(patch.read_bytes()).hexdigest():
            raise SystemExit(f"Unverified Concat source snapshot: {source}")
    applied = subprocess.run(["git", "apply", "--reverse", "--check", patch], cwd=source,
                             capture_output=True).returncode == 0
    if not applied:
        if subprocess.run(["git", "apply", "--check", patch], cwd=source, capture_output=True).returncode == 0:
            run("git", "apply", patch, cwd=source)
        elif (source / ".git").exists():
            upgrade_cached_patch(source, patch)
        else:
            raise SystemExit(f"The editor snapshot does not match the Layer patch: {source}")
    if prepare_only:
        print(f"Verified Layer editor source: {source}")
        return
    profile = os.environ.get("LAYER_EDITOR_PROFILE", "quick")
    if profile not in ("quick", "app"):
        raise SystemExit("LAYER_EDITOR_PROFILE must be quick or app.")
    workspace = source / "src"
    target = Path(os.environ.get("CARGO_TARGET_DIR", workspace / "target"))
    if not target.is_absolute():
        target = workspace / target
    environment = os.environ.copy()
    if environment.get("LAYER_EDITOR_REMAP") == "1":
        cargo_home = Path(environment.get("CARGO_HOME", Path.home() / ".cargo"))
        flags = [f"--remap-path-prefix={source}=/concat", f"--remap-path-prefix={cargo_home}=/cargo",
                 f"--remap-path-prefix={target}=/target"]
        environment["RUSTFLAGS"] = " ".join([environment.get("RUSTFLAGS", ""), *flags]).strip()
        map_source = f"-ffile-prefix-map={source}=/concat"
        for key in ("CFLAGS", "CXXFLAGS"):
            environment[key] = " ".join([environment.get(key, ""), map_source, f"-ffile-prefix-map={target}=/target"]).strip()
    run("cargo", "build", "--locked", "--profile", profile, "-p", "concat", "--bin", "concat",
        cwd=workspace, env=environment)
    binary = target / profile / "concat"
    bin_dir = Path(os.environ.get("LAYER_EDITOR_BIN_DIR", ROOT / "bin"))
    bin_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".editor-", dir=bin_dir) as stage:
        staged = Path(stage) / "layer-editor"
        shutil.copy2(binary, staged)
        staged.replace(bin_dir / "layer-editor")
    print(f"Built Layer's integrated editor at {bin_dir / 'layer-editor'}.")



def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('component',choices=['recorder','editor','layer-editor','gpu-screen-recorder','gsr-ui','whisper']);parser.add_argument('--reuse',action='store_true');parser.add_argument('--prepare-only',action='store_true',help='fetch and verify pinned helper sources without compiling');parser.add_argument('--prefix',type=Path);parser.add_argument('--destdir',type=Path);args=parser.parse_args()
    if args.component == 'layer-editor':
        layer_editor(args.prepare_only)
        return
    if args.component in ('recorder','editor'):
        crate=ROOT/'native'/args.component;binary='layer-recorderd' if args.component=='recorder' else 'layer-studio'
        if not shutil.which('cargo'):parser.error('Install Rust/Cargo to build the capture core.')
        env = os.environ.copy()
        cargo_home = Path(env.get('CARGO_HOME', Path.home()/'.cargo'))
        flags = env.get('CARGO_ENCODED_RUSTFLAGS')
        rustflags = flags.split('\x1f') if flags else env.get('RUSTFLAGS', '').split()
        rustflags += [f'--remap-path-prefix={ROOT}=.', f'--remap-path-prefix={cargo_home}=/cargo']
        env['CARGO_ENCODED_RUSTFLAGS'] = '\x1f'.join(rustflags)
        run('cargo','build','--locked','--release','--manifest-path',crate/'Cargo.toml',cwd=crate,env=env)
        target = crate / Path(env.get('CARGO_TARGET_DIR', 'target'))
        destination = ROOT/'bin'
        destination.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination) as stage:
            staged = Path(stage)/binary
            shutil.copy2(target/'release'/binary, staged)
            staged.replace(destination/binary)
        return
    required=['git']+([] if args.prepare_only else ['cmake'] if args.component=='whisper' else ['meson','ninja'])
    missing=[tool for tool in required if not shutil.which(tool)]
    if missing:parser.error('Missing build tools: '+', '.join(missing))
    spec=json.loads((ROOT/'packaging/native-lock.json').read_text())[args.component];workspace=ROOT/'build/native'/args.component;source=workspace/'source';suffix=os.environ.get('LAYER_NATIVE_BUILD_SUFFIX','');
    if suffix and (not suffix.replace('-','').replace('.','').isalnum()):parser.error('Invalid native build suffix.')
    build=workspace/('build-'+suffix if suffix else 'build');workspace.mkdir(parents=True,exist_ok=True)
    if spec.get('source'):source=ROOT/spec['source']
    fresh=not source.exists()
    if not spec.get('source') and source.exists() and not args.reuse:raise SystemExit('Build source already exists. Remove only this local build directory to rebuild: '+str(workspace))
    if not spec.get('source') and fresh:
        run('git','clone','--no-checkout',spec['url'],source);run('git','checkout','--detach',spec['revision'],cwd=source);run('git','submodule','update','--init','--recursive',cwd=source)
    if spec.get('patch') and fresh:run('git','apply',ROOT/spec['patch'],cwd=source)
    if not spec.get('source'):
        patch=ROOT/spec['patch'] if spec.get('patch') else None
        patch_hash=hashlib.sha256(patch.read_bytes()).hexdigest() if patch else None
        if (source/'.git').exists():
            revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=source,text=True).strip()
            if revision!=spec['revision']:raise SystemExit('Helper checkout has the wrong pinned revision: '+str(source))
            if patch and subprocess.run(['git','apply','--reverse','--check',str(patch)],cwd=source,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
                upgrade_cached_patch(source, patch)
        else:
            snapshot=source/'.layer-source.json'
            metadata=json.loads(snapshot.read_text()) if snapshot.is_file() else {}
            if metadata.get('revision')!=spec['revision'] or metadata.get('patch_sha256')!=patch_hash:
                raise SystemExit('Unverified helper source snapshot: '+str(source))
    if args.prepare_only:
        print('Verified helper source: '+args.component);return

    mapflag='-ffile-prefix-map='+str(ROOT)+'=.'
    compile_flags=['-Dc_args='+json.dumps(shlex.split(os.environ.get('CFLAGS',''))+[mapflag])]
    if args.component=='gsr-ui':compile_flags+=['-Dcpp_args='+json.dumps(shlex.split(os.environ.get('CXXFLAGS',''))+[mapflag])]
    reconfigure=['--reconfigure'] if (build/'meson-private/coredata.dat').exists() else []
    if args.component=='gpu-screen-recorder':
        run('meson','setup',*reconfigure,build,source,*compile_flags,'--prefix',ROOT/'build/gsr-prefix','--buildtype=release','-Dsystemd=false','-Dcapabilities=false','-Dnvidia_suspend_fix=false')
        run('meson','compile','-C',build,'-j',os.environ.get('LAYER_JOBS','4'));(ROOT/'bin').mkdir(exist_ok=True)
        for binary in ['gpu-screen-recorder','gsr-cli']:shutil.copy2(build/binary,ROOT/'bin'/binary)
        print('The unprivileged engine is ready. A compatible system gsr-kms-server is required for direct KMS capture; the matching broker is also built but not installed or granted capabilities automatically.')
    elif args.component=='whisper':
        run('cmake','-S',source,'-B',build,'-DCMAKE_C_FLAGS='+mapflag,'-DCMAKE_CXX_FLAGS='+mapflag,'-DBUILD_SHARED_LIBS=OFF','-DGGML_NATIVE=OFF','-DGGML_AVX=OFF','-DGGML_AVX2=OFF','-DGGML_FMA=OFF','-DGGML_F16C=OFF','-DGGML_SSE42=OFF','-DWHISPER_BUILD_TESTS=OFF','-DWHISPER_BUILD_EXAMPLES=ON')
        run('cmake','--build',build,'--target','whisper-cli','--parallel',os.environ.get('LAYER_JOBS','4'));dest=ROOT/'speech';dest.mkdir(exist_ok=True);shutil.copy2(build/'bin/whisper-cli',dest/'whisper-cli')
    else:
        dest=args.prefix or ROOT/'overlay';flags=['-Dcapabilities=false','-Ddesktop-files=false']
        run('meson','setup',*reconfigure,build,source,*compile_flags,'--prefix',dest,'--buildtype=release',*flags);run('meson','compile','-C',build,'-j',os.environ.get('LAYER_JOBS','4'))
        run('meson','install','-C',build,*(['--destdir',args.destdir] if args.destdir else []))
        # Render the same icon used by the desktop entry for the native menu.
        if shutil.which('rsvg-convert'):
            installed = (args.destdir.resolve() / dest.relative_to('/')) if args.destdir else dest
            icon = installed / 'share/gsr-ui/images/gpu_screen_recorder_logo.png'
            run('rsvg-convert','-w','128','-h','128','-o',icon,ROOT/'layer_core/assets/layer.svg')
    print('Built '+args.component+(' fork based on ' if args.component=='gpu-screen-recorder' else ' from ')+spec['revision'])

if __name__=='__main__':main()
