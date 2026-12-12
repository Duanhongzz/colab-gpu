#!/usr/bin/env python3
"""Rent a Colab GPU from a Claude Code cloud session, run one job, bring the outputs back,
and always give the runtime back.

    python3 colab_gpu.py doctor --setup   # first time: which SETUP.md step is not done yet
    python3 colab_gpu.py doctor
    python3 colab_gpu.py run --name probe --gpu L4,T4 --script jobs/probe.sh
    python3 colab_gpu.py sweep

Credentials come from environment variables that the person sets in the cloud environment:
COLAB_CLIENT_ID, COLAB_CLIENT_SECRET, COLAB_REFRESH_TOKEN and COLAB_QUOTA_PROJECT.
Standard library only. See README.md (README.en.md) and SETUP.md (SETUP.en.md) next to this file.
"""
import argparse
import base64
import fnmatch
import json
import os
import posixpath
import re
import shlex
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

API = os.environ.get('COLAB_GPU_API', 'https://colaboratory.googleapis.com').rstrip('/')
MCP = os.environ.get('COLAB_GPU_MCP', API + '/mcp')
TOKEN_URI = os.environ.get('COLAB_GPU_TOKEN_URI', 'https://oauth2.googleapis.com/token')
DRIVE = os.environ.get('COLAB_GPU_DRIVE', 'https://www.googleapis.com').rstrip('/')
REMOTE_ROOT = os.environ.get('COLAB_GPU_REMOTE_ROOT', '/content/claude-jobs')
PREFIX = 'claude-'
HERE = Path(__file__).resolve().parent
CHUNK = 8 << 20           # bytes of file data per upload request: ~40 s at the measured 0.2 MB/s
MAX_GRACE_MINUTES = 45    # the heartbeat token must outlive the grace period, and Google's last 60 minutes
GRPC = {3: 'INVALID_ARGUMENT', 4: 'DEADLINE_EXCEEDED', 5: 'NOT_FOUND', 6: 'ALREADY_EXISTS',
        7: 'PERMISSION_DENIED', 8: 'RESOURCE_EXHAUSTED', 9: 'FAILED_PRECONDITION', 13: 'INTERNAL',
        14: 'UNAVAILABLE', 16: 'UNAUTHENTICATED'}


class Fail(Exception):
    """An error with a message meant for the person; exits 1 without a traceback."""


class Gone(Fail):
    """The runtime no longer exists."""


class Interrupted(BaseException):
    """A signal asked us to stop. BaseException so no `except Exception` swallows it."""


class ApiError(Exception):
    def __init__(self, http, status, message, reason=''):
        super().__init__(f'{http} {status}{" " + reason if reason else ""}: {message}')
        self.http, self.status, self.reason = http, status, reason


def log(msg):
    print(time.strftime('[%H:%M:%S] ') + msg, flush=True)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(method, url, headers=None, body=None, timeout=120, retries=4):
    """One HTTP call. Returns (status, lower-cased headers, bytes). Retries network errors only."""
    headers = {'user-agent': 'claude-colab-gpu', **(headers or {})}
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        headers.setdefault('content-type', 'application/json')
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with _opener.open(req, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            if attempt == retries:
                raise Fail(f'连不上 {urllib.parse.urlsplit(url).netloc}：{e}')
            time.sleep(2 ** attempt)


def api_error(status, raw):
    try:
        err = json.loads(raw)['error']
    except Exception:
        return ApiError(status, 'HTTP', raw[:300].decode('utf-8', 'replace'))
    reason = next((d.get('reason', '') for d in err.get('details', []) if 'ErrorInfo' in d.get('@type', '')), '')
    return ApiError(status, err.get('status') or GRPC.get(err.get('code'), str(err.get('code'))),
                    err.get('message', ''), reason)


def clean_credential(name, value):
    """Undo common copy-paste slips (never prints the value). Returns (value, notes)."""
    notes = []
    v = value.strip().strip('"\'').strip()
    if v != value:
        notes.append('去掉了首尾空白或引号')
    if name in ('COLAB_CLIENT_SECRET', 'COLAB_CLIENT_ID') and '&' in v:
        # Copied out of the OAuth Playground request line: "GOCSPX-…&scope=&grant_type=…".
        v = v.split('&', 1)[0]
        notes.append('截掉了 & 之后多复制的请求参数')
    if '%' in v:
        decoded = urllib.parse.unquote(v)
        if decoded != v:
            v = decoded
            notes.append('还原了网址编码')
    if name == 'COLAB_REFRESH_TOKEN' and v.startswith('ya29.'):
        raise Fail('COLAB_REFRESH_TOKEN 填成了访问令牌（ya29. 开头，1 小时就过期）。'
                   '要填 Playground 返回结果里 "refresh_token" 的值（1// 开头）。')
    if name == 'COLAB_CLIENT_ID' and not v.endswith('.apps.googleusercontent.com'):
        notes.append('看起来不像客户端 ID（应以 .apps.googleusercontent.com 结尾）')
    if name == 'COLAB_CLIENT_SECRET' and not v.startswith('GOCSPX-'):
        notes.append('看起来不像客户端密钥（应以 GOCSPX- 开头）')
    return v, notes


class Auth:
    NEED = ('COLAB_CLIENT_ID', 'COLAB_CLIENT_SECRET', 'COLAB_REFRESH_TOKEN')

    def __init__(self, quiet=False):
        missing = [k for k in self.NEED if not os.environ.get(k)]
        if missing:
            raise Fail('缺环境变量 ' + '、'.join(missing) + '。请在 Project settings → 云端环境里添加，'
                       '新开的会话才读得到。设置步骤见 SETUP.md（SETUP.en.md），doctor --setup 会指出卡在哪一步。')
        self.cred = {}
        for k in self.NEED + ('COLAB_QUOTA_PROJECT',):
            self.cred[k], notes = clean_credential(k, os.environ.get(k, ''))
            if notes and not quiet:
                log(f'提醒：{k} {"；".join(notes)}。建议到 Project settings → 云端环境里改正。')
        self.quota = self.cred['COLAB_QUOTA_PROJECT']
        self.access, self.expiry, self.scopes, self.error = '', 0.0, [], ''

    def token(self, min_valid=300):
        """An access token that stays valid for at least `min_valid` more seconds."""
        if self.access and time.time() < self.expiry - min_valid:
            return self.access
        form = urllib.parse.urlencode({
            'grant_type': 'refresh_token', 'client_id': self.cred['COLAB_CLIENT_ID'],
            'client_secret': self.cred['COLAB_CLIENT_SECRET'],
            'refresh_token': self.cred['COLAB_REFRESH_TOKEN']}).encode()
        status, _, raw = http('POST', TOKEN_URI, {'content-type': 'application/x-www-form-urlencoded'}, form)
        data = json.loads(raw or b'{}') if raw[:1] == b'{' else {}
        if status != 200 or 'access_token' not in data:
            self.error = data.get('error', '') or f'HTTP {status}'
            hint = ('refresh token 失效了（被撤销、超过 6 个月没用，或 OAuth 应用还在「测试」状态，7 天就过期）。'
                    '按 SETUP.md 第 6 步重新拿一个，填回环境变量。') if data.get('error') == 'invalid_grant' else ''
            raise Fail(f'换访问令牌失败：{status} {data.get("error", "")} {data.get("error_description", "")} {hint}')
        self.access = data['access_token']
        self.expiry = time.time() + int(data.get('expires_in', 3600))
        self.scopes = data.get('scope', '').split()
        return self.access

    def headers(self):
        h = {'authorization': 'Bearer ' + self.token()}
        if self.quota:
            h['x-goog-user-project'] = self.quota
        return h


class Colab:
    def __init__(self, auth):
        self.auth = auth

    def api(self, method, path, body=None, query=None):
        url = f'{API}/{path}' + ('?' + urllib.parse.urlencode(query) if query else '')
        for attempt in range(6):
            status, _, raw = http(method, url, self.auth.headers(), body)
            if status in (429, 500, 502, 503) and attempt < 5:
                time.sleep(min(60, 3 * 2 ** attempt))
                continue
            break
        if status >= 400:
            raise api_error(status, raw)
        return json.loads(raw) if raw.strip() else {}

    def subscription(self):
        return self.api('GET', 'v1beta/subscription').get('tier', '?')

    def specs(self):
        return self.api('GET', 'v1beta/runtimespecs').get('runtimeSpecs', [])

    def runtimes(self):
        return self.api('GET', 'v1beta/runtimes').get('runtimes', [])

    def get(self, name):
        return self.api('GET', f'v1beta/{name}')

    def create(self, rid, key):
        op = self.api('POST', 'v1beta/runtimes', {'runtimeSpec': key},
                      {'runtimeId': rid, 'requestId': str(uuid.uuid4())})
        give_up, wait = time.time() + 15 * 60, 1
        while not op.get('done'):
            if time.time() > give_up:
                raise Fail('等了 15 分钟实例还没开好，放弃（退出时会删掉它）。')
            time.sleep(wait)
            wait = min(5, wait + 1)
            op = self.api('GET', f'v1/{op["name"]}')
        if 'error' in op:
            err = op['error']
            raise ApiError(200, GRPC.get(err.get('code'), str(err.get('code'))), err.get('message', ''),
                           next((d.get('reason', '') for d in err.get('details', [])), ''))
        return op.get('response', {})

    def delete(self, name):
        self.api('DELETE', f'v1beta/{name}', query={'allowMissing': 'true'})

    def exists(self, name):
        try:
            self.get(name)
            return True
        except ApiError as e:
            if e.status == 'NOT_FOUND' or e.http == 404:
                return False
            raise

    def mcp(self, tool, arguments, timeout=660):
        body = {'jsonrpc': '2.0', 'id': str(uuid.uuid4()), 'method': 'tools/call',
                'params': {'name': tool, 'arguments': arguments}}
        headers = dict(self.auth.headers(), accept='application/json, text/event-stream')
        status, h, raw = http('POST', MCP, headers, body, timeout=timeout, retries=0)
        text = raw.decode('utf-8', 'replace')
        if 'text/event-stream' in h.get('content-type', ''):
            data = [line[5:].strip() for line in text.splitlines() if line.startswith('data:')]
            text = data[-1] if data else '{}'
        try:
            msg = json.loads(text)
        except ValueError:
            raise Fail(f'MCP {tool} 返回了看不懂的内容（HTTP {status}）：{text[:300]}')
        if 'error' in msg:
            raise Fail(f'MCP {tool} 出错：{msg["error"]}')
        result = msg.get('result', {})
        if result.get('isError'):
            raise Fail(f'MCP {tool} 出错：' + ' '.join(c.get('text', '') for c in result.get('content', []))[:800])
        return result


def parse_time(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


class Runtime:
    """Files on one runtime, over the runtime's own Jupyter HTTP endpoint."""

    def __init__(self, colab, name):
        self.colab, self.name = colab, name
        self.refresh()

    def refresh(self):
        rt = self.colab.get(self.name)
        info = rt['connectionInfo']
        self.url, self.token = info['url'].rstrip('/'), info['token']
        self.expires = parse_time(info['expireTime'])
        self.spec = rt.get('runtimeSpec', {})

    def _call(self, method, route, path, body=None, headers=None, timeout=300, query=None, retries=4):
        if time.time() > self.expires - 600:
            self.refresh()
        h = {'X-Colab-Runtime-Proxy-Token': self.token, **(headers or {})}
        url = f'{self.url}/{route}/{urllib.parse.quote(path.lstrip("/"), safe="/")}'
        if query:
            url += '?' + urllib.parse.urlencode(query)
        status, rh, raw = http(method, url, h, body, timeout=timeout, retries=retries)
        if status == 404 and not self.colab.exists(self.name):
            raise Gone('实例已经不在了（被 Colab 收回或被删掉）。')
        return status, rh, raw

    def mkdir(self, path):
        cur = ''
        for part in path.strip('/').split('/'):
            cur = posixpath.join(cur, part)
            status, _, raw = self._call('PUT', 'api/contents', cur, {'type': 'directory'})
            if status >= 400:
                raise Fail(f'在实例上建目录 /{cur} 失败：{status} {raw[:200]!r}')

    def put(self, path, data, tries=4):
        """Write a file on the runtime, in CHUNK pieces, and check its size there.

        Chunk 1 overwrites and later chunks append, so a chunk is never resent on its own: a retry
        after a lost response would append it twice. Any failure starts the whole file again.
        """
        pieces = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)] or [b'']
        for attempt in range(tries):
            if attempt:
                time.sleep(2 ** attempt)
            try:
                for n, piece in enumerate(pieces, 1):
                    model = {'type': 'file', 'format': 'base64', 'content': base64.b64encode(piece).decode()}
                    if len(pieces) > 1:
                        model['chunk'] = -1 if n == len(pieces) else n
                    status, _, raw = self._call('PUT', 'api/contents', path, model, retries=0)
                    if status >= 400:
                        raise Fail(f'{status} {raw[:200]!r}')
                status, _, raw = self._call('GET', 'api/contents', path, query={'content': '0'})
                size = json.loads(raw).get('size') if status == 200 else None
                if status != 200 or size not in (None, len(data)):
                    raise Fail(f'实例上的大小不对（{size} 字节，应为 {len(data)}）' if status == 200
                               else f'查大小失败：{status}')
                return
            except Gone:
                raise
            except (Fail, ValueError) as e:
                log(f'上传 {posixpath.basename(path)} 第 {attempt + 1} 次失败：{e}' +
                    ('，整个文件重传。' if attempt + 1 < tries else ''))
        raise Fail(f'上传 {path} 失败，试了 {tries} 次。')

    def read(self, path, start=0):
        """Bytes of a file from `start`; None if it does not exist (yet)."""
        status, _, raw = self._call('GET', 'files', path, headers={'Range': f'bytes={start}-'} if start else None)
        if status in (404, 416):
            return None if status == 404 else b''
        if status >= 400:
            raise Fail(f'读 {path} 失败：{status}')
        return raw if (status == 206 or not start) else raw[start:]

    def download(self, path, dest, size):
        dest.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            data = self.read(path)
            if data is not None and len(data) == size:
                dest.write_bytes(data)
                return
        raise Fail(f'取回 {path} 不完整（应为 {size} 字节）。')

    def walk(self, path):
        status, _, raw = self._call('GET', 'api/contents', path)
        if status == 404:
            return
        for item in json.loads(raw).get('content') or []:
            if item['type'] == 'directory':
                yield from self.walk(item['path'])
            else:
                yield item['path'], item.get('size') or 0


class Guard:
    """Deletes every runtime it tracks on the way out: normal end, error or signal."""

    SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def __init__(self, colab):
        self.colab, self.names, self.report = colab, [], {}

    def __enter__(self):
        for s in self.SIGNALS:
            signal.signal(s, self._stop)
        return self

    def _stop(self, signum, _frame):
        raise Interrupted(signal.Signals(signum).name)

    def __exit__(self, exc_type, exc, tb):
        for s in self.SIGNALS:  # a second signal must not cut the clean-up short
            signal.signal(s, signal.SIG_IGN)
        for name in self.names:
            self.report[name] = self.release(name)
        for s in self.SIGNALS:
            signal.signal(s, signal.SIG_DFL)
        return False

    def release(self, name):
        for attempt in range(6):
            try:
                self.colab.delete(name)
                for _ in range(12):
                    if not self.colab.exists(name):
                        log(f'已销毁 {name}')
                        return 'deleted'
                    time.sleep(5)
            except (ApiError, Fail) as e:
                log(f'销毁 {name} 第 {attempt + 1} 次失败：{e}')
            time.sleep(5 * (attempt + 1))
        log(f'⚠ 没能确认 {name} 已销毁，它可能还在扣算力。下次运行会自动清理；也可以马上跑 sweep。')
        return 'UNCONFIRMED'


def runtime_deadline(name):
    """Epoch seconds after which a runtime this tool created may be swept, or None."""
    rid = name.rsplit('/', 1)[-1]
    if not rid.startswith(PREFIX + 'd'):
        return None
    try:
        return int(rid[len(PREFIX) + 1:].split('-')[0]) * 60
    except ValueError:
        return None


def describe(spec):
    return f'{spec.get("accelerator", "?")}/{spec.get("shape", "?").replace("SHAPE_", "")}'


def pick_specs(specs, wanted, high_mem):
    shape = 'SHAPE_HIGHMEM' if high_mem else 'SHAPE_STANDARD'
    out = []
    for acc in wanted:
        acc = acc.strip().upper()
        variant = 'VARIANT_CPU' if acc in ('CPU', 'NONE') else None
        matches = [s['key'] for s in specs if s.get('eligible')
                   and (s['key'].get('accelerator', '').upper() == acc
                        or (variant and s['key'].get('variant') == variant))]
        matches.sort(key=lambda k: k.get('shape') != shape)  # requested shape first
        out.extend(m for m in matches if m not in out)
    return out


def sweep(colab, mode='expired', quiet=False):
    now, gone = time.time(), []
    for rt in colab.runtimes():
        name, deadline = rt['name'], runtime_deadline(rt['name'])
        if mode == 'everything' or (deadline is not None and (mode == 'mine' or now > deadline + 300)):
            colab.delete(name)
            gone.append(name)
            log(f'清理掉遗留实例 {name}（{describe(rt.get("runtimeSpec", {}))}）')
    if not gone and not quiet:
        log('没有要清理的实例。')
    return gone


LAUNCH = '''
import os, subprocess, sys
job = {job!r}
pid_file = os.path.join(job, 'ctl', 'agent.pid')
alive = False
if os.path.exists(pid_file):
    try:
        os.kill(int(open(pid_file).read()), 0)
        alive = True
    except Exception:
        pass
if not alive:
    p = subprocess.Popen([sys.executable, os.path.join(job, 'agent.py'), job], cwd=job,
                         stdin=subprocess.DEVNULL, stdout=open(os.path.join(job, 'ctl', 'agent.out'), 'ab'),
                         stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    open(pid_file, 'w').write(str(p.pid))
print('CLAUDE_AGENT_READY')
'''


def default_out_dir(label):
    base = Path('/mnt/project-files/renders') if Path('/mnt/project-files').is_dir() else Path('tmp/colab')
    return base / f'{time.strftime("%Y%m%d-%H%M")}-{label}'


def local_files(spec):
    """--put LOCAL[:REMOTE] -> [(local file, path under in/)]."""
    local, _, remote = spec.partition(':')
    src = Path(local)
    if not src.exists():
        raise Fail(f'找不到要上传的 {local}')
    remote = remote or src.name
    if src.is_file():
        return [(src, remote)]
    skip = {'__pycache__', '.git', 'node_modules'}
    return [(f, posixpath.join(remote, f.relative_to(src).as_posix())) for f in sorted(src.rglob('*'))
            if f.is_file() and not skip & set(f.relative_to(src).parts)]


def cmd_run(a):
    if not (a.script or a.cmd):
        raise Fail('要给 --script 或 --cmd。')
    if not 0 < a.max_minutes <= 690:
        raise Fail('--max-minutes 要在 0 到 690 之间（Colab 单个实例最多 12 小时）。')
    if not 0 < a.grace_minutes <= MAX_GRACE_MINUTES:
        raise Fail(f'--grace-minutes 要在 0 到 {MAX_GRACE_MINUTES} 之间：实例自删用的访问令牌只有 1 小时有效，'
                   '宽限期再长就可能在令牌过期后才动手。')
    if a.max_minutes > 110:
        log('提醒：超过 110 分钟的任务撑不过 Claude 后台命令的 2 小时上限，建议按帧段拆开跑。')
    uploads = [item for spec in a.put for item in local_files(spec)]
    uploads += [(f, posixpath.join('..', 'lib', f.name)) for f in sorted((HERE / 'jobs').iterdir()) if f.is_file()]
    if a.script:
        uploads.append((Path(a.script), '../job.sh'))
        command = 'bash job.sh ' + ' '.join(shlex.quote(x) for x in a.args)
    else:
        command = a.cmd
    total = sum(f.stat().st_size for f, _ in uploads)
    max_s, grace = a.max_minutes * 60, a.grace_minutes * 60
    out_dir = Path(a.to) if a.to else default_out_dir(a.name)
    auth = Auth()
    colab = Colab(auth)
    t0 = time.time()
    summary = {'name': a.name, 'state': 'not-started', 'exit_code': None, 'outputs': [], 'out_dir': str(out_dir)}
    code = 1
    try:
        with Guard(colab) as guard:
            if not a.no_sweep:
                sweep(colab, quiet=True)
            candidates = pick_specs(colab.specs(), a.gpu.split(','), a.high_mem)
            if not candidates:
                eligible = ', '.join(describe(s['key']) for s in colab.specs() if s.get('eligible')) or '无'
                raise Fail(f'没有可用的 {a.gpu}。这个账号现在能用的：{eligible}')
            rt = None
            for key in candidates:
                # The deadline is written into the id so a later sweep can tell a stray runtime from a live job.
                rid = f'{PREFIX}d{int((time.time() + max_s + 2 * grace) / 60) + 1}-{uuid.uuid4().hex[:6]}'
                name = 'runtimes/' + rid
                guard.names.append(name)
                log(f'申请 {describe(key)} 实例 {rid} …')
                try:
                    colab.create(rid, key)
                except ApiError as e:
                    if e.status in ('FAILED_PRECONDITION', 'RESOURCE_EXHAUSTED'):
                        log(f'{describe(key)} 现在拿不到（{e.status} {e.reason}），换下一个。')
                        continue
                    raise
                rt = Runtime(colab, name)
                summary['runtime'], summary['spec'] = name, describe(key)
                break
            if rt is None:
                raise Fail('所有候选规格都拿不到（没有空闲卡、额度用完或已开太多实例）。稍后再试，或换 --gpu。')
            log(f'实例就绪，用时 {time.time() - t0:.0f} 秒。上传 {len(uploads)} 个文件（{total / 1e6:.1f} MB）…')
            job = posixpath.join(REMOTE_ROOT, rid)
            for sub in ('ctl', 'in', 'out'):
                rt.mkdir(posixpath.join(job, sub))
            config = {'cmd': command, 'runtime': name, 'max_seconds': max_s, 'grace_seconds': grace,
                      'hard_seconds': max_s + 2 * grace, 'tick_seconds': a.tick, 'env': dict(a.env)}
            rt.put(f'{job}/ctl/config.json', json.dumps(config).encode())
            rt.put(f'{job}/agent.py', (HERE / 'remote_agent.py').read_bytes())

            def heartbeat():
                # The agent may need this token up to `grace` seconds after the last heartbeat, then a few
                # minutes of retries: hand over one that lives that long.
                rt.put(f'{job}/ctl/token.json', json.dumps({
                    'api': API, 'access_token': auth.token(min_valid=grace + 300),
                    'quota_project': auth.quota}).encode())
                rt.put(f'{job}/ctl/heartbeat', str(time.time()).encode())

            heartbeat()
            made = set()
            for local, remote in uploads:
                target = posixpath.normpath(posixpath.join(job, 'in', remote))
                folder = posixpath.dirname(target)
                if folder not in made:
                    rt.mkdir(folder)
                    made.add(folder)
                rt.put(target, local.read_bytes())
            log(f'启动任务：{command}')
            result = colab.mcp('execute_code', {'runtime': name, 'code': LAUNCH.format(job=job)}, timeout=180)
            if 'CLAUDE_AGENT_READY' not in json.dumps(result):
                raise Fail('启动任务没有回应：' + json.dumps(result, ensure_ascii=False)[:500])
            summary['state'] = 'running'
            out_dir.mkdir(parents=True, exist_ok=True)
            log_path, offset, beat, status = out_dir / 'job.log', 0, time.time(), {}
            last_line, last_print = '', 0.0
            errors, agent_seen, agent_moved = 0, None, time.monotonic()
            while True:
                time.sleep(a.poll)
                try:
                    if time.time() - beat > min(60, grace / 3):
                        heartbeat()
                        beat = time.time()
                    chunk = rt.read(f'{job}/job.log', offset) or b''
                    raw = rt.read(f'{job}/ctl/status.json')
                    errors = 0
                except Gone:
                    raise
                except Fail as e:  # a network blip should not throw away a long render
                    errors += 1
                    log(f'查询进度失败（第 {errors} 次）：{e}')
                    if errors >= 6:
                        raise
                    continue
                if chunk:
                    offset += len(chunk)
                    with open(log_path, 'ab') as f:
                        f.write(chunk)
                    lines = [x.strip() for x in chunk.decode('utf-8', 'replace').replace('\r', '\n').split('\n')]
                    last_line = next((x for x in reversed(lines) if x), last_line)
                status = json.loads(raw) if raw else {}
                state = status.get('state', 'starting')
                if time.time() - last_print >= a.report or state != 'running':
                    log(f'{state} · 已运行 {(time.time() - t0) / 60:.1f} 分钟 · {last_line[:160]}')
                    last_print = time.time()
                if state not in ('starting', 'running'):
                    break
                if status.get('agent_time') != agent_seen:  # compared by change, so clock skew does not matter
                    agent_seen, agent_moved = status.get('agent_time'), time.monotonic()
                elif time.monotonic() - agent_moved > 120 + 3 * a.tick:
                    raise Fail('实例上的看门程序停止响应。')
                if time.time() - t0 > max_s + grace:
                    raise Fail('超过时间上限，强制结束。')
            summary.update(state=status['state'], exit_code=status.get('exit_code'))
            wanted = a.get or ['*']
            out_root = posixpath.join(job, 'out').lstrip('/')
            files = [(p, size) for p, size in rt.walk(out_root)
                     if any(fnmatch.fnmatch(posixpath.relpath(p, out_root), g) for g in wanted)]
            size = sum(s for _, s in files)
            if size > a.max_download_mb * 1e6:
                raise Fail(f'产物 {size / 1e6:.0f} MB 超过 --max-download-mb {a.max_download_mb}。'
                           '先在实例上压成视频或只取需要的文件（--get）。')
            log(f'取回 {len(files)} 个文件（{size / 1e6:.1f} MB）到 {out_dir} …')
            for p, n in files:
                dest = out_dir / posixpath.relpath(p, out_root)
                rt.download(p, dest, n)
                summary['outputs'].append(str(dest))
            for extra in ('ctl/agent.log', 'ctl/status.json'):
                data = rt.read(f'{job}/{extra}')
                if data:
                    (out_dir / extra.replace('/', '-')).write_bytes(data)
            code = 0 if summary['state'] == 'done' else 1
    except Interrupted as e:
        summary['state'] = f'interrupted-{e}'
        code = 130
    except (Fail, ApiError) as e:
        summary['error'] = str(e)
        log(f'出错：{e}')
    finally:
        summary['runtime_minutes'] = round((time.time() - t0) / 60, 1)
        if 'guard' in locals():
            summary['cleanup'] = guard.report
    if a.drive and summary['outputs']:
        try:
            summary['drive'] = drive_upload(auth, [Path(p) for p in summary['outputs']], out_dir.name)
        except (Fail, ApiError) as e:
            log(f'上传 Drive 失败（产物仍在 {out_dir}）：{e}')
    if out_dir.is_dir():
        (out_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print('SUMMARY ' + json.dumps(summary, ensure_ascii=False), flush=True)
    return code


def drive_upload(auth, files, folder_name):
    """Upload files into Drive/Claude 渲染/<folder_name>/ with the drive.file scope; returns links."""
    if 'https://www.googleapis.com/auth/drive.file' not in auth.scopes:
        raise Fail('refresh token 没有 drive.file 授权，跳过 Drive。')

    def call(method, url, body=None, headers=None):
        status, h, raw = http(method, url, {**auth.headers(), **(headers or {})}, body, timeout=600)
        if status >= 400 and status != 308:
            if b'SERVICE_DISABLED' in raw:
                raise Fail('Google Cloud 项目里还没启用 Google Drive API：到 API 库搜 Google Drive API 点「启用」，'
                           '几分钟后生效。产物仍在本地输出目录里。')
            raise api_error(status, raw)
        return status, h, raw

    def folder(name, parent=None):
        q = f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if parent:
            q += f" and '{parent}' in parents"
        _, _, raw = call('GET', f'{DRIVE}/drive/v3/files?' + urllib.parse.urlencode({'q': q, 'fields': 'files(id)'}))
        found = json.loads(raw).get('files')
        if found:
            return found[0]['id']
        meta = {'name': name, 'mimeType': 'application/vnd.google-apps.folder', **({'parents': [parent]} if parent else {})}
        _, _, raw = call('POST', f'{DRIVE}/drive/v3/files?fields=id', meta)
        return json.loads(raw)['id']

    parent = folder(folder_name, folder('Claude 渲染'))
    links = {}
    for f in files:
        size = f.stat().st_size
        _, h, _ = call('POST', f'{DRIVE}/upload/drive/v3/files?uploadType=resumable&fields=id,webViewLink',
                       {'name': f.name, 'parents': [parent]},
                       {'x-upload-content-length': str(size)})
        session, sent, raw = h['location'], 0, b''
        with open(f, 'rb') as src:
            while True:
                piece = src.read(8 << 20)
                end = sent + len(piece) - 1
                rng = f'bytes {sent}-{end}/{size}' if piece else f'bytes */{size}'
                status, _, raw = call('PUT', session, piece, {'content-range': rng})
                sent += len(piece)
                if status != 308:
                    break
        links[f.name] = json.loads(raw).get('webViewLink')
        log(f'Drive：{f.name} → {links[f.name]}')
    return links


# --- doctor --setup: walk SETUP.md step by step, never printing a credential -----------------------

SCOPE_COLAB = 'https://www.googleapis.com/auth/colaboratory'
SCOPE_DRIVE = 'https://www.googleapis.com/auth/drive.file'
PROJECT_ID = re.compile(r'[a-z][a-z0-9-]{4,28}[a-z0-9]')


class Stuck(Fail):
    """doctor --setup found the first SETUP.md step that is not done."""

    def __init__(self, step, why):
        super().__init__(why)
        self.step = step


def check_env_formats():
    """Check the four variables one by one. Returns {name: cleaned value}; raises Stuck at the first hard problem."""
    rules = {  # name: (SETUP step the value comes from, test, what is wrong when the test fails)
        'COLAB_CLIENT_ID': (5, lambda v: v.endswith('.apps.googleusercontent.com'),
                            '不像客户端 ID：应以 .apps.googleusercontent.com 结尾'),
        'COLAB_CLIENT_SECRET': (5, lambda v: v.startswith('GOCSPX-'),
                                '不像客户端密钥：应以 GOCSPX- 开头'),
        'COLAB_REFRESH_TOKEN': (6, lambda v: v.startswith('1//'),
                                '不像 refresh token：应以 1// 开头'),
        'COLAB_QUOTA_PROJECT': (1, lambda v: bool(PROJECT_ID.fullmatch(v)) or v.isdigit(),
                                '不像 Project ID：6–30 个小写字母、数字或连字符，字母开头（填成了项目名称？）'),
    }
    values, stuck = {}, None
    for name, (step, ok, wrong) in rules.items():
        raw = os.environ.get(name, '')
        if not raw.strip():
            if name == 'COLAB_QUOTA_PROJECT':
                print(f'  ! {name}：没设置。能用，但用量算在 OAuth 客户端所在项目上；'
                      f'出现 quota 或 API 未启用的报错时补上它（第 7 步）')
                values[name] = ''
                continue
            print(f'  ✗ {name}：没设置')
            stuck = stuck or Stuck(7, f'{name} 没设置：把第 {step} 步得到的值填进 Claude 云端环境的环境变量，再新开一个会话')
            continue
        try:
            value, notes = clean_credential(name, raw)
        except Fail:
            print(f'  ✗ {name}：填成了访问令牌（ya29. 开头，1 小时就过期）')
            stuck = stuck or Stuck(6, '要填 Playground 返回结果里 refresh_token 的值（1// 开头），不是 access_token')
            continue
        notes = [n for n in notes if not n.startswith('看起来不像')]
        if name == 'COLAB_REFRESH_TOKEN' and value.startswith('4/'):
            print(f'  ✗ {name}：填成了授权码（4/ 开头，只能用一次）')
            stuck = stuck or Stuck(6, '先在 Playground 点「Exchange authorization code for tokens」，'
                                      '再复制结果里 refresh_token 的值（1// 开头）')
            continue
        if not ok(value):
            print(f'  ✗ {name}：{wrong}')
            stuck = stuck or Stuck(step, f'{name} {wrong}')
            continue
        fixed = f'（已自动{"、".join(notes)}，建议在云端环境里改正）' if notes else ''
        number = '（填的是项目编号，也能用）' if name == 'COLAB_QUOTA_PROJECT' and value.isdigit() else ''
        print(f'  ✓ {name}：已设置，格式对{number}{fixed}')
        values[name] = value
    if stuck:
        raise stuck
    return values


def token_problem(error):
    """Map an OAuth token endpoint error to (SETUP step, explanation)."""
    if error in ('invalid_client', 'deleted_client'):
        return 5, ('Google 不认这对客户端 ID 和密钥：两者要来自同一个客户端，且客户端没被删除。'
                   '重新复制两个值；重置过密钥的话 refresh token 也要在第 6 步重拿')
    if error == 'unauthorized_client':
        return 6, ('refresh token 不是用这个客户端换出来的：多半是 Playground 齿轮里没勾'
                   '「Use your own OAuth credentials」。勾上、填自己的 ID 和密钥后重新授权')
    if error == 'invalid_grant':
        return 4, ('refresh token 已失效（被撤销，或应用还在「测试」状态，7 天就过期）。'
                   '先确认第 4 步已发布为正式版，再按第 6 步重拿一个；测试状态下拿的令牌发布后也要重拿')
    return 6, f'换访问令牌失败（{error}）。按第 6 步重新拿 refresh token'


def api_problem(e, what):
    """Map an ApiError from a Colab or Drive call to (SETUP step, explanation)."""
    if e.reason == 'SERVICE_DISABLED' or 'has not been used' in str(e) or 'is disabled' in str(e):
        return 2, f'{what} 在这个 Google Cloud 项目里没启用：到 API 库点「启用」，等几分钟再试'
    if e.reason in ('USER_PROJECT_DENIED', 'CONSUMER_INVALID') or 'quota project' in str(e).lower():
        return 1, ('COLAB_QUOTA_PROJECT 指的项目不存在或你没有权限：要填第 1 步那个项目的 Project ID，'
                   '并用创建它的 Google 账号授权')
    if e.http == 401:
        return 6, '访问令牌被拒：按第 6 步重新拿 refresh token'
    if e.http == 403:
        return 6, f'没有权限（{e.status} {e.reason}）：确认第 6 步授权时勾了 colaboratory 范围，并用订阅了 Colab 的账号登录'
    return 0, f'{what} 返回 {e.http} {e.status} {e.reason}'.rstrip()


def setup_checks():
    """Run the SETUP.md checks in order. Returns the tier; raises Stuck at the first step that is not done."""
    print('▸ 环境变量（只看格式，不显示值）')
    check_env_formats()
    auth = Auth(quiet=True)

    print('▸ 用 refresh token 换访问令牌')
    try:
        auth.token()
    except Fail:
        if not auth.error:  # the network, not the credentials
            raise
        print(f'  ✗ 失败：{auth.error}')
        raise Stuck(*token_problem(auth.error))
    print('  ✓ 成功，授权范围：' + ', '.join(s.rsplit('/', 1)[-1] for s in auth.scopes))
    if SCOPE_COLAB not in auth.scopes:
        print('  ✗ 令牌里没有 colaboratory 范围')
        raise Stuck(6, f'授权时 scope 要包含 {SCOPE_COLAB}，然后重新换 refresh token')

    print('▸ Colab API 是否在项目里启用')
    colab = Colab(auth)
    try:
        tier = colab.subscription()
    except ApiError as e:
        print(f'  ✗ {e.http} {e.status} {e.reason}'.rstrip())
        raise Stuck(*api_problem(e, 'Colab API'))
    print('  ✓ 已启用，接口能调用')

    print('▸ Colab 订阅档位')
    eligible = None
    try:
        eligible = [s['key'] for s in colab.specs() if s.get('eligible')]
    except ApiError as e:
        print(f'  ! 读不到可用规格：{e.http} {e.status}')
    gpus = sorted({k.get('accelerator') for k in eligible or [] if k.get('variant') == 'VARIANT_GPU'})
    if tier in ('SUBSCRIPTION_TIER_PRO', 'SUBSCRIPTION_TIER_PRO_PLUS'):
        print(f'  ✓ {tier}，能开的显卡：' + (', '.join(gpus) or '无'))
    else:
        print(f'  ! {tier}：没有付费档，开 GPU 要有计算单元（见 SETUP.md「开始前」）。能开的显卡：' + (', '.join(gpus) or '无'))
    if eligible is not None and not gpus:
        raise Stuck(0, '这个账号现在开不了任何显卡：买 Colab Pro 或计算单元后再试')

    if SCOPE_DRIVE in auth.scopes:
        print('▸ Google Drive API（可选，--drive 用）')
        status, _, raw = http('GET', f'{DRIVE}/drive/v3/files?pageSize=1&fields=files(id)', auth.headers())
        if status < 400:
            print('  ✓ 已启用')
        else:
            e = api_error(status, raw)
            print(f'  ! 不能用（{e.status} {e.reason}）：只影响 --drive。' + (
                '要用的话在第 2 步也启用 Google Drive API' if e.reason == 'SERVICE_DISABLED' else '').rstrip())
    return tier


def cmd_setup(_a):
    print('按 SETUP.md（英文 SETUP.en.md）逐步检查一次性设置。')
    try:
        setup_checks()
    except Stuck as e:
        where = '「开始前」' if e.step == 0 else f'第 {e.step} 步'
        en = 'Before you start' if e.step == 0 else f'step {e.step}'
        print(f'\n卡在 SETUP.md {where}（SETUP.en.md: {en}）：{e}')
        return 1
    print('\n一次性设置都做好了。下一步：python3 colab_gpu.py run --name probe --gpu L4,T4 --script jobs/probe.sh')
    return 0


def cmd_doctor(a):
    if a.setup:
        return cmd_setup(a)
    auth = Auth()
    log('环境变量齐全' + ('' if auth.quota else '（没设 COLAB_QUOTA_PROJECT：若报 quota/API 未启用，补上它）'))
    auth.token()
    log('换访问令牌成功，授权范围：' + ', '.join(s.rsplit('/', 1)[-1] for s in auth.scopes))
    if 'https://www.googleapis.com/auth/colaboratory' not in auth.scopes:
        raise Fail('令牌没有 colaboratory 授权，重新授权时勾上它。')
    colab = Colab(auth)
    log('Colab 订阅：' + colab.subscription())
    specs = colab.specs()
    log('能用的规格：' + (', '.join(describe(s['key']) for s in specs if s.get('eligible')) or '无'))
    log('不能用的规格：' + (', '.join(describe(s['key']) for s in specs if not s.get('eligible')) or '无'))
    rts = colab.runtimes()
    mine = [r for r in rts if runtime_deadline(r['name']) is not None]
    log(f'现有实例 {len(rts)} 个，其中本工具开的 {len(mine)} 个' + (
        '：' + ', '.join(r['name'] for r in rts) if rts else ''))
    result = colab.mcp('list_runtimes', {}, timeout=60)
    log('MCP 端点可用' if result is not None else 'MCP 端点无回应')
    return 0


def cmd_ls(_a):
    rts = Colab(Auth()).runtimes()
    for r in rts:
        deadline = runtime_deadline(r['name'])
        tag = time.strftime('本工具开的，%H:%M 后可清理', time.localtime(deadline)) if deadline else '不是本工具开的'
        print(f'{r["name"]}  {describe(r.get("runtimeSpec", {}))}  {tag}')
    if not rts:
        print('没有实例。')
    return 0


def cmd_sweep(a):
    mode = 'everything' if a.everything else 'mine' if a.all_mine else 'expired'
    sweep(Colab(Auth()), mode)
    return 0


def env_pair(text):
    key, sep, value = text.partition('=')
    if not sep or not key:
        raise argparse.ArgumentTypeError('写成 K=V')
    return key, value


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd_name', required=True)
    d = sub.add_parser('doctor', help='检查凭据、订阅、可用 GPU 和遗留实例')
    d.add_argument('--setup', action='store_true',
                   help='按 SETUP.md 逐步检查一次性设置，指出卡在哪一步（不显示任何凭据）')
    sub.add_parser('ls', help='列出实例')
    s = sub.add_parser('sweep', help='删除本工具遗留的过期实例')
    s.add_argument('--all-mine', action='store_true', help='删除本工具开的全部实例（含正在跑的）')
    s.add_argument('--everything', action='store_true', help='连本人在浏览器里开的实例一起删（只在本人要求时用）')
    r = sub.add_parser('run', help='开实例 → 上传 → 跑任务 → 取回产物 → 销毁实例')
    r.add_argument('--name', default='job', help='任务名，用在产物文件夹名里')
    r.add_argument('--gpu', default='L4,T4', help='按顺序尝试的加速器，如 L4,T4,A100,G4,H100 或 CPU')
    r.add_argument('--high-mem', action='store_true')
    r.add_argument('--put', action='append', default=[], metavar='LOCAL[:REMOTE]', help='上传到实例 in/ 下，可多次')
    r.add_argument('--script', help='在实例上用 bash 跑的脚本；-- 之后的参数传给它')
    r.add_argument('--cmd', help='代替 --script：在任务目录里执行的一行 bash')
    r.add_argument('--env', action='append', default=[], type=env_pair,
                   metavar='K=V', help='传给任务的环境变量，可多次')
    r.add_argument('--get', action='append', metavar='GLOB', help='只取回 out/ 下匹配的文件，可多次（默认全取）')
    r.add_argument('--to', help='产物存到哪（默认 /mnt/project-files/renders/<时间>-<任务名>/）')
    r.add_argument('--max-minutes', type=float, default=100, help='任务最长分钟数，到点杀掉（默认 100）')
    r.add_argument('--grace-minutes', type=float, default=10, help=f'收不到心跳多久后实例自毁（默认 10，最多 {MAX_GRACE_MINUTES}）')
    r.add_argument('--max-download-mb', type=float, default=3000)
    r.add_argument('--drive', action='store_true', help='产物另传一份到 Google Drive「Claude 渲染」文件夹')
    r.add_argument('--no-sweep', action='store_true', help='开始前不清理过期遗留实例')
    r.add_argument('--poll', type=float, default=15, help=argparse.SUPPRESS)
    r.add_argument('--report', type=float, default=60, help=argparse.SUPPRESS)
    r.add_argument('--tick', type=float, default=10, help=argparse.SUPPRESS)
    r.add_argument('args', nargs=argparse.REMAINDER, help='-- 之后：传给 --script 的参数')
    a = p.parse_args(argv)
    if getattr(a, 'args', None) and a.args[0] == '--':
        a.args = a.args[1:]
    try:
        return {'doctor': cmd_doctor, 'ls': cmd_ls, 'sweep': cmd_sweep, 'run': cmd_run}[a.cmd_name](a)
    except (Fail, ApiError) as e:
        log(f'出错：{e}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
