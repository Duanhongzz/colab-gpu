"""Jobs that finish without anyone watching: budget cap, detach and wait, frame segments, resume,
rescue after an error, estimate. Runs against mock_colab.py like test_colab_gpu.py.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mock_colab  # noqa: E402
from test_colab_gpu import DRIVER, DriverTest  # noqa: E402

# Writes one file per frame of its segment, slowly enough to see segments go by.
FRAMES_JOB = '''mkdir -p "$OUT/frames"
for f in $(seq "$FRAME_START" "$FRAME_END"); do
  sleep {delay}
  printf "frame $f" > "$OUT/frames/$(printf %04d "$f").png"
  echo "$f" >> "$JOB/../rendered-{tag}"
done
'''


class Unattended(DriverTest):
    def tearDown(self):
        subprocess.run(['pkill', '-KILL', '-f', str(self.root)], check=False)  # also frozen (SIGSTOP) agents
        super().tearDown()

    def frames_job(self, delay=0.05, tag='a', extra=''):
        return self.job(extra + FRAMES_JOB.format(delay=delay, tag=tag))

    def rendered(self, tag='a'):
        path = self.root / 'content' / 'claude-jobs' / f'rendered-{tag}'
        return [int(x) for x in path.read_text().split()] if path.exists() else []

    def drive(self, *args, timeout=90):
        return self.run_driver([sys.executable, str(DRIVER), *args, '--poll', '0.5', '--report', '1', '--tick', '0.5'],
                               timeout=timeout)

    def ledger(self):
        return json.loads((self.root / 'out' / '.colab-gpu.json').read_text())

    def wait_until(self, check, seconds=60, what='condition'):
        for _ in range(int(seconds / 0.25)):
            if check():
                return
            time.sleep(0.25)
        self.fail('timed out waiting for ' + what)


class Frames(Unattended):
    def test_segments_are_fetched_and_credited(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.4), '--frames', '1-12', '--first-frames', '2',
                                             '--segment-minutes', '0.03', '--frame-files', 'frames/####.png'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(s['state'], 'done')
        self.assertEqual(s['frames'], {'requested': '1-12', 'done': '1-12', 'missing': '无'})
        self.assertEqual(sorted(self.rendered()), list(range(1, 13)))
        frames = sorted(x.name for x in (self.root / 'out' / 'frames').iterdir())
        self.assertEqual(frames, [f'{i:04d}.png' for i in range(1, 13)])
        status = json.loads((self.root / 'out' / 'ctl-status.json').read_text())
        self.assertGreater(len(status['segments']), 2, 'the range should have been split')
        self.assertEqual(status['segments'][0], {**status['segments'][0], 'start': 1, 'end': 2})
        self.assertEqual(self.ledger()['done'], [[1, 12]])
        self.assertGreater(s['cu'], 0)
        self.assert_no_live_runtimes()

    def test_rerun_renders_only_missing_frames(self):
        # Frame 7 fails twice (the retry too), so the job stops there with frames 1-6 home.
        broken = self.frames_job(tag='a', extra='[ "$FRAME_START" -le 7 ] && [ "$FRAME_END" -ge 7 ] && exit 4\n')
        args = ('--frames', '1-10', '--first-frames', '2', '--segment-minutes', '0.001')
        p, s = self.run_driver(self.run_args(broken, *args))
        self.assertEqual(s['state'], 'failed', p.stdout)
        self.assertEqual(s['frames']['done'], '1-6')
        self.assertEqual(s['frames']['missing'], '7-10')
        self.assert_no_live_runtimes()
        p, s = self.run_driver(self.run_args(self.frames_job(tag='b'), *args))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(sorted(self.rendered('b')), [7, 8, 9, 10])
        self.assertEqual(s['frames']['missing'], '无')
        self.assertIn('提醒：命令或上传的文件跟这个输出目录上次不一样', p.stdout)
        # Nothing left: a third run does not even open a runtime.
        before = len(self.state.deleted)
        p, s = self.run_driver(self.run_args(self.frames_job(tag='b'), *args))
        self.assertEqual((p.returncode, s['state']), (0, 'done'))
        self.assertEqual(len(self.state.deleted), before)

    def test_time_limit_keeps_finished_frames_and_says_how_to_continue(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.4), '--frames', '1-200', '--first-frames', '2',
                                             '--segment-minutes', '0.01', '--max-minutes', '0.1'))
        self.assertEqual(s['state'], 'partial', p.stdout)
        done = s['frames']['done']
        self.assertTrue(done.startswith('1-'), done)
        self.assertIn('跑 next（同一条命令）', s['hint'])
        self.assertTrue(s['next'].startswith('python3 ') and ' run ' in s['next'], s['next'])  # a command, no prose
        self.assert_no_live_runtimes()

    def test_frames_need_placeholders(self):
        p, _ = self.run_driver(self.run_args(self.job('echo no frames here\n'), '--frames', '1-10'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('{START}', p.stdout)
        self.assertEqual(self.state.deleted, [])

    def test_rescue_after_driver_error_brings_frames_home(self):
        # The agent freezes (as if the runtime hung); the job keeps writing frames. The driver gives up on
        # the agent, rescues what is there, and deletes the runtime. The newest frame may be cut short,
        # so it is not kept.
        script = self.job('mkdir -p "$OUT/frames"\nwhile [ ! -s "$JOB/ctl/agent.pid" ]; do sleep 0.1; done\n'
                          'kill -STOP $(cat "$JOB/ctl/agent.pid")\n'
                          'for f in $(seq "$FRAME_START" "$FRAME_END"); do printf x > "$OUT/frames/$f.png"; done\n'
                          'sleep 60\n')
        p, s = self.run_driver(self.run_args(script, '--frames', '1-5', '--first-frames', '5',
                                             '--frame-files', 'frames/#.png', '--stall-seconds', '3'))
        self.assertEqual(s['state'], 'error', p.stdout)
        self.assertIn('抢救', p.stdout)
        kept = sorted(x.name for x in (self.root / 'out' / 'frames').iterdir())
        self.assertEqual(kept, ['1.png', '2.png', '3.png', '4.png'])
        self.assertEqual(s['frames']['done'], '1-4')
        self.assert_no_live_runtimes()


class Budget(Unattended):
    def test_budget_too_small_creates_nothing(self):
        self.env['COLAB_MAX_CU'] = '0.01'
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual(p.returncode, 1)
        self.assertIn('预算', p.stdout)
        self.assertEqual(self.state.deleted, [])

    def test_max_cu_above_cap_is_refused(self):
        self.env['COLAB_MAX_CU'] = '5'
        p, _ = self.run_driver(self.run_args(self.job('true\n'), '--max-cu', '6'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('COLAB_MAX_CU=5', p.stdout)
        self.assertEqual(self.state.deleted, [])

    def test_budget_becomes_the_time_limit(self):
        self.env.update(COLAB_MAX_CU='0.05', COLAB_CU_RATES='L4=0.1')  # 0.05 CU at 0.1 an hour: 30 minutes
        p, s = self.run_driver(self.run_args(self.job('cat "$JOB/ctl/config.json" > "$OUT/config.json"\n')))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        config = json.loads((self.root / 'out' / 'config.json').read_text())
        self.assertEqual(config['limit_state'], 'budget')
        self.assertLess(config['max_seconds'], 30 * 60 - 299)

    def test_projection_over_budget_is_refused(self):
        self.env['COLAB_CU_RATES'] = 'L4=4.8'
        out = self.root / 'out'
        out.mkdir()
        (out / '.colab-gpu.json').write_text(json.dumps({
            'done': [], 'spent_cu': 0, 'open': {},
            'timing': {'per_frame': 60, 'overhead': 10, 'setup': 60}}))  # 2400 min for 2400 frames
        p, _ = self.run_driver(self.run_args(self.frames_job(), '--frames', '1-2400'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('超过这个任务剩下的预算', p.stdout)
        self.assertEqual(self.state.deleted, [])

    def test_same_job_is_not_started_twice(self):
        # This output folder's job still has a live runtime (say, the session that started it died):
        # the tool points at wait instead of opening a second one.
        rid = f'claude-d{int(time.time() / 60) + 60}-cccccc'
        self.state.runtimes['runtimes/' + rid] = {'name': 'runtimes/' + rid, 'runtimeSpec': {}}
        out = self.root / 'out'
        out.mkdir()
        (out / '.colab-gpu.json').write_text(json.dumps({'done': [], 'spent_cu': 0, 'open': {
            rid: {'rate': 4.8, 'created': time.time() - 60, 'deadline': time.time() + 3600}}}))
        p, _ = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual(p.returncode, 1)
        self.assertIn(f'wait {rid}', p.stdout)
        self.assertEqual(list(self.state.runtimes), ['runtimes/' + rid])

    def test_other_jobs_on_the_account_are_left_alone(self):
        rid = f'claude-d{int(time.time() / 60) + 60}-dddddd'
        self.state.runtimes['runtimes/' + rid] = {'name': 'runtimes/' + rid, 'runtimeSpec': {}}
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('不要动它们', p.stdout)
        self.assertEqual(list(self.state.runtimes), ['runtimes/' + rid])


class Detach(Unattended):
    def test_detach_then_wait_from_a_new_process(self):
        script = self.job('sleep 4\necho made > "$OUT/result.txt"\n')
        p, s = self.run_driver(self.run_args(script, '--detach', '--grace-minutes', '0.02'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(s['state'], 'running')
        self.assertIn(f'wait {s["job"]}', s['next'])
        self.assertIn(s['runtime'], self.state.runtimes, 'detach must leave the runtime running')
        time.sleep(3)  # longer than the grace period: a detached job does not need heartbeats
        self.assertIn(s['runtime'], self.state.runtimes)
        p, w = self.drive('wait', s['job'])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(w['state'], 'done')
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assertEqual(w['cleanup'], {s['runtime']: 'deleted'})
        self.assert_no_live_runtimes()

    def test_wait_without_a_name_finds_the_only_job(self):
        p, s = self.run_driver(self.run_args(self.job('echo hi > "$OUT/x"\n'), '--detach'))
        p, w = self.drive('wait')
        self.assertEqual((p.returncode, w['state'], w['job']), (0, 'done', s['job']), p.stdout)
        self.assert_no_live_runtimes()

    def test_wait_for_returns_while_job_runs_on(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 8\necho late > "$OUT/x"\n'), '--detach'))
        p, w = self.drive('wait', s['job'], '--for', '0.03')
        self.assertEqual((p.returncode, w['state']), (0, 'running'), p.stdout)
        self.assertIn(s['runtime'], self.state.runtimes)
        p, w = self.drive('wait', s['job'])
        self.assertEqual(w['state'], 'done', p.stdout)
        self.assert_no_live_runtimes()

    def test_detached_job_deletes_itself_when_nobody_comes(self):
        p, s = self.run_driver(self.run_args(self.job('echo done > "$OUT/x"\n'), '--detach', '--keep-minutes', '0.05'))
        self.assertEqual(s['state'], 'running')
        self.wait_until(lambda: not self.state.runtimes, 30, 'self-delete')
        self.assertEqual(self.state.deleted_by[s['runtime']], 'unassign')
        agent_log = self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl' / 'agent.log'
        self.assertIn('nobody fetched', agent_log.read_text())

    def test_sigterm_during_wait_leaves_detached_job_running(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 30\n'), '--detach'))
        proc = subprocess.Popen([sys.executable, str(DRIVER), 'wait', s['job'], '--poll', '0.5', '--tick', '0.5'],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(3)
        proc.terminate()
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130, out)
        self.assertIn(s['runtime'], self.state.runtimes, 'a stopped wait must not throw the job away')
        p = subprocess.run([sys.executable, str(DRIVER), 'cancel', s['job']], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_no_live_runtimes()

    def test_long_max_minutes_detaches_by_itself(self):
        p, s = self.run_driver(self.run_args(self.job('echo ok > "$OUT/x"\n'), '--max-minutes', '300'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('改用脱离模式', p.stdout)
        self.assert_no_live_runtimes()


class SelfHealing(Unattended):
    def test_waits_for_a_gpu_with_backoff(self):
        self.state.fail.update({'L4', 'T4'})
        threading.Timer(1.5, self.state.fail.clear).start()
        p, s = self.run_driver(self.run_args(self.job('echo ok > "$OUT/x"\n'), '--wait-gpu', '0.1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('秒后再试', p.stdout)
        self.assert_no_live_runtimes()

    def test_gives_up_waiting_for_a_gpu(self):
        self.state.fail.update({'L4', 'T4'})
        p, s = self.run_driver(self.run_args(self.job('true\n'), '--wait-gpu', '0.02'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('等了 0.02 分钟', s['error'])
        self.assert_no_live_runtimes()

    def test_reclaimed_runtime_is_replaced_and_frames_continue(self):
        # The first runtime vanishes (as when Colab takes it back) while rendering frame 5.
        reclaim = ('if [ "$FRAME_START" -le 5 ] && [ "$FRAME_END" -ge 5 ] && [ ! -e "$JOB/../reclaimed" ]; then\n'
                   '  touch "$JOB/../reclaimed"\n'
                   '  sleep 2\n'  # frames 1-4 are fetched meanwhile: segments follow one another at once
                   '  python3 -c "import os,urllib.request as u; u.urlopen(u.Request(\'http://\'+os.environ[\'TBE_RUNTIME_ADDR\']+\'/unassign\', data=b\'\'))"\n'
                   '  sleep 30\nfi\n')
        p, s = self.run_driver(self.run_args(self.frames_job(extra=reclaim), '--frames', '1-8', '--first-frames', '2',
                                             '--segment-minutes', '0.001'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertEqual(s['restarts'], 1)
        self.assertEqual(s['frames']['missing'], '无')
        self.assertEqual(len(self.state.deleted), 2)
        rendered = self.rendered()
        self.assertEqual(sorted(set(rendered)), list(range(1, 9)))
        self.assertNotIn(1, rendered[4:], 'frames already home were rendered again')
        self.assert_no_live_runtimes()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
    def test_oversized_frames_come_home_as_video(self):
        script = self.job('mkdir -p "$OUT/frames"\n'
                          'ffmpeg -loglevel error -f lavfi -i testsrc=s=320x240:r=24:d=2 "$OUT/frames/%04d.png"\n'
                          'echo note > "$OUT/notes.txt"\n')
        p, s = self.run_driver(self.run_args(script, '--max-download-mb', '0.06'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertEqual(s['encoded'], 'frames.mp4')
        out = self.root / 'out'
        self.assertGreater((out / 'frames.mp4').stat().st_size, 1000)
        self.assertTrue((out / 'notes.txt').exists())
        self.assertFalse((out / 'frames').exists(), 'the frames should have stayed on the runtime')
        self.assert_no_live_runtimes()


class Estimate(Unattended):
    def test_estimate_measures_and_credits_its_frames(self):
        p, s = self.drive('estimate', '--name', 't', '--script', str(self.frames_job(delay=0.3)),
                          '--to', str(self.root / 'out'), '--frames', '1-100', '--sample', '3')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        est = s['estimate']
        self.assertTrue(0.2 < est['seconds_per_frame'] < 1.5, est)
        self.assertEqual(est['frames_left'], 97)
        self.assertTrue(est['fits'])
        self.assertIn(' run ', s['next'])
        self.assertEqual(sorted(self.rendered()), [50, 51, 52])
        ledger = self.ledger()
        self.assertEqual(ledger['done'], [[50, 52]])
        self.assertIn('timing', ledger)
        self.assert_no_live_runtimes()

    def test_estimate_needs_frames(self):
        p = subprocess.run([sys.executable, str(DRIVER), 'estimate', '--cmd', 'true'], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('--frames', p.stderr)


class StagedInDrive(Unattended):
    """Big --put files staged in Drive must outlive every runtime that may still pull them."""

    def big(self):
        path = self.root / 'big.mov'
        path.write_bytes(os.urandom(6_000_003))
        return path

    def staged(self):
        return [k for k in mock_colab.drive_tree(self.state) if k.startswith('colab-gpu/tmp/')]

    def test_detached_job_keeps_its_files_until_wait_ends_it(self):
        big = self.big()
        script = self.job('sleep 3\ncmp "$IN/big.mov" "$JOB/../../../big.mov" && echo same > "$OUT/r"\n')
        p, s = self.run_driver(self.run_args(script, '--put', str(big), '--detach'))
        self.assertEqual((p.returncode, s['state']), (0, 'running'), p.stdout)
        self.assertEqual(len(self.staged()), 2, 'the staged folder and file must stay while the job runs')
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout)
        self.assertEqual((self.root / 'out' / 'r').read_text(), 'same\n')
        self.assertEqual(self.staged(), [])
        self.assert_no_live_runtimes()

    def test_replacement_runtime_pulls_the_staged_files_again(self):
        big = self.big()
        reclaim = ('cmp "$IN/big.mov" "$JOB/../../../big.mov" || exit 9\n'
                   'if [ ! -e "$JOB/../reclaimed" ]; then\n'
                   '  touch "$JOB/../reclaimed"\n'
                   '  python3 -c "import os,urllib.request as u; u.urlopen(u.Request(\'http://\'+os.environ[\'TBE_RUNTIME_ADDR\']+\'/unassign\', data=b\'\'))"\n'
                   '  sleep 30\nfi\n')
        p, s = self.run_driver(self.run_args(self.frames_job(extra=reclaim), '--frames', '1-4', '--put', str(big),
                                             '--segment-minutes', '0.001'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertEqual(s['restarts'], 1)
        self.assertEqual(self.state.drive_media, ['big.mov', 'big.mov'])
        self.assertEqual(self.staged(), [])
        self.assert_no_live_runtimes()


if __name__ == '__main__':
    unittest.main()
