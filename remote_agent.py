"""Runs on the Colab runtime next to one job. Uploaded and started by colab_gpu.py.

It runs the job (or, with a frame range, the job once per segment of frames), records its state in
ctl/status.json, and gives the runtime back to Colab by itself when nobody will:

- the job runs longer than max_seconds: kill it (the driver then fetches and deletes);
- attached: no heartbeat from the driver for grace_seconds: kill the job and delete the runtime;
- detached: the job runs on without the driver; once it has ended, keep its outputs for
  keep_seconds after the last heartbeat (a `wait` sends them), then delete the runtime;
- hard_seconds pass, whatever the driver says: delete the runtime.

Deleting asks the runtime's own management service first (what google.colab.runtime.unassign()
does: no token needed), then the Colab API with the short-lived access token that the driver
refreshes in ctl/token.json. Standard library only.
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

STARTED = time.time()
JOB = sys.argv[1]
CTL = os.path.join(JOB, 'ctl')
CONFIG = json.load(open(os.path.join(CTL, 'config.json')))
TICK = CONFIG.get('tick_seconds', 10)
CURRENT = {'proc': None}  # the job's process, for the crash guard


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
                     detached=detached, segments=segments)
        if not detached and quiet > CONFIG['grace_seconds']:
            stop(proc)
            write_status(state='orphaned' if state == 'running' else state, exit_code=proc.poll(),
                         started=started, ended=ended or time.time(), heartbeat_age=round(quiet, 1),
                         detached=detached, segments=segments)
            delete_runtime(f'no heartbeat for {quiet:.0f}s')
            return
        if detached and state != 'running' and now - max(ended, beat) > CONFIG.get('keep_seconds', 1800):
            delete_runtime(f'job {state}; nobody fetched the outputs within keep_seconds')
            return
        if now - started > CONFIG['hard_seconds']:
            stop(proc)
            delete_runtime('hard deadline passed')
            return
        if state == 'running':
            # Wake the moment the job (or a frame segment) ends, not up to a tick later: status.json says
            # so at once and the next segment starts at once. The stop file is still looked at every tick.
            try:
                proc.wait(TICK)
            except subprocess.TimeoutExpired:
                pass
        else:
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
