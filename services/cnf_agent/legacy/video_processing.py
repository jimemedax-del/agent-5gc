"""Candidate FFmpeg video-processing adapter; no cluster or model commands.

Dimensions are job parameters, not approved SLA thresholds. The same bounded CLI
can be packaged for an edge instance after implementation selection is reviewed.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys


def sha256(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def run(command, timeout=120):
    flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    process = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding='utf-8', timeout=timeout, **flags)
    if process.returncode:
        raise RuntimeError('Video tool failed: ' + process.stderr[-1200:])
    return process.stdout


def video_info(path, ffprobe):
    value = json.loads(run([ffprobe, '-v', 'error', '-protocol_whitelist', 'file,pipe',
                           '-count_frames', '-show_entries',
                           'stream=index,codec_type,codec_name,width,height,nb_read_frames,avg_frame_rate,duration:format=duration,size',
                           '-of', 'json', str(path)]))
    streams = [s for s in value.get('streams', []) if s.get('codec_type') == 'video']
    if len(streams) != 1:
        raise ValueError('This candidate accepts exactly one video stream')
    stream = streams[0]
    frames = int(stream.get('nb_read_frames', 0))
    duration = float(value.get('format', {}).get('duration', stream.get('duration', 0)))
    if frames <= 0 or not math.isfinite(duration) or duration <= 0:
        raise ValueError('Video must contain independently decodable frames and a finite duration')
    return {'codec': stream['codec_name'], 'width': stream['width'], 'height': stream['height'],
            'frames': frames, 'durationSeconds': duration, 'frameRate': stream.get('avg_frame_rate'),
            'bytes': Path(path).stat().st_size}


def process_video(source, output, width, height, *, ffmpeg=None, ffprobe=None):
    if type(width) is not int or type(height) is not int or min(width, height) < 2 or max(width, height) > 8192 or width % 2 or height % 2:
        raise ValueError('Provide even positive output dimensions within the candidate tool bounds')
    source = Path(source).resolve(strict=True)
    output = Path(output).resolve()
    if not source.is_file() or source.suffix.lower() not in ('.mp4', '.mov', '.mkv'):
        raise ValueError('Expected a local MP4, MOV or Matroska input file')
    if output == source or output.exists() or output.suffix.lower() != '.mp4':
        raise ValueError('Output must be a new MP4 file distinct from the input')
    ffmpeg, ffprobe = ffmpeg or shutil.which('ffmpeg'), ffprobe or shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        raise ValueError('Install the selected FFmpeg/ffprobe candidate before using this adapter')
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    source_hash = sha256(source)
    before = video_info(source, ffprobe)
    if width > before['width'] or height > before['height']:
        raise ValueError('This candidate only downsizes; it does not invent an upscaling requirement')
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [ffmpeg, '-nostdin', '-v', 'error', '-n', '-protocol_whitelist', 'file,pipe',
               '-threads', '1', '-i', str(source), '-map', '0:v:0', '-vf', f'scale={width}:{height}',
               '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-threads', '1',
               '-an', '-movflags', '+faststart', str(output)]
    run(command)
    after = video_info(output, ffprobe)
    checks = {'sourceUnchanged': source_hash == sha256(source), 'outputDecodable': after['frames'] > 0,
              'requestedDimensions': (after['width'], after['height']) == (width, height),
              'h264Output': after['codec'] == 'h264', 'framesPreserved': after['frames'] == before['frames']}
    record = {'version': 'r3-video-processing-candidate-v1', 'mode': 'local_development',
              'implementationStatus': 'candidate_not_frozen', 'startedAt': started,
              'finishedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
              'operation': {'kind': 'resize_h264', 'width': width, 'height': height, 'audio': 'discarded'},
              'tools': {name: {'version': run([binary, '-version']).splitlines()[0], 'binarySha256': sha256(binary)}
                        for name, binary in [('ffmpeg', ffmpeg), ('ffprobe', ffprobe)]},
              'input': {'path': str(source), 'sha256': source_hash, **before},
              'output': {'path': str(output), 'sha256': sha256(output), **after},
              'checks': checks, 'outcome': 'passed' if all(checks.values()) else 'failed',
              'clusterChanged': False, 'edgeDeploymentVerified': False, 'nativeGuaranteeVerified': False}
    if not all(checks.values()):
        raise RuntimeError('Video processing verification failed: ' + json.dumps(record, ensure_ascii=False))
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description='R3 候选视频处理：本地缩放、H.264 编码与独立解码核验')
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--width', type=int, required=True)
    parser.add_argument('--height', type=int, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.evidence.resolve() in (args.input.resolve(), args.output.resolve()) or args.evidence.exists():
        raise ValueError('Evidence must be a separate new file')
    record = process_video(args.input, args.output, args.width, args.height)
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    with args.evidence.open('x', encoding='utf-8') as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({key: record[key] for key in ('version', 'mode', 'outcome', 'operation', 'checks')}, ensure_ascii=False))
    return 0
