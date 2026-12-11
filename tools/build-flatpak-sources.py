#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Assemble auditable corresponding sources for the Flatpak, without binaries or user data.

Run after staging all public changes and building the matching Flatpak. This tool
exports the Git index (not an older HEAD), exact pinned external checkouts, locked
Rust sources, original dependency archives, and Python sdists. It fails closed
when an OpenCV wheel introduces an additional untracked FFmpeg build.
"""
from __future__ import annotations

import argparse
import configparser
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_PARTS = {'.git', '__pycache__', '.venv', 'target', '.config', 'recordings', 'installation-backups'}
PRIVATE_PATTERNS = [re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
                    re.compile(rb'(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})')]
# Public registry examples and test keys are accepted only at reviewed paths
# with an exact file digest. Unknown matches still fail the source audit.
PUBLIC_VENDOR_FIXTURES = {
    'layer-recorder/vendor/native-tls/src/imp/openssl.rs': 'd832fb9ebe0cbf470a57b300ae368e285cdfa2934c10c9057ceee7d3fefd8a07',
    'layer-recorder/vendor/native-tls/src/imp/schannel.rs': 'b59661db1000fa5016e134906cc017d83c6878ac1d3a260886aecc1c9d0042ae',
    'layer-recorder/vendor/native-tls/src/imp/security_framework.rs': '3d0e6d13f18e2d3742aad44a2a2fcf719eefeaf815e16b6ec542e5301c8d94da',
    'layer-recorder/vendor/openssl/src/ec.rs': '816ba627279b1b3aa8b8eb6c537c1119a939671ad95efbf83c5bb448372bf52b',
    'layer-recorder/vendor/openssl/src/pkey.rs': '1f32be54d88ee49ad3db4dea4415f2ca8d508ac4de635dbab83957d5b414f16c',
    'layer-recorder/vendor/openssl/src/pkey_ctx.rs': 'f5a2f708afdd360135caa7c7984d639003dec6b012534b5c538fc9ca452aaaaa',
    'layer-recorder/vendor/openssl/src/rsa.rs': '32a1ce25338b49d50ce1b7de1c9f7f8b82ffd246328e5a2b672a469352bcac85',
    'layer-recorder/vendor/openssl/test/corrupted-rsa.pem': 'cff269f11b8db1222ae94a5bdfb16b5d4795c23cac7250ebe2c892a2428f5890',
    'layer-recorder/vendor/openssl/test/intermediate-ca.key': 'a5f3d331af87c1305843e235841e494a0669a95d3824a6c766d09371f62c3bab',
    'layer-recorder/vendor/openssl/test/key.pem': '12d9105a92bf39b615ccb4820c5c1e38c61905483cd30be13f9ab99b98af64ed',
    'layer-recorder/vendor/openssl/test/root-ca.key': 'b37cf88614980c38e43c4329cdf7162bae48cc8af1fafd54db2fe0d17e458e1d',
    'layer-recorder/vendor/openssl/test/rsa-encrypted.pem': 'ea41b0f1816056672de6abbab43d0e8089da047c329ceed14aace5a5bde713f1',
    'layer-recorder/vendor/openssl/test/rsa.pem': 'f866a5506ea9a37ed2f73f62f503e1aff32f7e4145be62b023535f4da1c24416',
    'layer-recorder/vendor/pem-rfc7468/README.md': 'ee3ffe59eb14ac62f08a75869e20993c4ee6be74a63be83f85665e7274392f3c',
    'layer-recorder/vendor/pem-rfc7468/src/lib.rs': '2874217b5a9893593d2d7776ce853d28fcbdf5701efc4947c1ed6596b498dcc6',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/chosen_header.pem': '76da209faa6a64bf9dfac228a1a3ccac63544a94ef9a16a6c295a35c995c4016',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/pkcs1.pem': '026c0bc90e1d06dc828a90dc4fcfb29d5b4cd0eeb93123047035804092569086',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/pkcs1_with_preceding_junk.pem': '4502747df2e3816e941989d5d63b6d3dadea50f0d38035992edcc6776e242605',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/pkcs8.pem': '8e39c38052cd63ab3870831a9f6cab76645426ca21ef77e24e2ead445aa4df16',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/ssh-id_ed25519.pem': '1d3eb512fd04aef12599c2540b08c95a3319170652a8c07c226c3aa3d431858b',
    'layer-recorder/vendor/pem-rfc7468/tests/examples/ssh_rsa_pem_password.pem': 'e1e2e46d0100cbfc13205c1c8a667d4139ea74d4e664cff9228175ad0e9ded52',
    'layer-recorder/vendor/proptest/src/regex-contrib/crates_regex.rs': '7812e91c25a2aad48ba024bcbeb8b922ffc1cfa3113a33615885d72d8a2cae64',
    'layer-recorder/vendor/schannel/src/crypt_prov.rs': '77284f20aeac4faa3747ef156b1e4ffe0b2e994229e975392a2d624936660dc9',
    'layer-recorder/vendor/ureq-2.12.1/tests/https-agent.rs': '886100aed5e2603e50b6582d09dff2dce1f5c5cda2beb9481fb716bdf5697686',
    'layer-recorder/vendor/ureq/src/unversioned/transport/testdata/key.pem': '46c6ddd38a141df7b27950e5d6ce2fc485e91c4fd7618aed2c0796bd1d5de31e',
}

# Source trees may include upstream test images and certificates. Only explicit
# model/media outputs are omitted; original upstream archives remain unchanged.
CONCAT_EMBEDDED_ASSET_DIRS = (
    Path('src/crates/concat-speech/assets'),
    Path('src/crates/concat-speech/voices'),
    Path('src/crates/concat-vision/models'),
)
OMIT_SUFFIXES = {'.mp4', '.mkv', '.webm', '.mka', '.wav', '.mp3', '.flac', '.onnx', '.gguf', '.ggml'}


def run(*command: object, cwd: Path = ROOT, **kwargs):
    return subprocess.run([str(part) for part in command], cwd=cwd, check=True, **kwargs)


def git(*command: str, cwd: Path = ROOT) -> str:
    return subprocess.check_output(['git', *command], cwd=cwd, text=True).strip()


def load_tool(filename: str):
    spec = importlib.util.spec_from_file_location(filename.replace('-', '_'), ROOT/'tools'/filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def digest(path: Path, algorithm: str = 'sha256') -> str:
    value = hashlib.new(algorithm)
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def safe_relative(value: str) -> Path:
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise ValueError('Unsafe source path: ' + value)
    return Path(*path.parts)


def privacy(data: bytes, label: str):
    # Generic upstream examples of Linux paths are not personal information.
    # Actual build-machine paths and credential material must never be shipped.
    if any(token in data for token in (str(ROOT).encode(), str(Path.home()).encode())):
        raise RuntimeError('Personal build path in source: ' + label)
    if any(pattern.search(data) for pattern in PRIVATE_PATTERNS):
        if PUBLIC_VENDOR_FIXTURES.get(label) != hashlib.sha256(data).hexdigest():
            raise RuntimeError('Credential material in source: ' + label)
    if compiled_format(data, label):
        raise RuntimeError('Compiled executable/library in source tree: ' + label)


def compiled_format(data: bytes, filename: str) -> str | None:
    signatures = ((b'\x7fELF', 'ELF'), (b'MZ', 'PE'), (b'!<arch>\n', 'archive'),
                  (b'\x00asm', 'WebAssembly'), (b'BC\xc0\xde', 'LLVM bitcode'),
                  (b'\xcf\xfa\xed\xfe', 'Mach-O'), (b'\xfe\xed\xfa\xcf', 'Mach-O'),
                  (b'\xce\xfa\xed\xfe', 'Mach-O'), (b'\xfe\xed\xfa\xce', 'Mach-O'),
                  (b'\xca\xfe\xba\xbe', 'Mach-O universal'))
    for signature, kind in signatures:
        if data.startswith(signature):
            return kind
    # Some COFF objects have no common leading magic. A source license named
    # COPYING.LIB must remain source text, so extensions alone are insufficient.
    if Path(filename).suffix.lower() in {'.a', '.lib', '.o', '.obj', '.dll', '.exe', '.so', '.dylib', '.rlib'} and b'\0' in data:
        return 'compiled object/library'
    return None


# Exact upstream files reviewed as unused for Linux builds. No broad directory
# or extension exclusion can silently hide a newly introduced native library.
# Version and original digest changes require another review before release.
OMIT_VENDOR_COMPILED = {
    ('libloading', '0.8.9', 'tests/nagisa32.dll'): '5c69b2bd9c8a6ad04165c221075fc9fade1dd66ca697399ace528a5a62328e36',
    ('libloading', '0.8.9', 'tests/nagisa64.dll'): 'e20b95e3036f3289421abd100760874d4f455afd33c3b5b64fec56b191f7d477',
    ('windows_aarch64_gnullvm', '0.52.6', 'lib/libwindows.0.52.0.a'): 'cd18bd02383f76d06385b08252519dc0244b56db48f40ac3f5a30dbc376156bc',
    ('windows_aarch64_msvc', '0.52.6', 'lib/windows.0.52.0.lib'): 'ca85dd7757f338ba00d0bc19229f176ee426a707425ee4fcf205ec491a95bd5a',
    ('windows_i686_gnu', '0.52.6', 'lib/libwindows.0.52.0.a'): '5a94ca1fca8c0f897380a2c857f246c0a34a0796218f2700d70cd724b5fe127c',
    ('windows_i686_gnullvm', '0.52.6', 'lib/libwindows.0.52.0.a'): '3c4f19addd23d359f1ec7664e902ce3cc587e526cd24c6e6f9ed183678295e1f',
    ('windows_i686_msvc', '0.52.6', 'lib/windows.0.52.0.lib'): '820506ebd44db30b5f429891fe629f31be412e583001b13df7ed8847886ad178',
    ('windows_x86_64_gnu', '0.52.6', 'lib/libwindows.0.52.0.a'): '33f0f658b3d2108a4b7ba7809e2dcb5ad0431d9c474be5adc5efa2944f24f665',
    ('windows_x86_64_gnullvm', '0.52.6', 'lib/libwindows.0.52.0.a'): '7d7617eae9e20e8026c39861f3c59906772bc8370996b9de45d12f53e4c78465',
    ('windows_x86_64_msvc', '0.52.6', 'lib/windows.0.52.0.lib'): '24d8cbc445955b0d48041948a3c71ce2cddb948c089b25ec7106fadd9f3efde0',
    ('libloading', '0.9.0', 'tests/nagisa32.dll'): '5c69b2bd9c8a6ad04165c221075fc9fade1dd66ca697399ace528a5a62328e36',
    ('libloading', '0.9.0', 'tests/nagisa64.dll'): 'e20b95e3036f3289421abd100760874d4f455afd33c3b5b64fec56b191f7d477',
    ('windows_aarch64_gnullvm', '0.48.5', 'lib/libwindows.0.48.5.a'): 'fdc7fa0ef085541b215d2507976a897b43b47c2c696f12110fe6d3d5900fae3d',
    ('windows_aarch64_msvc', '0.48.5', 'lib/windows.0.48.5.lib'): '1ffc48ce9284b9b7f44ded02a9b1946b0d1ebc60b0955fdcf9a241acd3280dbc',
    ('windows_i686_gnu', '0.48.5', 'lib/libwindows.0.48.5.a'): 'e99309212458a472fb569b8ab1b9f928f7d38581679b7b9b5ce711570a98569c',
    ('windows_i686_msvc', '0.48.5', 'lib/windows.0.48.5.lib'): '9658e397a48978851c853361112c43f5f806901b0f35e1d102f5db3a5f2de6ac',
    ('windows_x86_64_gnu', '0.48.5', 'lib/libwindows.0.48.5.a'): '7fd6c3f76f684bd6fda675b9fe190e0719e99d757c45fdf4a36c11105cd9c9b3',
    ('windows_x86_64_gnullvm', '0.48.5', 'lib/libwindows.0.48.5.a'): '13d4ca44fe2ed53a42d3b697818344ba631daeea9c59b834d1495c72f5fee741',
    ('windows_x86_64_msvc', '0.48.5', 'lib/windows.0.48.5.lib'): '6ebeba999507cb792a7220b6fe751324d05564fc8e867d5804496c6e733a4468',
    ('wit-bindgen', '0.57.1', 'wasi-cli@0.2.0.wasm'): '60b274319c9dce183269a0e3ad922b8ee4ead915f34d171de9da23a390863119',
    ('wit-bindgen', '0.57.1', 'src/rt/libwit_bindgen_cabi.a'): 'a18a4de12821dd777e6003625cc33896984a91a55bbf03c70abc5675842c60c1',
    ('wit-bindgen', '0.57.1', 'src/rt/wit_bindgen_cabi_realloc.o'): 'f5bef0033f3baaada79949e9c8e506d1de1722259c24dc752d2084784317f8de',
    ('wit-bindgen', '0.57.1', 'src/rt/wit_bindgen_cabi_wasip3.o'): '76a7b6bf1529c2657f0e7620a443db23294647b009916df1b3b55646879ef61a',
}


# Complete pinned file manifests for Windows-only objects in these crates.
OMIT_VENDOR_GROUPS = {
    ('ring', '0.17.14'): (
        'fce7afa6c1ee3a0c52d66cb4eeb59458d1bc2cf0387f1fb1b7f81be8780199f0',
        re.compile(r'pregenerated/[^/]+-(?:nasm|win32n)\.o'),
        'Windows NASM objects. Linux builds use the included assembly sources.',
    ),
    ('winapi-i686-pc-windows-gnu', '0.4.0'): (
        '78becd75c6da6669d23209422c48956ea4bdc051102e2221369437de3c1ec2ff',
        re.compile(r'lib/libwinapi_[^/]+\.a'),
        'Windows import libraries from a target-only crate.',
    ),
    ('winapi-x86_64-pc-windows-gnu', '0.4.0'): (
        'd4c3efe40c0961fdfe3a77b61ae3f16c96cfbf3c4177a3e223048f1721f490d9',
        re.compile(r'lib/libwinapi_[^/]+\.a'),
        'Windows import libraries from a target-only crate.',
    ),
}


def sanitize_vendor(vendor: Path):
    modifications = []
    for crate in sorted(vendor.iterdir()):
        if not crate.is_dir():
            continue
        package = tomllib.loads((crate/'Cargo.toml').read_text())['package']
        name, version = package['name'], package['version']
        checksum_path = crate/'.cargo-checksum.json'
        original_checksum = digest(checksum_path)
        checksum = json.loads(checksum_path.read_text())
        group = OMIT_VENDOR_GROUPS.get((name, version))
        if group and hashlib.sha256(json.dumps(checksum, sort_keys=True, separators=(',', ':')).encode()).hexdigest() != group[0]:
            raise RuntimeError('Vendor file manifest differs from the reviewed crate: '+crate.name)
        removed = []
        for path in sorted(crate.rglob('*')):
            if not path.is_file():
                continue
            relative = path.relative_to(crate).as_posix()
            data = path.read_bytes()
            kind = compiled_format(data, relative)
            if not kind:
                continue
            original_sha = hashlib.sha256(data).hexdigest()
            grouped = group and group[1].fullmatch(relative)
            if not grouped and OMIT_VENDOR_COMPILED.get((name, version, relative)) != original_sha:
                raise RuntimeError('Unreviewed compiled vendor artifact; no source archive produced: '+crate.name+'/'+relative)
            if checksum['files'].get(relative) != original_sha:
                raise RuntimeError('Vendor fixture checksum differs from Cargo manifest: '+crate.name+'/'+relative)
            if grouped:
                reason = group[2]
            elif name == 'libloading':
                reason = 'Windows-only ordinal-loading test DLL; tests/windows.rs is cfg(windows) and remains included.'
            elif name.startswith('windows_'):
                reason = 'Windows import library; this target-specific crate is unused by the Linux build.'
            else:
                reason = 'WebAssembly/WASI component or runtime object; build.rs returns before linking these on non-wasm targets. C/Rust sources remain included.'
            path.unlink()
            del checksum['files'][relative]
            removed.append({'path': 'vendor/'+crate.name+'/'+relative, 'original_sha256': original_sha,
                            'format': kind, 'reason': reason})
        if removed:
            # Cargo's package checksum continues to identify the original registry
            # archive; only its per-file map records the disclosed source changes.
            checksum_path.write_text(json.dumps(checksum, sort_keys=True, separators=(',', ':'))+'\n')
            modifications.append({'crate': name, 'version': version, 'removed_files': removed,
                                  'checksum_manifest': 'vendor/'+crate.name+'/.cargo-checksum.json',
                                  'original_checksum_manifest_sha256': original_checksum,
                                  'modified_checksum_manifest_sha256': digest(checksum_path),
                                  'original_package_checksum_preserved': checksum['package']})
    return modifications


def copy_file(source: Path, destination: Path, label: str):
    if source.is_symlink():
        # Git source symlinks are materialized only if their target stays inside
        # the source checkout; no host paths or external link targets survive.
        resolved = source.resolve(strict=True)
        if not resolved.is_relative_to(ROOT):
            raise RuntimeError('External source symlink: ' + label)
        source = resolved
    data = source.read_bytes()
    privacy(data, label)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    destination.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)


def copy_git_checkout(source: Path, destination: Path, *, expected: str | None = None, patch: Path | None = None):
    revision = git('rev-parse', 'HEAD', cwd=source)
    if expected and revision != expected:
        raise RuntimeError('External checkout does not match native-lock.json: ' + source.name)
    submodules = []
    omitted = []
    listing = subprocess.check_output(['git', 'ls-files', '-s', '-z'], cwd=source).decode().split('\0')
    for item in filter(None, listing):
        metadata, name = item.split('\t', 1)
        mode, object_id, stage = metadata.split()
        relative = safe_relative(name)
        if stage != '0':
            raise RuntimeError('Unmerged external source: ' + name)
        if mode == '160000':
            child = source/relative
            if not (child/'.git').exists():
                raise RuntimeError('Missing external submodule: ' + name)
            submodules.append({'path': name, **copy_git_checkout(child, destination/relative, expected=object_id)})
        elif not any(part in FORBIDDEN_PARTS for part in relative.parts):
            bundled_asset = patch and any(relative.is_relative_to(directory)
                                          for directory in CONCAT_EMBEDDED_ASSET_DIRS)
            if not bundled_asset and (relative.suffix.lower() in OMIT_SUFFIXES or
                                      (relative.name.startswith('ggml-') and relative.suffix == '.bin')):
                omitted.append(name)
                continue
            file = source/relative
            if not file.exists():
                raise RuntimeError('Missing tracked external source: ' + name)
            copy_file(file, destination/relative, name)
    if patch:
        summary = subprocess.check_output(['git', 'apply', '--summary', patch], cwd=source, text=True)
        for line in summary.splitlines():
            created = re.fullmatch(r' create mode [0-7]+ (.+)', line)
            if created:
                relative = safe_relative(created[1])
                copy_file(source/relative, destination/relative, relative.as_posix())
    return {'revision': revision, 'submodules': submodules, 'omitted_upstream_test_media': omitted}


def public_index(destination: Path):
    if subprocess.run(['git', 'diff', '--quiet'], cwd=ROOT).returncode:
        raise RuntimeError('Stage all public changes before archiving; the working tree differs from the index.')
    # The existing source audit also verifies approved upstream binary assets.
    run(sys.executable, ROOT/'tools/check-public-tree.py')
    listing = subprocess.check_output(['git', 'ls-files', '-s', '-z'], cwd=ROOT).decode().split('\0')
    for item in filter(None, listing):
        metadata, name = item.split('\t', 1)
        mode, _, stage = metadata.split()
        relative = safe_relative(name)
        if stage != '0' or mode == '160000':
            raise RuntimeError('Unmerged or unsupported index entry: ' + name)
        if any(part in FORBIDDEN_PARTS for part in relative.parts):
            raise RuntimeError('Private/generated path in public index: ' + name)
        data = subprocess.check_output(['git', 'show', ':'+name], cwd=ROOT)
        privacy(data, name)
        target = destination/relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == '120000':
            raise RuntimeError('Public index symlink: ' + name)
        target.write_bytes(data)
        target.chmod(0o755 if mode == '100755' else 0o644)
    return git('write-tree')


def put_archive(source: Path, target: Path, algorithm: str, expected: str):
    if not source.is_file():
        raise RuntimeError('Missing original dependency archive: ' + source.name)
    if digest(source, algorithm) != expected:
        raise RuntimeError('Dependency archive checksum mismatch: ' + source.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return {'path': target.name, algorithm: expected}


def pinned_archives(stage: Path, build: Path):
    output = stage/'dependency-archives'
    records = []
    wraps = ROOT/'upstream/gpu-screen-recorder/subprojects'
    for wrap in sorted(wraps.glob('*.wrap')):
        configuration = configparser.ConfigParser(interpolation=None)
        configuration.read(wrap)
        spec = configuration['wrap-file']
        filename = spec['source_filename']
        entry = put_archive(wraps/'packagecache'/filename, output/'gsr'/filename, 'sha256', spec['source_hash'])
        records.append({'component': wrap.stem, 'url': spec['source_url'], **entry})
    broker = load_tool('build-flatpak-broker.py')
    for filename, url, algorithm, expected in (
        ('libdrm.tar.xz', broker.DRM_URL, 'sha256', broker.DRM_SHA256),
        ('kms-server-proxy.tar.gz', broker.PROXY_URL, 'sha512', broker.PROXY_SHA512),
    ):
        entry = put_archive(build/'broker'/filename, output/'broker'/filename, algorithm, expected)
        records.append({'component': filename, 'url': url, **entry})
    driver = load_tool('build-flatpak-drivers.py')
    entry = put_archive(build/'intel-vaapi-driver/source.tar.gz', output/'intel-vaapi-driver.tar.gz', 'sha256', driver.SHA256)
    records.append({'component': 'intel-vaapi-driver', 'url': driver.URL, **entry})
    opencv = load_tool('build-flatpak-opencv.py')
    entry = put_archive(build/'opencv/source.tar.gz', output/'opencv-4.14.0.tar.gz', 'sha256', opencv.SHA256)
    records.append({'component': 'opencv', 'url': opencv.URL, **entry})
    renderer = load_tool('build-flatpak-renderer.py')
    for name, (url, expected, _) in renderer.INPUTS.items():
        # New recipes use checksum-qualified cache names; support earlier caches
        # only when they actually match the pinned current source.
        candidates = [build/'renderer'/f'{name}-{expected[:12]}.tar.gz', build/'renderer'/f'{name}.tar.gz']
        source = next((path for path in candidates if path.is_file() and digest(path) == expected), candidates[0])
        entry = put_archive(source, output/'renderer'/f'{name}.tar.gz', 'sha256', expected)
        records.append({'component': name, 'url': url, **entry})
    return records


def python_sdists(stage: Path, cache: Path, *, fetch: bool):
    cache.mkdir(parents=True, exist_ok=True)
    records = []
    for line in (ROOT/'packaging/flatpak/requirements.txt').read_text().splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        if not re.fullmatch(r'[A-Za-z0-9_-]+==[A-Za-z0-9_.]+', line):
            raise RuntimeError('Python requirements must use exact package==version pins.')
        name, version = line.split('==')
        metadata = cache/f'{name}-{version}.json'
        if not metadata.exists():
            if not fetch:
                raise RuntimeError('Python sdist metadata is missing; use --fetch-sdists: ' + line)
            with urllib.request.urlopen(f'https://pypi.org/pypi/{name}/{version}/json', timeout=90) as response:
                metadata.write_bytes(response.read())
        package = json.loads(metadata.read_text())
        source = next((entry for entry in package['urls'] if entry['packagetype'] == 'sdist'), None)
        if not source:
            raise RuntimeError('No source distribution found for ' + line)
        filename = safe_relative(source['filename'])
        if len(filename.parts) != 1:
            raise RuntimeError('Unsafe Python source filename.')
        archive = cache/filename
        if not archive.exists():
            if not fetch:
                raise RuntimeError('Python sdist missing; use --fetch-sdists: ' + line)
            with urllib.request.urlopen(source['url'], timeout=90) as response, archive.open('wb') as output:
                shutil.copyfileobj(response, output)
        entry = put_archive(archive, stage/'dependency-archives/python'/filename, 'sha256', source['digests']['sha256'])
        records.append({'component': name, 'version': version, 'url': source['url'], **entry})
    return records


def wheel_components(stage: Path, source_manifest: Path | None):
    """Require explicit sources for non-system native libraries bundled in wheels.

    Manifest format: {"components":[{"name":"opencv-wheel-ffmpeg", "url":...,
    "source":"relative/archive.tar.xz", "sha256":..., "build_recipe":"relative/build.sh"}, ...]}.
    Include every redistributed native wheel component, not just FFmpeg. The
    attestation is reviewed by the release maintainer; filenames alone do not
    establish corresponding-source completeness.
    """
    if source_manifest is None:
        requirements = (ROOT/'packaging/flatpak/requirements.txt').read_text().lower()
        if re.search(r'^opencv[-_]', requirements, re.MULTILINE):
            raise RuntimeError('An OpenCV wheel introduces an additional FFmpeg build. '
                               'Use the source-built OpenCV recipe or supply --wheel-sources with exact native sources and recipes.')
        return []
    manifest = json.loads(source_manifest.read_text())
    components = manifest.get('components', [])
    if not components or not manifest.get('reviewed_complete'):
        raise RuntimeError('The wheel source manifest must attest reviewed_complete and list all native components.')
    results = []
    for entry in components:
        name = entry['name']
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
            raise RuntimeError('Unsafe wheel component name.')
        source = source_manifest.parent/safe_relative(entry['source'])
        recipe = source_manifest.parent/safe_relative(entry['build_recipe'])
        target = stage/'dependency-archives/wheel-components'/name
        archive = put_archive(source, target/source.name, 'sha256', entry['sha256'])
        copy_file(recipe, target/'BUILD.sh', name+' build recipe')
        results.append({'component': name, 'url': entry['url'], **archive})
    return results


def vendor_rust(stage: Path, cargo: str, cargo_home: Path):
    environment = os.environ.copy()
    environment['CARGO_HOME'] = str(cargo_home)
    project = stage/'layer-recorder'
    # The Flatpak builder invokes Cargo at the project root with --manifest-path.
    # Cargo discovers configuration from that working directory, so a per-crate
    # .cargo directory would silently be ignored during the packaged build.
    manifests = {
        'editor': ROOT/'native/editor/Cargo.toml',
        'recorder': ROOT/'native/recorder/Cargo.toml',
        'concat': ROOT/'build/native/concat/source/src/Cargo.toml',
    }
    run(cargo, 'vendor', '--locked', '--manifest-path', manifests['editor'],
        '--sync', manifests['recorder'], '--sync', manifests['concat'], project/'vendor',
        env=environment, stdout=subprocess.DEVNULL)
    modifications = sanitize_vendor(project/'vendor')
    (project/'VENDOR_MODIFICATIONS.json').write_text(json.dumps(modifications, indent=2, sort_keys=True)+'\n')
    (project/'.cargo').mkdir(exist_ok=True)
    (project/'.cargo/config.toml').write_text('[source.crates-io]\nreplace-with = "vendored-sources"\n[source.vendored-sources]\ndirectory = "vendor"\n')
    records = []
    for component, manifest in manifests.items():
        packages = tomllib.loads(manifest.with_name('Cargo.lock').read_text())['package']
        records.append({'component': component, 'packages': [
            {key: package[key] for key in ('name', 'version', 'source', 'checksum') if key in package}
            for package in packages]})
    return records, modifications


def helper_snapshot(destination: Path, spec: dict):
    patch = ROOT/spec['patch'] if spec.get('patch') else None
    metadata = {'revision': spec['revision'], 'patch_sha256': digest(patch) if patch else None}
    (destination/'.layer-source.json').write_text(json.dumps(metadata, indent=2, sort_keys=True)+'\n')
    return metadata


REBUILD = '''# Layer Flatpak corresponding sources

This archive contains the indexed Layer tree, pinned patched GSRUI and its
submodules, pinned whisper.cpp and patched Concat sources, locked vendored Rust dependencies,
original checksum-verified capture/renderer/helper/driver source archives,
Python source distributions, and optional reviewed sources/build recipes for
additional native libraries. OpenCV is built without its own multimedia libraries;
video decoding uses the matching known FFmpeg CLI. NumPy and Pillow are built from the included source distributions against the SDK;
NumPy uses a generic C baseline without external BLAS/Fortran runtimes, and Pillow
uses SDK image/font libraries rather than wheel-vendored codec libraries. The
Concat snapshot includes its upstream embedded model and voice assets. The archive
excludes user recordings, settings, downloaded model weights, compiled applications,
build logs, Git metadata, and developer caches.

See SOURCE_MANIFEST.json and FILE_SHA256SUMS for the exact contents. The source
archive describes the matching release binary; a clean build may use the
Freedesktop SDK/runtime and compiler packages as documented system components.
Those platform packages are obtained separately from Flathub's source repositories.

To rebuild, enter layer-recorder and follow docs/FLATPAK.md. Restore external/gsr-ui
to build/native/gsr-ui/source, external/whisper to build/native/whisper/source,
and external/concat to build/native/concat/source.
The external trees already include Layer patches; do not apply them a second time.
The bundled build helper uses existing source directories with --reuse and verifies
their .layer-source.json snapshot metadata. Preserve these directories and metadata
when building; exact original revisions and submodules are in SOURCE_MANIFEST.json.
SDK builds use LAYER_NATIVE_BUILD_SUFFIX=sdk26.08 for separate compilation caches;
the verified source directories remain shared.
Copy dependency-archives/gsr/* into upstream/gpu-screen-recorder/subprojects/packagecache.
The wrap files and packagefiles there contain Meson's matching source patches.
The helper, renderer and legacy Intel recipes are tools/build-flatpak-*.py; their
source URLs, checksums, local patches and compiler flags are in those scripts.
Use their original archives from dependency-archives/ instead of downloading them.
The project root has .cargo/config.toml pointing to its unified vendor directory,
covering both locked Rust crates even when Cargo runs with --manifest-path.
VENDOR_MODIFICATIONS.json discloses the exact original hashes of removed Windows
test DLLs, Windows import libraries and WebAssembly objects. Their upstream test
and C/Rust source files remain included. Only reviewed artifacts unused by Linux
are omitted; the source archive targets Linux rather than Windows or WebAssembly.
Per-file Cargo checksum maps disclose those removals; registry package checksums
remain unchanged. Unexpected compiled vendor files cause an error.
Python source distributions are under dependency-archives/python/. Restore them
to build/flatpak08/source-sdists; tools/build-flatpak-python.py verifies their
checksums and rebuilds them with the recorded SDK/compiler flags. Build-tool pins
are in that script; they are not copied into the application runtime.
Model weights are optional user downloads, deliberately excluded from this archive.

The overall Layer fork is GPL-3.0-only. Third-party components keep their own
licenses. Every original archive and vendored dependency retains its license texts.
'''


def make_archive(stage: Path, output: Path, epoch: int):
    def normalized(info):
        info.uid = info.gid = 0
        info.uname = info.gname = 'root'
        info.mtime = epoch
        info.pax_headers = {}
        return info
    with tarfile.open(output, 'w:xz', format=tarfile.PAX_FORMAT, preset=6) as archive:
        for path in sorted(stage.rglob('*')):
            if path.is_symlink():
                raise RuntimeError('Unexpected symlink in completed source tree.')
            archive.add(path, arcname=str(Path(stage.name)/path.relative_to(stage)), recursive=False, filter=normalized)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, default=ROOT/'build/flatpak08')
    parser.add_argument('--output', type=Path, default=ROOT/'dist/flatpak')
    parser.add_argument('--cargo', default=shutil.which('cargo') or 'cargo')
    parser.add_argument('--cargo-home', type=Path)
    parser.add_argument('--fetch-sdists', action='store_true', help='download pinned PyPI sdists and their release metadata')
    parser.add_argument('--wheel-sources', type=Path, help='reviewed exact sources and recipes for native wheel dependencies')
    parser.add_argument('--development', action='store_true', help='allow dirty development binary provenance; never use for a public release')
    parser.add_argument('--check', action='store_true', help='report prerequisites; do not stage, vendor, fetch or archive')
    args = parser.parse_args()
    build = args.build_dir.resolve()
    lock = json.loads((ROOT/'packaging/native-lock.json').read_text())
    version = tomllib.loads((ROOT/'pyproject.toml').read_text())['project']['version']
    if args.check:
        print(json.dumps({'version': version, 'index_ready': subprocess.run(['git', 'diff', '--quiet'], cwd=ROOT).returncode == 0,
                          'external_checkouts': {name: (ROOT/'build/native'/name/'source').is_dir() for name in ('gsr-ui', 'whisper', 'concat')},
                          'cargo_available': bool(shutil.which(args.cargo)),
                          'wheel_source_manifest': bool(args.wheel_sources and args.wheel_sources.is_file()),
                          'release_requires': ['staged audited public tree', 'matching completed Flatpak build',
                                               'all pinned original dependency archives', 'exact Rust vendoring',
                                               'Python sdists', 'source-built OpenCV without bundled FFmpeg' ]}, indent=2))
        return
    binary_manifest_path = build/'app/files/share/doc/layer-recorder/SOURCES.json'
    if not binary_manifest_path.is_file():
        parser.error('Build the matching Flatpak first; its SOURCES.json manifest is required.')
    binary_manifest = json.loads(binary_manifest_path.read_text())
    if binary_manifest.get('version') != version:
        parser.error('Flatpak build version does not match the source version.')
    if 'concat' not in binary_manifest:
        parser.error('The matching binary must include the integrated Concat editor.')
    if not args.development and (binary_manifest.get('dirty') or binary_manifest.get('revision') != git('rev-parse', 'HEAD') or subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=ROOT).returncode):
        parser.error('Public source archives require the clean committed sources used by the matching binary. Rebuild after committing, or use --development for private QA.')
    args.output.mkdir(parents=True, exist_ok=True)
    work = ROOT/'build/flatpak-sources'
    work.mkdir(parents=True, exist_ok=True)
    epoch = int(os.environ.get('SOURCE_DATE_EPOCH', git('log', '-1', '--format=%ct')))
    with tempfile.TemporaryDirectory(prefix='source-stage-', dir=work) as temporary:
        stage = Path(temporary)/f'layer-recorder-{version}-sources'
        stage.mkdir()
        index = public_index(stage/'layer-recorder')
        external = {}
        for name in ('gsr-ui', 'whisper', 'concat'):
            spec = lock[name]
            patch = ROOT/spec['patch'] if name == 'concat' else None
            external[name] = copy_git_checkout(
                ROOT/'build/native'/name/'source', stage/'external'/name,
                expected=spec['revision'], patch=patch,
            )
            external[name]['snapshot'] = helper_snapshot(stage/'external'/name, lock[name])
        records = pinned_archives(stage, build)
        records += python_sdists(stage, build/'source-sdists', fetch=args.fetch_sdists)
        records += wheel_components(stage, args.wheel_sources.resolve() if args.wheel_sources else None)
        rust, vendor_modifications = vendor_rust(stage, args.cargo, (args.cargo_home or build/'cargo').resolve())
        manifest = {'version': version, 'source_date_epoch': epoch, 'layer_index_tree': index,
                    'layer_head': git('rev-parse', 'HEAD'), 'development_candidate': args.development,
                    'flatpak_binary_provenance': binary_manifest, 'external': external, 'archives': records, 'rust': rust, 'rust_vendor_modifications': vendor_modifications,
                    'system_components': {'platform': 'org.freedesktop.Platform/26.08', 'sdk': 'org.freedesktop.Sdk/26.08',
                                          'sdk_extensions': binary_manifest['sdk_extension_commits']}}
        (stage/'SOURCE_MANIFEST.json').write_text(json.dumps(manifest, indent=2, sort_keys=True)+'\n')
        (stage/'REBUILD.md').write_text(REBUILD)
        sums = []
        for path in sorted(stage.rglob('*')):
            if path.is_file():
                privacy(path.read_bytes(), str(path.relative_to(stage)))
                sums.append(digest(path)+'  '+path.relative_to(stage).as_posix()+'\n')
        (stage/'FILE_SHA256SUMS').write_text(''.join(sums))
        output = args.output/f'layer-recorder-{version}-flatpak-corresponding-sources.tar.xz'
        pending = output.with_suffix(output.suffix+'.partial')
        make_archive(stage, pending, epoch)
        pending.replace(output)
        (output.parent/(output.name+'.sha256')).write_text(digest(output)+'  '+output.name+'\n')
        print(json.dumps({'archive': str(output), 'sha256': digest(output), 'index_tree': index}, indent=2))


if __name__ == '__main__':
    main()
