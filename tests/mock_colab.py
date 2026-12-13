"""A small stand-in for the Colab API, its MCP endpoint, a runtime's Jupyter file API, the parts
of the Google Drive API this tool uses (files list/create/delete, resumable upload, alt=media) and
Google's token endpoint, so colab_gpu.py can be tested end to end without a Google account.

The "runtime" is this machine: execute_code runs the code in a local Python process, and the
file API reads and writes real paths under SANDBOX. Shapes follow the public discovery document
(colaboratory.googleapis.com, v1beta) and the MCP tool descriptions.
"""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

FAKE_KERNEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fake_kernel')

SPECS = [
    {'key': {'variant': 'VARIANT_CPU', 'accelerator': 'NONE', 'shape': 'SHAPE_STANDARD'}, 'eligible': True},
    {'key': {'variant': 'VARIANT_GPU', 'accelerator': 'T4', 'shape': 'SHAPE_STANDARD'}, 'eligible': True},
    {'key': {'variant': 'VARIANT_GPU', 'accelerator': 'L4', 'shape': 'SHAPE_STANDARD'}, 'eligible': True},
    {'key': {'variant': 'VARIANT_GPU', 'accelerator': 'A100', 'shape': 'SHAPE_STANDARD'}, 'eligible': False},
]


class State:
    def __init__(self, sandbox, fail_accelerators=()):
        self.sandbox = sandbox
        self.fail = set(fail_accelerators)
        self.runtimes = {}      # name -> runtime dict (live only)
        self.deleted = []       # names, in order
        self.deleted_by = {}    # name -> 'agent' | 'driver'
        self.ops = {}
        self.lock = threading.Lock()
        self.token_requests = 0     # calls to the token endpoint
        self.reject_tokens = False  # True: the API answers 401 to every access token, as after expiry
        self.drop_chunk = None      # a chunk number: write it, then hang up without answering, once
        self.dropped = 0
        self.reject_unassign = False  # True: the runtime's own unassign service refuses, as if it were missing
        self.drive = {}             # Drive file id -> {'meta': {...}, 'data': bytes}
        self.drive_sessions = {}    # resumable upload id -> {'meta': {...}, 'size': int, 'data': bytearray}
        self.drive_disabled = False  # True: Drive answers 403 SERVICE_DISABLED, as before the API is enabled
        self.drive_media = []       # names of Drive files downloaded with alt=media, in order
        self.drive_fail_media = 0   # answer the next N alt=media downloads with 500
        self.drive_drop_puts = 0    # upload pieces to take in without answering, like a lost response
        self.direct_bytes = 0       # file bytes written through the runtime's own file API
        self.truncate_files = {}    # file name -> N: the next N downloads of it stop halfway (IncompleteRead)
        self.slow_files = 0.0       # seconds each download of a file under out/ takes, like a slow link
        self.refuse_delete = set()  # runtime names the API refuses to delete (403)
        self.mcp_fail = 0           # answer the next N execute_code calls with a 503 page, like a proxy hiccup
        # Colab gives back a runtime whose kernels ran no code for a while (about 25 minutes, measured
        # 2026-12-13), however busy its GPU is. None: never.
        self.idle_reclaim = None    # seconds
        self.kernel_activity = {}   # runtime name -> when code last ran in one of its kernels
        self.kernel_runs = {}       # runtime name -> {'agent': n, 'mcp': n}: who ran that code
        self.no_kernel_client = False  # True: jupyter_client is missing on the runtime, so the agent cannot ping
        # One-time setup (SETUP.md), for doctor --setup:
        self.client_id = '1-id.apps.googleusercontent.com'  # other client IDs get invalid_client
        self.scope = ('https://www.googleapis.com/auth/colaboratory '
                      'https://www.googleapis.com/auth/drive.file')
        self.colab_disabled = False  # True: the Colab API answers 403 SERVICE_DISABLED (Drive: drive_disabled)
        self.quota_projects = None  # a set: any other x-goog-user-project gets 403 USER_PROJECT_DENIED
        self.tier = 'SUBSCRIPTION_TIER_PRO'
        self.specs = SPECS


def make_handler(state, base):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, obj=None, raw=None, ctype='application/json', headers=None):
            body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b'')
            self.send_response(code)
            self.send_header('content-type', ctype)
            self.send_header('content-length', str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def err(self, code, status, msg):
            self.send(code, {'error': {'code': code, 'status': status, 'message': msg}})

        def body(self):
            n = int(self.headers.get('content-length') or 0)
            return self.rfile.read(n) if n else b''

        def authed(self):
            if state.reject_tokens or self.headers.get('authorization') != 'Bearer mock-access':
                self.err(401, 'UNAUTHENTICATED', 'bad token')
                return False
            return True

        def refused(self):
            """Answer like Google when the Colab API is off in the quota project, or the project is not usable."""
            if state.colab_disabled:
                self.send(403, {'error': {'code': 403, 'status': 'PERMISSION_DENIED',
                                          'message': 'Colab API has not been used in project before or it is disabled.',
                                          'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                                                       'reason': 'SERVICE_DISABLED'}]}})
                return True
            project = self.headers.get('x-goog-user-project')
            if state.quota_projects is not None and project not in state.quota_projects:
                self.send(403, {'error': {'code': 403, 'status': 'PERMISSION_DENIED',
                                          'message': 'Caller does not have required permission to use project.',
                                          'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                                                       'reason': 'USER_PROJECT_DENIED'}]}})
                return True
            return False

        # --- routing -------------------------------------------------------------------------
        def do_GET(self):
            self.route('GET')

        def do_POST(self):
            self.route('POST')

        def do_PUT(self):
            self.route('PUT')

        def do_DELETE(self):
            self.route('DELETE')

        def route(self, method):
            u = urlsplit(self.path)
            path, q = u.path, parse_qs(u.query)
            if path == '/token' and method == 'POST':
                form = parse_qs(self.body().decode())
                with state.lock:
                    state.token_requests += 1
                if form.get('client_id') != [state.client_id]:
                    return self.send(401, {'error': 'invalid_client', 'error_description': 'The OAuth client was not found.'})
                if form.get('client_secret') != ['GOCSPX-secret']:
                    return self.send(401, {'error': 'invalid_client', 'error_description': 'The provided client secret is invalid.'})
                if form.get('refresh_token') == ['1//playground-refresh']:  # issued to the Playground's own client
                    return self.send(401, {'error': 'unauthorized_client', 'error_description': 'Unauthorized'})
                if form.get('refresh_token') not in (['good-refresh'], ['1//good-refresh']):
                    return self.send(400, {'error': 'invalid_grant', 'error_description': 'Token has been expired or revoked.'})
                return self.send(200, {'access_token': 'mock-access', 'expires_in': 3599, 'token_type': 'Bearer',
                                       'scope': state.scope})
            if path.startswith('/rt/'):
                return self.runtime_files(method, path, q)
            if path.startswith('/kernel/') and method == 'POST':
                # Code ran in a runtime's kernel from the runtime itself (tests/fake_kernel/jupyter_client).
                name = 'runtimes/' + path.split('/')[2]
                self.body()
                with state.lock:
                    if name not in state.runtimes:
                        return self.send(404, raw=b'gone', ctype='text/plain')
                    state.kernel_activity[name] = time.time()
                    runs = state.kernel_runs.setdefault(name, {'agent': 0, 'mcp': 0})
                    runs['agent'] += 1
                return self.send(200, raw=b'', ctype='text/plain')
            if path.startswith('/tbe/') and method == 'POST':
                # The runtime's own management service (TBE_RUNTIME_ADDR): unassign needs no token.
                rid = path.split('/')[2]
                self.body()
                with state.lock:
                    if state.reject_unassign:
                        return self.send(503, raw=b'unavailable', ctype='text/plain')
                    if state.runtimes.pop('runtimes/' + rid, None) is not None:
                        state.deleted.append('runtimes/' + rid)
                        state.deleted_by['runtimes/' + rid] = 'unassign'
                return self.send(200, raw=b'', ctype='text/plain')
            if not self.authed():
                return
            if path.startswith(('/drive/v3/', '/upload/drive/v3/')):
                return self.drive(method, path, q)
            if self.refused():
                return
            if path == '/mcp' and method == 'POST':
                return self.mcp(json.loads(self.body()))
            if path == '/v1beta/runtimespecs':
                return self.send(200, {'runtimeSpecs': state.specs})
            if path == '/v1beta/subscription':
                return self.send(200, {'name': 'subscription', 'tier': state.tier})
            if path == '/v1beta/runtimes' and method == 'GET':
                with state.lock:
                    return self.send(200, {'runtimes': list(state.runtimes.values())} if state.runtimes else {})
            if path == '/v1beta/runtimes' and method == 'POST':
                return self.create(json.loads(self.body()), q)
            if path.startswith('/v1/operations/'):
                with state.lock:
                    return self.send(200, state.ops[path[len('/v1/'):]])
            if path.startswith('/v1beta/runtimes/'):
                name = path[len('/v1beta/'):]
                with state.lock:
                    if method == 'GET':
                        rt = state.runtimes.get(name)
                        return self.send(200, rt) if rt else self.err(404, 'NOT_FOUND', name)
                    if method == 'DELETE':
                        if name in state.refuse_delete:
                            return self.err(403, 'PERMISSION_DENIED', 'not allowed')
                        if name in state.runtimes:
                            del state.runtimes[name]
                            state.deleted.append(name)
                            state.deleted_by[name] = self.headers.get('user-agent', '')
                            return self.send(200, {})
                        if q.get('allowMissing') == ['true']:
                            return self.send(200, {})
                        return self.err(404, 'NOT_FOUND', name)
            self.err(404, 'NOT_FOUND', path)

        def create(self, body, q):
            rid = q['runtimeId'][0]
            name = 'runtimes/' + rid
            op_name = 'operations/op-' + uuid.uuid4().hex[:8]
            acc = body['runtimeSpec']['accelerator']
            with state.lock:
                if acc in state.fail:
                    op = {'name': op_name, 'done': True,
                          'error': {'code': 9, 'message': f'No capacity for {acc}',
                                    'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                                                 'reason': 'ACCELERATOR_UNAVAILABLE'}]}}
                else:
                    rt = {'name': name, 'runtimeSpec': body['runtimeSpec'],
                          'connectionInfo': {'url': f'{base}/rt/{rid}', 'token': 'proxy-' + rid,
                                             'expireTime': datetime.fromtimestamp(time.time() + 3600, timezone.utc)
                                             .isoformat().replace('+00:00', 'Z')}}
                    state.runtimes[name] = rt
                    state.kernel_activity[name] = time.time()
                    op = {'name': op_name, 'done': True, 'response': rt}
                state.ops[op_name] = op
            self.send(200, {'name': op_name, 'done': False})

        # --- Drive -----------------------------------------------------------------------------
        def drive(self, method, path, q):
            if state.drive_disabled:
                return self.send(403, {'error': {'code': 403, 'status': 'PERMISSION_DENIED', 'message': 'Google Drive '
                                       'API has not been used in project demo before or it is disabled.',
                                       'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                                                    'reason': 'SERVICE_DISABLED'}]}})
            if path == '/upload/drive/v3/files' and method == 'POST' and 'upload_id' not in q:
                sid = uuid.uuid4().hex
                with state.lock:
                    state.drive_sessions[sid] = {'meta': json.loads(self.body() or b'{}'), 'data': bytearray(),
                                                 'fields': q.get('fields', [''])[0],
                                                 'size': int(self.headers['x-upload-content-length'])}
                return self.send(200, {}, headers={'location': f'{base}/upload/drive/v3/files?uploadType=resumable'
                                                               f'&upload_id={sid}'})
            if path == '/upload/drive/v3/files' and method == 'PUT':
                return self.drive_chunk(q['upload_id'][0])
            if path == '/drive/v3/files' and method == 'GET':
                with state.lock:
                    found = [f['meta'] for f in state.drive.values() if drive_match(f['meta'], q.get('q', [''])[0])]
                found.sort(key=lambda m: m['createdTime'], reverse='desc' in q.get('orderBy', [''])[0])
                fields = q.get('fields', [''])[0]
                inner = fields[len('files('):-1] if fields.startswith('files(') else ''
                return self.send(200, {'files': [only(m, inner) for m in found]})
            if path == '/drive/v3/files' and method == 'POST':
                return self.send(200, self.drive_add(json.loads(self.body()), b''))
            fid = path[len('/drive/v3/files/'):]
            with state.lock:
                f = state.drive.get(fid)
            if not path.startswith('/drive/v3/files/') or f is None:
                return self.err(404, 'NOT_FOUND', 'File not found: ' + fid)
            if method == 'DELETE':
                with state.lock:
                    doomed = [fid]
                    while doomed:
                        gone = doomed.pop()
                        state.drive.pop(gone, None)
                        doomed += [k for k, v in state.drive.items() if gone in v['meta'].get('parents', [])]
                return self.send(204, raw=b'')
            if method == 'GET' and q.get('alt') == ['media']:
                with state.lock:
                    state.drive_media.append(f['meta']['name'])
                    fail = state.drive_fail_media > 0
                    state.drive_fail_media -= fail
                if fail:
                    return self.err(500, 'INTERNAL', 'try again')
                return self.send(200, raw=f['data'], ctype='application/octet-stream')
            if method == 'GET':
                return self.send(200, f['meta'])
            self.err(405, 'METHOD', method)

        def drive_chunk(self, sid):
            with state.lock:
                sess = state.drive_sessions.get(sid)
            if sess is None:
                return self.err(404, 'NOT_FOUND', 'no upload session')
            rng = self.headers.get('content-range', '')
            piece = self.body()
            m = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', rng)
            if m:
                if int(m.group(1)) != len(sess['data']) or int(m.group(2)) - int(m.group(1)) + 1 != len(piece):
                    return self.err(400, 'INVALID_ARGUMENT', 'bad content-range ' + rng)
                sess['data'] += piece
                with state.lock:
                    drop = state.drive_drop_puts > 0 and len(sess['data']) < sess['size']
                    state.drive_drop_puts -= drop
                if drop:
                    self.close_connection = True
                    return
            if len(sess['data']) < sess['size']:
                return self.send(308, raw=b'', headers={'range': f'bytes=0-{len(sess["data"]) - 1}'}
                                 if sess['data'] else None)
            with state.lock:
                state.drive_sessions.pop(sid, None)
            return self.send(200, only(self.drive_add(sess['meta'], bytes(sess['data'])), sess['fields']))

        def drive_add(self, meta, data):
            fid = 'f' + uuid.uuid4().hex[:12]
            meta = dict(meta, id=fid, size=str(len(data)), createdTime=datetime.now(timezone.utc).isoformat(),
                        webViewLink=f'https://drive.example/{fid}')
            meta.setdefault('mimeType', 'application/octet-stream')
            if meta['mimeType'] != 'application/vnd.google-apps.folder':
                meta['sha256Checksum'] = hashlib.sha256(data).hexdigest()
            with state.lock:
                state.drive[fid] = {'meta': meta, 'data': data}
            return meta

        def mcp(self, msg):
            params = msg['params']
            with state.lock:
                fail = params['name'] == 'execute_code' and state.mcp_fail > 0
                state.mcp_fail -= fail
            if fail:
                return self.send(503, raw=b'<html>Service Unavailable</html>', ctype='text/html')
            if params['name'] != 'execute_code':
                return self.send(200, {'jsonrpc': '2.0', 'id': msg['id'], 'result': {
                    'content': [{'type': 'text', 'text': '{}'}], 'isError': False}})
            args = params['arguments']
            target = args.get('runtime') or args['session'].rsplit('/sessions/', 1)[0]
            with state.lock:
                alive = target in state.runtimes
                if alive:
                    state.kernel_activity[target] = time.time()
                    runs = state.kernel_runs.setdefault(target, {'agent': 0, 'mcp': 0})
                    runs['mcp'] += 1
            if not alive:
                return self.send(200, {'jsonrpc': '2.0', 'id': msg['id'], 'result': {
                    'content': [{'type': 'text', 'text': 'NOT_FOUND'}], 'isError': True}})
            rid = target.split('/')[1]
            # Like Colab, execute_code runs in a kernel whose connection file the runtime keeps; here the
            # file says where the fake jupyter_client reports that code ran.
            kernels = os.path.join(state.sandbox, 'jupyter-runtime', rid)
            os.makedirs(kernels, exist_ok=True)
            with open(os.path.join(kernels, 'kernel-1.json'), 'w') as f:
                json.dump({'activity_url': f'{base}/kernel/{rid}'}, f)
            env = dict(os.environ, TBE_RUNTIME_ADDR=f'{base[len("http://"):]}/tbe/{rid}', JUPYTER_RUNTIME_DIR=kernels)
            if not state.no_kernel_client:
                env['PYTHONPATH'] = os.pathsep.join(filter(None, [FAKE_KERNEL, env.get('PYTHONPATH')]))
            p = subprocess.run([sys.executable, '-c', args['code']], capture_output=True, text=True, timeout=60,
                               env=env)
            out = {'stdout': p.stdout, 'stderr': p.stderr}
            self.send(200, {'jsonrpc': '2.0', 'id': msg['id'], 'result': {
                'content': [{'type': 'text', 'text': json.dumps(out)}], 'structuredContent': out, 'isError': False}})

        def runtime_files(self, method, path, q):
            rid, _, rest = path[len('/rt/'):].partition('/')
            with state.lock:
                alive = ('runtimes/' + rid) in state.runtimes
            if not alive or self.headers.get('x-colab-runtime-proxy-token') != 'proxy-' + rid:
                return self.send(404, raw=b'not found', ctype='text/plain')
            route, _, rel = rest.partition('/')
            if route == 'api':
                route, _, rel = rel.partition('/')
                route = 'api/' + route
            real = os.path.realpath('/' + unquote(rel))
            if method == 'PUT' and os.path.isdir(real):  # Jupyter answers 200 for an existing folder
                return self.send(200, {'path': rel, 'type': 'directory'})
            if not real.startswith(state.sandbox):
                return self.send(403, raw=b'outside sandbox', ctype='text/plain')
            if route == 'files' and method == 'GET':
                if not os.path.isfile(real):
                    return self.send(404, raw=b'no file', ctype='text/plain')
                with open(real, 'rb') as f:
                    data = f.read()
                with state.lock:
                    cut = state.truncate_files.get(os.path.basename(real), 0) > 0
                    if cut:
                        state.truncate_files[os.path.basename(real)] -= 1
                if cut:  # promise the whole file, send half, hang up
                    self.send_response(200)
                    self.send_header('content-type', 'application/octet-stream')
                    self.send_header('content-length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data[:len(data) // 2])
                    self.close_connection = True
                    return
                if state.slow_files and '/out/' in real:
                    time.sleep(state.slow_files)
                rng = self.headers.get('range')
                if rng:
                    start = int(rng.split('=')[1].split('-')[0])
                    if start >= len(data):
                        return self.send(416, raw=b'', ctype='text/plain')
                    return self.send(206, raw=data[start:], ctype='application/octet-stream')
                return self.send(200, raw=data, ctype='application/octet-stream')
            if route == 'api/contents' and method == 'PUT':
                model = json.loads(self.body())
                if model['type'] == 'directory':
                    os.makedirs(real, exist_ok=True)
                    return self.send(201, {'path': rel, 'type': 'directory'})
                if not os.path.isdir(os.path.dirname(real)):
                    return self.send(404, raw=b'no parent', ctype='text/plain')
                data = base64.b64decode(model['content']) if model['format'] == 'base64' else model['content'].encode()
                chunk = model.get('chunk')
                with state.lock:
                    state.direct_bytes += len(data)
                with open(real, 'ab' if chunk not in (None, 1) else 'wb') as f:
                    f.write(data)
                with state.lock:
                    drop = chunk is not None and chunk == state.drop_chunk and not state.dropped
                    state.dropped += drop
                if drop:  # the write landed but the answer is lost, like a timeout on a slow upload
                    self.close_connection = True
                    return
                return self.send(201, {'path': rel, 'type': 'file'})
            if route == 'api/contents' and method == 'GET':
                if os.path.isdir(real):
                    items = []
                    for n in sorted(os.listdir(real)):
                        full = os.path.join(real, n)
                        items.append({'name': n, 'path': os.path.join(rel, n),
                                      'type': 'directory' if os.path.isdir(full) else 'file',
                                      'size': None if os.path.isdir(full) else os.path.getsize(full),
                                      'last_modified': datetime.fromtimestamp(os.path.getmtime(full), timezone.utc)
                                      .isoformat().replace('+00:00', 'Z')})
                    return self.send(200, {'type': 'directory', 'path': rel, 'content': items})
                if os.path.isfile(real):
                    return self.send(200, {'type': 'file', 'path': rel, 'size': os.path.getsize(real)})
                return self.send(404, raw=b'missing', ctype='text/plain')
            self.send(405, raw=b'method', ctype='text/plain')

    return H


def only(meta, fields):
    """Drive answers with just the fields asked for (a few by default)."""
    keep = fields.split(',') if fields else ['id', 'name', 'mimeType']
    return {k: v for k, v in meta.items() if k in keep}


def drive_match(meta, query):
    """Enough of Drive's query language for this tool: clauses joined by `and`."""
    for clause in filter(None, (c.strip() for c in query.split(' and '))):
        m = re.fullmatch(r"(name|mimeType) = '((?:[^'\\]|\\.)*)'", clause)
        if m:
            if meta.get(m.group(1)) != re.sub(r'\\(.)', r'\1', m.group(2)):
                return False
        elif clause == 'trashed = false':
            continue
        elif re.fullmatch(r"'[^']+' in parents", clause):
            if clause.split("'")[1] not in meta.get('parents', []):
                return False
        else:
            raise ValueError('mock Drive does not understand ' + clause)
    return True


def drive_tree(state):
    """{path: meta} of every file and folder in the mock Drive, paths from My Drive."""
    by_id = {k: v['meta'] for k, v in state.drive.items()}

    def path(meta):
        parent = (meta.get('parents') or ['root'])[0]
        return meta['name'] if parent not in by_id else path(by_id[parent]) + '/' + meta['name']
    return {path(m): m for m in by_id.values()}


def reclaim_idle(state, server):
    """Colab's side: give back runtimes whose kernels ran no code for state.idle_reclaim seconds."""
    while server.socket.fileno() != -1:  # until server_close()
        time.sleep(0.1)
        with state.lock:
            if state.idle_reclaim is None:
                continue
            for name in list(state.runtimes):
                if time.time() - state.kernel_activity.get(name, 0) > state.idle_reclaim:
                    del state.runtimes[name]
                    state.deleted.append(name)
                    state.deleted_by[name] = 'colab-idle'


def serve(sandbox, fail_accelerators=()):
    state = State(os.path.realpath(sandbox), fail_accelerators)
    server = ThreadingHTTPServer(('127.0.0.1', 0), None)
    base = f'http://127.0.0.1:{server.server_address[1]}'
    server.RequestHandlerClass = make_handler(state, base)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=reclaim_idle, args=(state, server), daemon=True).start()
    return server, state, base
