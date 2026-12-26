"""Build the x64 Arena ZIP with Python 3.14+ (tar.zst support); see CONTRIBUTING.md."""

import argparse
from hashlib import sha256
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from package_hardware_host import GC_BINARY, ROOT, source_bytes
from package_release import MODULES, host_files

PYTHON = 'python-3.13.17-embed-amd64.zip'
OPENSSL = 'openssl-3.5.10-hcddeb53_0.conda'
LINUX = 'efc-arena-0.3.0-linux-amd64.tar.gz'
GC_TREE = '240412bab4f84b76ab597568e6a07c970deea414'
PINS = {
    PYTHON: '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38',
    OPENSSL: '9573f874b2873e225e42fff83afa3c37dadab6d4cdf7b511385dbcaef3248d61',
    LINUX: '4d2cd2bbef65f2c943bccdb848985eb382cc5d0217c55d5ea57b72306d0d7b4f',
    'numpy-2.4.6-cp313-cp313-win_amd64.whl': 'c4fc99836233ea196540b17ab0983aff60ed07941751930f5f4d05bc3b3b7359',
    'mujoco_core-4.2.0-cp313-cp313-win_amd64.whl': '7bc721557e1a8aa8269462d25a4e263eaf3831a0e87ee551436ceddab1ee4048',
    'msgpack-1.1.2-cp313-cp313-win_amd64.whl': 'a465f0dceb8e13a487e54c07d04ae3ba131c7c5b95e2612596eafde1dccf64a9',
    'pyyaml-6.0.3-cp313-cp313-win_amd64.whl': '79005a0d97d5ddabfeeea4cf676af11e647e41d81c9a7722a193022accdb6b7c',
    'websockets-16.0-cp313-cp313-win_amd64.whl': '3425ac5cf448801335d6fdc7ae1eb22072055417a96cc6b31b3861f455fbc156',
}
CRT = ('msvcp140.dll', 'msvcp140_atomic_wait.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')


def url(name):
    if name == PYTHON:
        return 'https://www.python.org/ftp/python/3.13.17/' + name
    if name == OPENSSL:
        return 'https://conda.anaconda.org/conda-forge/win-64/' + name
    if name == LINUX:
        return 'https://github.com/Embodied-FC/arena/releases/download/v0.3.0/' + name
    package, version, *_ = name.split('-')
    with urlopen(f'https://pypi.org/pypi/{package}/{version}/json', timeout=60) as response:
        return next(row['url'] for row in json.load(response)['urls'] if row['filename'] == name)


def inputs(folder):
    for name, digest in PINS.items():
        path = folder / name
        if not path.exists():
            with urlopen(url(name), timeout=120) as response:
                data = response.read()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f'Unexpected download: {name}')
            path.write_bytes(data)
        elif sha256(source_bytes(path, folder)).hexdigest() != digest:
            raise ValueError(f'Unexpected input: {name}')


def runtime(folder):
    with ZipFile(folder / PYTHON) as archive:
        for name in archive.namelist():
            if name not in (*CRT, 'python313._pth', 'pythonw.exe', 'python.cat'):
                yield 'runtime/' + name, archive.read(name)
    yield 'runtime/python313._pth', b'python313.zip\n.\nLib/site-packages\n..\n../launcher\n'
    for name in CRT:
        yield 'runtime/' + name, source_bytes(folder / name, folder)
    for wheel in PINS:
        if not wheel.endswith('.whl'):
            continue
        with ZipFile(folder / wheel) as archive:
            for name in archive.namelist():
                path = PurePosixPath(name)
                package, *parts = path.parts
                if name.endswith('/') or {'tests', 'test', 'testdata'} & set(parts):
                    continue
                if package.endswith('.dist-info'):
                    if parts[0] not in {'licenses', 'METADATA', 'WHEEL'}:
                        continue
                elif (package not in MODULES | {'numpy.libs'} or name.endswith('_test.py')
                      or path.suffix not in {'.py', '.pyd', '.dll'}):
                    continue
                yield 'runtime/Lib/site-packages/' + name, archive.read(name)
    openssl = {f'Library/bin/{file}': f'openssl/{file}' for file in
               ('openssl.exe', 'libcrypto-3-x64.dll', 'libssl-3-x64.dll')}
    openssl['info/licenses/LICENSE.txt'] = 'openssl/LICENSE.txt'
    with ZipFile(folder / OPENSSL) as archive:
        for member in archive.namelist():
            if member.endswith('.tar.zst'):
                with tarfile.open(fileobj=io.BytesIO(archive.read(member)), mode='r|zst') as files:
                    for entry in files:
                        if entry.name in openssl and entry.isfile():
                            yield openssl.pop(entry.name), files.extractfile(entry).read()
    if openssl:
        raise ValueError(f'Missing OpenSSL files: {openssl}')


def files(folder):
    for name, data in host_files(folder / 'arena-gc.exe'):
        if not name.endswith('.sh'):
            yield 'gc/arena-gc.exe' if name == GC_BINARY else name, data
    for name in ('efc_arena/_windows_security.py', 'efc_arena/_windows_match_pipe.py', 'launcher/_windows_process.py'):
        yield name, source_bytes(ROOT / name)
    yield 'Arena.exe', source_bytes(folder / 'Arena.exe', folder)
    yield 'notices/RUST-Windows.html', source_bytes(folder / 'COPYRIGHT-library.html', folder)
    # Docker Desktop runs the Linux GC. Reuse the verified static binary only for identical GC sources.
    tree = subprocess.check_output(['git', 'rev-parse', 'HEAD:gc'], cwd=ROOT, text=True).strip()
    if tree != GC_TREE or subprocess.check_output(['git', 'status', '--porcelain', '--', 'gc'], cwd=ROOT):
        raise ValueError('Rebuild and pin the Linux GC for the changed referee sources')
    with tarfile.open(folder / LINUX, 'r:gz') as archive:
        for entry in archive:
            if entry.isfile() and (entry.name == 'arena-host/gc/arena-gc' or entry.name.startswith('arena-host/gc/notices/')):
                yield entry.name.removeprefix('arena-host/'), archive.extractfile(entry).read()
    yield from runtime(folder)


def build(folder, output):
    inputs(folder)
    with TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / 'windows.zip'
        hashes = []
        seen = set()
        with ZipFile(staged, 'x') as archive:
            for name, data in files(folder):
                if name.casefold() in seen or '..' in PurePosixPath(name).parts or name.startswith('/') or '\\' in name:
                    raise ValueError(f'Unsafe or duplicate ZIP entry: {name}')
                seen.add(name.casefold())
                archive.writestr(ZipInfo('arena-host/' + name), data, compress_type=ZIP_DEFLATED)
                hashes.append(f'{sha256(data).hexdigest()}  {name}\n')
            archive.writestr(ZipInfo('arena-host/SHA256SUMS'), ''.join(hashes), compress_type=ZIP_DEFLATED)
        output.hardlink_to(staged)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--inputs', type=Path, required=True)
    args = parser.parse_args()
    build(args.inputs.resolve(), args.output)
