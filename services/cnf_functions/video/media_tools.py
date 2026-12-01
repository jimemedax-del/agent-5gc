"""Bounded real FFmpeg processing and full video/audio verification.

Codec parameters describe a selected implementation profile, not a bandwidth or
latency promise. No network URL, shell expression or caller-supplied filter runs.
"""
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class MediaTools:
    def __init__(self, ffmpeg, ffprobe, *, timeout_seconds=60, max_output_bytes=16 * 1024 * 1024):
        self.ffmpeg = str(Path(ffmpeg).resolve(strict=True))
        self.ffprobe = str(Path(ffprobe).resolve(strict=True))
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120:
            raise ValueError('Use an explicit bounded tool execution deadline')
        self.timeout = timeout_seconds
        if type(max_output_bytes) is not int or not 1 <= max_output_bytes <= 64 * 1024 * 1024:
            raise ValueError('Use an explicit bounded output size')
        self.max_output_bytes = max_output_bytes

    def run(self, command):
        flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        value = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding='utf-8', errors='replace', timeout=self.timeout, **flags)
        if value.returncode:
            raise RuntimeError('Media tool failed: ' + value.stderr[-1600:])
        return value.stdout

    def identity(self):
        return {name: {'binary_sha256': sha256(path), 'version': self.run([path, '-version']).splitlines()[0]}
                for name, path in [('ffmpeg', self.ffmpeg), ('ffprobe', self.ffprobe)]}

    def info(self, path):
        value = json.loads(self.run([self.ffprobe, '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-count_frames', '-show_entries',
            'stream=index,codec_type,codec_name,width,height,nb_read_frames,avg_frame_rate,sample_rate,channels:format=duration,format_name:format_tags=major_brand',
            '-of', 'json', str(path)]))
        video, audio = [], []
        for stream in value.get('streams', []):
            if stream.get('codec_type') == 'video':
                rate = Fraction(stream['avg_frame_rate'])
                if rate <= 0:
                    raise ValueError('A known positive video frame rate is required')
                video.append({'index': int(stream['index']), 'codec': stream['codec_name'],
                    'width': int(stream['width']), 'height': int(stream['height']),
                    'frame_rate': {'numerator': rate.numerator, 'denominator': rate.denominator},
                    'frame_count': int(stream['nb_read_frames'])})
            elif stream.get('codec_type') == 'audio':
                audio.append({'index': int(stream['index']), 'codec': stream['codec_name'],
                    'sample_rate': int(stream['sample_rate']), 'channels': int(stream['channels'])})
            else:
                raise ValueError('This bounded profile does not silently discard other media tracks')
        fmt = value.get('format', {})
        duration = float(fmt['duration'])
        if not math.isfinite(duration) or duration <= 0 or len(video) != 1 or video[0]['frame_count'] <= 0:
            raise ValueError('Expected one complete positive-duration video track')
        brand = fmt.get('tags', {}).get('major_brand', '').strip()
        if brand not in ('isom', 'iso2', 'mp41', 'mp42', 'avc1', 'M4V'):
            raise ValueError('This profile accepts registered MP4 container brands only')
        return {'container': 'mp4', 'duration_seconds': duration, 'video_tracks': video, 'audio_tracks': audio}

    def decode(self, path):
        self.run([self.ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-err_detect', 'explode',
            '-protocol_whitelist', 'file,pipe', '-threads', '1', '-i', str(path),
            '-map', '0:v:0', '-map', '0:a?', '-f', 'null', '-'])

    def audio_hashes(self, path, tracks):
        values = []
        for index in range(len(tracks)):
            value = self.run([self.ffmpeg, '-nostdin', '-v', 'error', '-xerror',
                '-protocol_whitelist', 'file,pipe', '-threads', '1', '-i', str(path),
                '-map', '0:a:' + str(index), '-c:a', 'pcm_s16le', '-f', 'hash', '-hash', 'sha256', '-']).strip()
            if not value.startswith('SHA256=') or len(value) != 71:
                raise RuntimeError('Audio decoding did not return a complete PCM SHA256')
            values.append(value.split('=', 1)[1])
        return values

    def process(self, source, output, configuration, *, before_output=None):
        expected = {'width', 'height', 'video_codec', 'pixel_format', 'quality_crf', 'audio_mode', 'container'}
        if set(configuration) != expected:
            raise ValueError('Video configuration differs from its registered profile')
        width, height, crf = (configuration[k] for k in ('width', 'height', 'quality_crf'))
        if any(type(v) is not int for v in (width, height, crf)) or min(width, height) < 2 or max(width, height) > 1920 or width % 2 or height % 2 or not 0 <= crf <= 51:
            raise ValueError('Invalid bounded H.264 resize configuration')
        if (configuration['video_codec'], configuration['pixel_format'], configuration['audio_mode'], configuration['container']) != ('h264', 'yuv420p', 'copy_aac', 'mp4'):
            raise ValueError('Unsupported video/audio/container configuration')
        source, output = Path(source).resolve(strict=True), Path(output).resolve()
        if source == output or output.exists():
            raise ValueError('Output must be a new media object')
        before_hash, before = sha256(source), self.info(source)
        if before['video_tracks'][0]['codec'] != 'h264' or any(t['codec'] != 'aac' for t in before['audio_tracks']):
            raise ValueError('This profile accepts H.264 video and preserves all AAC tracks')
        if width > before['video_tracks'][0]['width'] or height > before['video_tracks'][0]['height']:
            raise ValueError('This resize profile does not upscale')
        self.decode(source)
        input_audio = self.audio_hashes(source, before['audio_tracks'])
        if before_output:
            before_output()
        output.parent.mkdir(parents=True, exist_ok=True)
        self.run([self.ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-n',
            '-protocol_whitelist', 'file,pipe', '-threads', '1', '-i', str(source),
            '-map', '0:v:0', '-map', '0:a?', '-map_metadata', '-1', '-vf', f'scale={width}:{height}:flags=bilinear',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', str(crf), '-pix_fmt', 'yuv420p', '-threads', '1',
            '-c:a', 'copy', '-movflags', '+faststart', '-fs', str(self.max_output_bytes), '-f', 'mp4', str(output)])
        after = self.info(output)
        self.decode(output)
        output_audio = self.audio_hashes(output, after['audio_tracks'])
        pixel = json.loads(self.run([self.ffprobe, '-v', 'error', '-protocol_whitelist', 'file,pipe',
            '-select_streams', 'v:0', '-show_entries', 'stream=pix_fmt', '-of', 'json', str(output)]))['streams'][0]['pix_fmt']
        v_before, v_after = before['video_tracks'][0], after['video_tracks'][0]
        audio_shape = lambda tracks: [{k: t[k] for k in ('codec', 'sample_rate', 'channels')} for t in tracks]
        checks = {'input_unchanged': sha256(source) == before_hash, 'complete_decode': True,
            'dimensions': (v_after['width'], v_after['height']) == (width, height), 'h264': v_after['codec'] == 'h264',
            'video_frame_count': v_before['frame_count'] == v_after['frame_count'],
            'frame_rate': v_before['frame_rate'] == v_after['frame_rate'],
            'pixel_format': pixel == configuration['pixel_format'],
            'duration': before['duration_seconds'] == after['duration_seconds'],
            'audio_tracks': audio_shape(before['audio_tracks']) == audio_shape(after['audio_tracks']),
            'decoded_audio_unchanged': input_audio == output_audio}
        if not all(checks.values()):
            raise RuntimeError('Actual media differs from the processing requirements: ' + json.dumps(checks))
        return {'input_info': before, 'output_info': after, 'checks': checks,
                'input_audio_pcm_sha256': input_audio, 'output_audio_pcm_sha256': output_audio,
                'input_sha256': before_hash, 'output_sha256': sha256(output)}
