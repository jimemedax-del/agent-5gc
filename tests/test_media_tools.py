"""Actual media encoding/decoding checks; skipped when FFmpeg is not supplied."""
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from services.cnf_functions.video.media_tools import MediaTools

FFMPEG = os.environ.get('R3_TEST_FFMPEG') or shutil.which('ffmpeg')
FFPROBE = os.environ.get('R3_TEST_FFPROBE') or shutil.which('ffprobe')


@unittest.skipUnless(FFMPEG and FFPROBE, 'Supply FFmpeg/ffprobe for actual media tests')
class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tools = MediaTools(FFMPEG, FFPROBE)
        self.configuration = {'width': 320, 'height': 180, 'video_codec': 'h264',
            'pixel_format': 'yuv420p', 'quality_crf': 23, 'audio_mode': 'copy_aac', 'container': 'mp4'}

    def source(self, audio):
        path = self.root / ('with-audio.mp4' if audio else 'silent.mp4')
        command = [FFMPEG, '-nostdin', '-v', 'error', '-n', '-f', 'lavfi', '-i',
                   'testsrc2=size=640x360:rate=10:duration=1']
        if audio:
            command += ['-f', 'lavfi', '-i', 'sine=frequency=800:sample_rate=48000:duration=1']
        command += ['-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p']
        if audio:
            command += ['-c:a', 'aac']
        self.tools.run(command + ['-movflags', '+faststart', str(path)])
        return path

    def test_resize_preserves_actual_aac_audio_and_all_frames(self):
        source = self.source(True)
        value = self.tools.process(source, self.root / 'processed.mp4', self.configuration)
        self.assertEqual(value['output_info']['video_tracks'][0]['frame_count'], 10)
        self.assertEqual((value['output_info']['video_tracks'][0]['width'],
                          value['output_info']['video_tracks'][0]['height']), (320, 180))
        self.assertEqual(len(value['output_info']['audio_tracks']), 1)
        self.assertEqual(value['input_audio_pcm_sha256'], value['output_audio_pcm_sha256'])
        self.assertEqual(value['input_info']['duration_seconds'], value['output_info']['duration_seconds'])
        self.assertTrue(all(value['checks'].values()))
        with self.assertRaises(ValueError):
            self.tools.process(source, self.root / 'processed.mp4', self.configuration)

    def test_silent_input_stays_silent_and_upscaling_never_creates_output(self):
        source = self.source(False)
        output = self.root / 'silent-processed.mp4'
        value = self.tools.process(source, output, self.configuration)
        self.assertEqual(value['input_info']['audio_tracks'], [])
        self.assertEqual(value['output_info']['audio_tracks'], [])
        rejected = self.root / 'upscale.mp4'
        with self.assertRaises(ValueError):
            self.tools.process(source, rejected, {**self.configuration, 'width': 1280, 'height': 720})
        self.assertFalse(rejected.exists())


if __name__ == '__main__':
    unittest.main()
