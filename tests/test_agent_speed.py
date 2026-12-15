"""What an agent pays around the job itself: requests to start it, seconds until its end is noticed,
commands and turns to follow it, and words to read. Runs against mock_colab.py.

    python3 -m unittest discover -s tests -v      (or: python3 tests/parallel.py)
"""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_colab_gpu import DRIVER  # noqa: E402
from test_unattended import Unattended  # noqa: E402


def to_runtime(requests, until_launch=True):
    """The requests to a runtime's own file API, up to the first code run through MCP (the launch)."""
    out = []
    for method, path in requests:
        if path == '/mcp' and until_launch:
            break
        if path.startswith('/rt/'):
            out.append((method, path))
    return out


class StartingAJob(Unattended):
    def job_with_inputs(self):
        (self.root / 'data').mkdir()
        (self.root / 'data' / 'a.txt').write_text('one\n')
        (self.root / 'data' / 'sub').mkdir()
        (self.root / 'data' / 'sub' / 'b.txt').write_text('two\n')
        return self.job('cat "$IN/data/a.txt" "$IN/data/sub/b.txt" "$IN/there.txt" > "$OUT/r"\n'
                        'test -s "$LIB/lib.sh" && test -s "$LIB/drive.py" && echo lib >> "$OUT/r"\necho "$1" >> "$OUT/r"\n')

    def args(self, *extra):
        return self.run_args(self.job_with_inputs(), '--put', f'{self.root / "data"}:data',
                             '--put', f'{self.root / "data" / "a.txt"}:there.txt', *extra, '--', 'arg')

    def test_job_files_go_up_as_one_bundle(self):
        p, s = self.run_driver(self.args())
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'r').read_text(), 'one\ntwo\none\nlib\narg\n')
        sent = to_runtime(self.state.requests)
        # One PUT per folder level of the job's path (3 on Colab: content, claude-jobs, the job), the tar
        # and its size check. Before bundling this was 57 requests for a job with no inputs at all.
        depth = len((self.root / 'content' / 'claude-jobs' / 'x').parts) - 1
        self.assertLessEqual(len(sent), depth + 2, sent)
        job = self.root / 'content' / 'claude-jobs' / s['job']
        self.assertFalse((job / 'job.tar').exists(), 'the bundle is removed once unpacked')
        self.assert_no_live_runtimes()

    def test_colabs_code_quota_is_waited_out(self):
        # Colab refuses code executions past a few a minute, for the whole account: the launch waits and
        # goes again instead of failing the job (or falling back to 50 single uploads).
        self.state.mcp_quota = 2
        self.env['COLAB_GPU_MCP_QUOTA_WAIT'] = '0.3'
        p, s = self.run_driver(self.args())
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual(p.stdout.count('限制了每分钟执行代码的次数'), 2, p.stdout)
        self.assertNotIn('逐个文件上传', p.stdout)
        self.assert_no_live_runtimes()

    def test_the_launch_counts_as_the_first_keep_alive(self):
        # The launch is code run through Colab: no `pass` right after it (2 s, and one of the few
        # executions a minute).
        p, s = self.run_driver(self.args())
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual(list(self.state.kernel_runs.values()), [1])

    def test_bundle_that_does_not_launch_falls_back_to_single_files(self):
        self.state.mcp_fail = 3  # all three launches of the bundle fail
        p, s = self.run_driver(self.args())
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertIn('改为逐个文件上传', p.stdout)
        self.assertEqual((self.root / 'out' / 'r').read_text(), 'one\ntwo\none\nlib\narg\n')
        self.assert_no_live_runtimes()

    def test_bundling_can_be_turned_off(self):
        p, s = self.run_driver(self.args('--bundle-files', '0'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'r').read_text(), 'one\ntwo\none\nlib\narg\n')
        self.assertGreater(len(to_runtime(self.state.requests)), 30)
        self.assert_no_live_runtimes()

    def test_a_put_outside_the_job_folder_still_arrives(self):
        (self.root / 'content').mkdir()
        elsewhere = self.root / 'content' / 'shared' / 'x.txt'
        (self.root / 'x.txt').write_text('far\n')
        script = self.job(f'cat {elsewhere} > "$OUT/r"\n')
        p, s = self.run_driver(self.run_args(script, '--put', f'{self.root / "x.txt"}:{elsewhere}'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'r').read_text(), 'far\n')


class NoticingTheEnd(Unattended):
    def test_a_short_job_is_back_within_seconds_at_default_settings(self):
        # No --poll or --tick: the defaults an agent gets. The agent on the runtime used to notice the
        # job's end up to 10 s late and the driver up to 15 s after that.
        script = self.job('sleep 1\necho ok > "$OUT/x"\n')
        started = time.time()
        p, s = self.run_driver([sys.executable, str(DRIVER), 'run', '--name', 't', '--script', str(script),
                                '--to', str(self.root / 'out')])
        took = time.time() - started
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertLess(took, 9, f'took {took:.1f} s')
        self.assert_no_live_runtimes()

    def test_segments_follow_one_another_without_waiting_for_a_tick(self):
        script = self.frames_job(delay=0.01)
        started = time.time()
        p, s = self.run_driver([sys.executable, str(DRIVER), 'run', '--name', 't', '--script', str(script),
                                '--to', str(self.root / 'out'), '--frames', '1-6', '--first-frames', '1',
                                '--segment-minutes', '0.0001'])  # six segments; a 10 s tick each made this a minute
        took = time.time() - started
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual(s['frames']['missing'], '无')
        self.assertLess(took, 15, f'took {took:.1f} s')


class OneRule(Unattended):
    """Run the command; while SUMMARY has a `next`, run that. Nothing in the background, no log to grep."""

    def follow(self, s, rounds=8):
        seen = [s]
        while s.get('next') and len(seen) <= rounds:
            p = subprocess.run(s['next'] + ' --poll 0.5 --tick 0.5 --report 1', shell=True, env=self.env,
                               capture_output=True, text=True, timeout=90)
            s = next(json.loads(x[8:]) for x in p.stdout.splitlines() if x.startswith('SUMMARY '))
            seen.append(s)
        return seen

    def test_run_for_comes_back_in_time_and_next_finishes_the_job(self):
        script = self.job('sleep 7\necho late > "$OUT/x"\n')
        started = time.time()
        p, s = self.run_driver(self.run_args(script, '--for', '0.04'))
        self.assertLess(time.time() - started, 6)
        self.assertEqual((p.returncode, s['state'], s['ask_human']), (0, 'running', False), p.stdout + p.stderr)
        self.assertTrue(s['next'].endswith(f'wait {s["job"]} --for 0.04'), s['next'])
        self.assertIn(s['runtime'], self.state.runtimes, 'the job runs on')
        seen = self.follow(s)
        self.assertEqual(seen[-1]['state'], 'done', seen)
        self.assertGreater(len(seen), 2, 'more than one wait round')
        self.assertEqual((self.root / 'out' / 'x').read_text(), 'late\n')
        self.assert_no_live_runtimes()

    def test_run_for_finishes_a_short_job_in_one_command(self):
        p, s = self.run_driver(self.run_args(self.job('echo ok > "$OUT/x"\n'), '--for', '1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertNotIn('next', s)
        self.assert_no_live_runtimes()

    def test_for_also_bounds_the_wait_for_a_gpu(self):
        self.state.fail.update({'L4', 'T4'})
        started = time.time()
        p, s = self.run_driver(self.run_args(self.job('true\n'), '--for', '0.52', '--wait-gpu', '30'))
        self.assertLess(time.time() - started, 20)
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('error', 'no_gpu', False), p.stdout)
        self.assertIn(' run ', s['next'])
        self.assertIn('--for 0.52', s['next'])
        self.assert_no_live_runtimes()

    def test_wait_says_to_rerun_the_original_command_when_time_is_up(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.4), '--frames', '1-200', '--first-frames', '2',
                                             '--segment-minutes', '0.01', '--max-minutes', '0.1', '--detach'))
        self.assertEqual(s['state'], 'running', p.stdout + p.stderr)
        p, w = self.drive('wait', s['job'])
        self.assertEqual(w['state'], 'partial', p.stdout + p.stderr)
        self.assertIn(' run ', w['next'])
        self.assertIn('--frames 1-200', w['next'])
        self.assertNotIn(' wait ', w['next'])
        self.assert_no_live_runtimes()

    def test_wait_follows_a_job_started_by_an_older_version(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.3), '--frames', '1-12', '--first-frames', '2',
                                             '--segment-minutes', '0.02', '--detach'))
        config = self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl' / 'config.json'
        old = json.loads(config.read_text())
        for key in ('budget_cu', 'fill_budget', 'rerun'):
            del old['meta'][key]
        config.write_text(json.dumps(old))
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual(w['frames']['missing'], '无')
        self.assert_no_live_runtimes()


class EstimateInsideRun(Unattended):
    """`run --frames` says what the whole job will take once its first frames are home, and stops at once
    when that is over budget: no separate `estimate` (a runtime of its own) before every animation."""

    def setUp(self):
        super().setUp()
        self.env['COLAB_CU_RATES'] = 'L4=360'  # 0.1 CU a second, so a mock job of a minute is a real budget

    def test_run_projects_and_carries_on_when_it_fits(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.3), '--frames', '1-12', '--first-frames', '2',
                                             '--segment-minutes', '0.02', '--frame-files', 'frames/####.png'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertTrue(s['projected']['fits'], s['projected'])
        self.assertTrue(0.2 < s['projected']['seconds_per_frame'] < 1.5, s['projected'])
        self.assertIn('timing', self.ledger())

    def test_run_stops_at_once_when_the_job_will_not_fit(self):
        started = time.time()
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.5), '--frames', '1-1000', '--first-frames', '2',
                                             '--segment-minutes', '0.05', '--frame-files', 'frames/####.png',
                                             '--max-cu', '40'))
        self.assertLess(time.time() - started, 40, 'stopped long before the budget ran out (100 s)')
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('budget', 'budget', False), p.stdout + p.stderr)
        self.assertFalse(s['projected']['fits'], s['projected'])
        self.assertTrue(400 < s['projected']['frames_that_fit'] < 1000, s['projected'])
        self.assertNotIn('next', s)
        self.assertIn('--fill-budget', s['hint'])
        self.assertTrue(s['frames']['done'].startswith('1-'), s['frames'])
        self.assert_no_live_runtimes()
        # The speed is on record now: the same command again does not even open a runtime.
        before = len(self.state.deleted)
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.5), '--frames', '1-1000', '--first-frames', '2',
                                             '--segment-minutes', '0.05', '--frame-files', 'frames/####.png',
                                             '--max-cu', '40'))
        self.assertEqual((s['state'], s['kind']), ('error', 'budget'), p.stdout)
        self.assertEqual(len(self.state.deleted), before)

    def test_fill_budget_renders_on(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.5), '--frames', '1-1000', '--first-frames', '2',
                                             '--segment-minutes', '0.03', '--frame-files', 'frames/####.png',
                                             '--max-cu', '40', '--max-minutes', '0.15', '--fill-budget'))
        self.assertEqual(s['state'], 'partial', p.stdout + p.stderr)  # --max-minutes, not the early stop
        self.assertIn('--fill-budget', p.stdout)
        self.assertFalse(s['projected']['fits'])
        self.assertGreater(len(self.rendered()), 6)
        self.assert_no_live_runtimes()


class ReadingTheSummary(Unattended):
    def test_a_failed_job_brings_the_end_of_its_log(self):
        p, s = self.run_driver(self.run_args(self.job('echo fine\necho "boom-marker: no such file" >&2\nexit 3\n')))
        self.assertEqual((s['state'], s['kind'], s['exit_code']), ('failed', 'job_failed', 3), p.stdout)
        self.assertIn('boom-marker: no such file', s['log_tail'])
        self.assertIn('log_tail', s['hint'])
        self.assertNotIn('next', s)

    def test_next_is_always_a_command(self):
        self.env['COLAB_REFRESH_TOKEN'] = 'bad'
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertTrue(s['next'].startswith('python3 ') and s['next'].endswith(' doctor --setup'), s['next'])
        self.assertIn('SETUP.md', s['hint'])

    def test_printed_summary_is_short_and_the_file_has_everything(self):
        script = self.job('for i in $(seq 1 31); do echo $i > "$OUT/$i.txt"; done\n')
        p, s = self.run_driver(self.run_args(script))
        self.assertEqual((s['state'], s['outputs_count'], len(s['outputs'])), ('done', 31, 10), p.stdout)
        self.assertNotIn('swept', s)  # nothing swept: not worth a field
        full = json.loads((self.root / 'out' / 'summary.json').read_text())
        self.assertEqual(len(full['outputs']), 31)

    def test_usage_errors_end_with_a_summary_too(self):
        for args in (['run', '--frames'], ['run', '--no-such-flag', '--cmd', 'true'], ['wait', '--for']):
            p = subprocess.run([sys.executable, str(DRIVER), *args], env=self.env, capture_output=True, text=True)
            s = json.loads(p.stdout.splitlines()[-1][8:])
            self.assertEqual((p.returncode, s['state'], s['kind'], s['ask_human']), (2, 'error', 'usage', False), args)
        p, s = self.run_driver([sys.executable, str(DRIVER), 'run', '--script', 'no-such.sh'])
        self.assertEqual((p.returncode, s['kind']), (1, 'usage'))
        self.assertIn('no-such.sh', s['error'])
        p, s = self.run_driver([sys.executable, str(DRIVER), 'run', '--cmd', 'true', '--script', str(self.job('true\n'))])
        self.assertEqual(s['kind'], 'usage')
        self.assertEqual(self.state.requests, [], 'none of these reaches Google')

    def test_no_arguments_prints_the_short_guide(self):
        p = subprocess.run([sys.executable, str(DRIVER)], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        for word in ('run --for 8', 'SUMMARY', 'next', 'ask_human', 'blender.sh', '{START}'):
            self.assertIn(word, p.stdout)
        self.assertLess(len(p.stdout.encode()), 4000, 'the guide stays short')


if __name__ == '__main__':
    unittest.main()
