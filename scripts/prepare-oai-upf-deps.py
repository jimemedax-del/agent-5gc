#!/usr/bin/env python3
"""Cache upstream-tag dependencies with resolved commits and SHA256 (TLS required)."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

SOURCES = [
    ('libbpf/libbpf', 'v1.5.0', '09b9e83102eb8ab9e540d36b4559c55f3bcdb95d'),
    ('libbpf/bpftool', 'v7.3.0', '687e7f06f2ee104ed6515ec3a9816af77bfa7a17'),
    ('fmtlib/fmt', '9.0.0', 'c4ee726532178e556d923372f29163bd206d7732'),
    ('gabime/spdlog', 'v1.17.0', '79524ddd08a4ec981b7fea76afd08ee05f83755d'),
    ('nlohmann/json', 'v3.12.0', '55f93686c01528224f448c19128836e7df245f72'),
    ('libcpr/cpr', '1.14.2', 'f091b2c061b307ee89b164c39976fc9202a1c79d'),
    ('jbeder/yaml-cpp', '0.8.0', 'f7320141120f720aecc4c32be25586e7da9eb978')]
BPFTOOL_LIBBPF = '20c0a9e3d7e7d4aeb283eae982543c9cacc29477'


def fetch(url, path):
    partial = path.with_name(path.name + '.partial')
    subprocess.run(['curl', '--fail', '--location', '--retry', '3', '--max-time', '180',
                    '--silent', '--show-error', url, '-o', str(partial)], check=True)
    partial.replace(path)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = []
    sources = list(SOURCES)
    for repo, ref, expected in sources:
        name = repo.replace('/', '-') + '-' + ref
        metadata = args.out / (name + '.json')
        if not metadata.exists():
            fetch('https://api.github.com/repos/' + repo + '/commits/' + expected, metadata)
        commit = json.loads(metadata.read_text(encoding='utf-8'))['sha']
        if commit != expected:
            raise ValueError('Dependency source commit mismatch: ' + repo)
        archive = args.out / (name + '.tar.gz')
        if not archive.exists():
            fetch('https://api.github.com/repos/' + repo + '/tarball/' + commit, archive)
        with tarfile.open(archive) as tar:
            tar.getmembers()  # Reject a failed or incomplete response before recording it.
        item = {'repo': repo, 'ref': ref, 'commit': commit, 'archive': archive.name,
                'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}
        manifest.append(item)
        if repo == 'libbpf/bpftool':
            tree = args.out / 'bpftool-tree.json'
            if not tree.exists():
                fetch('https://api.github.com/repos/' + repo + '/git/trees/' + commit, tree)
            sub = next(x for x in json.loads(tree.read_text(encoding='utf-8'))['tree'] if x['path'] == 'libbpf')
            if sub['sha'] != BPFTOOL_LIBBPF:
                raise ValueError('Unexpected bpftool libbpf submodule')
            sources.append(('libbpf/libbpf', sub['sha'], BPFTOOL_LIBBPF))
    (args.out / 'dependencies.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(manifest))


if __name__ == '__main__':
    main()
