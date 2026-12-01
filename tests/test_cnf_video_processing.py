"""Local adapter boundaries; actual FFmpeg behavior has standalone media evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services.cnf_agent.legacy.video_processing import process_video, video_info


class VideoProcessingTests(unittest.TestCase):
    def test_invalid_dimensions_never_start_a_process(self):
        with patch('services.cnf_agent.legacy.video_processing.run') as run:
            for width, height in [(True, 180), (321, 180), (320, 0), (8194, 180)]:
                with self.assertRaises(ValueError): process_video('missing.mp4', 'out.mp4', width, height)
        run.assert_not_called()

    def test_existing_input_output_and_nonmedia_file_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'input.mp4'; source.write_bytes(b'original')
            output = Path(folder) / 'output.mp4'; output.write_bytes(b'old-output')
            with patch('services.cnf_agent.legacy.video_processing.run') as run:
                for destination in (source, output):
                    with self.assertRaises(ValueError): process_video(source, destination, 320, 180)
            self.assertEqual(source.read_bytes(), b'original')
            self.assertEqual(output.read_bytes(), b'old-output')
            run.assert_not_called()

    def test_no_video_and_unmeasured_frames_cannot_pass_probe(self):
        for value in ('{"streams":[]}', '{"streams":[{"codec_type":"video","nb_read_frames":"0"}]}'):
            with patch('services.cnf_agent.legacy.video_processing.run', return_value=value):
                with self.assertRaises(ValueError): video_info('unused.mp4', 'ffprobe')

    def test_upscaling_rejected_before_encoding(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'input.mp4'; source.write_bytes(b'local-video')
            with patch('services.cnf_agent.legacy.video_processing.video_info', return_value={'width': 160, 'height': 90}), patch('services.cnf_agent.legacy.video_processing.run') as run:
                with self.assertRaises(ValueError):
                    process_video(source, Path(folder) / 'out.mp4', 320, 180, ffmpeg='ffmpeg', ffprobe='ffprobe')
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
