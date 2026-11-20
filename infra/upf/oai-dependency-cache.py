#!/usr/bin/env python3
"""Replace network git clones in the pinned upstream installers with checked archives."""
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

CACHE = Path('/openair-upf/r3-dependencies')


def extract(item, destination):
    archive = CACHE / item['archive']
    if hashlib.sha256(archive.read_bytes()).hexdigest() != item['sha256']:
        raise ValueError('Dependency SHA256 mismatch')
    destination.mkdir(parents=True, exist_ok=False)
    with tarfile.open(archive) as tar:
        for member in tar:
            name = member.name.partition('/')[2]
            if not name:
                continue
            member.name = name
            tar.extract(member, destination, filter='data')
    (destination / '.r3-source.json').write_text(json.dumps(item))


if len(sys.argv) > 1:
    # Called by the patched installer instead of git clone. No git history is fabricated.
    repo, ref = sys.argv[1:]
    manifest = json.loads((CACHE / 'dependencies.json').read_text())
    item = next(x for x in manifest if x['repo'] == repo and x['ref'] == ref)
    destination = Path(repo.split('/')[-1])
    extract(item, destination)
    if repo == 'libbpf/bpftool':
        # The archive contains the empty gitlink directory.
        sub = destination / 'libbpf'
        if sub.exists():
            sub.rmdir()
        extract(next(x for x in manifest if x['repo'] == 'libbpf/libbpf' and
                     x['ref'] != 'v1.5.0'), sub)
else:
    root = Path('/openair-upf')
    helper = root / 'build/scripts/build_helper.upf'
    value = helper.read_text()
    value = value.replace('git clone --branch $GIT_TAG $GIT_URL',
                          'python3 /openair-upf/r3-dependency-cache.py libbpf/libbpf v1.5.0')
    value = value.replace('git clone --branch v7.3.0 --recurse-submodules $GIT_URL',
                          'python3 /openair-upf/r3-dependency-cache.py libbpf/bpftool v7.3.0')
    value = value.replace('git log -n1', 'cat .r3-source.json')
    helper.write_text(value)
    for name, repo, ref in [('fmt', 'fmtlib/fmt', '9.0.0'),
                           ('spdlog', 'gabime/spdlog', 'v1.17.0'),
                           ('nlohmann', 'nlohmann/json', 'v3.12.0'),
                           ('cpr', 'libcpr/cpr', '1.14.2'),
                           ('yamlcpp', 'jbeder/yaml-cpp', '0.8.0')]:
        path = root / ('build/common-build/installation/build_helper.' + name)
        value = path.read_text()
        value, count = re.subn(r'git clone --depth 1 --branch "[^"\n]+" "\$GIT_URL"',
                              'python3 /openair-upf/r3-dependency-cache.py ' + repo + ' ' + ref,
                              value)
        if count != 1:
            raise ValueError('Unexpected upstream installer: ' + name)
        path.write_text(value)
