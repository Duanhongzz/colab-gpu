"""Runs on the Colab runtime next to one job. Uploaded and started by colab_gpu.py.

It starts the job, records its state in ctl/status.json, and gives the runtime
back to Colab by itself when the driver in the Claude session goes quiet:

- the job runs longer than max_seconds: kill the job (the driver then deletes);
- no heartbeat from the driver for grace_seconds: kill the job and delete the runtime;
- hard_seconds pass, whatever the driver says: delete the runtime.

Deleting uses the short-lived access token that the driver refreshes in
ctl/token.json with every heartbeat. Standard library only.
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

JOB = sys.argv[1]
CTL = os.path.join(JOB, 'ctl')
CONFIG = json.load(open(os.path.join(CTL, 'config.json')))
TICK = CONFIG.get('tick_seconds', 10)


def write_status(**fields):
    fields['agent_time'] = time.time()
    tmp = os.path.join(CTL, 'status.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(fields, f)
    os.replace(tmp, os.path.join(CTL, 'status.json'))


def note(msg):
    with open(os.path.join(CTL, 'agent.log'), 'a') as f:
        f.write(time.strftime('%H:%M:%S ') + msg + '\n')


def last_heartbeat():
    try:
        return os.path.getmtime(os.path.join(CTL, 'heartbeat'))
    except OSError:
        return 0.0


def stop(proc):
    if proc.poll() is not None:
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


def delete_runtime(reason):
    """Ask Colab to unassign this runtime, and keep asking until it says yes.

    This is the last line of defence, so it never gives up: each try re-reads ctl/token.json, in case
    the driver comes back and leaves a fresh token. The hard deadline in the runtime id lets a later
    sweep delete the runtime should every try fail.
    """
    note('self-delete: ' + reason)
    attempt = 0
    while True:
        try:
            token = json.load(open(os.path.join(CTL, 'token.json')))
            req = urllib.request.Request(
                f"{token['api']}/v1beta/{CONFIG['runtime']}?allowMissing=true", method='DELETE')
            req.add_header('Authorization', 'Bearer ' + token['access_token'])
            req.add_header('User-Agent', 'claude-colab-gpu-agent')
            if token.get('quota_project'):
                req.add_header('x-goog-user-project', token['quota_project'])
            urllib.request.urlopen(req, timeout=60).read()
            note('self-delete accepted')
            return
        except Exception as exc:
            note(f'self-delete attempt {attempt + 1} failed: {type(exc).__name__}: {exc}')
        time.sleep(min(60, TICK * (attempt + 1)))
        attempt += 1


def main():
    started = time.time()
    env = dict(os.environ, **CONFIG.get('env', {}))
    env.update(JOB=JOB, IN=os.path.join(JOB, 'in'), OUT=os.path.join(JOB, 'out'), LIB=os.path.join(JOB, 'lib'),
               PYTHONUNBUFFERED='1')
    os.makedirs(env['OUT'], exist_ok=True)
    log = open(os.path.join(JOB, 'job.log'), 'ab', buffering=0)
    proc = subprocess.Popen(['bash', '-c', CONFIG['cmd']], cwd=JOB, env=env, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    note(f'job started pid={proc.pid}')
    state, exit_code, ended = 'running', None, None
    while True:
        now = time.time()
        if state == 'running':
            code = proc.poll()
            if code is not None:
                state, exit_code, ended = ('done' if code == 0 else 'failed'), code, now
                note(f'job ended with {code}')
            elif now - started > CONFIG['max_seconds']:
                stop(proc)
                state, exit_code, ended = 'timeout', proc.poll(), time.time()
                note('job killed: over max_seconds')
        quiet = now - max(last_heartbeat(), started)
        write_status(state=state, exit_code=exit_code, started=started, ended=ended,
                     heartbeat_age=round(quiet, 1))
        if quiet > CONFIG['grace_seconds']:
            stop(proc)
            write_status(state='orphaned' if state == 'running' else state, exit_code=proc.poll(),
                         started=started, ended=ended or time.time(), heartbeat_age=round(quiet, 1))
            delete_runtime(f'no heartbeat for {quiet:.0f}s')
            return
        if now - started > CONFIG['hard_seconds']:
            stop(proc)
            delete_runtime('hard deadline passed')
            return
        time.sleep(TICK)


if __name__ == '__main__':
    main()
