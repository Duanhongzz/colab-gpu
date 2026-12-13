"""End-to-end tests of colab_gpu.py against mock_colab.py. Every exit path must give the runtime back.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab_gpu  # noqa: E402
import mock_colab  # noqa: E402

DRIVER = Path(__file__).resolve().parents[1] / 'colab_gpu.py'


class DriverTest(unittest.TestCase):
    fail_accelerators = ()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.server, self.state, self.base = mock_colab.serve(self.root, self.fail_accelerators)
        self.env = dict(os.environ, COLAB_GPU_API=self.base, COLAB_GPU_TOKEN_URI=self.base + '/token',
                        COLAB_GPU_DRIVE=self.base,
                        COLAB_GPU_REMOTE_ROOT=str(self.root / 'content' / 'claude-jobs'),
                        COLAB_CLIENT_ID='1-id.apps.googleusercontent.com', COLAB_CLIENT_SECRET='GOCSPX-secret', COLAB_REFRESH_TOKEN='good-refresh',
                        COLAB_QUOTA_PROJECT='demo-project', COLAB_GPU_STATE=str(self.root / 'state.json'))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        subprocess.run(['pkill', '-f', str(self.root)], check=False)
        self.tmp.cleanup()

    def job(self, text):
        path = self.root / 'job.sh'
        path.write_text(text)
        return path

    def run_args(self, script, *extra):
        return [sys.executable, str(DRIVER), 'run', '--name', 't', '--script', str(script),
                '--to', str(self.root / 'out'), '--poll', '0.5', '--report', '1', '--tick', '0.5', *extra]

    def run_driver(self, args, timeout=90):
        p = subprocess.run(args, env=self.env, capture_output=True, text=True, timeout=timeout)
        summary = next((json.loads(line[8:]) for line in p.stdout.splitlines() if line.startswith('SUMMARY ')), None)
        return p, summary

    def assert_no_live_runtimes(self):
        self.assertEqual(self.state.runtimes, {}, 'a runtime was left running')


class HappyPath(DriverTest):
    def test_outputs_come_back_and_runtime_is_deleted(self):
        script = self.job('echo "gpu job $1"\nmkdir -p "$OUT/frames"\nprintf png > "$OUT/frames/0001.png"\n'
                          'head -c 70000000 /dev/zero > "$OUT/big.bin"\necho "$GREETING" > "$OUT/env.txt"\n'
                          'cat "$IN/data/in.txt" >> "$OUT/env.txt"\nstat -c %s "$IN/data/big.in" >> "$OUT/env.txt"\n'
                          'cmp "$IN/data/big.in" "$JOB/../../../data/big.in" && echo same >> "$OUT/env.txt"\n')
        data = self.root / 'data'
        data.mkdir()
        (data / 'in.txt').write_text('uploaded\n')
        (data / 'big.in').write_bytes(os.urandom(70_000_001))  # nine upload chunks
        p, s = self.run_driver(self.run_args(script, '--put', f'{data}:data', '--env', 'GREETING=hello',
                                             '--drive-put-mb', '0', '--', 'one'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(s['state'], 'done')
        self.assertEqual(s['spec'], 'L4/STANDARD')
        out = self.root / 'out'
        self.assertEqual((out / 'frames' / '0001.png').read_text(), 'png')
        self.assertEqual((out / 'big.bin').stat().st_size, 70000000)
        self.assertEqual((out / 'env.txt').read_text(), 'hello\nuploaded\n70000001\nsame\n')
        self.assertIn('gpu job one', (out / 'job.log').read_text())
        self.assertEqual(list(s['cleanup'].values()), ['deleted'])
        self.assert_no_live_runtimes()
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu')

    def test_get_filters_outputs(self):
        script = self.job('mkdir -p "$OUT/frames"; echo a > "$OUT/frames/1.png"; echo b > "$OUT/film.mp4"\n')
        p, s = self.run_driver(self.run_args(script, '--get', '*.mp4'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([Path(x).name for x in s['outputs']], ['film.mp4'])
        self.assert_no_live_runtimes()


class Failures(DriverTest):
    def test_failing_job_still_deletes(self):
        p, s = self.run_driver(self.run_args(self.job('echo boom >&2\nexit 3\n')))
        self.assertEqual(p.returncode, 1)
        self.assertEqual((s['state'], s['exit_code']), ('failed', 3))
        self.assertIn('boom', (self.root / 'out' / 'job.log').read_text())
        self.assert_no_live_runtimes()

    def test_time_limit_kills_job_and_deletes(self):
        p, s = self.run_driver(self.run_args(self.job('sleep 120\n'), '--max-minutes', '0.05'))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(s['state'], 'timeout')
        self.assert_no_live_runtimes()

    def test_sigterm_deletes(self):
        proc = subprocess.Popen(self.run_args(self.job('echo started\nsleep 120\n')), env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait_for_job(proc)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 130, out)
        self.assertIn('interrupted-SIGTERM', out)
        self.assert_no_live_runtimes()

    def test_sigkill_runtime_deletes_itself(self):
        proc = subprocess.Popen(self.run_args(self.job('echo started\nsleep 120\n'), '--grace-minutes', '0.1'),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait_for_job(proc)
        proc.kill()  # the driver gets no chance to clean up, like a reclaimed container
        proc.wait()
        proc.stdout.close()
        name = next(iter(self.state.runtimes))
        for _ in range(60):
            if not self.state.runtimes:
                break
            time.sleep(0.5)
        self.assert_no_live_runtimes()
        self.assertEqual(self.state.deleted_by[name], 'unassign')  # no token needed
        job = self.root / 'content' / 'claude-jobs' / name.split('/')[1]
        self.assertEqual(json.loads((job / 'ctl' / 'status.json').read_text())['state'], 'orphaned')
        self.assertIn('self-delete accepted', (job / 'ctl' / 'agent.log').read_text())

    def test_bad_refresh_token_creates_nothing(self):
        self.env['COLAB_REFRESH_TOKEN'] = 'zz-secret-refresh-zz'
        p, s = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual(p.returncode, 1)
        self.assertIn('invalid_grant', p.stdout)
        self.assertNotIn('zz-secret-refresh-zz', p.stdout + p.stderr)
        self.assertEqual(self.state.deleted, [])
        self.assert_no_live_runtimes()

    def test_secret_pasted_from_playground_request_still_works(self):
        # The Playground request line runs on: client_secret=GOCSPX-…&scope=&grant_type=authorization_code
        self.env['COLAB_CLIENT_SECRET'] = ' GOCSPX-secret&scope=&grant_type=authorization_code\n'
        p = subprocess.run([sys.executable, str(DRIVER), 'doctor'], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('截掉了 & 之后', p.stdout)
        self.assertNotIn('GOCSPX-secret', p.stdout + p.stderr)

    def test_access_token_in_place_of_refresh_token_is_explained(self):
        self.env['COLAB_REFRESH_TOKEN'] = 'ya29.zz-secret-access-zz'
        p = subprocess.run([sys.executable, str(DRIVER), 'doctor'], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn('refresh_token', p.stdout)
        self.assertNotIn('zz-secret-access-zz', p.stdout + p.stderr)
        self.assertEqual(self.state.runtimes, {})

    def test_missing_env_is_explained(self):
        del self.env['COLAB_REFRESH_TOKEN']
        p, _ = self.run_driver(self.run_args(self.job('true\n')))
        self.assertEqual(p.returncode, 1)
        self.assertIn('COLAB_REFRESH_TOKEN', p.stdout)

    def test_self_delete_keeps_trying_until_the_api_takes_it(self):
        # The agent used to give up after 6 tries; now it keeps going and re-reads token.json each time.
        proc = subprocess.Popen(self.run_args(self.job('echo started\nsleep 120\n'), '--grace-minutes', '0.05',
                                              '--tick', '0.2'),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait_for_job(proc)
        proc.kill()
        proc.wait()
        proc.stdout.close()
        self.state.reject_tokens = True  # every access token is now refused, as if it had expired
        self.state.reject_unassign = True  # and the runtime's own unassign service is not there
        name = next(iter(self.state.runtimes))
        agent_log = self.root / 'content' / 'claude-jobs' / name.split('/')[1] / 'ctl' / 'agent.log'
        for _ in range(240):
            if agent_log.exists() and 'self-delete attempt 8 failed' in agent_log.read_text():
                break
            time.sleep(0.25)
        else:
            self.fail('agent stopped retrying: ' + (agent_log.read_text() if agent_log.exists() else 'no log'))
        self.assertIn(name, self.state.runtimes)
        self.state.reject_tokens = False
        for _ in range(120):
            if not self.state.runtimes:
                break
            time.sleep(0.25)
        self.assert_no_live_runtimes()
        self.assertEqual(self.state.deleted_by[name], 'claude-colab-gpu-agent')
        self.assertIn('self-delete accepted', agent_log.read_text())

    def test_grace_is_capped(self):
        p, _ = self.run_driver(self.run_args(self.job('true\n'), '--grace-minutes', '50'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('--grace-minutes', p.stdout)
        self.assertEqual(self.state.runtimes, {})
        self.assertEqual(self.state.deleted, [])

    def test_lost_chunk_response_does_not_corrupt_upload(self):
        # The runtime writes chunk 2 but the answer never arrives. Resending only that chunk would
        # append it twice; the whole file must be sent again and arrive intact.
        self.state.drop_chunk = 2
        data = self.root / 'big.in'
        data.write_bytes(os.urandom(3 * colab_gpu.CHUNK + 5))
        script = self.job('stat -c %s "$IN/big.in" > "$OUT/size"\n'
                          'cmp "$IN/big.in" "$JOB/../../../big.in" && echo same >> "$OUT/size"\n')
        p, s = self.run_driver(self.run_args(script, '--put', str(data), '--drive-put-mb', '0'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.dropped, 1)
        self.assertIn('整个文件重传', p.stdout)
        self.assertEqual((self.root / 'out' / 'size').read_text(), f'{3 * colab_gpu.CHUNK + 5}\nsame\n')
        self.assert_no_live_runtimes()

    def wait_for_job(self, proc):
        for _ in range(120):
            if list((self.root / 'content' / 'claude-jobs').glob('*/ctl/status.json')):
                return
            time.sleep(0.25)
        proc.kill()
        self.fail('job never started: ' + proc.communicate()[0])


class ViaDrive(DriverTest):
    """Big --put files go to Drive before the runtime exists, and the runtime pulls them from there."""

    BIG = 6_000_001

    def inputs(self):
        data = self.root / 'scene'
        (data / 'tex').mkdir(parents=True)
        (data / 'scene.py').write_text('print(1)\n')
        (data / 'tex' / 'wood.png').write_bytes(os.urandom(self.BIG))
        (data / '__pycache__').mkdir()
        (data / '__pycache__' / 'x.pyc').write_bytes(b'skip me')
        single = self.root / 'assets.zip'
        single.write_bytes(os.urandom(self.BIG + 1))
        small = self.root / 'notes.txt'
        small.write_text('small\n')
        return data, single, small

    def checks_job(self):
        return self.job('cd "$IN"; find . -type f | sort > "$OUT/files"\n'
                        'cmp my/scene/tex/wood.png "$JOB/../../../scene/tex/wood.png" && echo same >> "$OUT/files"\n'
                        'cmp sub/assets.zip "$JOB/../../../assets.zip" && echo same >> "$OUT/files"\n')

    def test_big_puts_travel_through_drive(self):
        data, single, small = self.inputs()
        p, s = self.run_driver(self.run_args(self.checks_job(), '--put', f'{data}:my/scene',
                                             '--put', f'{single}:sub/assets.zip', '--put', str(small)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'files').read_text(),
                         './my/scene/scene.py\n./my/scene/tex/wood.png\n./notes.txt\n./sub/assets.zip\nsame\nsame\n')
        self.assertEqual(s['via_drive'], ['scene.tar', 'assets.zip'])
        self.assertEqual(sorted(self.state.drive_media), ['assets.zip', 'scene.tar'])
        self.assertLess(self.state.direct_bytes, 1_000_000, 'big files went over the slow path')
        self.assertIn('MB/秒', p.stdout)
        tree = mock_colab.drive_tree(self.state)
        self.assertEqual(sorted(tree), ['colab-gpu', 'colab-gpu/cache', 'colab-gpu/tmp'], 'staged files left behind')
        self.assert_no_live_runtimes()

    def test_drive_is_staged_before_the_runtime_exists(self):
        data, _, _ = self.inputs()
        self.state.fail = {'L4', 'T4'}  # no GPU: the run ends before a runtime is ever made
        p, s = self.run_driver(self.run_args(self.checks_job(), '--put', f'{data}:my/scene', '--wait-gpu', '0'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('Drive：', p.stdout)
        self.assertEqual(sorted(mock_colab.drive_tree(self.state)), ['colab-gpu', 'colab-gpu/cache', 'colab-gpu/tmp'])

    def test_failing_job_still_cleans_drive(self):
        _, single, _ = self.inputs()
        p, s = self.run_driver(self.run_args(self.job('exit 4\n'), '--put', str(single)))
        self.assertEqual((s['state'], s['exit_code']), ('failed', 4))
        self.assertEqual(sorted(mock_colab.drive_tree(self.state)), ['colab-gpu', 'colab-gpu/cache', 'colab-gpu/tmp'])
        self.assert_no_live_runtimes()

    def test_upload_resumes_after_a_lost_response(self):
        big = self.root / 'big.mov'
        big.write_bytes(os.urandom(70_000_007))  # three 32 MB pieces
        self.state.drive_drop_puts = 1
        p, s = self.run_driver(self.run_args(self.job('cmp "$IN/big.mov" "$JOB/../../../big.mov"\n'),
                                             '--put', str(big)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.drive_drop_puts, 0)
        self.assertEqual(s['via_drive'], ['big.mov'])

    def test_pull_retries_a_failed_download(self):
        _, single, _ = self.inputs()
        self.state.drive_fail_media = 2
        p, s = self.run_driver(self.run_args(self.job('cmp "$IN/assets.zip" "$JOB/../../../assets.zip"\n'),
                                             '--put', str(single)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.drive_media, ['assets.zip'] * 3)

    def test_disabled_drive_falls_back_to_direct_upload(self):
        _, single, _ = self.inputs()
        self.state.drive_disabled = True
        p, s = self.run_driver(self.run_args(self.job('cmp "$IN/assets.zip" "$JOB/../../../assets.zip"\n'
                                                      'test ! -e "$JOB/ctl/drive.json"\n'), '--put', str(single)))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('启用 Google Drive API', p.stdout)
        self.assertNotIn('via_drive', s)
        self.assertGreater(self.state.direct_bytes, self.BIG)
        self.assert_no_live_runtimes()

    def test_runtime_gets_the_cache_folder(self):
        p, s = self.run_driver(self.run_args(self.job('cp "$JOB/ctl/drive.json" "$OUT/"\n')))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        cfg = json.loads((self.root / 'out' / 'drive.json').read_text())
        self.assertEqual(cfg['cache'], mock_colab.drive_tree(self.state)['colab-gpu/cache']['id'])
        self.assertEqual(cfg['pull'], [])
        self.assertNotIn('access_token', json.dumps(cfg))

    def test_sweep_deletes_expired_staging_only(self):
        drive = self.state
        now_min = int(time.time() / 60)
        ids = {}
        for name, parent in (('colab-gpu', 'root'), ('tmp', 'colab-gpu'), (f'claude-d{now_min - 30}-aaaaaa', 'tmp'),
                             (f'claude-d{now_min + 60}-bbbbbb', 'tmp')):
            ids[name] = 'id-' + name
            drive.drive[ids[name]] = {'data': b'', 'meta': {
                'id': ids[name], 'name': name, 'parents': [ids.get(parent, parent)], 'createdTime': str(len(ids)),
                'mimeType': 'application/vnd.google-apps.folder'}}
        p = subprocess.run([sys.executable, str(DRIVER), 'sweep'], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        left = sorted(mock_colab.drive_tree(self.state))
        self.assertNotIn(f'colab-gpu/tmp/claude-d{now_min - 30}-aaaaaa', left)
        self.assertIn(f'colab-gpu/tmp/claude-d{now_min + 60}-bbbbbb', left)


class Fallback(DriverTest):
    fail_accelerators = ('L4',)

    def test_falls_back_to_next_gpu(self):
        p, s = self.run_driver(self.run_args(self.job('echo ok\n'), '--gpu', 'L4,T4'))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(s['spec'], 'T4/STANDARD')
        self.assertIn('L4/STANDARD 现在拿不到', p.stdout)
        self.assert_no_live_runtimes()

    def test_ineligible_gpu_is_refused_before_creating(self):
        p, _ = self.run_driver(self.run_args(self.job('echo ok\n'), '--gpu', 'A100'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('没有可用的 A100', p.stdout)
        self.assertEqual(self.state.deleted, [])


class Sweep(DriverTest):
    def test_sweep_only_touches_expired_runtimes_of_this_tool(self):
        now_min = int(time.time() / 60)
        for rid in (f'claude-d{now_min - 30}-aaaaaa', f'claude-d{now_min + 60}-bbbbbb', 'users-own-notebook'):
            self.state.runtimes['runtimes/' + rid] = {'name': 'runtimes/' + rid, 'runtimeSpec': {}}
        p = subprocess.run([sys.executable, str(DRIVER), 'sweep'], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.deleted, [f'runtimes/claude-d{now_min - 30}-aaaaaa'])
        self.assertEqual(len(self.state.runtimes), 2)

    def test_doctor(self):
        p = subprocess.run([sys.executable, str(DRIVER), 'doctor'], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('SUBSCRIPTION_TIER_PRO', p.stdout)
        self.assertIn('L4/STANDARD', p.stdout)
        self.assertNotIn('mock-access', p.stdout)
        self.assertIn('Drive 可用', p.stdout)


class TokenRefresh(unittest.TestCase):
    """The heartbeat asks for a token that outlives the grace period, not just the next 5 minutes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server, self.state, base = mock_colab.serve(self.tmp.name)
        self.saved = colab_gpu.TOKEN_URI, dict(os.environ)
        colab_gpu.TOKEN_URI = base + '/token'
        os.environ.update(COLAB_CLIENT_ID='1-id.apps.googleusercontent.com', COLAB_CLIENT_SECRET='GOCSPX-secret',
                          COLAB_REFRESH_TOKEN='good-refresh', COLAB_QUOTA_PROJECT='demo-project')

    def tearDown(self):
        colab_gpu.TOKEN_URI = self.saved[0]
        os.environ.clear()
        os.environ.update(self.saved[1])
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_min_valid_forces_refresh(self):
        auth = colab_gpu.Auth()
        auth.token()
        self.assertEqual(self.state.token_requests, 1)
        auth.expiry = time.time() + 600  # 10 minutes left, as 50 minutes into a long render
        auth.token()
        self.assertEqual(self.state.token_requests, 1, 'more than 5 minutes left: no refresh needed')
        auth.token(min_valid=10 * 60 + 300)  # grace 10 min + 5 min of retries
        self.assertEqual(self.state.token_requests, 2)
        self.assertGreater(auth.expiry - time.time(), 10 * 60 + 300)
        auth.token(min_valid=10 * 60 + 300)
        self.assertEqual(self.state.token_requests, 2, 'a fresh token is reused')

    def test_max_grace_leaves_room_in_an_hour_token(self):
        self.assertLess(colab_gpu.MAX_GRACE_MINUTES * 60 + 300, 3599)


if __name__ == '__main__':
    unittest.main()
