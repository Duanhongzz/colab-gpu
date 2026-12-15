"""--env PREVIEW=1: small, rough frames for a look before the real render. They get a folder of their
own and never count as the real frames (or the other way round). What PREVIEW does inside Blender is
tested in test_lib_sh.RenderSettings. Runs against mock_colab.py.

    python3 -m unittest discover -s tests -v
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab_gpu  # noqa: E402
from test_unattended import Unattended  # noqa: E402


class Preview(Unattended):
    FRAMES = ('--frames', '1-4', '--first-frames', '2', '--segment-minutes', '0.01', '--frame-files', 'frames/####.png')

    def test_preview_is_told_from_the_env(self):
        self.assertTrue(colab_gpu.is_preview([('PREVIEW', '1')]))
        self.assertTrue(colab_gpu.is_preview([('A', 'b'), ('PREVIEW', 'yes')]))
        for env in ([], [('PREVIEW', '0')], [('PREVIEW', '')], [('PERSISTENT_DATA', '1')]):
            self.assertFalse(colab_gpu.is_preview(env), env)

    def test_the_job_sees_preview_and_its_frames_are_fetched(self):
        script = self.frames_job(delay=0.02, extra='echo "PREVIEW=$PREVIEW" > "$OUT/env.txt"\n')
        p, s = self.run_driver(self.run_args(script, *self.FRAMES, '--env', 'PREVIEW=1'))
        self.assertEqual((p.returncode, s['state'], s['frames']['missing']), (0, 'done', '无'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'env.txt').read_text(), 'PREVIEW=1\n')
        self.assertTrue(self.ledger()['preview'])

    def test_real_frames_are_not_skipped_because_preview_frames_are_there(self):
        script = self.frames_job(delay=0.02)
        p, s = self.run_driver(self.run_args(script, *self.FRAMES, '--env', 'PREVIEW=1'))
        self.assertEqual(s['state'], 'done', p.stdout + p.stderr)
        made = len(self.state.deleted)
        # The same folder, now for the real render: refused before anything is opened, not "all done".
        p, s = self.run_driver(self.run_args(script, *self.FRAMES))
        self.assertEqual((p.returncode, s['state'], s['kind']), (1, 'error', 'usage'), p.stdout + p.stderr)
        self.assertIn('预览帧', s['error'])
        self.assertIn('--name', s['error'])
        self.assertEqual(len(self.state.deleted), made, 'no runtime was opened')

    def test_preview_frames_are_not_rendered_into_a_folder_of_real_ones(self):
        script = self.frames_job(delay=0.02)
        p, s = self.run_driver(self.run_args(script, *self.FRAMES))
        self.assertEqual(s['state'], 'done', p.stdout + p.stderr)
        p, s = self.run_driver(self.run_args(script, *self.FRAMES, '--env', 'PREVIEW=1'))
        self.assertEqual((p.returncode, s['kind']), (1, 'usage'), p.stdout + p.stderr)
        self.assertIn('正式渲的帧', s['error'])

    def test_a_folder_from_before_this_version_still_resumes(self):
        # Its ledger has no `preview` entry: taken as whatever this run is.
        script = self.frames_job(delay=0.02)
        p, s = self.run_driver(self.run_args(script, *self.FRAMES))
        self.assertEqual(s['state'], 'done', p.stdout + p.stderr)
        path = self.root / 'out' / '.colab-gpu.json'
        data = json.loads(path.read_text())
        del data['preview']
        path.write_text(json.dumps(data))
        p, s = self.run_driver(self.run_args(script, *self.FRAMES))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)


if __name__ == '__main__':
    unittest.main()
