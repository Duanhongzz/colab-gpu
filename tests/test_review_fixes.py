"""Regression tests for the 2026-12-13 review (reviews/2026-12-13-code-review.md in the project):
one or more per finding, numbered as in the review. Runs against mock_colab.py.

    python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import socket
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
from test_colab_gpu import DRIVER, DriverTest  # noqa: E402
from test_unattended import FRAMES_JOB, Unattended  # noqa: E402

HERE = Path(__file__).resolve().parents[1]


def cut_off_server(body=b'x' * 1000, sent=10, chunked=False):
    """A server that promises `body` and hangs up after `sent` bytes: the client gets IncompleteRead."""
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(8)

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            conn.recv(65536)
            if chunked:  # read in blocks, a cut chunk raises IncompleteRead
                conn.sendall(b'HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n%x\r\n' % len(body) + body[:sent])
            else:
                conn.sendall(b'HTTP/1.1 200 OK\r\ncontent-length: %d\r\n\r\n' % len(body) + body[:sent])
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.getsockname()[1]}'


class InProcess(unittest.TestCase):
    """colab_gpu imported here, pointed at the mock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.server, self.state, self.base = mock_colab.serve(self.root)
        self.saved = (colab_gpu.API, colab_gpu.TOKEN_URI, dict(os.environ))
        colab_gpu.API, colab_gpu.TOKEN_URI = self.base, self.base + '/token'
        os.environ.update(COLAB_CLIENT_ID='1-id.apps.googleusercontent.com', COLAB_CLIENT_SECRET='GOCSPX-secret',
                          COLAB_REFRESH_TOKEN='good-refresh', COLAB_QUOTA_PROJECT='demo-project',
                          COLAB_GPU_STATE=str(self.root / 'state.json'))

    def tearDown(self):
        colab_gpu.API, colab_gpu.TOKEN_URI = self.saved[:2]
        os.environ.clear()
        os.environ.update(self.saved[2])
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def runtime(self, rid='claude-d99999999-abcdef'):
        name = 'runtimes/' + rid
        self.state.runtimes[name] = {'name': name, 'runtimeSpec': {}, 'connectionInfo': {
            'url': f'{self.base}/rt/{rid}', 'token': 'proxy-' + rid, 'expireTime': '2099-01-01T00:00:00Z'}}
        return colab_gpu.Runtime(colab_gpu.Colab(colab_gpu.Auth(quiet=True)), name)

    # 2: a body cut off halfway is a network error to retry, not a crash.
    def test_2_cut_off_body_is_a_network_error(self):
        srv, url = cut_off_server()
        try:
            with self.assertRaises(colab_gpu.Fail) as cm:
                colab_gpu.http('GET', url, retries=1)
            self.assertIn('IncompleteRead', str(cm.exception))
        finally:
            srv.close()

    # 2: the runtime's drive.py treats it the same way: retries, then reports failure.
    def test_2_drive_py_download_survives_a_cut_off_body(self):
        job = self.root / 'job'
        (job / 'ctl').mkdir(parents=True)
        (job / 'ctl' / 'token.json').write_text(json.dumps({'access_token': 'x'}))
        spec = importlib.util.spec_from_file_location('drive_under_test', HERE / 'jobs' / 'drive.py')
        drive = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drive)
        drive.CTL = str(job / 'ctl')
        drive.time = type('T', (), {'sleep': staticmethod(lambda s: None), 'time': staticmethod(time.time)})
        srv, url = cut_off_server(chunked=True)
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                ok = drive.download(url, 'fid', str(job / 'in' / 'big'), size=1000, tries=2)
        finally:
            srv.close()
        self.assertFalse(ok)
        self.assertIn('IncompleteRead', err.getvalue())
        self.assertFalse((job / 'in' / 'big').exists())

    # 2, 9: whatever escapes a command, run/estimate/wait still end with a SUMMARY line.
    def test_2_unexpected_error_still_prints_a_summary(self):
        def boom(_a):
            raise RuntimeError('surprise')
        saved = colab_gpu.cmd_wait
        colab_gpu.cmd_wait = boom
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                code = colab_gpu.main(['wait', 'claude-d1-aaaaaa'])
        finally:
            colab_gpu.cmd_wait = saved
        self.assertEqual(code, 1)
        last = out.getvalue().strip().splitlines()[-1]
        self.assertTrue(last.startswith('SUMMARY '), last)
        s = json.loads(last[8:])
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('error', 'infra', False))
        self.assertIn('surprise', s['error'])

    # 7, 18: a download that never completes leaves neither a short file nor a .part behind.
    def test_7_cut_off_download_leaves_no_short_file(self):
        rt = self.runtime()
        src = self.root / 'frame.png'
        src.write_bytes(os.urandom(100_000))
        dest = self.root / 'home' / 'frames' / '0001.png'
        self.state.truncate_files['frame.png'] = 99
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(colab_gpu.Fail):
            rt.download(str(src), dest, 100_000, tries=2)
        self.assertEqual(list(dest.parent.iterdir()), [])
        self.state.truncate_files.clear()
        rt.download(str(src), dest, 100_000)
        self.assertEqual(dest.read_bytes(), src.read_bytes())
        self.assertEqual(list(dest.parent.iterdir()), [dest])

    # 8: UNCONFIRMED names the command to run, and asks for the person.
    def test_8_unconfirmed_cleanup_says_what_to_run(self):
        guard = colab_gpu.Guard(None)
        guard.report = {'runtimes/claude-d5-abcdef': 'UNCONFIRMED'}
        summary = {'name': 't', 'state': 'done', 'out_dir': str(self.root / 'nowhere')}
        ledger = colab_gpu.Ledger(self.root / 'nowhere')
        with contextlib.redirect_stdout(io.StringIO()) as out:
            colab_gpu.finish(summary, None, ledger, guard, lambda s: True)
        s = json.loads(out.getvalue().strip().splitlines()[-1][8:])
        self.assertEqual((s['kind'], s['ask_human']), ('unconfirmed', True))
        self.assertIn('cancel claude-d5-abcdef', s['next'])
        self.assertTrue(s['next'].endswith(' ls'), s['next'])


class Pulls(Unattended):
    """1: staged Drive files are pulled once per runtime, not once per frame segment."""

    def big(self):
        path = self.root / 'big.mov'
        path.write_bytes(os.urandom(6_000_003))
        return path

    def test_1_frame_segments_pull_once(self):
        big = self.big()
        p, s = self.run_driver(self.run_args(self.frames_job(), '--put', str(big), '--frames', '1-12',
                                             '--first-frames', '2', '--segment-minutes', '0.005'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        status = json.loads((self.root / 'out' / 'ctl-status.json').read_text())
        self.assertGreater(len(status['segments']), 2)
        self.assertEqual(self.state.drive_media, ['big.mov'])
        self.assert_no_live_runtimes()

    def test_1_detached_segments_do_not_need_a_fresh_token(self):
        # After the first segment the token the runtime holds is dead, as an hour after `run --detach`.
        big = self.big()
        expire = ('[ "$FRAME_START" = 1 ] && echo \'{"api": "x", "access_token": "expired"}\' '
                  '> "$JOB/ctl/token.json"\n')
        p, s = self.run_driver(self.run_args(self.frames_job(extra=expire), '--put', str(big), '--frames', '1-6',
                                             '--first-frames', '2', '--segment-minutes', '0.001', '--detach'))
        self.assertEqual(s['state'], 'running', p.stdout)
        status = self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl' / 'status.json'
        self.wait_until(lambda: status.exists() and json.loads(status.read_text()).get('state') != 'running', 60,
                        'job end')
        self.assertEqual(json.loads(status.read_text())['state'], 'done', (status.parent.parent / 'job.log').read_text())
        p, w = self.drive('wait', s['job'])
        self.assertEqual((w['state'], w['frames']['missing']), ('done', '无'), p.stdout)
        self.assert_no_live_runtimes()


class Fetching(Unattended):
    def test_2_cut_off_output_download_is_retried(self):
        script = self.job('head -c 3000000 /dev/urandom > "$OUT/result.bin"\n')
        self.state.truncate_files['result.bin'] = 1
        p, s = self.run_driver(self.run_args(script))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertNotIn('Traceback', p.stderr)
        self.assertEqual((self.root / 'out' / 'result.bin').stat().st_size, 3_000_000)
        self.assertEqual(self.state.truncate_files['result.bin'], 0)
        self.assert_no_live_runtimes()

    def test_3_a_failed_fetch_between_segments_does_not_end_the_job(self):
        # Every try of frame 3 fails in the first round it is fetched; a later round brings it home.
        self.state.truncate_files['0003.png'] = 3
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.2), '--frames', '1-9', '--first-frames', '3',
                                             '--segment-minutes', '0.01', '--frame-files', 'frames/####.png'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('下一轮再取', p.stdout)
        self.assertEqual(s['frames']['missing'], '无')
        self.assertEqual((self.root / 'out' / 'frames' / '0003.png').read_text(), 'frame 3')
        self.assertEqual(self.ledger()['done'], [[1, 9]])
        self.assert_no_live_runtimes()

    def test_4_heartbeat_continues_during_a_long_fetch(self):
        # Fetching takes longer than the grace period; the agent must not delete the runtime meanwhile.
        script = self.job('for i in 1 2 3 4 5; do echo $i > "$OUT/f$i.txt"; done\n')
        self.state.slow_files = 1.5
        p, s = self.run_driver(self.run_args(script, '--grace-minutes', '0.05'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertEqual(sorted(x.name for x in (self.root / 'out').glob('f*.txt')),
                         [f'f{i}.txt' for i in range(1, 6)])
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu', 'the agent deleted it early')


class Agent(Unattended):
    def test_5_detached_error_says_to_wait_not_rerun(self):
        # Auto-detached (long --max-minutes); the agent then freezes, so following it fails.
        script = self.job('while [ ! -s "$JOB/ctl/agent.pid" ]; do sleep 0.1; done\n'
                          'kill -STOP $(cat "$JOB/ctl/agent.pid")\nsleep 60\n')
        p, s = self.run_driver(self.run_args(script, '--max-minutes', '300', '--stall-seconds', '3'))
        self.assertEqual(s['state'], 'error', p.stdout)
        self.assertIn(f'wait {s["job"]}', s['next'])
        self.assertIn(s['runtime'], self.state.runtimes, 'a detached job is not deleted on a driver error')
        self.assertEqual(s['ask_human'], False)
        subprocess.run([sys.executable, str(DRIVER), 'cancel', s['job']], env=self.env, capture_output=True, timeout=60)

    def test_6_crashed_agent_still_gives_the_runtime_back(self):
        # The job makes the agent's status file unwritable, so the agent dies on its next write.
        script = self.job('sleep 1\nfor i in $(seq 100); do mkdir "$JOB/ctl/status.json.tmp" 2>/dev/null && break; '
                          'sleep 0.05; done\nsleep 60\n')
        p, s = self.run_driver(self.run_args(script, '--detach', '--max-minutes', '0.1', '--keep-minutes', '0.05'))
        self.assertEqual(s['state'], 'running', p.stdout)
        self.wait_until(lambda: not self.state.runtimes, 60, 'self-delete after the crash')
        agent_log = (self.root / 'content' / 'claude-jobs' / s['job'] / 'ctl' / 'agent.log').read_text()
        self.assertIn('agent crashed: IsADirectoryError', agent_log)
        self.assertIn('self-delete accepted', agent_log)


class AgentExperience(Unattended):
    def test_9_bad_credentials_ask_for_the_person(self):
        self.env['COLAB_REFRESH_TOKEN'] = 'zz-secret-refresh-zz'
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual(p.returncode, 1)
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('error', 'credentials', True), p.stdout)
        self.assertIn('doctor --setup', s['next'])
        self.assertNotIn('zz-secret-refresh-zz', p.stdout + p.stderr)
        del self.env['COLAB_REFRESH_TOKEN']
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual((s['kind'], s['ask_human']), ('credentials', True), p.stdout)
        self.assertEqual(self.state.deleted, [])

    def test_9_other_outcomes_do_not(self):
        p, s = self.run_driver(self.run_args(self.job('exit 3\n')))
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('failed', 'job_failed', False))
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual((s['state'], s['ask_human']), ('done', False))
        self.assertNotIn('kind', s)
        p, s = self.run_driver(self.run_args(self.job('true\n'), '--max-minutes', '0'))
        self.assertEqual((s['state'], s['kind'], s['ask_human']), ('error', 'usage', False), p.stdout)
        self.state.fail.update({'L4', 'T4'})
        p, s = self.run_driver(self.run_args(self.job('true\n'), '--wait-gpu', '0'))
        self.assertEqual((s['kind'], s['ask_human']), ('no_gpu', False), p.stdout)
        self.assertIn('T4', s['hint'])
        self.assertIn(' run ', s['next'])  # the same command again

    def test_10_cancel_needs_a_name(self):
        p = subprocess.run([sys.executable, str(DRIVER), 'cancel'], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('job', p.stderr)

    def test_10_wait_without_a_name_leaves_other_sessions_alone(self):
        other = f'claude-d{int(time.time() / 60) + 60}-0ther0'
        self.state.runtimes['runtimes/' + other] = {'name': 'runtimes/' + other, 'runtimeSpec': {}}
        p, w = self.drive('wait')
        self.assertEqual((p.returncode, w['kind']), (1, 'usage'), p.stdout)
        self.assertIn('别的会话', w['error'])
        self.assertIn('runtimes/' + other, self.state.runtimes)
        p, s = self.run_driver(self.run_args(self.job('echo hi > "$OUT/x"\n'), '--detach'))
        p, w = self.drive('wait')
        self.assertEqual((p.returncode, w['state'], w['job']), (0, 'done', s['job']), p.stdout)
        self.assertEqual(list(self.state.runtimes), ['runtimes/' + other])

    def test_11_a_stray_that_cannot_be_deleted_does_not_stop_the_run(self):
        stray = f'runtimes/claude-d{int(time.time() / 60) - 30}-5tray0'
        self.state.runtimes[stray] = {'name': stray, 'runtimeSpec': {}}
        self.state.refuse_delete.add(stray)
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('清理遗留实例', p.stdout)
        self.assertEqual(list(self.state.runtimes), [stray])

    def test_12_launch_is_retried(self):
        self.state.mcp_fail = 1
        p, s = self.run_driver(self.run_args(self.job('echo ok > "$OUT/x"\n')))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('启动任务第 1 次失败', p.stdout)
        self.assertEqual(len(self.state.deleted), 1)
        self.assert_no_live_runtimes()

    def test_13_ls_json_and_times_with_a_zone(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 20\n'), '--detach'))
        self.assertIsNotNone(datetime.fromisoformat(s['reclaim_after']).tzinfo, s['reclaim_after'])
        other = f'claude-d{int(time.time() / 60) + 60}-0ther0'
        self.state.runtimes['runtimes/' + other] = {'name': 'runtimes/' + other, 'runtimeSpec': {}}
        p = subprocess.run([sys.executable, str(DRIVER), 'ls', '--json'], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rows = {r['job']: r for r in map(json.loads, p.stdout.splitlines())}
        self.assertEqual(set(rows), {s['job'], other})
        self.assertEqual((rows[s['job']]['mine'], rows[s['job']]['here']), (True, True))
        self.assertEqual(rows[s['job']]['spec'], 'L4/STANDARD')
        self.assertIn(rows[s['job']]['state'], ('starting', 'running'))
        self.assertIsNotNone(datetime.fromisoformat(rows[s['job']]['deadline']).tzinfo)
        self.assertEqual(rows[other]['here'], False)
        subprocess.run([sys.executable, str(DRIVER), 'cancel', s['job']], env=self.env, capture_output=True, timeout=60)


class SmallOnes(Unattended):
    def test_14_gpu_retries_do_not_fill_cleanup(self):
        self.state.fail.update({'L4'})
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual((p.returncode, s['spec']), (0, 'T4/STANDARD'), p.stdout)
        self.assertEqual(list(s['cleanup'].values()), ['deleted'])

    def test_15_estimate_next_drops_sample_written_with_equals(self):
        p, s = self.drive('estimate', '--name', 't', '--script', str(self.frames_job()),
                          '--to', str(self.root / 'out'), '--frames', '1-20', '--sample=2')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(' run ', s['next'])
        self.assertNotIn('--sample', s['next'])

    def test_16_start_up_counts_towards_auto_detach(self):
        p, s = self.run_driver(self.run_args(self.job('echo ok > "$OUT/x"\n'), '--max-minutes', '106'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout)
        self.assertIn('改用脱离模式', p.stdout)
        self.assert_no_live_runtimes()


if __name__ == '__main__':
    unittest.main()
