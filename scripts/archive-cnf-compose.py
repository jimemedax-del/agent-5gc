#!/usr/bin/env python3
"""Export original immutable releases/operation evidence without model credentials."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tarfile

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from services.cnf_agent.compose_transport import ComposeTransport

EXPORT=r'''
import base64,hashlib,io,json,pathlib,re,tarfile
v=json.load(__import__('sys').stdin)
if not re.fullmatch('[a-f0-9]{32}',v['operation_id']) or not re.fullmatch('[a-f0-9]{64}',v['release_id']):raise ValueError('Invalid archive identity')
home=pathlib.Path.home();stream=io.BytesIO()
paths=[(home/'.work/cnf-agent-compose/operations'/v['operation_id'],'operation'),
       (home/'.work/cnf-agent-f3a/releases'/v['release_id'],'release')]
with tarfile.open(fileobj=stream,mode='w:gz') as archive:
 for path,name in paths:
  if not path.is_dir():raise ValueError('Missing evidence directory')
  for item in sorted(path.rglob('*')):
   if item.is_file() and not item.is_symlink() and '__pycache__' not in item.parts:
    archive.add(item,arcname=name+'/'+item.relative_to(path).as_posix(),recursive=False)
raw=stream.getvalue()
print(json.dumps({'ok':True,'value':{'archive':base64.b64encode(raw).decode(),'sha256':hashlib.sha256(raw).hexdigest()}}))
'''


def export(operation_id,release_id,target):
    target.mkdir(parents=True,exist_ok=False)
    value=ComposeTransport()._python(EXPORT,{'operation_id':operation_id,'release_id':release_id},90)
    raw=base64.b64decode(value['archive'],validate=True)
    if hashlib.sha256(raw).hexdigest()!=value['sha256']:raise ValueError('Archive transport hash differs')
    (target/'original.tar.gz').write_bytes(raw)
    with tarfile.open(fileobj=io.BytesIO(raw),mode='r:gz') as archive:archive.extractall(target,filter='data')
    files={v.relative_to(target).as_posix():hashlib.sha256(v.read_bytes()).hexdigest() for v in target.rglob('*') if v.is_file()}
    (target/'archive-manifest.json').write_text(json.dumps({'operation_id':operation_id,'release_id':release_id,
        'archive_sha256':value['sha256'],'files':files},indent=2)+'\n',encoding='utf-8')
    return {'operation_id':operation_id,'release_id':release_id,'files':len(files)}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('folder',type=Path)
    parser.add_argument('--out',type=Path,required=True);args=parser.parse_args()
    default_release=json.loads((args.folder/'metadata.json').read_text(encoding='utf-8'))['release_id']
    records=json.loads((args.folder/'summary.json').read_text(encoding='utf-8'))['rows'];args.out.mkdir(parents=True,exist_ok=True)
    for row in records:
        release=row.get('release_id',default_release)
        target=args.out/row['operation_id']
        if target.exists():
            saved=json.loads((target/'archive-manifest.json').read_text(encoding='utf-8'))
            if saved['release_id']!=release:raise ValueError('Existing release differs')
            continue
        print(json.dumps(export(row['operation_id'],release,target)),flush=True)


if __name__=='__main__':main()
