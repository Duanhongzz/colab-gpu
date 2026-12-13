"""Runs on the Colab runtime next to one job. Uploaded and started by colab_gpu.py.

It runs the job (or, with a frame range, the job once per segment of frames), records its state in
ctl/status.json, and gives the runtime back to Colab by itself when nobody will:

- the job runs longer than max_seconds: kill it (the driver then fetches and deletes);
- attached: no heartbeat from the driver for grace_seconds: kill the job and delete the runtime;
- detached: the job runs on without the driver; once it has ended, keep its outputs for
  keep_seconds after the last heartbeat (a `wait` sends them), then delete the runtime;
- hard_seconds pass, whatever the driver says: delete the runtime.

Colab reclaims a runtime whose kernel has run no code for about 25 minutes, however busy the job
keeps the GPU, so until it starts deleting the runtime it runs `pass` in this runtime's own kernel
every keepalive_seconds (see Keepalive).

Deleting asks the runtime's own management service first (what google.colab.runtime.unassign()
does: no token needed), then the Colab API with the short-lived access token that the driver
refreshes in ctl/token.json. Standard library only.
"""
import glob
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

STARTED = time.time()
JOB = sys.argv[1]
CTL = os.path.join(JOB, 'ctl')
CONFIG = json.load(open(os.path.join(CTL, 'config.json')))
TICK = CONFIG.get('tick_seconds', 10)
CURRENT = {'proc': None}  # the job's process, for the crash guard
KEEPALIVE = []  # the running Keepalive, stopped before any self-delete


def write_status(**fields):
    fields['agent_time'] = time.time()
    tmp = os.path.join(CTL, 'status.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(fields, f)
    os.replace(tmp, os.path.join(CTL, 'status.json'))


def note(msg):
    try:
        with open(os.path.join(CTL, 'agent.log'), 'a') as f:
            f.write(time.strftime('%H:%M:%S ') + msg + '\n')
    except OSError:  # a full disk must not stop the self-delete that comes after a note
        pass


def mtime(name):
    try:
        return os.path.getmtime(os.path.join(CTL, name))
    except OSError:
        return 0.0


def stop(proc):
    if proc is None or proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, 20), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            pass


def unassign():
    """The runtime's own management service, as google.colab.runtime.unassign() calls it."""
    addr = os.environ.get('TBE_RUNTIME_ADDR')
    if not addr:
        raise RuntimeError('no TBE_RUNTIME_ADDR')
    req = urllib.request.Request(f'http://{addr}/unassign', data=b'', method='POST')
    req.add_header('User-Agent', 'claude-colab-gpu-agent')
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f'unassign answered {r.status}')


def api_delete():
    token = json.load(open(os.path.join(CTL, 'token.json')))
    req = urllib.request.Request(f"{token['api']}/v1beta/{CONFIG['runtime']}?allowMissing=true", method='DELETE')
    req.add_header('Authorization', 'Bearer ' + token['access_token'])
    req.add_header('User-Agent', 'claude-colab-gpu-agent')
    if token.get('quota_project'):
        req.add_header('x-goog-user-project', token['quota_project'])
    urllib.request.urlopen(req, timeout=60).read()


def delete_runtime(reason):
    """Give the runtime back, and keep trying until something takes it.

    This is the last line of defence, so it never gives up: each round tries the local unassign
    service, then the API with whatever token the driver last left (re-read every time). The hard
    deadline in the runtime id lets a later sweep delete the runtime should every try fail.
    """
    note('self-delete: ' + reason)
    for k in KEEPALIVE:  # if every try fails, let Colab's own idle reclaim take the runtime too
        k.stop()
    attempt = 0
    while True:
        for how in (unassign, api_delete):
            try:
                how()
                note(f'self-delete accepted ({how.__name__})')
                return
            except Exception as exc:
                note(f'self-delete attempt {attempt + 1} failed ({how.__name__}): {type(exc).__name__}: {exc}')
        time.sleep(min(60, TICK * (attempt + 1)))
        attempt += 1


def kernel_files():
    """Connection files of the runtime's Jupyter kernels, newest first."""
    folder = os.environ.get('JUPYTER_RUNTIME_DIR') or os.path.expanduser('~/.local/share/jupyter/runtime')
    files = glob.glob(os.path.join(folder, 'kernel-*.json'))
    return sorted(files, key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0, reverse=True)


def start_kernel():
    """Ask the runtime's local Jupyter server for a kernel (it listens without a token)."""
    host = os.environ.get('COLAB_JUPYTER_IP', '127.0.0.1')
    port = os.environ.get('KMP_TARGET_PORT', '9000')
    req = urllib.request.Request(f'http://{host}:{port}/api/kernels', data=b'{"name": "python3"}', method='POST')
    req.add_header('Content-Type', 'application/json')
    urllib.request.urlopen(req, timeout=60).read()


def ping_kernel():
    """Run `pass` in one of this runtime's own kernels. Returns the connection file used."""
    import jupyter_client  # part of every Colab image
    if not kernel_files():
        start_kernel()
        time.sleep(5)
    errors = []
    for path in kernel_files()[:3]:
        kc = jupyter_client.BlockingKernelClient(connection_file=path)
        try:
            kc.load_connection_file()
            kc.start_channels()
            kc.wait_for_ready(timeout=30)
            msg_id = kc.execute('pass', silent=False, store_history=False)
            give_up = time.time() + 30
            while time.time() < give_up:
                reply = kc.get_shell_msg(timeout=30)
                if reply.get('parent_header', {}).get('msg_id') == msg_id:
                    return os.path.basename(path)
            raise RuntimeError('no execute_reply')
        except Exception as exc:  # noqa: BLE001 - try the next kernel
            errors.append(f'{os.path.basename(path)}: {type(exc).__name__}: {exc}')
        finally:
            try:
                kc.stop_channels()
            except Exception:
                pass
    raise RuntimeError('; '.join(errors) or 'no kernel')


class Keepalive:
    """Colab gives a runtime back when its kernels have run no code for about 25 minutes (measured
    2026-12-13: L4 and T4 both went at 23-26 minutes), whatever the GPU is doing: the job runs in a
    process of its own, and file transfers do not count. So while this agent lives, it runs `pass`
    in the runtime's own kernel every few minutes. It only ever touches this runtime, and the agent
    still gives the runtime back on its own schedule (max_seconds, keep_seconds, hard_seconds)."""

    def __init__(self, every):
        self.every = every
        self.info = {'every': every, 'last_ok': None, 'error': None, 'pings': 0}
        self.lock = threading.Lock()
        self.halt = threading.Event()

    def start(self):
        if self.every > 0:
            threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        failures = 0
        while not self.halt.is_set():
            try:
                used = ping_kernel()
                failures = 0
                with self.lock:
                    self.info.update(last_ok=time.time(), error=None, pings=self.info['pings'] + 1, kernel=used)
            except Exception as exc:  # noqa: BLE001 - reported in status.json; the driver pings instead
                failures += 1
                with self.lock:
                    self.info['error'] = f'{type(exc).__name__}: {exc}'[:300]
                if failures in (1, 10):
                    note(f'keep-alive failed: {type(exc).__name__}: {exc}')
            # After a failure, try again sooner: the runtime may be a few minutes from being reclaimed.
            self.halt.wait(self.every if not failures else min(self.every, 60))

    def stop(self):
        self.halt.set()

    def status(self):
        """For status.json. Nothing when switched off, as from an agent older than this, so the driver
        knows to run the code itself."""
        if self.every <= 0:
            return {}
        with self.lock:
            return {'keepalive': dict(self.info)}


class Segments:
    """The frames still to render, handed out a consecutive run at a time.

    The first run is short so the time per frame is known early; later runs are sized to take about
    target_seconds each, so each one ends (and its frames can be fetched) every few minutes.
    """

    def __init__(self, spec):
        self.todo = sorted({f for s, e in spec['todo'] for f in range(s, e + 1)})
        self.first = max(1, int(spec.get('first', 5)))
        self.target = spec.get('target_seconds', 600)
        self.per_frame = spec.get('per_frame')  # seconds, measured; includes each run's start-up

    def next(self):
        if not self.todo:
            return None
        n = self.first if not self.per_frame else max(1, min(1000, int(self.target / self.per_frame)))
        start = end = self.todo[0]
        taken = 1
        while taken < n and taken < len(self.todo) and self.todo[taken] == end + 1:
            end += 1
            taken += 1
        del self.todo[:taken]
        return start, end

    def done(self, start, end, seconds):
        self.per_frame = max(0.01, seconds / (end - start + 1))

    def put_back(self, start, end):
        self.todo = sorted(set(self.todo) | set(range(start, end + 1)))


def main():
    started = STARTED
    env = dict(os.environ, **CONFIG.get('env', {}))
    env.update(JOB=JOB, IN=os.path.join(JOB, 'in'), OUT=os.path.join(JOB, 'out'), LIB=os.path.join(JOB, 'lib'),
               PYTHONUNBUFFERED='1')
    os.makedirs(env['OUT'], exist_ok=True)
    log = open(os.path.join(JOB, 'job.log'), 'ab', buffering=0)
    frames = Segments(CONFIG['frames']) if CONFIG.get('frames') else None
    detached = CONFIG.get('detached', False)
    state, exit_code, ended = 'running', None, None
    proc, seg, segments, retried = None, None, [], set()
    keepalive = Keepalive(CONFIG.get('keepalive_seconds', 240))
    KEEPALIVE.append(keepalive)
    keepalive.start()

    def launch():
        nonlocal proc, seg
        cmd, seg_env = CONFIG['cmd'], dict(env)
        if frames:
            nxt = frames.next()
            if nxt is None:
                return False
            s, e = nxt
            cmd = cmd.replace('{START}', str(s)).replace('{END}', str(e))
            seg_env.update(FRAME_START=str(s), FRAME_END=str(e))
            seg = {'start': s, 'end': e, 'state': 'running', 'began': time.time()}
            segments.append(seg)
            log.write(f'\n== 帧 {s}-{e}\n'.encode())
        proc = subprocess.Popen(['bash', '-c', cmd], cwd=JOB, env=seg_env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        CURRENT['proc'] = proc
        note(f'job started pid={proc.pid}' + (f' frames {seg["start"]}-{seg["end"]}' if frames else ''))
        return True

    launch()
    while True:
        now = time.time()
        if state == 'running':
            code = proc.poll()
            over = now - started > CONFIG['max_seconds']
            if over and code is None:
                stop(proc)
                state, exit_code, ended = CONFIG.get('limit_state', 'timeout'), proc.poll(), time.time()
                note(f'job killed: over max_seconds ({state})')
            elif os.path.exists(os.path.join(CTL, 'stop')):
                stop(proc)
                state, exit_code, ended = 'stopped', proc.poll(), time.time()
                note('job stopped on request')
            elif code is not None:
                if frames and code == 0:
                    seg.update(state='done', ended=now, exit_code=0)
                    frames.done(seg['start'], seg['end'], now - seg['began'])
                elif frames and (seg['start'], seg['end']) not in retried:
                    # One retry per segment: a flaky download or a driver hiccup should not end the job.
                    seg.update(state='retried', ended=now, exit_code=code)
                    retried.add((seg['start'], seg['end']))
                    frames.put_back(seg['start'], seg['end'])
                    note(f'frames {seg["start"]}-{seg["end"]} ended with {code}; trying once more')
                else:
                    if seg:
                        seg.update(state='failed', ended=now, exit_code=code)
                    state, exit_code, ended = ('done' if code == 0 else 'failed'), code, now
                    note(f'job ended with {code}')
                if state == 'running' and over and frames and frames.todo:
                    state, exit_code, ended = CONFIG.get('limit_state', 'timeout'), None, now
                    note(f'time is up between segments ({state})')
                elif state == 'running' and not (frames and launch()):
                    state, exit_code, ended = 'done', 0, now
                    note('all frames done' if frames else 'job ended with 0')
            if state != 'running' and seg and seg['state'] == 'running':
                seg.update(state=state, ended=ended, exit_code=exit_code)
        beat = max(mtime('heartbeat'), started)
        quiet = now - beat
        write_status(state=state, exit_code=exit_code, started=started, ended=ended, heartbeat_age=round(quiet, 1),
                     detached=detached, segments=segments, **keepalive.status())
        if not detached and quiet > CONFIG['grace_seconds']:
            stop(proc)
            write_status(state='orphaned' if state == 'running' else state, exit_code=proc.poll(),
                         started=started, ended=ended or time.time(), heartbeat_age=round(quiet, 1),
                         detached=detached, segments=segments, **keepalive.status())
            delete_runtime(f'no heartbeat for {quiet:.0f}s')
            return
        if detached and state != 'running' and now - max(ended, beat) > CONFIG.get('keep_seconds', 1800):
            delete_runtime(f'job {state}; nobody fetched the outputs within keep_seconds')
            return
        if now - started > CONFIG['hard_seconds']:
            stop(proc)
            delete_runtime('hard deadline passed')
            return
        time.sleep(TICK)


def crashed(exc):
    """The agent itself failed (a full disk, a bad config...). Nobody may be watching a detached job,
    so keep the last line of defence: let the job run to the hard deadline, as it would have, then
    stop it and give the runtime back. Never earlier, so a crash costs no outputs a wait could fetch."""
    note(f'agent crashed: {type(exc).__name__}: {exc}')
    time.sleep(max(0, STARTED + CONFIG.get('hard_seconds', 12 * 3600) - time.time()))
    try:
        stop(CURRENT['proc'])
    except Exception:
        pass
    delete_runtime('agent crashed; hard deadline passed')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - see crashed()
        crashed(exc)
