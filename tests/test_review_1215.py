"""Regression tests for the code review of 2026-12-15 (docs/measurements.md has its real-Colab part).
The number in a test's name is the finding's number in that review. Runs against mock_colab.py.

    python3 tests/parallel.py Review1215
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab_gpu  # noqa: E402
import mock_colab  # noqa: E402
from test_colab_gpu import DRIVER  # noqa: E402
from test_unattended import Unattended  # noqa: E402

UNASSIGN = ('python3 -c "import os,urllib.request as u; '
            "u.urlopen(u.Request('http://'+os.environ['TBE_RUNTIME_ADDR']+'/unassign', data=b''))\"")


class Review1215(Unattended):
    def next(self, s, *extra):
        """Run the SUMMARY's `next` as it is (plus the tests' fast polling)."""
        p = subprocess.run(s['next'] + ' ' + ' '.join(extra), shell=True, env=self.env, capture_output=True,
                           text=True, timeout=90)
        return p, next((json.loads(x[8:]) for x in p.stdout.splitlines() if x.startswith('SUMMARY ')), None)

    def follow(self, s, rounds=10):
        seen = [s]
        while s.get('next') and ' wait ' in s['next'] and len(seen) <= rounds:
            _, s = self.next(s, '--poll 0.5 --tick 0.5 --report 1')
            seen.append(s)
        return seen

    def reclaim(self):
        """Colab takes every runtime back, as it does with one that nobody follows."""
        with self.state.lock:
            for name in list(self.state.runtimes):
                del self.state.runtimes[name]
                self.state.deleted.append(name)

    # 1: a job that ended but whose outputs did not come home is not `done`.
    def test_1_failed_final_fetch_is_an_error(self):
        self.state.truncate_files = {'x.bin': 99}  # every download of the output is cut off
        p, s = self.run_driver(self.run_args(self.job('head -c 50000 /dev/urandom > "$OUT/x.bin"\n')))
        self.assertEqual((p.returncode, s['state'], s['job_state']), (1, 'error', 'done'), p.stdout)
        self.assertNotIn('next', s)
        self.assertIn('重跑', s['hint'])
        self.assert_no_live_runtimes()

    def test_1_failed_final_fetch_with_for_is_fetched_again_by_next(self):
        self.state.truncate_files = {'x.bin': 3}  # the three tries of the first fetch
        p, s = self.run_driver(self.run_args(self.job('head -c 50000 /dev/urandom > "$OUT/x.bin"\n'), '--for', '1'))
        self.assertEqual((p.returncode, s['state'], s['job_state']), (1, 'error', 'done'), p.stdout)
        self.assertIn(f'wait {s["job"]}', s['next'])
        self.assertIn('再取一次', s['hint'])
        self.assertIn(s['runtime'], self.state.runtimes, 'the outputs are still there to fetch')
        p, w = self.next(s)
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout)
        self.assertEqual((self.root / 'out' / 'x.bin').stat().st_size, 50000)
        self.assert_no_live_runtimes()

    # 2: an error that a retry cannot cure does not say `wait` for ever.
    def test_2_outputs_over_the_limit_can_be_fetched_by_wait(self):
        script = self.job('head -c 200000 /dev/urandom > "$OUT/big.bin"\necho small > "$OUT/note.txt"\n')
        p, s = self.run_driver(self.run_args(script, '--for', '1', '--max-download-mb', '0.05'))
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('error', 'too_big', False), p.stdout)
        self.assertNotIn('next', s)
        self.assertIn('--max-download-mb', s['hint'])
        self.assertIn(s['runtime'], self.state.runtimes)
        p, w = self.drive('wait', s['job'], '--get', 'note.txt')
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout)
        self.assertEqual(sorted(x.name for x in (self.root / 'out').iterdir() if x.suffix in ('.bin', '.txt')), ['note.txt'])
        self.assert_no_live_runtimes()

    def test_2_wait_can_raise_the_download_limit(self):
        script = self.job('head -c 200000 /dev/urandom > "$OUT/big.bin"\n')
        p, s = self.run_driver(self.run_args(script, '--for', '1', '--max-download-mb', '0.05'))
        self.assertEqual(s['kind'], 'too_big', p.stdout)
        p, w = self.drive('wait', s['job'], '--max-download-mb', '1')
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout)
        self.assertEqual((self.root / 'out' / 'big.bin').stat().st_size, 200000)
        self.assert_no_live_runtimes()

    def test_2_the_same_error_three_times_stops_saying_wait(self):
        script = self.job('while [ ! -s "$JOB/ctl/agent.pid" ]; do sleep 0.1; done\n'
                          'kill -STOP $(cat "$JOB/ctl/agent.pid")\nsleep 120\n')
        p, s = self.run_driver(self.run_args(script, '--for', '1', '--stall-seconds', '2'))
        self.assertIn(f'wait {s["job"]}', s['next'], p.stdout)
        p, s2 = self.drive('wait', s['job'], '--stall-seconds', '2')
        self.assertIn(f'wait {s["job"]}', s2['next'], p.stdout)
        p, s3 = self.drive('wait', s['job'], '--stall-seconds', '2')
        self.assertEqual((s3['state'], s3['ask_human']), ('error', False), p.stdout)
        self.assertNotIn('next', s3)
        self.assertIn(f'cancel {s["job"]}', s3['hint'])
        p = subprocess.run([sys.executable, str(DRIVER), 'cancel', s['job']], env=self.env, capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0)

    # 3: a `wait --for` that looks in on a job started without --for leaves it running.
    def test_3_wait_for_does_not_delete_an_attached_job(self):
        script = self.job('sleep 7\necho late > "$OUT/x"\n')
        proc = subprocess.Popen(self.run_args(script, '--grace-minutes', '1'), env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait_until(lambda: list(self.root.glob('content/claude-jobs/*/ctl/status.json')), 30, 'the job')
        proc.kill()  # the driver that started it is gone without a clean-up, as when a turn is cut off
        proc.wait()
        rid = list(self.state.runtimes)[0].split('/')[1]
        p, s = self.drive('wait', rid, '--for', '0.03')
        self.assertEqual((p.returncode, s['state']), (0, 'running'), p.stdout)
        self.assertNotIn('cleanup', s)
        self.assertIn('runtimes/' + rid, self.state.runtimes, 'the job is not over: its runtime must stay')
        self.assertIn('心跳', s['hint'])
        self.assertIn('reclaim_after', s)
        self.assertNotIn('kept_until', s)  # 13
        seen = self.follow(s)
        self.assertEqual(seen[-1]['state'], 'done', seen)
        self.assertEqual((self.root / 'out' / 'x').read_text(), 'late\n')
        self.assert_no_live_runtimes()

    # 4: --drive copies the outputs whichever command ends the job, once.
    def test_4_drive_copy_is_made_by_the_wait_that_ends_the_job(self):
        script = self.job('echo early > "$OUT/a.txt"\nsleep 5\necho late > "$OUT/final.mp4"\n')
        p, s = self.run_driver(self.run_args(script, '--for', '0.03', '--drive'))
        self.assertEqual(s['state'], 'running', p.stdout)
        self.assertNotIn('drive', s)
        seen = self.follow(s)
        self.assertEqual(seen[-1]['state'], 'done', seen)
        self.assertEqual(sorted(seen[-1]['drive']), ['a.txt', 'final.mp4'])
        tree = mock_colab.drive_tree(self.state)
        self.assertEqual(sorted(k for k in tree if k.startswith('Claude 渲染/out/')),
                         ['Claude 渲染/out/a.txt', 'Claude 渲染/out/final.mp4'])
        self.assert_no_live_runtimes()

    # 5: a frame still being written stays on the runtime until its segment is done.
    def test_5_half_written_frame_is_not_taken_for_done(self):
        script = self.job('mkdir -p "$OUT/frames"\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do\n'
                          '  p="$OUT/frames/$(printf %04d "$f").png"\n'
                          '  printf "half" > "$p"; sleep 3; printf -- "-whole" >> "$p"\n'
                          '  echo "$f" >> "$JOB/../rendered-a"\ndone\n')

        def reclaim_mid_frame_2():
            self.wait_until(lambda: (self.root / 'out' / 'frames' / '0001.png').exists()
                            and list(self.root.glob('content/claude-jobs/*/out/frames/0002.png')), 60, 'frame 2')
            time.sleep(1.5)  # a poll or two: the old driver fetched the half frame here
            self.reclaim()
            subprocess.run(['pkill', '-KILL', '-f', str(self.root / 'content')], check=False)  # this test's agent and job only
        threading.Thread(target=reclaim_mid_frame_2, daemon=True).start()
        p, s = self.run_driver(self.run_args(script, '--frames', '1-3', '--first-frames', '1',
                                             '--segment-minutes', '0.0001', '--frame-files', 'frames/####.png'),
                               timeout=120)
        self.assertEqual((s['state'], s['restarts'], s['frames']['missing']), ('done', 1, '无'), p.stdout)
        for f in sorted((self.root / 'out' / 'frames').iterdir()):
            self.assertEqual(f.read_text(), 'half-whole', f.name)
        self.assertEqual(self.rendered()[-2:], [2, 3], 'frame 2 was rendered again on the new runtime')

    def test_5_frame_cut_off_at_the_time_limit_is_rendered_again(self):
        script = self.job('mkdir -p "$OUT/frames"\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do\n'
                          '  p="$OUT/frames/$(printf %04d "$f").png"\n'
                          '  printf "half" > "$p"; [ "$f" -lt 3 ] || sleep 30; printf -- "-whole" >> "$p"\ndone\n')
        p, s = self.run_driver(self.run_args(script, '--frames', '1-5', '--first-frames', '5', '--max-minutes', '0.05',
                                             '--frame-files', 'frames/####.png'), timeout=120)
        self.assertEqual(s['state'], 'partial', p.stdout)
        self.assertEqual(sorted(x.name for x in (self.root / 'out' / 'frames').iterdir()), ['0001.png', '0002.png'])
        self.assertEqual(s['frames']['missing'], '3-5')
        self.assert_no_live_runtimes()

    # 6: `wait` for a job whose runtime was reclaimed says what to run, not "usage".
    def test_6_wait_for_a_reclaimed_frame_job_says_to_rerun(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=2), '--for', '0.03', '--frames', '1-20',
                                             '--frame-files', 'frames/####.png'))
        self.assertEqual(s['state'], 'running', p.stdout)
        self.reclaim()
        p, w = self.next(s)
        self.assertEqual((p.returncode, w['state'], w['kind'], w['ask_human']), (1, 'error', 'infra', False), p.stdout)
        self.assertIn(' run ', w['next'])
        self.assertIn('--frames 1-20', w['next'])
        self.assertEqual(self.ledger()['open'], {})
        self.assertLess(self.ledger()['spent_cu'], 0.1, 'charged to when it was last seen, not to its deadline')

    def test_6_wait_for_a_reclaimed_job_without_frames_gives_the_command_in_words(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 30\n'), '--for', '0.03'))
        self.reclaim()
        p, w = self.next(s)
        self.assertEqual((w['state'], w['kind']), ('error', 'infra'), p.stdout)
        self.assertNotIn('next', w)
        self.assertIn(' run ', w['hint'])

    def test_6_wait_for_an_unknown_name_is_still_a_usage_error(self):
        p, w = self.drive('wait', 'claude-d1-nosuch')
        self.assertEqual((p.returncode, w['kind']), (1, 'usage'), p.stdout)

    # 7: estimate can run in the foreground like every other command.
    def test_7_estimate_with_for_reports_from_the_wait_that_ends_it(self):
        p, s = self.drive('estimate', '--name', 't', '--script', str(self.frames_job(delay=1.5)), '--for', '0.03',
                          '--to', str(self.root / 'out'), '--frames', '1-100', '--sample', '3')
        self.assertEqual((p.returncode, s['state']), (0, 'running'), p.stdout + p.stderr)
        self.assertIn(f'wait {s["job"]}', s['next'])
        seen = self.follow(s)
        last = seen[-1]
        self.assertEqual(last['state'], 'done', seen)
        self.assertEqual(last['estimate']['frames_left'], 97)
        self.assertAlmostEqual(last['estimate']['seconds_per_frame'], 1.5, delta=0.6)
        self.assertIn(' run ', last['next'])
        self.assertNotIn('--sample', last['next'])
        self.assertIn('--frames 1-100', last['next'])
        self.assert_no_live_runtimes()

    # 8: the time per frame comes from the frame files, not from every file a frame writes.
    def test_8_two_files_a_frame_do_not_halve_the_projection(self):
        script = self.job('mkdir -p "$OUT/frames" "$OUT/depth"\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do\n'
                          '  sleep 0.6; n=$(printf %04d "$f")\n'
                          '  printf x > "$OUT/frames/$n.png"; sleep 0.05; printf y > "$OUT/depth/$n.exr"\ndone\n')
        p, s = self.run_driver(self.run_args(script, '--frames', '1-9', '--first-frames', '5',
                                             '--frame-files', 'frames/####.png'), timeout=120)
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertAlmostEqual(s['projected']['seconds_per_frame'], 0.65, delta=0.3)

    def test_8_without_frame_files_extra_outputs_are_not_timed_as_frames(self):
        script = self.job('mkdir -p "$OUT/frames" "$OUT/depth"\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do\n'
                          '  sleep 0.6; n=$(printf %04d "$f")\n'
                          '  printf x > "$OUT/frames/$n.png"; sleep 0.05; printf y > "$OUT/depth/$n.exr"\ndone\n')
        p, s = self.run_driver(self.run_args(script, '--frames', '1-12', '--first-frames', '3',
                                             '--segment-minutes', '0.03'), timeout=120)
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertGreater(s['projected']['seconds_per_frame'], 0.4)  # from a whole segment's time

    # 9: a runtime that is gone just when its proxy token is renewed is still "gone", and is replaced.
    def test_9_gone_at_token_renewal_is_replaced_like_any_reclaim(self):
        stop = threading.Event()

        def near_expiry():  # within ten minutes of expiry: every file call first asks the API for a new token
            while not stop.is_set():
                with self.state.lock:
                    for rt in self.state.runtimes.values():
                        rt['connectionInfo']['expireTime'] = datetime.fromtimestamp(
                            time.time() + 300, timezone.utc).isoformat().replace('+00:00', 'Z')
                time.sleep(0.005)
        threading.Thread(target=near_expiry, daemon=True).start()
        reclaim = ('if [ "$FRAME_START" -le 5 ] && [ "$FRAME_END" -ge 5 ] && [ ! -e "$JOB/../reclaimed" ]; then\n'
                   f'  touch "$JOB/../reclaimed"\n  sleep 2\n  {UNASSIGN}\n  sleep 30\nfi\n')
        p, s = self.run_driver(self.run_args(self.frames_job(extra=reclaim), '--frames', '1-8', '--first-frames', '2',
                                             '--segment-minutes', '0.001'))
        stop.set()
        self.assertEqual((p.returncode, s['state'], s['restarts']), (0, 'done', 1), p.stdout)
        self.assertEqual(s['frames']['missing'], '无')

    # 10, 11: cancel.
    def test_10_cancel_of_a_runtime_that_is_gone_succeeds(self):
        p = subprocess.run(f'{sys.executable} {DRIVER} cancel claude-d99999999-abcdef && echo THEN-LS', shell=True,
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('已经不在了', p.stdout)
        self.assertIn('THEN-LS', p.stdout)
        p = subprocess.run([sys.executable, str(DRIVER), 'cancel', 'my-notebook'], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout)

    def test_11_cancel_settles_the_ledger_at_once(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 60\n'), '--detach'))
        self.assertIn(s['job'], self.ledger()['open'])
        p = subprocess.run([sys.executable, str(DRIVER), 'cancel', s['job']], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.ledger()['open'], {})
        self.assertLess(self.ledger()['spent_cu'], 0.1)

    # 14: every frame was home when the runtime went: that is done, not an error.
    def test_14_gone_with_every_frame_home_is_done(self):
        script = self.job('mkdir -p "$OUT/frames"\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do\n'
                          '  printf "frame $f" > "$OUT/frames/$(printf %04d "$f").png"\ndone\n'
                          'echo "$FRAME_END" > "$OUT/zz-note.txt"\n')
        self.state.slow_files = 0.5  # so the runtime can go between the last frame and the files after it

        def reclaim_when_the_last_frame_is_home():
            self.wait_until((self.root / 'out' / 'frames' / '0005.png').exists, 90, 'frame 5 at home')
            self.reclaim()
        threading.Thread(target=reclaim_when_the_last_frame_is_home, daemon=True).start()
        p, s = self.run_driver(self.run_args(script, '--frames', '1-5', '--first-frames', '1', '--bundle-files', '0',
                                             '--fetch-threads', '1',  # in order: the frames, then the note
                                             '--segment-minutes', '0.0001', '--frame-files', 'frames/####.png'),
                               timeout=120)
        self.assertIn('这时帧都已经取回', p.stdout + p.stderr)
        self.assertEqual((p.returncode, s['state'], s['frames']['missing']), (0, 'done', '无'), p.stdout)
        self.assertNotIn('restarts', s)
        self.assertNotIn('next', s)

    # 17: --max-cu.
    def test_17_max_cu_must_be_positive(self):
        for value in ('0', '-1'):
            p, s = self.run_driver(self.run_args(self.job('true\n'), '--max-cu', value))
            self.assertEqual((p.returncode, s['kind']), (1, 'usage'), p.stdout)
            self.assertIn('--max-cu', s['error'])
        self.assertEqual(self.state.deleted, [])

    # 18: a file rewritten on the runtime with the same size is fetched again.
    def test_18_rewritten_file_of_the_same_size_is_fetched_again(self):
        script = self.frames_job(delay=0.3, extra='printf "seg-$FRAME_START" > "$OUT/note.txt"\n')
        p, s = self.run_driver(self.run_args(script, '--frames', '1-6', '--first-frames', '1', '--bundle-files', '0',
                                             '--segment-minutes', '0.0001'), timeout=120)
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertEqual((self.root / 'out' / 'note.txt').read_text(), 'seg-6')

    # 20: an upload that cannot finish within --for is refused before a runtime is opened.
    def test_20_upload_longer_than_for_is_refused_up_front(self):
        self.state.drive_disabled = True  # so the big file would go over the slow direct path
        big = self.root / 'big.bin'
        big.write_bytes(os.urandom(6_000_000))
        p, s = self.run_driver(self.run_args(self.job('true\n'), '--put', str(big), '--for', '0.5'))
        self.assertEqual((p.returncode, s['state'], s['ask_human']), (1, 'error', False), p.stdout)
        self.assertIn('doctor --setup', s['next'])
        self.assertIn('不带 --for', s['hint'])
        self.assertEqual(self.state.deleted, [], 'no runtime was opened')
        self.assert_no_live_runtimes()


class Review1215InProcess(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.saved = (colab_gpu.default_out_dir, os.environ.get('COLAB_GPU_STATE'))
        os.environ['COLAB_GPU_STATE'] = str(self.root / 'state.json')
        colab_gpu.default_out_dir = lambda label, stable=False: self.root / 'renders' / label

    def tearDown(self):
        colab_gpu.default_out_dir = self.saved[0]
        os.environ.pop('COLAB_GPU_STATE')
        if self.saved[1] is not None:
            os.environ['COLAB_GPU_STATE'] = self.saved[1]
        self.tmp.cleanup()

    # 11: a runtime nobody saw go is charged to soon after it was last seen, not to its deadline.
    def test_11_unfollowed_runtime_is_charged_to_soon_after_it_was_last_seen(self):
        ledger = colab_gpu.Ledger(self.root / 'job')
        now = time.time()
        ledger.open('claude-d1-aaaaaa', 6.0, now - 3 * 3600, now + 3600)
        ledger.data['open']['claude-d1-aaaaaa']['seen'] = now - 2.5 * 3600  # followed for the first half hour
        ledger.close('claude-d1-aaaaaa')
        self.assertAlmostEqual(ledger.data['spent_cu'], 6.0, delta=0.05)  # 30 min followed + 30 min more, at 6 CU/h
        ledger.data['open']['old'] = {'rate': 6.0, 'created': now - 7200, 'deadline': now - 3600}  # an older ledger
        ledger.close('old')
        self.assertAlmostEqual(ledger.data['spent_cu'], 12.0, delta=0.05)

    # 15: `wait` without a name does not pick a job that only the project's shared folder knows.
    def test_15_wait_without_a_name_does_not_pick_another_threads_job(self):
        rid = f'claude-d{int(time.time() / 60) + 60}-0ther0'

        class Account:
            def runtimes(self):
                return [{'name': 'runtimes/' + rid}]
        other = colab_gpu.Ledger(self.root / 'renders' / 'film')  # written by another thread of the project
        other.open(rid, 4.8, time.time(), time.time() + 3600)
        with self.assertRaises(colab_gpu.Usage) as raised:
            colab_gpu.find_job(Account(), None)
        self.assertIn(rid, str(raised.exception))
        self.assertIn('别的线程', str(raised.exception))
        colab_gpu.remember_out_dir(self.root / 'renders' / 'film')  # started on this machine after all
        self.assertEqual(colab_gpu.find_job(Account(), None), 'runtimes/' + rid)


if __name__ == '__main__':
    unittest.main()
