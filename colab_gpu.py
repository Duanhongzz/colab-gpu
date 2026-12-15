#!/usr/bin/env python3
"""Rent a Colab GPU from a Claude Code cloud session, run one job, bring the outputs back,
and always give the runtime back.

    python3 colab_gpu.py                  # the short guide for agents (GUIDE below)
    python3 colab_gpu.py run --for 8 --name probe --script jobs/probe.sh
    python3 colab_gpu.py run --for 8 --frames 1-2400 ...    then whatever SUMMARY's `next` says
    python3 colab_gpu.py wait [job] --for 8      python3 colab_gpu.py cancel job
    python3 colab_gpu.py ls [--json]     python3 colab_gpu.py sweep     python3 colab_gpu.py doctor [--setup]

Credentials come from environment variables that the person sets in the cloud environment:
COLAB_CLIENT_ID, COLAB_CLIENT_SECRET, COLAB_REFRESH_TOKEN and COLAB_QUOTA_PROJECT.
Standard library only. See README.md (README.en.md) and SETUP.md (SETUP.en.md) next to this file.
"""
import argparse
import base64
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.client import HTTPException  # not `import http.client`: this module has a function named http
from pathlib import Path

API = os.environ.get('COLAB_GPU_API', 'https://colaboratory.googleapis.com').rstrip('/')
MCP = os.environ.get('COLAB_GPU_MCP', API + '/mcp')
TOKEN_URI = os.environ.get('COLAB_GPU_TOKEN_URI', 'https://oauth2.googleapis.com/token')
DRIVE = os.environ.get('COLAB_GPU_DRIVE', 'https://www.googleapis.com').rstrip('/')
REMOTE_ROOT = os.environ.get('COLAB_GPU_REMOTE_ROOT', '/content/claude-jobs')
PREFIX = 'claude-'
HERE = Path(__file__).resolve().parent
DRIVE_HOME = 'colab-gpu'  # Drive folder: tmp/ for staged --put files, cache/ for the runtime's downloads
DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive.file'
FOLDER_MIME = 'application/vnd.google-apps.folder'
CHUNK = 8 << 20           # bytes of file data per upload request: ~40 s at the measured 0.2 MB/s
FETCH_THREADS = 8         # files brought home at a time: 40 files of 50 KB in 1.2 s instead of 4.3 (T4, 2026-12-15)
BUNDLE_FILES = 64         # fetching this many files or more: tar them on the runtime and fetch one file
KEEPALIVE_SECONDS = 240   # how often run/wait run code on the runtime over MCP: Colab reclaims it ~25 minutes
IDLE_RECLAIM_MINUTES = 20  # after code last ran through Colab (21-26 measured); this leaves a margin
UNFOLLOWED_MINUTES = 30   # a runtime nobody follows is charged to at most this long after it was last seen
SAME_ERROR_LIMIT = 3      # a followed job that ends a command with the same error this often: stop saying `wait`
MAX_GRACE_MINUTES = 45    # the heartbeat token must outlive the grace period, and Google's last 60 minutes
FAST_POLL_SECONDS = 2     # how often a job is looked at when it has just started; grows to --poll (5 s)
MCP_QUOTA_WAIT = float(os.environ.get('COLAB_GPU_MCP_QUOTA_WAIT', 20))  # seconds between tries, see Colab.mcp
STARTED = time.time()     # --for counts from here, so a command is back within the minutes it was given
GRPC = {3: 'INVALID_ARGUMENT', 4: 'DEADLINE_EXCEEDED', 5: 'NOT_FOUND', 6: 'ALREADY_EXISTS',
        7: 'PERMISSION_DENIED', 8: 'RESOURCE_EXHAUSTED', 9: 'FAILED_PRECONDITION', 13: 'INTERNAL',
        14: 'UNAVAILABLE', 16: 'UNAUTHENTICATED'}


class Fail(Exception):
    """An error with a message meant for the person; exits 1 without a traceback.

    `kind` goes into SUMMARY so an agent can tell what happened without reading the Chinese text;
    `next` is the command to run, when there is one, and `hint` the advice in words.
    """
    kind = 'infra'

    def __init__(self, message='', next=None, hint=None):
        super().__init__(message)
        self.next, self.hint = next, hint


class Gone(Fail):
    """The runtime no longer exists."""


class CredentialError(Fail):
    """A credential is missing or Google refuses it: only the person can fix this."""
    kind = 'credentials'


class Usage(Fail):
    """The command line asks for something that cannot work."""
    kind = 'usage'


class NoGpu(Fail):
    kind = 'no_gpu'


class OverBudget(Fail):
    kind = 'budget'


class AlreadyRunning(Fail):
    kind = 'already_running'


class TooBig(Fail):
    """The outputs are over --max-download-mb and cannot be shrunk: retrying will not help."""
    kind = 'too_big'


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
            try:
                raw = e.read()
            except (OSError, HTTPException):
                raw = b''
            return e.code, {k.lower(): v for k, v in e.headers.items()}, raw
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, HTTPException) as e:
            # HTTPException: a connection cut in the middle of a body raises IncompleteRead, not OSError.
            if attempt == retries:
                raise Fail(f'连不上 {urllib.parse.urlsplit(url).netloc}：{type(e).__name__}: {e}')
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
        raise CredentialError('COLAB_REFRESH_TOKEN 填成了访问令牌（ya29. 开头，1 小时就过期）。'
                   '要填 Playground 返回结果里 "refresh_token" 的值（1// 开头）。')
    if name == 'COLAB_CLIENT_ID' and not v.endswith('.apps.googleusercontent.com'):
        notes.append('看起来不像客户端 ID（应以 .apps.googleusercontent.com 结尾）')
    if name == 'COLAB_CLIENT_SECRET' and not v.startswith('GOCSPX-'):
        notes.append('看起来不像客户端密钥（应以 GOCSPX- 开头）')
    return v, notes


CREDENTIAL_ERRORS = ('invalid_grant', 'invalid_client', 'unauthorized_client', 'deleted_client')


class Auth:
    NEED = ('COLAB_CLIENT_ID', 'COLAB_CLIENT_SECRET', 'COLAB_REFRESH_TOKEN')

    def __init__(self, quiet=False):
        missing = [k for k in self.NEED if not os.environ.get(k)]
        if missing:
            raise CredentialError('缺环境变量 ' + '、'.join(missing) + '。请在 Project settings → 云端环境里添加，'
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
            why = f'换访问令牌失败：{status} {data.get("error", "")} {data.get("error_description", "")} {hint}'
            if data.get('error') in CREDENTIAL_ERRORS or status in (400, 401) and data.get('error'):
                raise CredentialError(why)
            raise Fail(why)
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
        """One tool call on Colab's MCP endpoint. Colab allows an account only a few code executions a
        minute, across every session that uses it (the fifth within a minute was refused, 2026-12-15),
        and a refused call has run nothing: wait for the minute to pass and send it again."""
        for attempt in range(5):
            try:
                return self._mcp(tool, arguments, timeout)
            except Fail as e:
                if 'Quota exceeded' not in str(e) or attempt == 4:
                    raise
                log(f'Colab 限制了每分钟执行代码的次数，{MCP_QUOTA_WAIT:.0f} 秒后再试（第 {attempt + 1} 次）。')
                time.sleep(MCP_QUOTA_WAIT)

    def _mcp(self, tool, arguments, timeout):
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
        try:
            rt = self.colab.get(self.name)
        except ApiError as e:
            if e.status == 'NOT_FOUND' or e.http == 404:
                raise Gone('实例已经不在了（被 Colab 收回或被删掉）。')
            raise
        info = rt['connectionInfo']
        self.url, self.token = info['url'].rstrip('/'), info['token']
        self.expires = parse_time(info['expireTime'])
        self.spec = rt.get('runtimeSpec', {})

    def _url(self, route, path, query=None):
        if time.time() > self.expires - 600:
            self.refresh()
        url = f'{self.url}/{route}/{urllib.parse.quote(path.lstrip("/"), safe="/")}'
        return url + ('?' + urllib.parse.urlencode(query) if query else '')

    def _call(self, method, route, path, body=None, headers=None, timeout=300, query=None, retries=4):
        url = self._url(route, path, query)
        h = {'X-Colab-Runtime-Proxy-Token': self.token, **(headers or {})}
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

    def put(self, path, data, tries=4, verify=True):
        """Write a file on the runtime, in CHUNK pieces, and check its size there. `data` is bytes, or
        a local Path that is read one piece at a time (a big file never sits in memory whole).
        verify=False skips the size check (one request less) for a small file that is rewritten every
        minute anyway, like the heartbeat.

        Chunk 1 overwrites and later chunks append, so a chunk is never resent on its own: a retry
        after a lost response would append it twice. Any failure starts the whole file again.
        """
        size = data.stat().st_size if isinstance(data, Path) else len(data)
        count = max(1, -(-size // CHUNK))

        def piece(n):
            if isinstance(data, Path):
                with open(data, 'rb') as f:
                    f.seek(n * CHUNK)
                    return f.read(CHUNK)
            return data[n * CHUNK:(n + 1) * CHUNK]

        for attempt in range(tries):
            if attempt:
                time.sleep(2 ** attempt)
            try:
                for n in range(1, count + 1):
                    model = {'type': 'file', 'format': 'base64', 'content': base64.b64encode(piece(n - 1)).decode()}
                    if count > 1:
                        model['chunk'] = -1 if n == count else n
                    status, _, raw = self._call('PUT', 'api/contents', path, model, retries=0)
                    if status >= 400:
                        raise Fail(f'{status} {raw[:200]!r}')
                if not verify and count == 1:
                    return
                status, _, raw = self._call('GET', 'api/contents', path, query={'content': '0'})
                there = json.loads(raw).get('size') if status == 200 else None
                if status != 200 or there not in (None, size):
                    raise Fail(f'实例上的大小不对（{there} 字节，应为 {size}）' if status == 200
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

    def download(self, path, dest, size, tries=3):
        """Stream a file into dest.part and rename it to dest only once it is whole, so a cut-off
        download never leaves a short file that looks finished (frames_on_disk trusts any file)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + '.part')
        got = None
        for attempt in range(tries):
            if attempt:
                time.sleep(2 * attempt)
            try:
                got = self._stream(path, part)
            except Gone:
                raise
            except Fail as e:
                log(f'取回 {posixpath.basename(path)} 第 {attempt + 1} 次失败：{e}')
                continue
            if got == size:
                part.replace(dest)
                return
        with contextlib.suppress(OSError):
            part.unlink()
        raise Fail(f'取回 {path} 不完整（{got} 字节，应为 {size}）。')

    def _stream(self, path, dest, timeout=300):
        """Write the runtime's file at `path` to local `dest`; the number of bytes, or None if missing."""
        req = urllib.request.Request(self._url('files', path), headers={
            'user-agent': 'claude-colab-gpu', 'X-Colab-Runtime-Proxy-Token': self.token})
        try:
            with _opener.open(req, timeout=timeout) as r, open(dest, 'wb') as f:
                got = 0
                for block in iter(lambda: r.read(1 << 20), b''):
                    f.write(block)
                    got += len(block)
                return got
        except urllib.error.HTTPError as e:
            if e.code == 404:
                if not self.colab.exists(self.name):
                    raise Gone('实例已经不在了（被 Colab 收回或被删掉）。')
                return None
            raise Fail(f'读 {path} 失败：{e.code}')
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, HTTPException) as e:
            raise Fail(f'读 {path} 断了：{type(e).__name__}: {e}')

    def remove(self, path):
        status, _, raw = self._call('DELETE', 'api/contents', path)
        if status >= 400 and status != 404:
            raise Fail(f'删 {path} 失败：{status} {raw[:200]!r}')

    def walk(self, path):
        """(path, size, modified epoch or None) of every file under `path`."""
        status, _, raw = self._call('GET', 'api/contents', path)
        if status == 404:
            return
        if status >= 400:
            raise Fail(f'列出 {path} 失败：{status}')
        for item in json.loads(raw).get('content') or []:
            if item['type'] == 'directory':
                yield from self.walk(item['path'])
            else:
                modified = item.get('last_modified')
                yield item['path'], item.get('size') or 0, parse_time(modified) if modified else None


def parallel(fn, items, stop=None, threads=None):
    """fn(item) for every item, several at a time. Returns, in the order of `items`, one (result, error)
    each; (None, None) for items not started because `stop` (a threading.Event) was set meanwhile.
    The threads are daemons and are not waited for when a signal ends the command: deleting the runtime
    must not wait for a download."""
    results = [(None, None)] * len(items)
    todo = list(range(len(items)))[::-1]
    stop = stop or threading.Event()

    def work():
        while not stop.is_set():
            try:
                i = todo.pop()
            except IndexError:
                return
            try:
                results[i] = (fn(items[i]), None)
            except Exception as e:  # noqa: BLE001 - handed to the caller, in order
                results[i] = (None, e)

    workers = [threading.Thread(target=work, daemon=True)
               for _ in range(min(max(1, threads or FETCH_THREADS), len(items)))]
    for w in workers:
        w.start()
    try:
        for w in workers:
            w.join()
    except BaseException:
        stop.set()
        raise
    return results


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
                for pause in (1, 1, 2, 3) + (5,) * 10:  # usually gone within 3 s; give it a minute
                    if not self.colab.exists(name):
                        log(f'已销毁 {name}')
                        return 'deleted'
                    time.sleep(pause)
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


def sweep(colab, mode='expired', quiet=False, runtimes=None):
    now, gone = time.time(), []
    for rt in colab.runtimes() if runtimes is None else runtimes:
        name, deadline = rt['name'], runtime_deadline(rt['name'])
        if mode == 'everything' or (deadline is not None and (mode == 'mine' or now > deadline + 300)):
            try:
                colab.delete(name)
            except (ApiError, Fail) as e:  # tidying up after others must not stop this run
                log(f'清理遗留实例 {name} 失败，跳过（下次 run 或 sweep 再试）：{e}')
                continue
            gone.append(name)
            log(f'清理掉遗留实例 {name}（{describe(rt.get("runtimeSpec", {}))}）')
    if not gone and not quiet:
        log('没有要清理的实例。')
    return gone


# Run on the runtime through MCP: unpack the job's files (sent as one tar, see send_job), then start
# the agent. Safe to run again after a lost answer: the tar is gone by then and the agent's pid is checked.
LAUNCH = '''
import os, shutil, subprocess, sys, tarfile
job = {job!r}
bundle = {bundle!r}
for sub in ('ctl', 'in', 'out'):
    os.makedirs(os.path.join(job, sub), exist_ok=True)
if bundle and os.path.exists(bundle):
    with tarfile.open(bundle) as tar:
        for m in tar:
            if not m.isfile():
                continue
            dest = os.path.join(job, m.name)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with tar.extractfile(m) as src, open(dest + '.part', 'wb') as out:
                shutil.copyfileobj(src, out)
            os.replace(dest + '.part', dest)
    os.remove(bundle)
missing = [f for f in ('agent.py', 'ctl/config.json') if not os.path.exists(os.path.join(job, f))]
pid_file = os.path.join(job, 'ctl', 'agent.pid')
alive = False
if os.path.exists(pid_file):
    try:
        os.kill(int(open(pid_file).read()), 0)
        alive = True
    except Exception:
        pass
if not alive and not missing:
    p = subprocess.Popen([sys.executable, os.path.join(job, 'agent.py'), job], cwd=job,
                         stdin=subprocess.DEVNULL, stdout=open(os.path.join(job, 'ctl', 'agent.out'), 'ab'),
                         stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    open(pid_file, 'w').write(str(p.pid))
print('CLAUDE_AGENT_MISSING ' + ' '.join(missing) if missing else 'CLAUDE_AGENT_READY')
'''

# Compute units per hour, by accelerator. Colab publishes no rates and its API reports no balance, so these
# are rough community measurements rounded up (2024-2026: T4 1.2-2, L4 1.7-4.8, A100 10.6-15). They only
# turn a CU budget into a time limit. Override with COLAB_CU_RATES='L4=3,T4=1.2'.
RATES = {'NONE': 0.1, 'T4': 1.8, 'L4': 4.8, 'G4': 8.7, 'A100': 11.0, 'H100': 15.0}
UNKNOWN_RATE = 15.0
DEFAULT_MAX_CU = 50
SESSION_MINUTES = 110      # a Claude background command lives at most 2 hours
SETUP_SECONDS = 300        # runtime start, Blender download and the like, before a job's own time starts
UPLOAD_BYTES_PER_SECOND = 150e3


def cu_rates():
    table = dict(RATES)
    for item in os.environ.get('COLAB_CU_RATES', '').split(','):
        key, sep, value = item.partition('=')
        if not sep:
            continue
        try:
            table[key.strip().upper()] = float(value)
        except ValueError:
            log(f'提醒：COLAB_CU_RATES 里的 {item.strip()!r} 不是数字，忽略。')
    return table


def rate_of(key):
    return cu_rates().get((key.get('accelerator') or 'NONE').upper(), UNKNOWN_RATE)


def cu_cap():
    raw = os.environ.get('COLAB_MAX_CU', '').strip()
    if not raw:
        return DEFAULT_MAX_CU
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if value <= 0:
        raise Usage(f'COLAB_MAX_CU 要是正数（一个任务最多花多少计算单元），现在是 {raw!r}。')
    return value


def parse_frames(text):
    frames = set()
    for part in text.split(','):
        part = part.strip()
        if not part:
            continue
        a, sep, b = part.partition('-')
        try:
            start, end = int(a), int(b) if sep else int(a)
        except ValueError:
            raise Usage(f'--frames 写成 1-240 或 1-100,200-240，不认识 {part!r}。')
        if end < start:
            raise Usage(f'--frames 里 {part} 的结束帧比开始帧小。')
        frames.update(range(start, end + 1))
    if not frames:
        raise Usage('--frames 是空的。')
    return frames


def frame_ranges(frames):
    out = []
    for f in sorted(frames):
        if out and f == out[-1][1] + 1:
            out[-1][1] = f
        else:
            out.append([f, f])
    return out


def ranges_text(frames):
    return ','.join(f'{s}-{e}' if s != e else str(s) for s, e in frame_ranges(frames)) or '无'


def frame_pattern(pattern):
    """'frames/####.png' -> a regex whose group 1 is the frame number."""
    if not pattern or '#' not in pattern:
        raise Usage("--frame-files 要用 # 标出帧号，如 'frames/####.png'。")
    out = ''
    for token in re.findall(r'#+|\*|[^#*]+', pattern):
        out += r'(\d+)' if token[0] == '#' else '[^/]*' if token == '*' else re.escape(token)
    return re.compile(out + '$')


def frames_on_disk(out_dir, pattern):
    """Frame numbers whose files, matching --frame-files, are already in the local output folder."""
    if not pattern or not out_dir.is_dir():
        return {}
    rx, found = frame_pattern(pattern), {}
    for f in out_dir.rglob('*'):
        m = rx.match(f.relative_to(out_dir).as_posix())
        if m and f.is_file() and f.stat().st_size > 0:
            found[int(m.group(1))] = f
    return found


class Ledger:
    """out_dir/.colab-gpu.json: frames that are safely home, timing, and compute units spent on this job.

    A job with --frames keeps one output folder (renders/<name>/), so the ledger carries its spend and
    progress across runs: a rerun picks up the frames still missing and counts against the same budget.
    """

    def __init__(self, out_dir):
        self.path = out_dir / '.colab-gpu.json'
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault('done', [])
        self.data.setdefault('spent_cu', 0.0)
        self.data.setdefault('open', {})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        tmp.replace(self.path)

    def done(self):
        return {f for s, e in self.data['done'] for f in range(s, e + 1)}

    def add_done(self, frames):
        self.data['done'] = frame_ranges(self.done() | set(frames))

    def open(self, rid, rate, created, deadline, rerun=None, frames=False):
        """`rerun` is the command that started the job and `frames` whether it renders frame ranges: a
        `wait` that finds the runtime gone (and its config with it) can then say what to run."""
        self.data['open'][rid] = {'rate': rate, 'created': created, 'deadline': deadline, 'seen': time.time(),
                                  'rerun': rerun, 'frames': frames}
        self.save()

    def seen(self, rid):
        if rid in self.data['open']:
            self.data['open'][rid]['seen'] = time.time()

    def close(self, rid, ended=None):
        """Charge a runtime that is gone: its real time if we saw it go. Else its worst case: its
        deadline, or UNFOLLOWED_MINUTES after a run or wait last saw it, since Colab reclaims a runtime
        that nobody follows well before that."""
        info = self.data['open'].pop(rid, None)
        if info:
            end = ended or min(time.time(), info['deadline'],
                               (info.get('seen') or info['deadline']) + UNFOLLOWED_MINUTES * 60)
            self.data['spent_cu'] = round(self.data['spent_cu'] + info['rate'] * max(0, end - info['created']) / 3600, 2)
            self.save()

    def settle(self, live_names):
        for rid in list(self.data['open']):
            if 'runtimes/' + rid not in live_names:
                self.close(rid)

    def committed(self):
        """Spent so far, plus what still-open runtimes have cost up to now."""
        now = time.time()
        return self.data['spent_cu'] + sum(i['rate'] * max(0, now - i['created']) / 3600
                                           for i in self.data['open'].values())


def default_out_dir(label, stable=False):
    base = Path('/mnt/project-files/renders') if Path('/mnt/project-files').is_dir() else Path('tmp/colab')
    return base / label if stable else base / f'{time.strftime("%Y%m%d-%H%M")}-{label}'


def is_preview(env):
    """--env PREVIEW=1 (anything but empty or 0), as jobs/lib.sh reads it."""
    return dict(env).get('PREVIEW', '0') not in ('', '0')


def local_files(spec):
    """--put LOCAL[:REMOTE] -> [(local file, path under in/)]."""
    local, _, remote = spec.partition(':')
    src = Path(local)
    if not src.exists():
        raise Usage(f'找不到要上传的 {local}')
    remote = remote or src.name
    if src.is_file():
        return [(src, remote)]
    skip = {'__pycache__', '.git', 'node_modules'}
    return [(f, posixpath.join(remote, f.relative_to(src).as_posix())) for f in sorted(src.rglob('*'))
            if f.is_file() and not skip & set(f.relative_to(src).parts)]


def me():
    return f'python3 {shlex.quote(str(HERE / "colab_gpu.py"))}'


def same_command():
    """This very command line, to run again as it is."""
    return me() + ' ' + ' '.join(shlex.quote(x) for x in sys.argv[1:])


def wait_command(rid, a):
    """The `wait` that picks a job up again; it keeps the caller's --for, so every step of following a
    job comes back within the same number of minutes."""
    minutes = getattr(a, 'wait_for', None)
    return f'{me()} wait {rid}' + (f' --for {minutes:g}' if minutes is not None else '')


def busy_jobs(runtimes):
    """This tool's runtimes that are still within their deadline: a job is probably running there."""
    now = time.time()
    return [r['name'] for r in runtimes if (runtime_deadline(r['name']) or 0) > now]


class Attachment:
    """The driver's side of one job: heartbeat, progress, fetching outputs as frames finish."""

    def __init__(self, colab, auth, rt, config, out_dir, ledger, a):
        self.colab, self.auth, self.rt, self.a = colab, auth, rt, a
        self.config, self.meta = config, config['meta']
        self.rid = config['runtime'].rsplit('/', 1)[-1]
        self.job = posixpath.join(REMOTE_ROOT, self.rid)
        self.out_dir, self.ledger = out_dir, ledger
        self.grace = config['grace_seconds']
        self.credited = set()
        self.fetched = []
        self.times = {}      # path under out/ -> modified time, on the runtime's clock
        self.have = {}       # path under out/ -> the modified time of the copy this command brought home
        self.status = {}
        self.encoded = None
        self.projection = None   # what the rest of a frame job will take, once the first frames are timed
        self.over_budget = self.stopping = False
        self.last_beat = 0.0
        self.last_kernel_ping = 0.0  # `wait` may come long after the last ping: ping first thing

    def beat_every(self):
        return min(60, self.grace / 3)

    @contextlib.contextmanager
    def keepalive(self):
        """Keep the heartbeat (and the kernel keep-alive) going during a long fetch or encode: in attached
        mode the agent deletes the runtime after grace_seconds without one, and Colab reclaims it after
        ~25 minutes without code, even when the job is over and outputs are pending."""
        stop = threading.Event()

        def loop():
            every = self.config.get('keepalive_seconds', KEEPALIVE_SECONDS) or 3600
            while not stop.wait(max(0.2, min(self.beat_every() - (time.time() - self.last_beat),
                                             every - (time.time() - self.last_kernel_ping)))):
                if time.time() - self.last_beat >= self.beat_every():
                    try:
                        self.heartbeat()
                    except Exception as e:  # noqa: BLE001 - a missed beat is retried; never kill the fetch
                        log(f'心跳失败（稍后再试）：{e}')
                self.keep_kernel_busy()
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()

    def beat_files(self):
        # The agent may need this token up to `grace` seconds after the last heartbeat, then a few
        # minutes of retries: hand over one that lives that long. (It tries the token-free unassign first.)
        return {'ctl/token.json': json.dumps({
            'api': API, 'access_token': self.auth.token(min_valid=min(self.grace + 300, 3000)),
            'quota_project': self.auth.quota}).encode(),
            'ctl/heartbeat': str(time.time()).encode()}

    def heartbeat(self):
        for rel, data in self.beat_files().items():
            self.rt.put(f'{self.job}/{rel}', data, verify=False)
        self.last_beat = time.time()

    def pause(self):
        """Seconds until the next look at the job. A job that has just started is looked at every 2 s,
        so a short one is noticed as soon as it ends; the gap grows to --poll (15 s) within 2.5 minutes."""
        age = time.time() - (self.meta.get('launched') or time.time())
        return min(self.a.poll, max(FAST_POLL_SECONDS, age / 10))

    def keep_kernel_busy(self):
        """Colab gives a runtime back after about 25 minutes in which no code ran in its kernel through
        Colab, however busy the job keeps the GPU: the job runs in a process of its own, and neither file
        transfers nor code the runtime runs in its own kernel count (measured 2026-12-13). Code run
        through Colab's MCP endpoint does count, so run `pass` that way every few minutes, on this
        job's own runtime only."""
        every = self.config.get('keepalive_seconds', KEEPALIVE_SECONDS)
        if not every or time.time() - self.last_kernel_ping < every:
            return
        self.last_kernel_ping = time.time()
        try:
            self.colab.mcp('execute_code', {'runtime': self.config['runtime'], 'code': 'pass'}, timeout=120)
        except Exception as e:  # noqa: BLE001 - try again next round
            log(f'保活失败（稍后再试）：{e}')

    def read_status(self):
        raw = self.rt.read(f'{self.job}/ctl/status.json')
        self.status = json.loads(raw) if raw else {}
        return self.status

    def frames_total(self):
        return len(parse_frames(self.meta['todo'])) if self.meta.get('todo') else 0

    def frames_done(self):
        return sum(s['end'] - s['start'] + 1 for s in self.status.get('segments', []) if s['state'] == 'done')

    def follow(self, until):
        """Poll until the job ends (returns its status) or `until` (epoch) passes (returns None)."""
        a = self.a
        log_path = self.out_dir / 'job.log'
        offsets = self.ledger.data.setdefault('log_offsets', {})
        offset, last_line, last_print = offsets.get(self.rid, 0), '', 0.0
        errors, agent_seen, agent_moved = 0, None, time.monotonic()
        limit = self.meta['launched'] + self.config['max_seconds'] + self.grace + 120
        while True:
            try:
                if time.time() - self.last_beat > self.beat_every():
                    self.heartbeat()
                chunk = self.rt.read(f'{self.job}/job.log', offset) or b''
                status = self.read_status()
                self.keep_kernel_busy()
                if any(s['state'] == 'done' and (s['start'], s['end']) not in self.credited
                       for s in status.get('segments', [])):
                    self.fetch(lenient=True)  # a file that fails now is fetched on a later round
                    self.check_budget()
                if self.over_budget and not self.stopping:
                    self.rt.put(f'{self.job}/ctl/stop', b'1')
                    self.stopping = True
                errors = 0
            except (Gone, TooBig):
                raise
            except Fail as e:  # a network blip should not throw away a long render
                errors += 1
                log(f'查询进度失败（第 {errors} 次）：{e}')
                if errors >= 6:
                    raise
                time.sleep(self.pause())
                continue
            if chunk:
                offset += len(chunk)
                offsets[self.rid] = offset
                with open(log_path, 'ab') as f:
                    f.write(chunk)
                lines = [x.strip() for x in chunk.decode('utf-8', 'replace').replace('\r', '\n').split('\n')]
                last_line = next((x for x in reversed(lines) if x), last_line)
            state = status.get('state', 'starting')
            if time.time() - last_print >= a.report or state not in ('starting', 'running'):
                frames = f' · 帧 {self.frames_done()}/{self.frames_total()}' if self.meta.get('todo') else ''
                log(f'{state} · 已运行 {(time.time() - self.meta["launched"]) / 60:.1f} 分钟{frames} · {last_line[:160]}')
                last_print = time.time()
            if state not in ('starting', 'running'):
                return status
            if status.get('agent_time') != agent_seen:  # compared by change, so clock skew does not matter
                agent_seen, agent_moved = status.get('agent_time'), time.monotonic()
            elif time.monotonic() - agent_moved > a.stall_seconds:
                raise Fail('实例上的看门程序停止响应。')
            if time.time() > limit:
                raise Fail('超过时间上限，强制结束。')
            if until and time.time() > until:
                return None
            time.sleep(self.pause())

    def fetch(self, rescue=False, lenient=False):
        """Bring home files under out/ that are new or changed, then credit the frame segments that had
        finished before the listing. A rescue (after an error) has 90 seconds and skips no frame checks.
        Lenient (between segments, while the job runs): a file that fails is skipped and fetched on a
        later round, and nothing is credited this round.

        While the job runs, the frames of a segment that has not finished stay where they are: the newest
        may be half written, and a half frame at home would count as done if the runtime then went away
        (frames_on_disk trusts any file). They come with their segment."""
        status = self.read_status() if not rescue else self.status
        finished = [(s['start'], s['end']) for s in status.get('segments', []) if s['state'] == 'done']
        settled = {f for s, e in finished for f in range(s, e + 1)}
        running = status.get('state', 'starting') in ('starting', 'running')
        rx = frame_pattern(self.meta['frame_files']) if self.meta.get('frame_files') else None
        wanted = self.meta.get('get') or ['*']
        out_root = posixpath.join(self.job, 'out').lstrip('/')
        files = []
        for p, size, modified in self.rt.walk(out_root):
            rel = posixpath.relpath(p, out_root)
            if any(fnmatch.fnmatch(rel, g) for g in wanted) and not any(
                    fnmatch.fnmatch(rel, g) for g in self.meta.get('skip', [])):
                self.times[rel] = modified
                frame = rx.match(rel) if rx and running and not rescue else None
                if frame and int(frame.group(1)) not in settled:
                    continue
                files.append((p, rel, size, modified))

        def home(rel, size, modified):
            """Already here, and not rewritten on the runtime since this command fetched it."""
            f = self.out_dir / rel
            return f.is_file() and f.stat().st_size == size and self.have.get(rel, modified) == modified
        when = {rel: modified for _, rel, _, modified in files}
        new = [(p, rel, size) for p, rel, size, modified in files if not home(rel, size, modified)]
        total = sum(size for *_, size in new)
        if total > self.meta['max_download_mb'] * 1e6:
            if not rescue and self.shrink(new):
                return self.fetch()
            raise TooBig(f'产物 {total / 1e6:.0f} MB 超过 --max-download-mb {self.meta["max_download_mb"]:.0f}，'
                       '也没有能压成视频的帧。只取需要的文件（--get），或调高 --max-download-mb。')
        if new:
            log(('抢救' if rescue else '取回') + f' {len(new)} 个文件（{sum(s for *_, s in new) / 1e6:.1f} MB）到 {self.out_dir} …')
        deadline = time.time() + 90
        complete = True
        with self.keepalive():
            if len(new) >= self.a.bundle_files > 0 and not rescue:
                new = self.bundle(new, when)
            # Several at a time: a request costs the same wait whatever its size, and the runtime sends
            # eight files as fast as one.
            stop = threading.Event()

            def one(item):
                p, rel, size = item
                if rescue and time.time() > deadline:
                    return False
                try:
                    self.rt.download(p, self.out_dir / rel, size)
                except Gone:
                    stop.set()
                    raise
                except Fail as e:
                    if not (lenient or rescue):
                        stop.set()  # the files already on their way still come; no new ones start
                        raise
                    log(f'{rel} 这次没取回（{e}），' + ('先跳过。' if rescue else '下一轮再取。'))
                    return None
                return True

            failed = None
            for (p, rel, size), (ok, error) in zip(new, parallel(one, new, stop, getattr(self.a, "fetch_threads", None))):
                if ok:
                    self.got(rel, when)
                    continue
                complete = False
                failed = failed or error
            if failed:
                raise failed
            if rescue and time.time() > deadline and not complete:
                log('抢救时间到，剩下的不取了。')
        if complete and finished:
            self.ledger.add_done(f for s, e in finished for f in range(s, e + 1))
            self.credited.update(finished)
            self.ledger.save()
        if rx and (rescue or not running):
            # The frame that was being written when the job was stopped (on request, at its time limit,
            # by an error) may be cut short: render it again.
            cut = [s for s in status.get('segments', []) if s['state'] != 'done']
            on_disk = frames_on_disk(self.out_dir, self.meta['frame_files'])
            partial = [f for s in cut for f in on_disk if s['start'] <= f <= s['end'] and f not in settled]
            if partial:
                newest = on_disk[max(partial)]
                newest.unlink()
                if str(newest) in self.fetched:
                    self.fetched.remove(str(newest))

    def got(self, rel, when):
        """Note a file that has just come home."""
        path = str(self.out_dir / rel)
        if path not in self.fetched:
            self.fetched.append(path)
        self.have[rel] = when.get(rel)
        if self.meta.get('drive'):  # --drive sends them on at the end, whichever command that is
            names = self.ledger.data.setdefault('outputs', [])
            if rel not in names:
                names.append(rel)

    def bundle(self, files, when):
        """A great many files to bring home: each costs a request (0.1 s on 2026-12-15, but about 1 s
        on 2026-12-13, when 200 files of 50 KB took 3 minutes one by one and 433 frames took so long that
        the runtime went mid-way). So tar them on the runtime, fetch the one archive, unpack it here.
        The tar costs one code execution (2 s and one of the few Colab allows a minute), so fewer than
        BUNDLE_FILES come one by one, FETCH_THREADS at a time, which is faster.
        Returns the files still to fetch one by one: none, or all of them if bundling failed."""
        job = '/' + self.job.lstrip('/')
        tag = uuid.uuid4().hex[:8]
        listing, tar = f'{job}/ctl/bundle-{tag}.list', f'{job}/ctl/bundle-{tag}.tar'
        total = sum(size for *_, size in files)
        try:
            self.rt.put(listing, b'\0'.join(rel.encode() for _, rel, _ in files))
            code = ('import os, subprocess\n'
                    f'r = subprocess.run(["tar", "-cf", {tar + ".part"!r}, "--null", "-T", {listing!r}], '
                    f'cwd={job + "/out"!r}, capture_output=True, text=True)\n'
                    # 1: a file changed while it was read (a frame still being written); its copy in the
                    # archive is cut to the size tar first saw, and a later round fetches it again.
                    'ok = r.returncode in (0, 1)\n'
                    f'os.replace({tar + ".part"!r}, {tar!r}) if ok else None\n'
                    f'print("BUNDLE_RC", 0 if ok else r.returncode, os.path.getsize({tar!r}) if ok else -1)\n'
                    'print(r.stderr[-800:])\n')
            result = json.dumps(self.colab.mcp('execute_code', {'runtime': self.config['runtime'], 'code': code},
                                               timeout=600), ensure_ascii=False)
            m = re.search(r'BUNDLE_RC 0 (\d+)', result)
            if not m:
                raise Fail('打包失败：' + result[-500:])
            local = self.out_dir / f'.bundle-{tag}.tar'
            started = time.time()
            self.rt.download(tar.lstrip('/'), local, int(m.group(1)))
            log(f'{len(files)} 个文件（{total / 1e6:.1f} MB）在实例上打成一个包取回，用时 {time.time() - started:.0f} 秒。')
            self.unpack(local, {rel for _, rel, _ in files}, when)
        except Gone:
            raise
        except Fail as e:
            log(f'打包取回没成（{e}），改为逐个文件取回。')
            return files
        finally:
            for path in (listing, tar):
                with contextlib.suppress(Exception):
                    self.rt.remove(path.lstrip('/'))
        return []

    def unpack(self, local, expected, when):
        """Put the files of a bundle in place: only the ones asked for, each written whole then renamed."""
        try:
            with tarfile.open(local) as tar:
                members = [m for m in tar.getmembers() if m.isfile()]
                if {m.name for m in members} != expected:
                    raise Fail(f'包里的文件跟要取的对不上（{len(members)} 个，应为 {len(expected)} 个）')
                for m in members:
                    dest = self.out_dir / m.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    part = dest.with_name(dest.name + '.part')
                    with tar.extractfile(m) as src, open(part, 'wb') as out:
                        shutil.copyfileobj(src, out)
                    part.replace(dest)
                    self.got(m.name, when)
        except (tarfile.TarError, OSError) as e:
            raise Fail(f'解包失败：{e}')
        finally:
            with contextlib.suppress(OSError):
                local.unlink()

    def shrink(self, files):
        """Too much to bring home: encode the biggest folder of image frames into an H.264 video on the
        runtime (NVENC when it can) and bring that home instead of the frames."""
        if self.meta.get('requested'):  # a frame job brings its frames home segment by segment
            return False
        groups = {}
        for _, rel, size in files:
            ext = posixpath.splitext(rel)[1].lower()
            if ext in ('.png', '.jpg', '.jpeg', '.exr', '.tif', '.tiff', '.webp', '.bmp'):
                groups.setdefault((posixpath.dirname(rel), ext), []).append(size)
        if not groups:
            return False
        (folder, ext), sizes = max(groups.items(), key=lambda kv: sum(kv[1]))
        if len(sizes) < 2:
            return False
        out = '/' + posixpath.join(self.job, 'out').lstrip('/')
        frames = posixpath.join(out, folder, '*' + ext)
        video = posixpath.join(out, (folder.replace('/', '-') or 'frames') + '.mp4')
        fps = self.meta.get('fps') or 24
        log(f'产物超过 --max-download-mb {self.meta["max_download_mb"]:.0f}：把 {folder or "out"}/ 下 {len(sizes)} 帧'
            f'（{sum(sizes) / 1e6:.0f} MB）在实例上合成 {posixpath.basename(video)}（{fps} 帧/秒）带回，帧留在实例上。')
        script = (f'export JOB={shlex.quote(self.job)}; source {shlex.quote(self.job)}/lib/lib.sh && '
                  f'encode_frames {shlex.quote(frames)} {fps} {shlex.quote(video)}')
        code = ('import subprocess\n'
                f'r = subprocess.run(["bash", "-c", {script!r}], capture_output=True, text=True)\n'
                'print("ENCODE_RC", r.returncode)\nprint(r.stderr[-1500:])\n')
        try:
            with self.keepalive():
                result = self.colab.mcp('execute_code', {'runtime': self.config['runtime'], 'code': code}, timeout=660)
        except Fail as e:
            log(f'合成视频失败：{e}')
            return False
        text = json.dumps(result, ensure_ascii=False)
        if 'ENCODE_RC 0' not in text:
            log('合成视频失败：' + text[-800:])
            return False
        self.meta.setdefault('skip', []).append(posixpath.join(folder, '*' + ext) if folder else '*' + ext)
        self.encoded = posixpath.basename(video)
        return True

    def rescue(self):
        """After an error: stop the job, then bring home whatever frames it finished, briefly."""
        try:
            self.rt.put(f'{self.job}/ctl/stop', b'1')
            give_up = time.time() + 3 * self.a.tick + 5
            while time.time() < give_up:
                if self.read_status().get('state') not in ('starting', 'running'):
                    break
                time.sleep(max(self.a.tick / 2, 0.1))
            self.fetch(rescue=True)
        except Exception as e:  # noqa: BLE001 - the rescue is a bonus; the runtime must still be deleted
            log(f'抢救产物失败：{type(e).__name__}: {e}')

    def measure(self):
        """(seconds per frame, start-up seconds of each run, exact). Exact: taken from the gaps between
        the frame files' times, so the start-up (Blender download, shader compile) is not counted in."""
        segs = [s for s in self.status.get('segments', []) if s['state'] == 'done' and s.get('ended')]
        if not segs:
            return None, None, False
        span = sum(s['ended'] - s['began'] for s in segs)
        frames = sum(s['end'] - s['start'] + 1 for s in segs)
        if self.meta.get('frame_files'):
            # One time per frame: when its frame file was written. A frame may write other files too
            # (passes, previews), and the gaps between those are not the time a frame takes.
            rx, done, by_frame = frame_pattern(self.meta['frame_files']), set(), {}
            for s in segs:
                done.update(range(s['start'], s['end'] + 1))
            for rel, t in self.times.items():
                m = rx.match(rel)
                if m and t and int(m.group(1)) in done:
                    by_frame[int(m.group(1))] = max(t, by_frame.get(int(m.group(1)), 0))
            times = sorted(by_frame.values())
        else:
            times = sorted(t for t in self.times.values() if t and segs[0]['began'] <= t <= segs[-1]['ended'] + 5)
            if len(times) != frames:  # not one file a frame: cannot tell which gaps are frames
                times = []
        gaps = [b - a for a, b in zip(times, times[1:]) if b - a > 0.01]
        each = sorted(gaps)[len(gaps) // 2] if gaps else span / frames
        overhead = max(0.0, span / len(segs) - each * frames / len(segs))
        return each, overhead, bool(gaps)

    def per_frame(self):
        """Seconds per frame, from file times when there are two or more frames, and per-run start-up."""
        return self.measure()[:2]

    def check_budget(self):
        """Once, when the first frames of a frame job are home: say what the rest will take, and mark the
        job over budget when that is more than it has left. This is what `estimate` would have said, without
        a runtime of its own.

        The first run's start-up (Blender download, shader compile) happens once, so only the rendering
        itself is projected: the gaps between the frame files' times, times the frames left. That is the
        least the rest can cost, so stopping on it is never a false alarm. Without frame files to time,
        the start-up cannot be told from rendering: wait for a second run and take its time per frame."""
        if (self.projection is not None or not self.credited or not self.meta.get('todo')
                or self.meta.get('estimate') or getattr(self.a, 'estimate_only', False)):
            return
        each, overhead, exact = self.measure()
        done = [s for s in self.status.get('segments', []) if s['state'] == 'done' and s.get('ended')]
        if each is None:
            return
        if not exact:
            if len(done) < 2:
                return
            last = done[-1]
            each, overhead = (last['ended'] - last['began']) / (last['end'] - last['start'] + 1), 0.0
        left = parse_frames(self.meta['todo']) - self.ledger.done()
        seconds = len(left) * each
        rate = self.meta['rate']
        self.projection = {'spec': self.meta['spec'], 'seconds_per_frame': round(each, 2), 'frames_left': len(left),
                           'minutes': round(seconds / 60, 1), 'cu': round(rate * seconds / 3600, 2)}
        if 'timing' not in self.ledger.data:  # a rerun of this job then knows before it opens a runtime
            self.ledger.data['timing'] = {
                'per_frame': round(each, 2), 'overhead': 0.0,
                'setup': round((self.meta.get('setup_seconds') or 0) + overhead, 1),
                'spec': self.meta['spec'], 'measured': time.strftime('%Y-%m-%d %H:%M')}
            self.ledger.save()
        budget = self.meta.get('budget_cu')
        text = (f'按测得的速度（{self.meta["spec"]} 每帧约 {each:.1f} 秒），剩下 {len(left)} 帧预计 '
                f'{seconds / 60:.0f} 分钟、约 {self.projection["cu"]:.1f} CU')
        if budget is None:  # a job started by an older version: no budget on record
            return log(text + '。')
        room = budget - self.ledger.committed()
        fits = self.projection['cu'] <= room
        self.projection.update(cu_room=round(room, 2), fits=fits,
                               frames_that_fit=min(len(left), int(max(0, room) / (rate * each / 3600))))
        if fits or self.meta.get('fill_budget'):
            return log(text + f'（预算还剩 {room:.1f}）' + ('。' if fits else '，超过预算：按 --fill-budget 渲到预算用完为止。'))
        log(text + f'，超过剩下的预算 {room:.1f} CU：现在就停，不把预算烧在渲不完的设置上。')
        self.over_budget = True

    def logs(self):
        for extra in ('ctl/agent.log', 'ctl/status.json'):
            data = self.rt.read(f'{self.job}/{extra}')
            if data:
                (self.out_dir / extra.replace('/', '-')).write_bytes(data)


def fingerprint(command, uploads):
    h = hashlib.sha256(command.encode())
    for local, remote in uploads:
        if remote.startswith('../lib/'):
            continue
        h.update(f'{remote}:{local.stat().st_size}'.encode())
        if local.stat().st_size < 50 << 20:
            h.update(local.read_bytes())
    return h.hexdigest()[:16]


def project(ledger, frames, rate, segment_seconds):
    """Minutes and compute units the given frames should take, from what this job has measured."""
    est = ledger.data.get('timing')
    if not est or not frames:
        return None
    work = len(frames) * est['per_frame']
    runs = max(1, -(-work // segment_seconds))
    seconds = est['setup'] + runs * est['overhead'] + work + 120
    return {'minutes': round(seconds / 60, 1), 'cu': round(rate * seconds / 3600, 2)}


def summarize(summary, att, ledger, rate):
    """Fill the SUMMARY's frames, cost and next-step fields."""
    if att and att.meta.get('requested'):
        requested = parse_frames(att.meta['requested'])
        done = ledger.done() & requested
        if att.meta.get('frame_files'):
            done |= set(frames_on_disk(att.out_dir, att.meta['frame_files'])) & requested
        summary['frames'] = {'requested': att.meta['requested'], 'done': ranges_text(done),
                             'missing': ranges_text(requested - done)}
    summary['cu'] = round(ledger.data['spent_cu'], 2)
    summary['cu_note'] = f'粗估，按 {rate} CU/小时；准确余额只能在 Colab 网页看'


def start_job(a, colab, auth, guard, ledger, out_dir, summary, command, uploads, frames, requested):
    """Sweep, pick a GPU within budget, create the runtime, upload, start the agent. Returns an Attachment."""
    runtimes = colab.runtimes()
    live = {r['name'] for r in runtimes}
    if not a.no_sweep:
        summary['swept'] = sweep(colab, quiet=True, runtimes=runtimes)
        live -= set(summary['swept'])
    ledger.settle(live)
    same = [rid for rid in ledger.data['open'] if 'runtimes/' + rid in live]
    if same and not a.parallel:
        raise AlreadyRunning(f'这个任务（{out_dir}）已经有实例在跑：{same[0]}。接上它看进度、取产物：跑 next；'
                             f'确定不要它了：`{me()} cancel {same[0]}`。确实要再开一台同时跑，加 --parallel。',
                             next=wait_command(same[0], a))
    others = [n.rsplit('/', 1)[-1] for n in busy_jobs(runtimes) if n in live and n.rsplit('/', 1)[-1] not in same]
    if others:
        log(f'提醒：账号里还有本工具开的其他实例在跑（{", ".join(others)}），多半是别的会话的任务，不要动它们。')
    cap = cu_cap()
    budget = a.max_cu or cap
    if budget > cap:
        raise OverBudget(f'--max-cu {budget:g} 超过上限 COLAB_MAX_CU={cap:g}。降低设置（采样、分辨率、帧数）让任务装进上限；'
                   '要花更多，由人调高 COLAB_MAX_CU。')
    left = budget - ledger.committed()
    if left < 0.05:
        raise OverBudget(f'这个任务（{out_dir}）已经花了约 {ledger.committed():.1f} CU，到了预算 {budget:g}。'
                   '降低设置（采样、分辨率、帧数）换个 --name 重来，或在回复里说明还差多少、需要人调高 COLAB_MAX_CU。')
    specs = colab.specs()
    candidates = pick_specs(specs, a.gpu.split(','), a.high_mem)
    if not candidates:
        eligible = ', '.join(describe(s['key']) for s in specs if s.get('eligible')) or '无'
        raise NoGpu(f'没有可用的 {a.gpu}。这个账号现在能用的：{eligible}')
    if frames and not a.estimate_only:
        guess = project(ledger, frames, rate_of(candidates[0]), a.segment_minutes * 60)
        if guess:
            summary['projected'] = guess
            log(f'按测得的速度，剩下 {len(frames)} 帧预计 {guess["minutes"]:.0f} 分钟、约 {guess["cu"]:.1f} CU'
                f'（预算还剩 {left:.1f}）。')
            if guess['cu'] > left:
                raise OverBudget(f'预计要 {guess["cu"]:.1f} CU，超过这个任务剩下的预算 {left:.1f} CU（上限 COLAB_MAX_CU={cap:g}）。'
                           '降低设置（采样、分辨率、帧数）后换个 --name 先 estimate；装不进就只渲一部分帧，'
                           '在回复里说明剩下的需要多少 CU。')
    total = sum(f.stat().st_size for f, _ in uploads)
    upload_s = total / UPLOAD_BYTES_PER_SECOND
    keep = a.keep_minutes * 60 if a.detached else 2 * a.grace_minutes * 60
    grace = a.grace_minutes * 60
    t0 = time.time()
    give_up, pause = time.time() + a.wait_gpu * 60, 30
    if a.wait_for is not None:  # --for: be back in time, and say to run the same command again
        give_up = min(give_up, max(time.time(), STARTED + a.wait_for * 60 - 30))
    while True:
        got, skipped, busy = None, [], []
        for key in candidates:
            rate = rate_of(key)
            by_budget = left / rate * 3600 - SETUP_SECONDS - upload_s - (keep if a.detached else 0)
            if by_budget < 60:
                skipped.append(describe(key))
                log(f'{describe(key)} 每小时约 {rate} CU，剩下的预算 {left:.2f} CU 不够跑，跳过。')
                continue
            max_s = min(a.max_minutes * 60, by_budget)
            limit_state = 'budget' if by_budget < a.max_minutes * 60 else ('partial' if frames else 'timeout')
            hard = max_s + keep + SETUP_SECONDS + upload_s
            # The deadline is written into the id so a later sweep can tell a stray runtime from a live job.
            rid = f'{PREFIX}d{int((time.time() + hard) / 60) + 1}-{uuid.uuid4().hex[:6]}'
            name = 'runtimes/' + rid
            guard.names.append(name)
            log(f'申请 {describe(key)} 实例 {rid} …')
            try:
                colab.create(rid, key)
            except ApiError as e:
                if e.status in ('FAILED_PRECONDITION', 'RESOURCE_EXHAUSTED', 'UNAVAILABLE'):
                    busy.append(f'{describe(key)}（{e.reason or e.status}）')
                    log(f'{describe(key)} 现在拿不到（{e.status} {e.reason}），换下一个。')
                    forget_if_never_made(colab, guard, name)
                    continue
                raise
            got = key
            break
        if got:
            break
        if not busy:
            raise OverBudget(f'剩下的预算 {left:.2f} CU 不够开任何一台候选（{", ".join(skipped)}）。'
                       '降低设置换个 --name 重来，或在回复里说明需要人调高 COLAB_MAX_CU。')
        if time.time() + 1 > give_up:
            raise NoGpu(f'等了 {min(a.wait_gpu, (give_up - t0) / 60):.2g} 分钟，候选都拿不到：{"、".join(busy)}。'
                        '换 --gpu（比如加上 T4），或过一阵再跑。')
        wait = min(pause, give_up - time.time())
        log(f'候选都拿不到，{wait:.0f} 秒后再试（最多等到 {time.strftime("%H:%M", time.localtime(give_up))}）…')
        time.sleep(wait)
        pause = min(300, pause * 2)
    key = got
    created = time.time()
    ledger.open(rid, rate, created, created + hard, rerun=same_command(), frames=bool(requested))
    remember_out_dir(out_dir)
    if created - t0 > 60:
        summary['gpu_waited_minutes'] = round((created - t0) / 60, 1)
    rt = Runtime(colab, name)
    summary.update(job=rid, runtime=name, spec=describe(key))
    if limit_state == 'budget':
        log(f'预算 {budget:g} CU（已花约 {ledger.committed():.1f}）按 {describe(key)} 约 {rate} CU/小时，'
            f'任务最多跑 {max_s / 60:.0f} 分钟。')
    log(f'实例就绪，用时 {time.time() - t0:.0f} 秒。上传 {len(uploads)} 个文件（{total / 1e6:.1f} MB）…')
    config = {'cmd': command, 'runtime': name, 'max_seconds': max_s, 'grace_seconds': grace,
              'hard_seconds': max_s + keep, 'tick_seconds': a.tick, 'env': dict(a.env),
              'keepalive_seconds': a.keepalive,
              'detached': a.detached, 'keep_seconds': keep, 'limit_state': limit_state,
              'frames': {'todo': frame_ranges(frames), 'first': a.first_frames,
                         'target_seconds': a.segment_minutes * 60,
                         'per_frame': (ledger.data.get('timing') or {}).get('per_frame')} if frames else None,
              'meta': {'name': a.name, 'out_dir': str(out_dir), 'get': a.get, 'max_download_mb': a.max_download_mb,
                       'frame_files': a.frame_files, 'requested': requested, 'fps': a.fps,
                       'todo': ranges_text(frames) if frames else None, 'spec': describe(key), 'rate': rate,
                       'created': created, 'launched': None, 'drive_tmp': getattr(a, 'drive_tmp', None),
                       'budget_cu': budget, 'fill_budget': a.fill_budget, 'rerun': same_command(),
                       'drive': a.drive, 'estimate': getattr(a, 'estimate', None)}}
    att = Attachment(colab, auth, rt, config, out_dir, ledger, a)
    log(f'启动任务：{command.replace(PULL, "")}' + (f'（帧 {ranges_text(frames)}）' if frames else ''))
    send_job(att, uploads)
    return att


def send_job(att, uploads):
    """Put the job's files on the runtime and start its agent.

    Every request to a runtime costs about a second whatever its size (measured 2026-12-13), and a job is
    some twenty small files in six folders: sent one by one, that was 57 requests before the job could
    start. So they go as one tar, which the launch code unpacks on the runtime: 3 requests plus one per
    folder level of the job's path. Files over one upload chunk, or outside the job's folder, still go one
    by one, and so does everything if the tar does not work out (or with --bundle-files 0)."""
    a, rt, config, job = att.a, att.rt, att.config, '/' + att.job.strip('/')
    files = {'agent.py': (HERE / 'remote_agent.py').read_bytes()}
    if getattr(a, 'drive_json', None):  # where the runtime finds staged --put files and its download cache
        files['ctl/drive.json'] = json.dumps(a.drive_json).encode()
    for local, remote in uploads:
        files[posixpath.normpath(posixpath.join(job, 'in', remote))] = local
    inside = lambda path: not path.startswith('/') or path.startswith(job + '/')  # noqa: E731
    packed = {path: data for path, data in files.items() if a.bundle_files > 0 and inside(path)
              and (isinstance(data, bytes) or data.stat().st_size <= CHUNK)}

    def one_by_one(which):
        made = set()
        for path, data in which.items():
            target = posixpath.join(job, path)
            if posixpath.dirname(target) not in made:
                rt.mkdir(posixpath.dirname(target))
                made.add(posixpath.dirname(target))
            rt.put(target, data)

    def launch(bundle):
        for attempt in range(3):  # LAUNCH checks the agent's pid first, so calling it again is safe
            try:
                result = json.dumps(att.colab.mcp('execute_code', {
                    'runtime': config['runtime'], 'code': LAUNCH.format(job=job, bundle=bundle)}, timeout=180),
                    ensure_ascii=False)
                if 'CLAUDE_AGENT_READY' not in result:
                    raise Fail('启动任务没有回应：' + result[:500])
                att.last_kernel_ping = time.time()  # the launch was code run through Colab: no ping yet
                return
            except Fail as e:
                if attempt == 2:
                    raise
                log(f'启动任务第 {attempt + 1} 次失败，{5 * (attempt + 1)} 秒后再试：{e}')
                time.sleep(5 * (attempt + 1))

    def stamp():
        """The files that say when the job starts: written last, just before the launch."""
        config['meta']['launched'] = time.time()
        config['meta']['setup_seconds'] = round(config['meta']['launched'] - config['meta']['created'], 1)
        return {**att.beat_files(), 'ctl/config.json': json.dumps(config).encode()}

    one_by_one({path: data for path, data in files.items() if path not in packed})
    if packed:
        try:
            rt.mkdir(job)
            with tempfile.TemporaryDirectory(prefix='colab-gpu-') as tmp:
                local = Path(tmp) / 'job.tar'
                with tarfile.open(local, 'w') as tar:
                    for path, data in {**packed, **stamp()}.items():
                        info = tarfile.TarInfo(posixpath.relpath(path, job) if path.startswith('/') else path)
                        info.size = len(data) if isinstance(data, bytes) else data.stat().st_size
                        with (contextlib.nullcontext(None) if isinstance(data, bytes) else open(data, 'rb')) as f:
                            tar.addfile(info, f or io.BytesIO(data))
                rt.put(f'{job}/job.tar', local)
            att.last_beat = time.time()
            return launch(f'{job}/job.tar')
        except Gone:
            raise
        except Fail as e:
            with contextlib.suppress(Fail):
                if rt.read(f'{job}/ctl/agent.pid'):
                    # The launch did run and only its answer was lost: the job is going. Sending its
                    # files again would rewrite a script while bash reads it.
                    return log(f'启动任务的回应丢了（{e}），但任务已经在实例上跑起来了。')
            log(f'打包上传没成（{e}），改为逐个文件上传。')
            one_by_one(packed)
    one_by_one(stamp())
    att.last_beat = time.time()
    launch(None)


def forget_if_never_made(colab, guard, name):
    """A create that Colab refused made nothing: keep its name out of the clean-up report, which would
    otherwise list a "deleted" runtime for every try while waiting for a GPU."""
    try:
        if colab.exists(name):
            return
    except (ApiError, Fail):
        return  # cannot tell: leave it to the guard
    guard.names.remove(name)


def state_file():
    return Path(os.environ.get('COLAB_GPU_STATE') or Path.home() / '.cache' / 'colab-gpu' / 'out_dirs.json')


def remember_out_dir(out_dir):
    """Note where this machine keeps a job's ledger, so `wait` without a name finds this machine's jobs."""
    path = state_file()
    try:
        dirs = json.loads(path.read_text())
    except (OSError, ValueError):
        dirs = []
    dirs = [d for d in dirs if d != str(out_dir)][-49:] + [str(out_dir)]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dirs, ensure_ascii=False))
    except OSError as e:
        log(f'提醒：记不下任务目录（{e}），之后 wait 要写上任务名。')


def open_jobs(shared=True):
    """{runtime id: output folder} of the runtimes that ledgers say are still open. The ledgers are the ones
    this machine's runs wrote and, with `shared`, every one in the project's shared renders folder, which
    other threads of the project write to as well."""
    try:
        dirs = set(json.loads(state_file().read_text()))
    except (OSError, ValueError, TypeError):
        dirs = set()
    if shared:
        with contextlib.suppress(OSError):
            dirs.update(str(d) for d in default_out_dir('x', stable=True).parent.iterdir() if d.is_dir())
    jobs = {}
    for d in sorted(dirs):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            for rid in json.loads((Path(d) / '.colab-gpu.json').read_text()).get('open', {}):
                jobs[rid] = Path(d)
    return jobs


def local_jobs(shared=True):
    """Ids of the runtimes that open_jobs lists: this session's jobs (or this project's), as opposed to
    other sessions' jobs on the account."""
    return set(open_jobs(shared))


def gone_job(rid):
    """`wait` for a job whose runtime no longer exists, as when Colab reclaimed it while no command
    followed it. The runtime took its config along, so the ledger says what to run: settle its cost and
    print the SUMMARY. Returns None when no ledger here knows the job (the name is probably wrong)."""
    home = open_jobs().get(rid)
    if home is None:
        return None
    ledger = Ledger(home)
    info = ledger.data['open'].get(rid) or {}
    ledger.close(rid)
    summary = {'job': rid, 'state': 'error', 'kind': 'infra', 'out_dir': str(home), 'cu': ledger.data['spent_cu'],
               'error': f'实例 {rid} 已经不在了：没有命令跟着时被 Colab 当空闲收回了，或任务结束后没人来取、自己删了。'}
    if info.get('rerun') and info.get('frames'):
        summary['next'] = info['rerun']
        summary['hint'] = '已取回的帧都在：跑 next（当初的 run 命令），只渲还缺的帧。'
    elif info.get('rerun'):
        summary['hint'] = (f'out_dir 里没有要的产物就重跑一次当初的命令：{info["rerun"]}'
                           '（重跑后在一个回合里接连跑 next）；再被收回就停下，在回复里说明。')
    else:
        summary['hint'] = '重跑当初的 run 命令；按帧段跑的只渲还缺的帧。'
    log('出错：' + summary['error'])
    print_summary(summary)
    return 1


def see_through(att, guard, summary, until):
    """Follow a started job until it ends, fetch everything, and let the guard delete the runtime.
    For a detached job, returns early with state 'running' when `until` passes, leaving it running."""
    detached = att.config['detached']
    if not detached and att.config['runtime'] not in guard.names:
        guard.names.append(att.config['runtime'])
    try:
        status = att.follow(until)
        if status is None:
            att.ledger.data.get('same_error', {}).pop(att.rid, None)
            summary['state'] = 'running'
            summary['next'] = wait_command(att.rid, att.a)
            if not detached:
                # A job started without --for, and this `wait` only looked in on it: the job is not over,
                # so the runtime stays. Its agent deletes it when no heartbeat comes for grace_seconds.
                guard.names.remove(att.config['runtime'])
            note_reclaim(att, summary)
            return
        summary.update(state=status['state'], exit_code=status.get('exit_code'))
        if att.over_budget and status['state'] == 'stopped':
            summary['state'] = 'budget'
        att.fetch()
        att.logs()
        att.ledger.data.get('same_error', {}).pop(att.rid, None)
    except (Gone, Interrupted):
        raise
    except Exception:  # anything else, expected or not: bring the finished frames home first
        if not detached:
            att.rescue()
        raise
    if detached:
        guard.names.append(att.config['runtime'])  # outputs are home: now it may go


def reclaim_time(att):
    """When a runtime that no command follows is likely to go: Colab reclaims it as idle some 20 minutes
    after code last ran on it through MCP; a job started without --for deletes itself sooner, when no
    heartbeat comes for its grace period; and no runtime outlives its hard deadline."""
    last = att.last_kernel_ping or att.meta.get('launched') or time.time()
    times = [last + IDLE_RECLAIM_MINUTES * 60,
             (att.meta.get('launched') or att.meta['created']) + att.config['hard_seconds']]
    if not att.config['detached']:
        times.append((att.last_beat or time.time()) + att.grace)
    return local_time(min(times))


def note_reclaim(att, summary):
    """A job left running: nobody runs code on its runtime now, so Colab reclaims it as idle unless a
    `wait` attaches before then (and a job started without --for misses its heartbeat). Say by when."""
    summary['reclaim_after'] = reclaim_time(att)
    if att.config['detached']:
        log(f'任务还在实例上跑。Colab 大约 {summary["reclaim_after"][11:16]} 起会把没人跟着的实例当空闲收回'
            f'（任务没跑完也一样）：现在就跑 next 接上。')
    else:
        summary['hint'] = (f'这个任务是不带 --for 开的，靠心跳活着：{att.grace / 60:g} 分钟收不到心跳实例就自删。'
                           '马上跑 next 接上。')
        log(f'任务还在实例上跑。它是不带 --for 开的：大约 {summary["reclaim_after"][11:16]} 起收不到心跳就自删，'
            '现在就跑 next 接上。')


def left_running(summary, att, e, next_command):
    """A command that followed a job ended in an error, and the runtime stays (the job has --for or
    --detach). Usually the next `wait` gets further. Not when the error is one a retry cannot cure: then
    `next` would send an agent round in circles while the runtime bills, so say what to do instead."""
    seen = att.ledger.data.setdefault('same_error', {})
    text = f'{type(e).__name__}: {e}'
    count = seen.get(att.rid, {}).get('count', 0) + 1 if seen.get(att.rid, {}).get('error') == text else 1
    seen[att.rid] = {'error': text, 'count': count}
    summary.pop('next', None)
    if isinstance(e, TooBig):
        summary['hint'] = (f"产物超过下载上限，实例和产物都还在。只取需要的：`{me()} wait {att.rid} --for 8 --get '通配符'`；"
                           f'或确认本地放得下后放宽上限：`{me()} wait {att.rid} --for 8 --max-download-mb N`。'
                           f'都不要了：`{me()} cancel {att.rid}`。')
    elif count >= SAME_ERROR_LIMIT:
        summary['hint'] = (f'同样的错误已经连续 {count} 次，再 wait 也一样，实例还在扣计算单元：'
                           f'跑 `{me()} cancel {att.rid}` 删掉它，再重跑当初的 run 命令'
                           '（按帧段跑的已取回帧都在，只渲还缺的）；在回复里说明。')
    else:
        summary['next'] = next_command
        summary['hint'] = ('任务已经结束，产物还在实例上：跑 next 再取一次，不要重跑（会多开一台）。'
                           if summary.get('job_state') else
                           '跟随时出错，任务还在实例上跑：跑 next 接上，不要重跑（会多开一台）。')


def job_ended(summary):
    """An error after the job itself was over (while fetching its outputs): the command did not succeed,
    whatever the job's own state says. Keep that state in job_state."""
    if summary['state'] not in ('running', 'not-started', 'error') and not summary['state'].startswith('interrupted'):
        summary['job_state'] = summary['state']
    summary['state'] = 'error'


def local_time(epoch):
    """An ISO 8601 time with its UTC offset: a cloud container runs on UTC, the person may not."""
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec='minutes')


def note_error(summary, e):
    """Record an exception in the SUMMARY: its text, its kind, and the next step when it names one."""
    summary['error'] = str(e) if isinstance(e, (Fail, ApiError)) else f'内部错误：{type(e).__name__}: {e}'
    summary['kind'] = error_kind(e)
    if getattr(e, 'next', None):
        summary['next'] = e.next
    if getattr(e, 'hint', None):
        summary['hint'] = e.hint


def error_kind(e):
    if isinstance(e, Fail):
        return e.kind
    if isinstance(e, ApiError) and e.http == 401:
        return 'credentials'
    return 'infra'


def triage(summary):
    """`kind` says what went wrong in one word; `ask_human` is true only for the two cases an agent
    cannot handle by itself: credentials, and a runtime that may still be running unconfirmed.
    `next`, when there is one, is always a command to run as it is; `hint` is the advice in words."""
    unconfirmed = [n for n, r in (summary.get('cleanup') or {}).items() if r == 'UNCONFIRMED']
    state = summary.get('state', '')
    if unconfirmed:
        summary['kind'] = 'unconfirmed'
        summary['next'] = f'{me()} cancel {unconfirmed[0].rsplit("/", 1)[-1]} && {me()} ls'
        summary['hint'] = '这台实例可能还在扣计算单元：跑 next 确认它已删掉，并告诉人。'
    elif 'kind' not in summary:
        kind = {'budget': 'budget', 'failed': 'job_failed', 'timeout': 'job_failed', 'error': 'infra'}.get(state)
        if kind:
            summary['kind'] = kind
    if summary.get('kind') == 'credentials':
        summary['next'] = f'{me()} doctor --setup'
        summary['hint'] = ('跑 next，把它指出的 SETUP.md 那一步告诉人，请人在云端环境里改好'
                           '（不要让人把值发进聊天），然后停下，不要拿 CPU 结果冒充。')
    elif summary.get('kind') == 'no_gpu':
        summary.setdefault('next', same_command())
        summary.setdefault('hint', '现在拿不到卡：过几分钟跑 next（同一条命令），或在 --gpu 里加上 T4。')
    elif summary.get('kind') == 'usage':
        summary.setdefault('hint', '命令写错了：照 error 改好再跑。写法见不带参数的 colab_gpu.py。')
    summary['ask_human'] = summary.get('kind') in ('credentials', 'unconfirmed')


_printed = []  # the SUMMARY line, once printed: main() prints one for errors that escape a command


SHOWN_OUTPUTS = 10  # paths in the printed SUMMARY; outputs_count has the number, summary.json the full list


def print_summary(summary):
    """The last line of run, estimate and wait. An agent reads it every round, so it stays short: empty
    fields are left out and a long list of outputs is cut (the whole summary is in out_dir/summary.json)."""
    triage(summary)
    _printed.append(summary)
    shown = {k: v for k, v in summary.items() if v not in (None, [], {}) and k != 'cu_note'}
    if len(summary.get('outputs') or []) > SHOWN_OUTPUTS:
        shown['outputs'] = summary['outputs'][:SHOWN_OUTPUTS]
        shown.setdefault('outputs_count', len(summary['outputs']))
    if len(summary.get('drive') or {}) > SHOWN_OUTPUTS:
        shown['drive'] = dict(list(summary['drive'].items())[:SHOWN_OUTPUTS])
        shown['drive_count'] = len(summary['drive'])
    print('SUMMARY ' + json.dumps(shown, ensure_ascii=False), flush=True)


def log_tail(out_dir, lines=12, width=240):
    """The end of the job's own log, for the SUMMARY of a failed job: what went wrong, without another
    command to read job.log."""
    try:
        with open(Path(out_dir) / 'job.log', 'rb') as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 8000))
            text = f.read().decode('utf-8', 'replace')
    except OSError:
        return None
    kept = [x.strip()[:width] for x in text.replace('\r', '\n').split('\n') if x.strip()]
    return kept[-lines:] or None


def finish(summary, att, ledger, guard, code_ok):
    """After the guard has run: charge the runtime, fill the SUMMARY, write it out, print it."""
    if guard:
        summary['cleanup'] = guard.report
    if guard and att:
        # Charge what we saw. UNCONFIRMED stays open and is charged at its worst case once it is gone.
        if guard.report.get(att.config['runtime']) == 'deleted':
            ledger.close(att.rid, time.time())
        if att.config['runtime'] not in guard.report and att.rid in ledger.data['open']:
            ledger.seen(att.rid)  # left running: a later run charges it to soon after now, not to its deadline
            summary.setdefault('reclaim_after', reclaim_time(att))
    if att:
        summarize(summary, att, ledger, att.meta['rate'])
        summary['outputs_count'] = len(att.fetched)
        if att.encoded:
            summary['encoded'] = att.encoded
        summary['outputs'] = list(att.fetched)
        if att.projection:
            summary['projected'] = att.projection
        ledger.save()
    rerun = (att.meta.get('rerun') if att else None) or (same_command() if sys.argv[1:2] != ['wait'] else None)
    if summary.get('state') == 'partial':
        if rerun:
            summary['next'] = rerun
        summary['hint'] = ('到了 --max-minutes，已渲的帧都已取回：' +
                           ('跑 next（同一条命令），会接着渲还缺的帧。' if rerun else '再跑一次当初的 run 命令，会接着渲还缺的帧。'))
    elif summary.get('state') == 'budget':
        fit = (att.projection or {}).get('frames_that_fit') if att else None
        summary['hint'] = ('预算不够渲完，已渲的帧都在。降低设置（采样、分辨率、帧数）换个 --name 重来；' + (
            f'或按现在的设置只渲一部分：预算内大约还能渲 {fit} 帧（把 --frames 缩小，或加 --fill-budget 渲到预算用完）；'
            if fit else '') + '在回复里说明还差多少帧、大约还要多少 CU，由人决定是否调高 COLAB_MAX_CU。'
            '不要拆成多次 run 绕过上限。')
    elif summary.get('state') in ('failed', 'timeout'):
        summary['log_tail'] = log_tail(summary['out_dir'])
        summary.setdefault('hint', '任务自己出错或超时：原因看 log_tail（完整日志在 out_dir 的 job.log），改好再跑；'
                                   '按帧段跑的已完成帧不会重渲。')
    triage(summary)
    out_dir = Path(summary['out_dir'])
    if out_dir.is_dir():
        with contextlib.suppress(OSError):
            (out_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print_summary(summary)
    return 0 if code_ok(summary) else 1


PULL = 'python3 "$LIB/drive.py" pull || exit 97\n'  # exit 97: staged files could not be pulled (see job.log)


def stage_for_run(a, drive, uploads, command, workdir, summary):
    """Send big --put files through Drive and tell the runtime where its Drive cache is.

    Runs before any runtime exists. Returns the uploads left for the runtime's own file API and the
    command, which pulls the staged files first. Sets a.drive_json (written to ctl/drive.json on the
    runtime) and a.drive_tmp (the folder to delete once the job is over).
    """
    a.drive_json = a.drive_tmp = None
    available = (a.drive_put_mb or not a.no_drive_cache) and not drive.unavailable()
    if available and not a.no_sweep:
        try:
            drive_sweep(drive, quiet=True)
        except (Fail, ApiError) as e:
            log(f'清理 Drive 临时文件失败，不影响这次任务：{e}')
    keep = a.keep_minutes * 60 if a.detached else 2 * a.grace_minutes * 60
    tmp_name = f'{PREFIX}d{int((time.time() + 7200 + a.max_minutes * 60 + keep) / 60) + 1}-{uuid.uuid4().hex[:6]}'
    puts = [x for spec in a.put for x in local_files(spec)]
    direct, pulls = stage_puts(drive, a.put, a.drive_put_mb, tmp_name, workdir)  # says why when Drive is off
    uploads = direct + [u for u in uploads if u not in puts]
    if available:
        a.drive_tmp = drive.tmp
        a.drive_json = {'api': DRIVE, 'pull': pulls,
                        'cache': None if a.no_drive_cache else drive.folder(DRIVE_HOME, 'cache')}
    if pulls:
        summary['via_drive'] = [p['name'] for p in pulls]
        command = PULL + command
    return uploads, command


def release_staged(drive, folder, att, guard, gone=False):
    """Delete a run's staged --put files from Drive once no runtime can still be pulling them: the
    runtime was deleted, or (`gone`) it was seen to be gone."""
    if not folder:
        return
    if att and att.config['detached'] and att.config['runtime'] not in (guard.report if guard else {}) and not gone:
        return  # still running on its own: wait deletes them at the end, or sweep once the deadline passes
    try:
        drive.delete(folder)
    except (Fail, ApiError) as e:
        if getattr(e, 'http', None) != 404:
            log(f'删 Drive 临时文件失败（下次 run 或 sweep 会清理）：{e}')


def cmd_run(a):
    if bool(a.script) == bool(a.cmd):
        raise Usage('要给 --script 脚本（-- 之后是它的参数）或 --cmd \'一行 bash\'，二选一。'
                    f'渲 .blend 用 --script {HERE / "jobs" / "blender.sh"}。')
    if a.script and not Path(a.script).is_file():
        raise Usage(f'找不到 --script {a.script}（路径相对当前目录 {Path.cwd()}）。')
    if a.args and not a.script:
        raise Usage('-- 之后的参数只传给 --script；用 --cmd 时把参数直接写进那一行 bash。')
    if not 0 < a.max_minutes <= 690:
        raise Usage('--max-minutes 要在 0 到 690 之间（Colab 单个实例最多 12 小时）。')
    if not 0 < a.grace_minutes <= MAX_GRACE_MINUTES:
        raise Usage(f'--grace-minutes 要在 0 到 {MAX_GRACE_MINUTES} 之间：实例自删的后备办法用的访问令牌只有 1 小时有效，'
                   '宽限期再长就可能在令牌过期后才动手。')
    if a.max_cu is not None and a.max_cu <= 0:
        raise Usage(f'--max-cu 要是正数（这个任务最多花多少计算单元），现在是 {a.max_cu:g}。')
    # --for N: the job runs detached and this command follows it for at most N minutes from its start,
    # so it can run in the foreground of an agent's turn; SUMMARY's `next` then picks the job up again.
    a.detached = a.detach or a.wait_for is not None
    uploads = [item for spec in a.put for item in local_files(spec)]
    uploads += [(f, posixpath.join('..', 'lib', f.name)) for f in sorted((HERE / 'jobs').iterdir()) if f.is_file()]
    if a.script:
        uploads.append((Path(a.script), '../job.sh'))
        command = 'bash job.sh ' + ' '.join(shlex.quote(x) for x in a.args)
    else:
        command = a.cmd
    if a.frame_files:
        frame_pattern(a.frame_files)
    frames = requested = None
    if a.frames:
        requested_set = parse_frames(a.frames)
        requested = ranges_text(requested_set)
        script_text = Path(a.script).read_text(errors='replace') if a.script else ''
        if '{START}' not in command and 'FRAME_START' not in command + script_text:
            raise Usage('用 --frames 时，命令里要有 {START} 和 {END}（会换成每段的首尾帧），'
                        "或者脚本读 $FRAME_START、$FRAME_END。Blender 写成 -s '{START}' -e '{END}' -a。")
    # --env PREVIEW=1 (jobs/lib.sh) renders small, rough frames. They must never pass for the real ones,
    # which a later run with the same name would otherwise skip as done: a folder of their own.
    preview = is_preview(a.env)
    out_dir = Path(a.to) if a.to else default_out_dir(a.name + ('-preview' if preview else ''), stable=bool(a.frames))
    ledger = Ledger(out_dir)
    if a.frames:
        if ledger.data.get('preview', preview) != preview:
            raise Usage(f'{out_dir} 里是' + ('正式渲的帧' if preview else '预览帧（PREVIEW=1 渲的）') +
                        '，不能跟这次的混在一起：换个 --name 或 --to。')
        ledger.data['preview'] = preview
        ledger.data['requested'] = requested
        print_fp = fingerprint(command, uploads)
        if ledger.data.get('fingerprint') not in (None, print_fp):
            log('提醒：命令或上传的文件跟这个输出目录上次不一样，之前测的速度作废；已完成的帧仍算完成。'
                '设置变了要全部重渲，换个 --name。')
            ledger.data.pop('timing', None)
        ledger.data['fingerprint'] = print_fp
        frames = requested_set - ledger.done() - set(frames_on_disk(out_dir, a.frame_files))
        if a.estimate_only:
            ordered = sorted(frames)
            mid = len(ordered) // 2 - a.sample // 2
            frames = set(ordered[max(0, mid):max(0, mid) + a.sample])
        if not frames:
            summary = {'name': a.name, 'state': 'done', 'exit_code': 0, 'outputs': [], 'out_dir': str(out_dir),
                       'frames': {'requested': requested, 'done': requested, 'missing': '无'},
                       'cu': ledger.data['spent_cu']}
            log(f'{requested} 帧都已在 {out_dir}，不用再渲。')
            print_summary(summary)
            return 0
    # What `estimate` needs once its frames are rendered; kept with the job, so a `wait` can report it too.
    a.estimate = {'segment_seconds': a.segment_minutes * 60, 'cap': a.max_cu or cu_cap(),
                  'run': estimate_to_run(sys.argv[1:])} if a.estimate_only else None
    auth = Auth()
    colab = Colab(auth)
    summary = {'name': a.name, 'state': 'not-started', 'exit_code': None, 'outputs': [], 'out_dir': str(out_dir)}
    drive, workdir = Drive(auth), tempfile.TemporaryDirectory(prefix='colab-gpu-')
    try:
        with Guard(colab):  # owns no runtime yet: only turns a signal into Interrupted, so Drive is tidied
            uploads, command = stage_for_run(a, drive, uploads, command, Path(workdir.name), summary)
    except Interrupted as e:
        summary['state'] = f'interrupted-{e}'
    # Detach when following could outlast a Claude background command (2 hours): the job's own time,
    # plus starting the runtime and the direct uploads, which come before it.
    upload_minutes = sum(f.stat().st_size for f, _ in uploads) / UPLOAD_BYTES_PER_SECOND / 60
    if a.wait_for is not None and upload_minutes > a.wait_for and not summary['state'].startswith('interrupted'):
        # --for bounds the wait for a GPU and the following, not the upload: this one would be cut off by
        # the caller's timeout with the runtime already open, and again on every retry.
        release_staged(drive, drive.tmp, None, None)
        workdir.cleanup()
        raise Usage(f'要直传实例的文件有 {upload_minutes * UPLOAD_BYTES_PER_SECOND * 60 / 1e6:.0f} MB，按约 0.15 MB/秒要 '
                    f'{upload_minutes:.0f} 分钟，超过 --for {a.wait_for:g}：命令会在上传中途被超时打断。'
                    f'大文件本该先走 Google Drive（{drive.unavailable() or "这次没走成，见上面的日志"}）。',
                    next=f'{me()} doctor --setup' if drive.unavailable() else None,
                    hint='大文件要走 Drive 中转才赶得上：next（doctor --setup）会指出 SETUP.md 里开 Drive 的是哪一步，'
                         '告诉人有空开一下。这一次可以不带 --for、放后台跑（上传慢，但能跑完）。')
    if not a.detached and a.max_minutes + SETUP_SECONDS / 60 + upload_minutes > SESSION_MINUTES:
        log(f'任务连同开机和上传可能超过 {SESSION_MINUTES} 分钟（Claude 后台命令最多 2 小时）：改用脱离模式，'
            '这条命令停了任务也会接着跑，之后跑 SUMMARY 的 next 接上。')
        a.detached = True
    att, guard, restarts, earlier, gone = None, None, 0, [], False
    while not summary['state'].startswith('interrupted'):
        try:
            with Guard(colab) as guard:
                att = start_job(a, colab, auth, guard, ledger, out_dir, summary, command, uploads, frames, requested)
                summary['state'] = 'running'
                if a.detach and a.wait_for is None:
                    guard.names.remove(att.config['runtime'])
                    summary['next'] = wait_command(att.rid, a)
                    log('已脱离：任务在实例上接着跑。接上看进度、取产物、删实例：跑 next。')
                    note_reclaim(att, summary)
                else:
                    if a.detached:
                        guard.names.remove(att.config['runtime'])
                    until = STARTED + a.wait_for * 60 if a.wait_for is not None else time.time() + 100 * 60
                    see_through(att, guard, summary, until if a.detached else None)
        except Gone as e:
            # Colab took the runtime back mid-job. Frames already home stay; open another for the rest.
            gone = True
            if att:
                ledger.close(att.rid, time.time())  # we saw it go: charge it up to now
            if att and frames and not a.estimate_only:
                frames = requested_set - ledger.done() - set(frames_on_disk(out_dir, a.frame_files))
                if not frames:
                    log(f'{e} 这时帧都已经取回：任务完成。')
                    summary.update(state='done', exit_code=0)
                    break
                if restarts < 2:
                    restarts += 1
                    earlier += att.fetched
                    log(f'{e} 已取回的帧保留，换一台接着渲剩下的 {ranges_text(frames)}（第 {restarts} 次）…')
                    summary.update(state='not-started', restarts=restarts)
                    gone = False
                    continue
            note_error(summary, e)
            summary['state'] = 'error'
            if frames:
                summary['next'] = same_command()
                summary['hint'] = '实例被 Colab 收回了，已取回的帧都在：跑 next（同一条命令），只渲还缺的帧。'
            else:
                summary['hint'] = '实例被 Colab 收回了：重跑一次同一条命令；再被收回就停下，在回复里说明。'
            log(f'出错：{e}')
        except Interrupted as e:
            summary['state'] = f'interrupted-{e}'
            if att and att.config['detached']:
                summary['next'] = wait_command(att.rid, a)
                summary['hint'] = '被打断了，任务还在实例上跑：跑 next 接上，不要重跑（会多开一台）。'
        except Exception as e:  # noqa: BLE001 - whatever it is, clean up and print a SUMMARY
            if not isinstance(e, (Fail, ApiError)):
                traceback.print_exc()
            note_error(summary, e)
            job_ended(summary)
            log(f'出错：{summary["error"]}')
            if att and att.config['detached'] and att.config['runtime'] not in guard.names:
                # The job runs on by itself and is not deleted: pick it up again rather than start another.
                left_running(summary, att, e, wait_command(att.rid, a))
            elif summary.get('job_state'):
                summary.setdefault('hint', f'任务本身已经结束（{summary["job_state"]}），但取回产物时出错，实例已删：'
                                           'out_dir 里只有出错前取回的；缺的要重跑才有（长任务加 --for，出错时实例会留着等再取）。')
        break
    if att:
        att.fetched[:0] = earlier
    release_staged(drive, drive.tmp, att, guard, gone)
    workdir.cleanup()
    if a.estimate_only and att and summary['state'] == 'done':
        report_estimate(att, ledger, summary)
    send_to_drive(summary, att, auth, ledger, out_dir)
    code = finish(summary, att, ledger, guard, lambda s: s['state'] in ('done', 'running'))
    return 130 if summary['state'].startswith('interrupted') else code


def estimate_to_run(args):
    """The `run` that an `estimate` command line stands for: the same arguments without --sample."""
    args = list(args)
    args[args.index('estimate')] = 'run'
    if '--sample' in args:
        del args[args.index('--sample'):args.index('--sample') + 2]
    return me() + ' ' + ' '.join(shlex.quote(x) for x in args if not x.startswith('--sample='))


def send_to_drive(summary, att, auth, ledger, out_dir):
    """--drive: once the job is over and its outputs are home, copy them to Drive. The job may have been
    fetched by several commands (a run with --for, then waits): the ledger lists everything that came
    home, and what Drive already has is not sent again."""
    state = summary['state']
    if not (att and att.meta.get('drive')) or state in ('running', 'error', 'not-started') or state.startswith('interrupted'):
        return
    sent = ledger.data.setdefault('drive_sent', {})
    files = [out_dir / rel for rel in ledger.data.get('outputs', [])]
    files = [f for f in files if f.is_file() and sent.get(str(f)) != f.stat().st_size]
    if not files:
        return
    try:
        summary['drive'] = drive_upload(auth, files, out_dir.name, sent)
    except (Fail, ApiError) as e:
        log(f'上传 Drive 失败（产物仍在 {out_dir}）：{e}')
    ledger.save()


def report_estimate(att, ledger, summary):
    est = att.meta.get('estimate') or {}
    each, overhead = att.per_frame()
    if each is None:
        return
    setup = att.meta['setup_seconds'] + overhead
    ledger.data['timing'] = {'per_frame': round(each, 2), 'overhead': round(overhead, 1), 'setup': round(setup, 1),
                             'spec': att.meta['spec'], 'measured': time.strftime('%Y-%m-%d %H:%M')}
    requested = parse_frames(ledger.data['requested'])
    left = requested - ledger.done()
    guess = project(ledger, left, att.meta['rate'], est.get('segment_seconds', 600)) or {'minutes': 0, 'cu': 0}
    cap = est.get('cap') or cu_cap()
    total = round(guess['cu'] + ledger.committed(), 2)
    fits = total <= cap
    summary['estimate'] = {'spec': att.meta['spec'], 'seconds_per_frame': round(each, 2),
                           'startup_seconds': round(setup), 'frames_left': len(left),
                           'minutes_left': guess['minutes'], 'cu_left': guess['cu'], 'cu_total': total,
                           'cu_cap': cap, 'fits': fits}
    log(f'估算（{att.meta["spec"]}）：每帧约 {each:.1f} 秒，开机和准备约 {setup:.0f} 秒；还剩 {len(left)} 帧，'
        f'约 {guess["minutes"]:.0f} 分钟、{guess["cu"]:.1f} CU，连同已花的共约 {total:.1f} CU（上限 {cap:g}）。'
        + ('可以直接 run。' if fits else '超过上限：降低设置后换个 --name 再估，或只渲一部分。'))
    if fits and est.get('run'):
        summary['next'] = est['run']
        summary['hint'] = '装得进上限：跑 next 正式渲（估算渲的帧已算完成），不用问人。'
    else:
        summary['hint'] = '降低设置（采样、分辨率、帧数）后换个 --name 再估；装不进就只渲一部分，在回复里说明剩下的要多少 CU。'


def find_job(colab, job, runtimes=None):
    """The runtime of the named job. Without a name, the one job that this machine's runs started: never
    another session's job, which `wait` would end and delete. A job that only the project's shared
    renders folder knows may be another thread's, so it is named, not picked."""
    runtimes = colab.runtimes() if runtimes is None else runtimes
    if job:
        name = job if job.startswith('runtimes/') else 'runtimes/' + job
        if name not in {r['name'] for r in runtimes}:
            raise Usage(f'找不到实例 {name}：已经删掉了（任务结束后 keep 时间内没人取，实例会自删），'
                        f'或名字不对。`{me()} ls` 看现有实例。')
        return name
    tool = [r['name'] for r in runtimes if runtime_deadline(r['name']) is not None]
    ours = [n for n in tool if n.rsplit('/', 1)[-1] in local_jobs(shared=False)]
    if len(ours) == 1:
        return ours[0]
    if ours:
        raise Usage('这里开过好几个还在跑的任务，写上任务名（SUMMARY 里的 job）：'
                    + ', '.join(n.rsplit('/', 1)[-1] for n in ours))
    project = [n.rsplit('/', 1)[-1] for n in tool if n.rsplit('/', 1)[-1] in local_jobs()]
    if project:
        raise Usage('这台机器没有记录还在跑的任务。项目共享的产物目录里记着：' + ', '.join(project) +
                    f'，可能是项目里别的线程开的；确实是你的，写上任务名：`{me()} wait <任务>`。')
    others = '、'.join(n.rsplit('/', 1)[-1] for n in tool)
    raise Usage('这台机器和项目的产物目录里没有记录还在跑的任务。' + (
        f'账号里本工具的实例有：{others}，多半是别的会话的任务，不要动；确实是你的，写上任务名：'
        f'`{me()} wait <任务>`。' if tool else '账号里也没有本工具开的实例。'))


def cmd_wait(a):
    auth = Auth()
    colab = Colab(auth)
    runtimes = colab.runtimes()
    if a.job and 'runtimes/' + a.job.rsplit('/', 1)[-1] not in {r['name'] for r in runtimes}:
        code = gone_job(a.job.rsplit('/', 1)[-1])
        if code is not None:
            return code
    name = find_job(colab, a.job, runtimes)
    rt = Runtime(colab, name)
    rid = name.rsplit('/', 1)[-1]
    raw = rt.read(posixpath.join(REMOTE_ROOT, rid, 'ctl', 'config.json'))
    if not raw:
        raise Fail(f'{rid} 上没有任务配置，可能还在启动，或不是用这个版本开的。')
    config = json.loads(raw)
    meta = config['meta']
    out_dir = Path(a.to) if a.to else Path(meta['out_dir'])
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        out_dir = default_out_dir(meta['name'], stable=True)
    ledger = Ledger(out_dir)
    if rid not in ledger.data['open']:
        ledger.open(rid, meta['rate'], meta['created'], meta['created'] + config['hard_seconds'] + SETUP_SECONDS)
    a.frame_files = meta.get('frame_files')
    if a.get:  # this time, fetch only these (the job said otherwise, or its outputs were over the limit)
        meta['get'] = a.get
    if a.max_download_mb is not None:
        meta['max_download_mb'] = a.max_download_mb
    att = Attachment(colab, auth, rt, config, out_dir, ledger, a)
    summary = {'name': meta['name'], 'job': rid, 'runtime': name, 'spec': meta['spec'], 'state': 'running',
               'exit_code': None, 'outputs': [], 'out_dir': str(out_dir)}
    remember_out_dir(out_dir)
    log(f'接上 {rid}（{meta["spec"]}，{"脱离" if config["detached"] else "跟随"}模式），产物存到 {out_dir}')
    guard, gone = None, False
    until = STARTED + a.wait_for * 60 if a.wait_for is not None else time.time() + 100 * 60
    try:
        with Guard(colab) as guard:
            see_through(att, guard, summary, until)
    except Interrupted as e:
        summary['state'] = f'interrupted-{e}'
        if config['detached']:
            summary['next'] = wait_command(rid, a)
            summary['hint'] = '被打断了，任务还在实例上跑：跑 next 接上。'
    except Exception as e:  # noqa: BLE001 - whatever it is, clean up and print a SUMMARY
        if not isinstance(e, (Fail, ApiError)):
            traceback.print_exc()
        note_error(summary, e)
        job_ended(summary)
        log(f'出错：{summary["error"]}')
        if isinstance(e, Gone):
            gone = True
            ledger.close(rid, time.time())  # we saw it go: charge it up to now
            if meta.get('rerun') and meta.get('requested'):
                summary['next'] = meta['rerun']
                summary['hint'] = '实例被 Colab 收回了，已取回的帧都在：跑 next（当初的 run 命令），只渲还缺的帧。'
            else:
                summary['hint'] = '实例被 Colab 收回了：重跑一次当初的 run 命令；再被收回就停下，在回复里说明。'
        elif config['detached']:
            left_running(summary, att, e, wait_command(rid, a))
        elif summary.get('job_state'):
            summary['hint'] = (f'任务本身已经结束（{summary["job_state"]}），但取回产物时出错，实例已删：'
                               'out_dir 里只有出错前取回的；缺的要重跑才有。')
    if meta.get('estimate') and summary['state'] == 'done':
        report_estimate(att, ledger, summary)
    send_to_drive(summary, att, auth, ledger, out_dir)
    release_staged(Drive(auth), meta.get('drive_tmp'), att, guard, gone)
    code = finish(summary, att, ledger, guard, lambda s: s['state'] in ('done', 'running'))
    return 130 if summary['state'].startswith('interrupted') else code


def cmd_cancel(a):
    colab = Colab(Auth())
    rid = a.job.rsplit('/', 1)[-1]
    name, home = 'runtimes/' + rid, open_jobs().get(rid)
    if name not in {r['name'] for r in colab.runtimes()}:
        if runtime_deadline(name) is None:
            raise Usage(f'找不到实例 {name}，名字也不像本工具开的（claude-d…）。`{me()} ls` 看现有实例。')
        if home:
            Ledger(home).close(rid)
        print(f'{name}: 已经不在了（不用再删）')  # the answer an UNCONFIRMED clean-up is looking for
        return 0
    report = Guard(colab).release(name)
    if report == 'deleted' and home:
        Ledger(home).close(rid, time.time())  # charged up to now, not to its deadline
    print(f'{name}: {report}')
    return 0 if report == 'deleted' else 1


class Drive:
    """Google Drive with the drive.file scope, which sees only the files this tool made.

    Everything lives under one folder, colab-gpu/: tmp/ holds --put files staged for one run (deleted
    after it), cache/ holds downloads the runtime keeps for next time (Blender, nvoptix.bin, fonts).
    """

    def __init__(self, auth):
        self.auth, self.folders, self._why = auth, {}, None
        self.tmp = None  # the folder holding this run's staged --put files

    def call(self, method, url, body=None, headers=None, timeout=600, retries=4):
        url = url if url.startswith('http') else DRIVE + url
        status, h, raw = http(method, url, {**self.auth.headers(), **(headers or {})}, body, timeout, retries)
        if status >= 400:
            if b'SERVICE_DISABLED' in raw:
                raise Fail('Google Cloud 项目里还没启用 Google Drive API（到 API 库搜 Google Drive API 点「启用」，'
                           '几分钟后生效）')
            raise api_error(status, raw)
        return status, h, raw

    def unavailable(self):
        """'' when Drive works with this token, else the reason. Asks Google once."""
        if self._why is None:
            try:
                self.auth.token()
                if DRIVE_SCOPE not in self.auth.scopes:
                    raise Fail('refresh token 没有 drive.file 授权')
                self.folder(DRIVE_HOME, 'cache')
                self._why = ''
            except (Fail, ApiError) as e:
                self._why = str(e)
        return self._why

    def find(self, parent, name=None, folders=False):
        q = [f"'{parent}' in parents", 'trashed = false']
        if name is not None:
            q.append('name = ' + drive_quote(name))
        if folders:
            q.append(f"mimeType = '{FOLDER_MIME}'")
        _, _, raw = self.call('GET', '/drive/v3/files?' + urllib.parse.urlencode({
            'q': ' and '.join(q), 'orderBy': 'createdTime desc', 'pageSize': 1000,
            'fields': 'files(id,name,size,createdTime,sha256Checksum)'}))
        return json.loads(raw).get('files', [])

    def mkdir(self, name, parent=None):
        meta = {'name': name, 'mimeType': FOLDER_MIME, **({'parents': [parent]} if parent else {})}
        return json.loads(self.call('POST', '/drive/v3/files?fields=id', meta)[2])['id']

    def folder(self, *path):
        """The id of the folder at this path under My Drive, made where missing."""
        for depth in range(1, len(path) + 1):
            key = path[:depth]
            if key not in self.folders:
                parent = self.folders.get(key[:-1], 'root')
                found = self.find(parent, key[-1], folders=True)
                self.folders[key] = found[0]['id'] if found else self.mkdir(key[-1], parent)
        return self.folders[path]

    def upload(self, src, name, parent, chunk=32 << 20):
        """Resumable upload of the file `src`; resumes where Google says it stopped. Returns the metadata."""
        size, sha = src.stat().st_size, file_sha256(src)
        _, h, _ = self.call('POST', '/upload/drive/v3/files?uploadType=resumable&fields=id,name,size,sha256Checksum,'
                            'webViewLink', {'name': name, 'parents': [parent]}, {'x-upload-content-length': str(size)})
        session, sent, failures = h['location'], 0, 0
        with open(src, 'rb') as f:
            while True:
                f.seek(sent)
                piece = f.read(chunk)
                rng = f'bytes {sent}-{sent + len(piece) - 1}/{size}' if piece else f'bytes */{size}'
                try:
                    status, h, raw = self.call('PUT', session, piece, {'content-range': rng}, retries=0)
                except (Fail, ApiError) as e:
                    if isinstance(e, ApiError) and e.http < 500 and e.http != 429 or failures >= 5:
                        raise
                    failures += 1
                    time.sleep(2 ** failures)
                    status, h, raw = self.call('PUT', session, b'', {'content-range': f'bytes */{size}'})
                if status != 308:
                    break
                sent = int(h['range'].rsplit('-', 1)[1]) + 1 if h.get('range') else 0
        meta = json.loads(raw)
        if meta.get('sha256Checksum', sha) != sha or int(meta.get('size', size)) != size:
            self.delete(meta['id'])
            raise Fail(f'Drive 上的 {name} 和本地不一致，已删掉')
        return meta

    def delete(self, fid):
        """Deletes for good (no trash), with everything inside when it is a folder."""
        self.call('DELETE', f'/drive/v3/files/{fid}')


def drive_quote(text):
    return "'" + text.replace('\\', '\\\\').replace("'", "\\'") + "'"


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def drive_sweep(drive, mode='expired', quiet=False):
    """Delete --put files staged in Drive by runs that are over (or all of this tool's, by mode)."""
    gone = []
    for item in drive.find(drive.folder(DRIVE_HOME, 'tmp')):
        deadline = runtime_deadline(item['name'])
        if mode != 'expired' or deadline is None or time.time() > deadline + 300:
            drive.delete(item['id'])
            gone.append(item['name'])
            log(f'清理掉 Drive 上遗留的临时文件 {DRIVE_HOME}/tmp/{item["name"]}')
    if not gone and not quiet:
        log('Drive 上没有要清理的临时文件。')
    return gone


def stage_puts(drive, specs, threshold_mb, tmp_name, workdir):
    """Send each big --put through Drive before any runtime exists, so the slow part burns no compute.

    Returns (files still to send over the runtime's own file API, files for the runtime to pull from
    Drive, which sit in the folder drive.tmp). A folder goes as one tar. Anything Drive refuses falls
    back to the direct path, so a run never stops over Drive.
    """
    direct, pulls = [], []
    for spec in specs:
        files = local_files(spec)
        size = sum(f.stat().st_size for f, _ in files)
        if not threshold_mb or size < threshold_mb * 1e6:
            direct += files
            continue
        why = drive.unavailable()
        if why:
            log(f'提醒：{why}，{size / 1e6:.0f} MB 只能走实例直传，按 0.2 MB/秒约 {size / 0.2e6 / 60:.0f} 分钟。')
            direct += files
            continue
        local, _, remote = spec.partition(':')
        src, remote = Path(local), remote or Path(local).name
        try:
            if src.is_file():
                blob, pull = src, {'path': remote, 'unpack': False}
            else:
                blob = workdir / f'{len(pulls)}.tar'
                with tarfile.open(blob, 'w') as tar:
                    for f, arc in files:
                        tar.add(f, arcname=arc, recursive=False)
                pull = {'path': '.', 'unpack': True}
            if drive.tmp is None:
                drive.tmp = drive.mkdir(tmp_name, drive.folder(DRIVE_HOME, 'tmp'))
            t = time.time()
            meta = drive.upload(blob, posixpath.basename(remote) + ('.tar' if pull['unpack'] else ''), drive.tmp)
            took = max(time.time() - t, 0.001)
            log(f'Drive：{spec} 传完（{size / 1e6:.1f} MB，{took:.0f} 秒，{size / 1e6 / took:.1f} MB/秒），'
                '实例开好后从 Drive 拉取。')
            pulls.append(dict(pull, id=meta['id'], name=meta.get('name', blob.name), size=blob.stat().st_size,
                              sha256=meta.get('sha256Checksum') or file_sha256(blob)))
        except (Fail, ApiError) as e:
            log(f'Drive 上传 {spec} 失败（{e}），改走实例直传。')
            direct += files
    return direct, pulls


def drive_upload(auth, files, folder_name, sent=None):
    """Upload files into Drive/Claude 渲染/<folder_name>/; returns {name: link}. `sent` collects
    {path: size} of each file as it arrives."""
    drive = Drive(auth)
    why = drive.unavailable()
    if why:
        raise Fail(why + '，跳过 Drive。')
    parent = drive.folder('Claude 渲染', folder_name)
    links = {}
    for f in files:
        links[f.name] = drive.upload(f, f.name, parent).get('webViewLink')
        if sent is not None:
            sent[str(f)] = f.stat().st_size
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

    print('▸ Google Drive（建议开：大文件中转、冷启动缓存、--drive）')
    slow = '不开也能跑，只是大文件直传实例很慢（约 0.2 MB/秒），也没有冷启动缓存和 --drive'
    if SCOPE_DRIVE not in auth.scopes:
        print(f'  ! 令牌里没有 drive.file 范围：{slow}。要开就按第 6 步把两个范围都填上，重拿 refresh token')
    else:
        status, _, raw = http('GET', f'{DRIVE}/drive/v3/files?pageSize=1&fields=files(id)', auth.headers())
        if status < 400:
            print('  ✓ Drive API 已启用，令牌有 drive.file 范围')
        else:
            e = api_error(status, raw)
            print(f'  ! Drive 不能用（{e.status} {e.reason}）：{slow}。' + (
                '要开就在第 2 步也启用 Google Drive API' if e.reason == 'SERVICE_DISABLED' else '').rstrip('。') + '。')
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
    print(f'\n一次性设置都做好了。可以跑个体检（约 3 分钟）：{me()} run --for 8 --name probe --script {HERE / "jobs" / "probe.sh"}')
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
    drive = Drive(auth)
    why = drive.unavailable()
    if why:
        log(f'Drive 不可用：{why}。大文件只能直传实例（约 0.2 MB/秒），也没有冷启动缓存；其他功能不受影响。')
    else:
        cached = drive.find(drive.folder(DRIVE_HOME, 'cache'))
        log(f'Drive 可用：超过 5 MB 的 --put 先传 Drive；缓存 {len(cached)} 个文件'
            f'（{sum(int(f.get("size", 0)) for f in cached) / 1e6:.0f} MB）' +
            ('：' + ', '.join(f['name'] for f in cached) if cached else ''))
    return 0


def cmd_ls(a):
    """One line per runtime on the account; with --json, one JSON object per line for an agent."""
    colab = Colab(Auth())
    rts = colab.runtimes()
    here = local_jobs()
    for r in rts:
        rid = r['name'].rsplit('/', 1)[-1]
        deadline = runtime_deadline(r['name'])
        row = {'name': r['name'], 'job': rid, 'spec': describe(r.get('runtimeSpec', {})), 'mine': deadline is not None,
               'here': rid in here, 'deadline': local_time(deadline) if deadline else None,
               'state': None, 'frames_done': None}
        if deadline:
            try:
                raw = Runtime(colab, r['name']).read(posixpath.join(REMOTE_ROOT, rid, 'ctl', 'status.json'))
                st = json.loads(raw) if raw else {}
                row['state'] = st.get('state', 'starting')
                if st.get('segments'):
                    row['frames_done'] = sum(s['end'] - s['start'] + 1 for s in st['segments'] if s['state'] == 'done')
            except (Fail, ApiError, ValueError, KeyError):
                pass
        if a.json:
            print(json.dumps(row, ensure_ascii=False))
            continue
        tag = (f'本工具开的{"（这里开的）" if row["here"] else "（多半是别的会话的，不要动）"}，{row["deadline"]} 后可清理'
               if deadline else '不是本工具开的')
        if row['state']:
            tag += f'；任务 {row["state"]}' + (f'，已完成 {row["frames_done"]} 帧' if row['frames_done'] is not None else '')
        print(f'{r["name"]}  {row["spec"]}  {tag}')
    if not rts and not a.json:
        print('没有实例。')
    return 0


def cmd_sweep(a):
    mode = 'everything' if a.everything else 'mine' if a.all_mine else 'expired'
    auth = Auth()
    sweep(Colab(auth), mode)
    drive = Drive(auth)
    if not drive.unavailable():
        drive_sweep(drive, 'expired' if mode == 'expired' else 'mine')
    return 0


def env_pair(text):
    key, sep, value = text.partition('=')
    if not sep or not key:
        raise argparse.ArgumentTypeError('写成 K=V')
    return key, value


GUIDE = """colab-gpu：在 Claude 云端会话里借一台 Colab 显卡跑一个任务，取回产物，删掉实例。

怎么用（每条命令都在前台跑，Bash 的 timeout 设 600000；G 是本目录）：
  1. 跑任务。任务在实例上跑，这条命令最多跟 8 分钟就返回：
       python3 $G/colab_gpu.py run --for 8 --name 任务名 --put 本地文件 --script 脚本 -- 脚本的参数
  2. 读最后一行 SUMMARY {...}，照它做，直到没有 next：
       state=done      完成，产物在 out_dir
       有 next         原样跑 next（任务没跑完时它是 wait，再跟 8 分钟）
       没有 next       照 hint 自己处理（任务失败时 log_tail 是日志最后几行）
       ask_human=true  只有这时才找人：跑完 next，把情况告诉人，然后停下

例子：
  渲 .blend 动画（按帧段跑；第一段量完速度自动估算，超预算马上停；断了重跑同一条命令只渲缺的帧）：
    python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend --frames 1-240 \\
      --frame-files 'frames/####.png' --script $G/jobs/blender.sh -- \\
      scene.blend -o '{OUT}/frames/####' -s '{START}' -e '{END}' -a
  先预览再正式渲：上面的命令加 --env PREVIEW=1（半分辨率、四分之一采样、降噪，每帧快约 9 倍，帧存到
  <任务名>-preview）；正式渲动画可加 --env PERSISTENT_DATA=1（画面不变，省两成多，更占显存）。
  一次渲完，在实例上合成视频，只取视频：
    python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend \\
      --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \\
      --script $G/jobs/blender.sh -- scene.blend -o '{OUT}/frames/####' -a
  任意命令（ffmpeg、Python…）：--put 的文件在 $IN，产物写到 $OUT：
    python3 $G/colab_gpu.py run --for 8 --name enc --put in.mov \\
      --cmd 'source "$LIB/lib.sh"; ffmpeg -i "$IN/in.mov" -c:v "$(video_encoder)" "$OUT/out.mp4"'

其他命令（各自 -h 看参数）：
  wait [任务] --for 8   接上在跑的任务        cancel 任务      不要了，马上删实例
  ls [--json]           账号下的实例和进度    estimate …       只估算不正式渲（参数同 run，要 --frames）
  doctor [--setup]      查凭据和一次性设置    sweep            清理本工具遗留的过期实例

规则：默认 --gpu L4,T4（不要为渲染选 A100、H100）；一个任务最多花 COLAB_MAX_CU（默认 50）个计算单元，
工具自己把关，上限以内不用问人；不打印凭据；不碰别的会话的任务；不自己写保活脚本。细节见 README.md。
"""


class Parser(argparse.ArgumentParser):
    """Says what is wrong with the command line in SUMMARY form too, so an agent that reads only the
    last line still learns it was a usage error."""

    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'{self.prog}: 参数错误：{message}', file=sys.stderr)
        if any(x in sys.argv[1:2] for x in ('run', 'estimate', 'wait')):
            print_summary({'state': 'error', 'kind': 'usage', 'error': f'参数错误：{message}',
                           'hint': f'照 error 改好再跑；`{me()} {sys.argv[1]} -h` 看参数，不带参数看用法。'})
        sys.exit(2)


def main(argv=None):
    global STARTED
    STARTED = time.time()
    if argv is None and len(sys.argv) == 1:
        print(GUIDE)
        return 0
    p = Parser(description=GUIDE, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd_name', required=True, metavar='{run,wait,cancel,ls,estimate,doctor,sweep}')
    d = sub.add_parser('doctor', help='检查凭据、订阅、可用 GPU 和遗留实例（run 自己也会查凭据，平时不用先跑它）')
    d.add_argument('--setup', action='store_true',
                   help='按 SETUP.md 逐步检查一次性设置，指出卡在哪一步（不显示任何凭据）')
    ls = sub.add_parser('ls', help='列出账号下的实例和任务进度')
    ls.add_argument('--json', action='store_true', help='每个实例一行 JSON（name、job、spec、mine、here、deadline、state、frames_done）')
    s = sub.add_parser('sweep', help='删除本工具遗留的过期实例（run 开始前也会自动做）')
    s.add_argument('--all-mine', action='store_true', help='删除本工具开的全部实例（含正在跑的、别的会话的）')
    s.add_argument('--everything', action='store_true', help='连本人在浏览器里开的实例一起删（只在本人要求时用）')
    for_help = ('最多跟多少分钟就返回（从命令开始算）：任务在实例上接着跑，SUMMARY 的 state 是 running、next 是接上它的 '
                'wait。前台跑时用 --for 8（配 Bash timeout 600000）')

    def job_args(r):
        r.add_argument('--name', default='job', help='任务名，用在产物文件夹名里')
        r.add_argument('--gpu', default='L4,T4', help='按顺序尝试的加速器（默认 L4,T4；还有 G4、A100、H100、CPU）')
        r.add_argument('--high-mem', action='store_true', help='要高内存规格')
        r.add_argument('--put', action='append', default=[], metavar='本地[:实例上的路径]',
                       help='上传文件或目录到实例的 $IN 下，可多次；超过 5 MB 自动先走 Google Drive')
        r.add_argument('--script', help='在实例上用 bash 跑的脚本；-- 之后的参数传给它（渲 .blend 用 jobs/blender.sh）')
        r.add_argument('--cmd', help='代替 --script：在任务目录里执行的一行 bash（可用 $IN $OUT $LIB）')
        r.add_argument('--env', action='append', default=[], type=env_pair,
                       metavar='K=V', help='传给任务的环境变量，可多次')
        r.add_argument('--get', action='append', metavar='通配符', help='只取回 $OUT 下匹配的文件，可多次（默认全取）')
        r.add_argument('--to', help='产物存到哪（默认 /mnt/project-files/renders/<时间>-<任务名>/；'
                                    '用 --frames 时是 renders/<任务名>/，重跑接着渲）')
        r.add_argument('--frames', metavar='1-2400', help='按帧段跑：命令里的 {START} {END} 换成每段首尾帧；每段完成就取回，'
                                                          '重跑只渲还缺的帧；第一段量完速度就估算，预计超预算马上停')
        r.add_argument('--frame-files', metavar="'frames/####.png'",
                       help='产物里帧文件的样子（# 是帧号）：本地已有的帧算完成，出错抢救回来的帧也算')
        r.add_argument('--segment-minutes', type=float, default=10, help='每段大约跑多久（默认 10 分钟）')
        r.add_argument('--first-frames', type=int, default=5, help=argparse.SUPPRESS)
        r.add_argument('--max-cu', type=float, help='这个任务最多花多少计算单元（默认 COLAB_MAX_CU，不能超过它）')
        r.add_argument('--fill-budget', action='store_true',
                       help='按帧段跑时，预计超预算也照渲，渲到预算用完为止（默认：量完速度发现超预算就停）')
        r.add_argument('--max-minutes', type=float, default=100, help='任务最长分钟数，到点停（默认 100，最多 690）')
        r.add_argument('--grace-minutes', type=float, default=10,
                       help=f'跟随模式下收不到心跳多久后实例自毁（默认 10，最多 {MAX_GRACE_MINUTES}）')
        r.add_argument('--keep-minutes', type=float, default=30,
                       help='脱离模式下任务结束后产物保留多久等 wait 来取（默认 30）')
        r.add_argument('--max-download-mb', type=float, default=3000,
                       help='产物超过它时，把最大的一组帧在实例上合成视频带回（默认 3000）')
        r.add_argument('--fps', type=float, default=24, help='合成视频用的帧率（默认 24）')
        r.add_argument('--drive', action='store_true', help='产物另传一份到 Google Drive「Claude 渲染」文件夹')
        r.add_argument('--drive-put-mb', type=float, default=5,
                       help='--put 的一项超过这么大就先传 Drive、实例再从 Drive 拉（默认 5；0 = 一律直传实例）')
        r.add_argument('--no-drive-cache', action='store_true',
                       help='实例不用 Drive 缓存（Blender、nvoptix.bin、中文字体每次都从公开地址下载）')
        r.add_argument('--no-sweep', action='store_true', help='开始前不清理过期遗留实例')
        r.add_argument('--parallel', action='store_true', help='这个任务已有实例在跑时仍然再开一台')
        r.add_argument('--wait-gpu', type=float, default=30,
                       help='候选 GPU 都拿不到时，退避重试最多多少分钟（默认 30，0 不等；不会超过 --for）')
        r.add_argument('--poll', type=float, default=5, help=argparse.SUPPRESS)
        r.add_argument('--report', type=float, default=60, help=argparse.SUPPRESS)
        r.add_argument('--tick', type=float, default=10, help=argparse.SUPPRESS)
        r.add_argument('--keepalive', type=float, default=KEEPALIVE_SECONDS, help=argparse.SUPPRESS)
        r.add_argument('--bundle-files', type=int, default=BUNDLE_FILES, help=argparse.SUPPRESS)
        r.add_argument('--fetch-threads', type=int, default=FETCH_THREADS, help=argparse.SUPPRESS)
        r.add_argument('--stall-seconds', type=float, default=150, help=argparse.SUPPRESS)
        r.add_argument('args', nargs=argparse.REMAINDER, help='-- 之后：传给 --script 的参数')

    examples = '例子和 SUMMARY 的读法：不带参数运行 colab_gpu.py。'
    r = sub.add_parser('run', help='开实例 → 上传 → 跑任务 → 取回产物 → 销毁实例', epilog=examples)
    job_args(r)
    r.add_argument('--for', dest='wait_for', type=float, metavar='分钟', help=for_help + '。不写：一直跟到任务结束'
                   '（要放后台跑；被打断会删实例），太长的任务自动脱离并跟 100 分钟')
    r.add_argument('--detach', action='store_true', help='任务启动后马上返回（不带 --for 时），之后用 wait 接上')
    e = sub.add_parser('estimate', help='只渲几帧量速度，报预计分钟数和计算单元（这几帧算完成）；'
                                        'run --frames 自己也会估算，想先看数字再决定才用它', epilog=examples)
    job_args(e)
    e.add_argument('--sample', type=int, default=3, help='试渲几帧（取剩余帧的中间，默认 3）')
    e.add_argument('--for', dest='wait_for', type=float, metavar='分钟', help=for_help + '，估算在任务结束的那次 wait 里报')
    w = sub.add_parser('wait', help='接上在跑的任务：看进度、取产物、结束后删实例；新会话里也能用', epilog=examples)
    w.add_argument('job', nargs='?', help='任务名（claude-d…，SUMMARY 里的 job）；这里只开过一个时可省略')
    w.add_argument('--for', dest='wait_for', type=float, metavar='分钟', help=for_help + '。不写：最多 100 分钟')
    w.add_argument('--to', help='产物存到哪（默认用 run 时定的目录）')
    w.add_argument('--get', action='append', metavar='通配符',
                   help='这次只取回 $OUT 下匹配的文件，可多次（默认按 run 时定的）')
    w.add_argument('--max-download-mb', type=float, help='这次的下载上限（默认按 run 时定的）；产物超过上限取不回时用')
    w.add_argument('--poll', type=float, default=5, help=argparse.SUPPRESS)
    w.add_argument('--report', type=float, default=60, help=argparse.SUPPRESS)
    w.add_argument('--tick', type=float, default=10, help=argparse.SUPPRESS)
    w.add_argument('--stall-seconds', type=float, default=150, help=argparse.SUPPRESS)
    w.add_argument('--bundle-files', type=int, default=BUNDLE_FILES, help=argparse.SUPPRESS)
    w.add_argument('--fetch-threads', type=int, default=FETCH_THREADS, help=argparse.SUPPRESS)
    c = sub.add_parser('cancel', help='不要这个任务了：马上删掉它的实例')
    c.add_argument('job', help='任务名（SUMMARY 里的 job）：必须写，免得删掉别的会话的任务')
    a = p.parse_args(argv)
    if getattr(a, 'args', None) and a.args[0] == '--':
        a.args = a.args[1:]
    if a.cmd_name in ('run', 'estimate'):
        a.estimate_only = a.cmd_name == 'estimate'
        if a.estimate_only:
            if not a.frames:
                p.error('estimate 要配 --frames：它渲其中几帧来量速度。')
            a.detach, a.first_frames = False, max(1, a.sample)
    if getattr(a, 'wait_for', None) is not None and a.wait_for <= 0:
        p.error('--for 要是正数（分钟）。')
    del _printed[:]
    try:
        return {'doctor': cmd_doctor, 'ls': cmd_ls, 'sweep': cmd_sweep, 'run': cmd_run, 'estimate': cmd_run,
                'wait': cmd_wait, 'cancel': cmd_cancel}[a.cmd_name](a)
    except Exception as e:  # noqa: BLE001 - run, estimate and wait always end with a SUMMARY line
        if not isinstance(e, (Fail, ApiError)):
            traceback.print_exc()
        log(f'出错：{e}')
        if a.cmd_name in ('run', 'estimate', 'wait') and not _printed:
            summary = {'name': getattr(a, 'name', None) or getattr(a, 'job', None), 'state': 'error'}
            note_error(summary, e)
            print_summary(summary)
        return 1


if __name__ == '__main__':
    sys.exit(main())
