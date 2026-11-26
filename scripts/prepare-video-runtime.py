#!/usr/bin/env python3
"""Prepare an immutable Linux FFmpeg runtime without changing VM system packages."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile
import urllib.request

SOURCE = 'https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError('Keep the original runtime preparation evidence')
    args.cache.mkdir(parents=True, exist_ok=True)
    download = args.cache / 'ffmpeg-release-amd64-static.tar.xz'
    if not download.exists():
        partial = args.cache / 'download.part'
        with urllib.request.urlopen(SOURCE, timeout=30) as response, partial.open('xb') as stream:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > 128 * 1024 * 1024:
                    raise ValueError('FFmpeg package exceeds the preparation bound')
                stream.write(chunk)
        partial.rename(download)
    digest = hashlib.sha256(download.read_bytes()).hexdigest()
    runtime = args.cache / digest
    runtime.mkdir(exist_ok=True)
    binaries = {}
    with tarfile.open(download, 'r:xz') as archive:
        for name in ('ffmpeg', 'ffprobe'):
            selected = [m for m in archive.getmembers() if Path(m.name).name == name and m.isfile()]
            if len(selected) != 1 or selected[0].size > 128 * 1024 * 1024:
                raise ValueError('Package does not contain exactly one bounded regular binary')
            with archive.extractfile(selected[0]) as stream:
                raw = stream.read(selected[0].size + 1)
            if len(raw) != selected[0].size or not raw.startswith(b'\x7fELF'):
                raise ValueError('Invalid Linux runtime binary')
            target = runtime / name
            if target.exists():
                if target.read_bytes() != raw:
                    raise ValueError('Immutable runtime conflict')
            else:
                with target.open('xb') as stream:
                    stream.write(raw)
            binaries[name] = {'path': str(target.resolve()), 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)}
    result = {'version': 'r3-ffmpeg-runtime-preparation-v1', 'source_url': SOURCE,
        'archive': str(download.resolve()), 'archive_sha256': digest, 'binaries': binaries,
        'host_packages_changed': False, 'edge_deployment_verified': False}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps({'archive_sha256': digest, 'runtime': str(runtime), 'binaries': list(binaries)}))


if __name__ == '__main__':
    main()
