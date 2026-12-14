"""Colab reclaims a runtime in which no code ran through Colab for about 25 minutes, even while a job
keeps its GPU busy (2026-12-13: L4 and T4 went 21-26 minutes in, mid-render; code the runtime ran in
its own kernel did not help, code run through Colab's MCP endpoint did). So run and wait run `pass`
on their own runtime over MCP every few minutes. mock_colab.py reclaims idle runtimes the same way,
in seconds instead of minutes.

    python3 -m unittest discover -s tests -v
"""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_unattended import Unattended  # noqa: E402

IDLE = 3  # seconds without code run through MCP before the mock reclaims the runtime


class Keepalive(Unattended):
    def setUp(self):
        super().setUp()
        self.state.idle_reclaim = IDLE

    def long_job(self, seconds=3 * IDLE):
        return self.job(f'sleep {seconds}\necho made > "$OUT/result.txt"\n')

    def runs(self, name):
        return self.state.kernel_runs.get(name, 0)

    def test_without_keepalive_colab_reclaims_a_busy_runtime(self):
        # What happened before the fix: the job is busy, yet the runtime goes.
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '0'))
        self.assertNotEqual(s['state'], 'done', p.stdout)
        self.assertEqual(self.state.deleted_by[s['runtime']], 'colab-idle')
        self.assertFalse((self.root / 'out' / 'result.txt').exists())

    def test_run_keeps_its_runtime_alive(self):
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu')
        self.assertGreaterEqual(self.runs(s['runtime']), 4)  # the launch, then one a second or so

    def test_keepalive_goes_on_during_a_long_fetch(self):
        self.state.slow_files = 1.5  # four files: about 6 seconds of fetching, twice the idle limit
        script = self.job('for i in 1 2 3 4; do echo $i > "$OUT/f$i"; done\n')
        p, s = self.run_driver(self.run_args(script, '--keepalive', '1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual(sorted(x.name for x in (self.root / 'out').glob('f*')), ['f1', 'f2', 'f3', 'f4'])
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu')

    def test_wait_keeps_a_detached_runtime_alive(self):
        p, s = self.run_driver(self.run_args(self.long_job(), '--detach', '--keepalive', '1'))
        self.assertEqual(s['state'], 'running', p.stdout)
        self.assertIn('reclaim_after', s)
        self.assertIn('空闲收回', p.stdout)
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assert_no_live_runtimes()

    def test_wait_for_says_by_when_to_come_back(self):
        p, s = self.run_driver(self.run_args(self.long_job(6 * IDLE), '--detach', '--keepalive', '1'))
        p, w = self.drive('wait', s['job'], '--for', '0.03')
        self.assertEqual(w['state'], 'running', p.stdout)
        self.assertEqual(w['next'], s['next'] + ' --for 0.03')  # the next round comes back as fast
        self.assertIn('reclaim_after', w)
        self.assertGreaterEqual(w['reclaim_after'], s['reclaim_after'])

    def test_a_detached_job_nobody_waits_for_is_reclaimed(self):
        # The limit of the fix, documented in README: with no `wait` running, nothing runs code on
        # the runtime through Colab, so Colab takes it.
        p, s = self.run_driver(self.run_args(self.long_job(), '--detach', '--keepalive', '1'))
        self.wait_until(lambda: s['runtime'] not in self.state.runtimes, 30, 'idle reclaim')
        self.assertEqual(self.state.deleted_by[s['runtime']], 'colab-idle')

    def test_only_this_jobs_runtime_is_touched(self):
        other = 'runtimes/claude-d99999999-other1'  # another session's job on the same account
        with self.state.lock:
            self.state.runtimes[other] = {'name': other, 'runtimeSpec': {}, 'connectionInfo': {
                'url': f'{self.base}/rt/other1', 'token': 'proxy-other1', 'expireTime': '2099-01-01T00:00:00Z'}}
            self.state.kernel_activity[other] = time.time() + 3600  # not reclaimed during this test
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '1', '--parallel'))
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertEqual(self.runs(other), 0)
        self.assertIn(other, self.state.runtimes)

    def test_a_failed_ping_is_retried_not_fatal(self):
        def fail_one_ping():  # after the launch: one ping gets a 503 page, like a proxy hiccup
            self.wait_until(lambda: sum(self.state.kernel_runs.values()) >= 2, 30, 'first ping')
            self.state.mcp_fail = 1
        threading.Thread(target=fail_one_ping, daemon=True).start()
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '0.5'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertIn('保活失败', p.stdout)
