"""Colab reclaims a runtime whose kernels ran no code for about 25 minutes, even while a job keeps its
GPU busy (2026-12-13: L4 and T4 both went 23-26 minutes in, mid-render). The agent on the runtime
runs code in the runtime's own kernel every few minutes; the driver does it over MCP when the agent
cannot. mock_colab.py reclaims idle runtimes the same way, seconds instead of minutes.

    python3 -m unittest discover -s tests -v
"""
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_colab_gpu import DRIVER  # noqa: E402
from test_unattended import Unattended  # noqa: E402

IDLE = 3  # seconds without code in a kernel before the mock reclaims the runtime


class Keepalive(Unattended):
    def setUp(self):
        super().setUp()
        self.state.idle_reclaim = IDLE

    def long_job(self, seconds=3 * IDLE):
        return self.job(f'sleep {seconds}\necho made > "$OUT/result.txt"\n')

    def runs(self, name):
        return self.state.kernel_runs.get(name, {'agent': 0, 'mcp': 0})

    def test_without_keepalive_colab_reclaims_a_busy_runtime(self):
        # What happened before the fix: the job is busy, yet the runtime goes once the kernel is idle.
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '0'))
        self.assertNotEqual(s['state'], 'done', p.stdout)
        self.assertEqual(self.state.deleted_by[s['runtime']], 'colab-idle')
        self.assertFalse((self.root / 'out' / 'result.txt').exists())

    def test_agent_keeps_the_kernel_busy_while_the_job_runs(self):
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu')
        runs = self.runs(s['runtime'])
        self.assertGreaterEqual(runs['agent'], 3, runs)
        self.assertEqual(runs['mcp'], 1, 'only the launch should go over MCP while the agent pings')
        self.assertNotIn('保活', p.stdout)

    def test_detached_job_survives_with_nobody_watching(self):
        p, s = self.run_driver(self.run_args(self.long_job(), '--detach', '--keepalive', '1'))
        self.assertEqual(s['state'], 'running', p.stdout)
        time.sleep(3 * IDLE)  # no driver at all: only the agent keeps the runtime
        self.assertIn(s['runtime'], self.state.runtimes, 'the detached runtime was reclaimed as idle')
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assert_no_live_runtimes()

    def test_detached_outputs_wait_for_pickup_past_the_idle_limit(self):
        p, s = self.run_driver(self.run_args(self.job('echo made > "$OUT/result.txt"\n'), '--detach',
                                             '--keepalive', '1', '--keep-minutes', '1'))
        self.wait_until(lambda: (self.root / 'content' / 'claude-jobs' / s['job'] / 'out' / 'result.txt').exists(),
                        30, 'job end')
        time.sleep(2 * IDLE)
        self.assertIn(s['runtime'], self.state.runtimes, 'finished outputs were lost to the idle reclaim')
        p, w = self.drive('wait', s['job'])
        self.assertEqual(w['state'], 'done', p.stdout)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')

    def test_driver_pings_over_mcp_when_the_agent_cannot(self):
        self.state.no_kernel_client = True  # the agent's ping fails: no jupyter_client on the runtime
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '1'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        runs = self.runs(s['runtime'])
        self.assertEqual(runs['agent'], 0)
        self.assertGreaterEqual(runs['mcp'], 3, runs)
        self.assertIn('保活没在工作', p.stdout)
        agent_log = (self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl' / 'agent.log').read_text()
        self.assertIn('keep-alive failed', agent_log)

    def test_only_this_jobs_runtime_is_touched(self):
        other = 'runtimes/claude-d99999999-other1'  # another session's job on the same account
        with self.state.lock:
            self.state.runtimes[other] = {'name': other, 'runtimeSpec': {}, 'connectionInfo': {
                'url': f'{self.base}/rt/other1', 'token': 'proxy-other1', 'expireTime': '2099-01-01T00:00:00Z'}}
            self.state.kernel_activity[other] = time.time() + 3600  # not reclaimed during this test
        self.state.no_kernel_client = True  # the driver's fallback too, not just the agent
        p, s = self.run_driver(self.run_args(self.long_job(), '--keepalive', '1', '--parallel'))
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertEqual(self.runs(other), {'agent': 0, 'mcp': 0})
        self.assertIn(other, self.state.runtimes)

    def test_pings_stop_once_the_runtime_gives_itself_back(self):
        # The driver dies; the agent's self-delete fails every way it can. Its pings stop, so Colab's
        # idle reclaim takes the runtime instead of it running to the hard deadline.
        self.state.reject_unassign = True
        proc = subprocess.Popen(self.run_args(self.job('sleep 60\n'), '--keepalive', '1', '--grace-minutes', '0.03'),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait_until(lambda: self.state.runtimes, 30, 'runtime')
        name = next(iter(self.state.runtimes))
        self.state.refuse_delete.add(name)
        self.wait_until(lambda: self.runs(name)['agent'] >= 2, 30, 'agent pings')
        proc.send_signal(signal.SIGKILL)
        proc.communicate(timeout=30)
        self.wait_until(lambda: name not in self.state.runtimes, 30, 'reclaim')
        self.assertEqual(self.state.deleted_by[name], 'colab-idle')

    def test_wait_on_a_job_from_an_older_agent_pings_over_mcp(self):
        # A detached job started before this fix: its agent does not ping (no `keepalive` in its
        # status), so `wait` runs the code over MCP instead, on the job's own runtime.
        self.state.idle_reclaim = None
        p, s = self.run_driver(self.run_args(self.long_job(4 * IDLE), '--detach', '--keepalive', '0'))
        self.assertEqual(s['state'], 'running', p.stdout)
        ctl = self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl'
        self.wait_until(lambda: (ctl / 'status.json').exists(), 30, 'the agent to read its config')
        config = ctl / 'config.json'
        data = json.loads(config.read_text())
        data['keepalive_seconds'] = 1
        config.write_text(json.dumps(data))
        self.state.idle_reclaim = IDLE
        with self.state.lock:
            self.state.kernel_activity[s['runtime']] = time.time()
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertGreaterEqual(self.runs(s['runtime'])['mcp'], 3, self.runs(s['runtime']))
        self.assertIn('旧版', p.stdout)
        self.assertEqual(self.runs(s['runtime'])['agent'], 0)
