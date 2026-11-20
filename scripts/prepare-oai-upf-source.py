#!/usr/bin/env python3
"""Create a Linux build context from immutable upstream Git objects, not CRLF work files."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = {'': '51aaa5086027e90c46ef250a1d93bb4c63d5a76c',
        'build/common-build': 'd813b9de40e1b40accf5a5764f8b40542d4047fb',
        'src/common-src': '053c610aff79a3ba6a1cf461f36d6d6a7af0b092',
        'ci-scripts/common': 'b7a11696cb029327a2234569578c323724f958e7'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--dependencies', type=Path)
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError('Refuse to overwrite a prior source archive')
    args.out.parent.mkdir(parents=True, exist_ok=True)
    recipe = (ROOT / 'infra/upf/Dockerfile.oai-native-qos').read_bytes().replace(b'\r\n', b'\n')
    support = {
        'r3-generic-xdp.patch': ROOT / 'infra/patches/oai-upf-testbed-generic-xdp.patch',
        'r3-pfcp-qos-interop.patch': ROOT / 'infra/patches/oai-upf-pfcp-qos-interop.patch',
        'r3-native-qos-link.patch': ROOT / 'infra/patches/oai-upf-bounded-native-qos-link.patch',
        'r3-native-flow-queue.patch': ROOT / 'infra/patches/oai-upf-native-flow-queue.patch',
        'r3-dependency-cache.py': ROOT / 'infra/upf/oai-dependency-cache.py'}
    payloads = {name: path.read_bytes().replace(b'\r\n', b'\n') for name, path in support.items()}
    manifests = {'sourceCommits': LOCK, 'dockerfileSha256': hashlib.sha256(recipe).hexdigest(),
                 'supportSha256': {name: hashlib.sha256(raw).hexdigest() for name, raw in payloads.items()},
                 'dependencyCacheIncluded': args.dependencies is not None}
    if args.dependencies:
        raw = (args.dependencies / 'dependencies.json').read_bytes()
        dependencies = json.loads(raw)
        if len(dependencies) != 8 or len({(d['repo'], d['commit']) for d in dependencies}) != 8:
            raise ValueError('Expected all eight pinned dependency source archives')
        for dependency in dependencies:
            if hashlib.sha256((args.dependencies / dependency['archive']).read_bytes()).hexdigest() != dependency['sha256']:
                raise ValueError('Cached dependency archive hash mismatch')
        manifests['dependencyManifestSha256'] = hashlib.sha256(raw).hexdigest()
    with tarfile.open(args.out, 'w:gz') as destination:
        for relative, expected in LOCK.items():
            cwd = args.source / relative
            actual = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=cwd, text=True).strip()
            if actual != expected:
                raise ValueError('Upstream commit mismatch for ' + relative)
            raw = subprocess.check_output(['git', '-c', 'core.autocrlf=false', '-c', 'core.eol=lf',
                                           'archive', 'HEAD'], cwd=cwd)
            with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
                for item in archive:
                    if item.pax_headers:
                        item.pax_headers = {}
                    item.name = relative + '/' + item.name if relative else item.name
                    body = archive.extractfile(item) if item.isfile() else None
                    destination.addfile(item, body)
        extras = [('Dockerfile.r3', recipe), ('r3-source-lock.json', json.dumps(manifests, indent=2).encode()),
                  *payloads.items()]
        if args.dependencies:
            for path in sorted(args.dependencies.iterdir()):
                if path.name == 'dependencies.json' or path.name.endswith('.tar.gz'):
                    extras.append(('r3-dependencies/' + path.name, path.read_bytes()))
        for name, raw in extras:
            item = tarfile.TarInfo(name); item.size = len(raw); item.mode = 0o644
            destination.addfile(item, io.BytesIO(raw))
    report = {**manifests, 'archiveSha256': hashlib.sha256(args.out.read_bytes()).hexdigest(),
              'archiveBytes': args.out.stat().st_size}
    args.out.with_suffix(args.out.suffix + '.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
