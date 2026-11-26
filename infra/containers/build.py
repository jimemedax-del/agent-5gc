#!/usr/bin/env python3
"""R3 三类业务功能（identify / steer / video）可复现容器打包、构建与导出工具。

支持两种模式：
1. --stage-only：仅在本地 .work/r3-containers/<name>/ 生成标准 Docker 构建上下文，方便本机复现。
2. --remote-host free5gc-vm-1（默认）：打包最小上下文上传至 VM1，使用 Docker 构建镜像、
   运行容器级健康冒烟，并导出离线 tar 包供 k3s containerd 导入。
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[2]
CONTAINERS_DIR = ROOT / 'infra' / 'containers'
FUNCTIONS = ('identify', 'steer', 'video')
WIN_FLAGS = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}


def _load_spec(name: str) -> dict:
    path = CONTAINERS_DIR / name / 'config.json'
    if not path.is_file():
        raise FileNotFoundError(f'Missing container spec: {path}')
    return json.loads(path.read_text(encoding='utf-8'))


def _build_context_tar(name: str, spec: dict) -> bytes:
    """将单个功能的最小构建上下文打包为确定性 tar.gz 字节流。"""
    buf = io.BytesIO()
    func_dir = CONTAINERS_DIR / name
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        # 1. Dockerfile / config.json / entrypoint.py
        for fname in ('Dockerfile', 'config.json', 'entrypoint.py'):
            raw = (func_dir / fname).read_bytes().replace(b'\r\n', b'\n')
            info = tarfile.TarInfo(name=fname)
            info.size = len(raw)
            info.mode = 0o755 if fname == 'entrypoint.py' else 0o644
            tar.addfile(info, io.BytesIO(raw))
        # 2. 最小源码集合（放入 src/）
        for rel in spec['source_files']:
            src_path = ROOT / rel
            if not src_path.is_file():
                raise FileNotFoundError(f'Missing source file for {name}: {src_path}')
            raw = src_path.read_bytes().replace(b'\r\n', b'\n')
            info = tarfile.TarInfo(name=f'src/{rel}')
            info.size = len(raw)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def stage_local(name: str, out_root: Path) -> Path:
    """在本地生成可直接 `docker build` 的构建目录。"""
    spec = _load_spec(name)
    target = out_root / name
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    raw = _build_context_tar(name, spec)
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tar:
        tar.extractall(target, filter='data')
    return target


def _ssh_run(host: str, cmd: str, *, input_bytes: bytes | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
         '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3', host, cmd],
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        **WIN_FLAGS,
    )


def _ensure_remote_ffmpeg(build_host: str, spec: dict) -> None:
    """确保构建主机缓存有经校验的静态 ffmpeg/ffprobe（从 VM3 拉取一次并复用）。"""
    check = _ssh_run(
        build_host,
        'test -x ~/.work/r3-containers/bin/ffmpeg && test -x ~/.work/r3-containers/bin/ffprobe && echo OK || echo MISS',
        timeout=20,
    )
    if b'OK' in check.stdout:
        return
    rt = spec['ffmpeg_runtime']
    src_host = rt['source_host']
    src_dir = rt['source_dir']
    print(f'  [video] 从 {src_host} 同步静态 ffmpeg/ffprobe 到 {build_host} 缓存...', flush=True)
    _ssh_run(build_host, 'mkdir -p ~/.work/r3-containers/bin', timeout=20)
    for binary in ('ffmpeg', 'ffprobe'):
        p_read = _ssh_run(src_host, f'cat {src_dir}/{binary}', timeout=120)
        if p_read.returncode != 0 or not p_read.stdout.startswith(b'\x7fELF'):
            raise RuntimeError(f'Failed to fetch {binary} from {src_host}: {p_read.stderr.decode("utf-8", "replace")}')
        p_write = _ssh_run(
            build_host,
            f'cat > ~/.work/r3-containers/bin/{binary} && chmod 0755 ~/.work/r3-containers/bin/{binary}',
            input_bytes=p_read.stdout,
            timeout=120,
        )
        if p_write.returncode != 0:
            raise RuntimeError(f'Failed to write {binary} to {build_host}: {p_write.stderr.decode("utf-8", "replace")}')


def build_remote(name: str, build_host: str, *, export_tar: bool = True, smoke: bool = True) -> dict:
    """在远端 Docker 主机构建单个功能镜像，执行容器内健康冒烟，并导出离线 tar 包。"""
    t0 = time.monotonic()
    spec = _load_spec(name)
    image = spec['image']
    if name == 'video':
        _ensure_remote_ffmpeg(build_host, spec)

    ctx_bytes = _build_context_tar(name, spec)
    remote_dir = f'$HOME/.work/r3-containers/ctx-{name}'
    prep_cmd = f'rm -rf {remote_dir} && mkdir -p {remote_dir} $HOME/.work/r3-containers/images && tar -xzf - -C {remote_dir}'
    p_upload = _ssh_run(build_host, prep_cmd, input_bytes=ctx_bytes, timeout=60)
    if p_upload.returncode != 0:
        raise RuntimeError(f'Upload context failed for {name}: {p_upload.stderr.decode("utf-8", "replace")}')

    if name == 'video':
        p_cp = _ssh_run(
            build_host,
            f'mkdir -p {remote_dir}/bin && cp $HOME/.work/r3-containers/bin/ffmpeg $HOME/.work/r3-containers/bin/ffprobe {remote_dir}/bin/',
            timeout=30,
        )
        if p_cp.returncode != 0:
            raise RuntimeError(f'Copy ffmpeg failed: {p_cp.stderr.decode("utf-8", "replace")}')

    p_build = _ssh_run(build_host, f'docker build -t {image} {remote_dir}', timeout=240)
    if p_build.returncode != 0:
        raise RuntimeError(f'docker build failed for {name}:\n{p_build.stderr.decode("utf-8", "replace")[-2000:]}')

    smoke_result = None
    if smoke:
        ctrl_port = spec['ports']['control']
        smoke_script = (
            f'cid=$(docker run -d --rm {image}); '
            f'trap "docker rm -f $cid >/dev/null 2>&1 || true" EXIT; '
            f'sleep 2; '
            f'docker exec $cid python3 -c "import urllib.request; print(urllib.request.urlopen(\'http://127.0.0.1:{ctrl_port}/healthz\', timeout=5).read().decode())"'
        )
        p_smoke = _ssh_run(build_host, smoke_script, timeout=45)
        if p_smoke.returncode != 0:
            raise RuntimeError(f'Container smoke failed for {name}: {p_smoke.stderr.decode("utf-8", "replace")}')
        smoke_result = json.loads(p_smoke.stdout.decode('utf-8').strip())

    tar_path = None
    if export_tar:
        tar_name = f'r3-{name}-v1.tar'
        tar_path = f'$HOME/.work/r3-containers/images/{tar_name}'
        p_save = _ssh_run(build_host, f'docker save -o {tar_path} {image} && ls -lh {tar_path}', timeout=120)
        if p_save.returncode != 0:
            raise RuntimeError(f'docker save failed for {name}: {p_save.stderr.decode("utf-8", "replace")}')

    p_size = _ssh_run(build_host, f"docker images --format '{{{{.Size}}}}' {image}", timeout=15)
    size_str = p_size.stdout.decode('utf-8', 'replace').strip()
    return {
        'function': name,
        'image': image,
        'size': size_str,
        'tar_path': tar_path,
        'smoke_passed': bool(smoke_result),
        'smoke_state': (
            smoke_result.get('state')
            or (smoke_result.get('instance') or {}).get('state')
            if isinstance(smoke_result, dict) else None
        ),
        'elapsed_s': round(time.monotonic() - t0, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--functions', nargs='+', choices=FUNCTIONS, default=list(FUNCTIONS))
    parser.add_argument('--stage-only', action='store_true', help='仅在本地 .work/r3-containers 生成构建目录')
    parser.add_argument('--remote-host', default='free5gc-vm-1', help='执行 docker build 的远端主机别名')
    parser.add_argument('--no-export', action='store_true', help='跳过 docker save 离线 tar 导出')
    parser.add_argument('--no-smoke', action='store_true', help='跳过容器内 /healthz 冒烟')
    args = parser.parse_args(argv)

    results = []
    if args.stage_only:
        out_root = ROOT / '.work' / 'r3-containers'
        for name in args.functions:
            path = stage_local(name, out_root)
            results.append({'function': name, 'staged_dir': str(path)})
    else:
        for name in args.functions:
            print(f'==> Building {name} on {args.remote_host}...', flush=True)
            res = build_remote(
                name,
                args.remote_host,
                export_tar=not args.no_export,
                smoke=not args.no_smoke,
            )
            results.append(res)
            print(f'    OK: {res["image"]} ({res["size"]}), smoke={res["smoke_state"]}, {res["elapsed_s"]}s', flush=True)

    print(json.dumps({'results': results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
