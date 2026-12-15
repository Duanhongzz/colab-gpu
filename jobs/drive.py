"""Google Drive on the Colab runtime: fetch the big --put files staged there, and keep a download cache.

colab_gpu.py writes $JOB/ctl/drive.json (the Drive API address, the files to pull, the cache folder)
only when Drive works, and refreshes a short-lived access token in $JOB/ctl/token.json with every
heartbeat. With the drive.file scope that token sees only the files this tool made.

    python3 $LIB/drive.py pull                   # staged --put files into $IN (run before the job)
    python3 $LIB/drive.py get NAME DEST [SHA256] # copy NAME from the cache; exit 1 if it is not there
    python3 $LIB/drive.py put NAME SRC [--remove] [--replace]
                                                 # add SRC to the cache as NAME (skipped if there);
                                                 # --replace: then delete older copies named NAME
    python3 $LIB/drive.py pack DIR ENTRY OUT     # DIR/ENTRY as a .tar.zst in OUT (no Drive involved)
    python3 $LIB/drive.py unpack NAME DIR        # stream the .tar.zst NAME from the cache into DIR

pack and unpack need the zstandard module, which Colab's image has; without it they exit 1 and the
caller carries on as it did before.

Exit status: 0 done, 1 failed or not in the cache, 2 Drive is not set up for this run.
Standard library only.
"""
import fcntl
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

JOB = os.environ.get('JOB', '')
CTL = os.path.join(JOB, 'ctl')
BLOCK = 1 << 20
CHUNK = 32 << 20  # resumable upload piece, a multiple of 256 KiB as Drive requires


class NotSetUp(Exception):
    pass


def say(msg):
    print('== ' + msg, file=sys.stderr, flush=True)


def config():
    try:
        with open(os.path.join(CTL, 'drive.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        raise NotSetUp()


def headers():
    # Re-read every time: the driver leaves a fresh token with each heartbeat.
    with open(os.path.join(CTL, 'token.json')) as f:
        token = json.load(f)
    h = {'authorization': 'Bearer ' + token['access_token'], 'user-agent': 'claude-colab-gpu-runtime'}
    if token.get('quota_project'):
        h['x-goog-user-project'] = token['quota_project']
    return h


def call(method, url, body=None, extra=None, timeout=120):
    """Returns (status, headers, response). HTTP errors come back as a status, not an exception."""
    req = urllib.request.Request(url, data=body, method=method, headers={**headers(), **(extra or {})})
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.status, r.headers, r
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e


def api_json(method, url, body=None, extra=None):
    status, _, r = call(method, url, json.dumps(body).encode() if body is not None else None,
                        {'content-type': 'application/json', **(extra or {})})
    raw = r.read()
    if status >= 400:
        raise OSError(f'Drive {method} {status}: {raw[:300].decode("utf-8", "replace")}')
    return json.loads(raw) if raw.strip() else {}


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(BLOCK), b''):
            h.update(block)
    return h.hexdigest()


def download(api, fid, dest, size=None, sha256=None, tries=4):
    """Stream one Drive file to dest, checking size and sha256. True on success."""
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    part = dest + '.part'
    for attempt in range(tries):
        if attempt:
            time.sleep(2 ** attempt)
        h, got = hashlib.sha256(), 0
        try:
            status, _, r = call('GET', f'{api}/drive/v3/files/{fid}?alt=media', timeout=300)
            if status != 200:
                raise OSError(f'HTTP {status}: {r.read()[:200]!r}')
            with open(part, 'wb') as f:
                for block in iter(lambda: r.read(BLOCK), b''):
                    f.write(block)
                    h.update(block)
                    got += len(block)
        except (OSError, ValueError, http.client.HTTPException) as e:  # IncompleteRead is not an OSError
            say(f'从 Drive 下载第 {attempt + 1} 次失败：{type(e).__name__}: {e}')
            continue
        if size is not None and got != int(size) or sha256 and h.hexdigest() != sha256:
            say(f'从 Drive 下载的文件校验不对（{got} 字节，sha256 {h.hexdigest()[:12]}…），重下')
            continue
        os.replace(part, dest)
        return True
    try:
        os.remove(part)
    except OSError:
        pass
    return False


def quote(text):
    return "'" + text.replace('\\', '\\\\').replace("'", "\\'") + "'"


def cached(cfg, name):
    if not cfg.get('cache'):
        raise NotSetUp()
    q = f"'{cfg['cache']}' in parents and name = {quote(name)} and trashed = false"
    return api_json('GET', f"{cfg['api']}/drive/v3/files?" + urllib.parse.urlencode({
        'q': q, 'orderBy': 'createdTime desc', 'fields': 'files(id,name,size,sha256Checksum,createdTime)'})).get('files', [])


def cmd_pull(cfg):
    """Pull each staged file once per runtime. A frame job runs this before every segment: the marker
    keeps later segments off Drive, so they neither download again nor need a fresh token (a detached
    job gets no heartbeat, and the token it was given expires within the hour)."""
    inbox = os.environ.get('IN') or os.path.join(JOB, 'in')
    for item in cfg.get('pull', []):
        mark = os.path.join(CTL, 'pulled-' + item['id'])
        if os.path.exists(mark):
            continue
        t = time.time()
        target = os.path.normpath(os.path.join(inbox, item['path']))
        blob = os.path.join(JOB, 'ctl', 'pull-' + item['id']) if item['unpack'] else target
        if not download(cfg['api'], item['id'], blob, item['size'], item['sha256']):
            say(f'从 Drive 拉取 {item["name"]} 失败')
            return 1
        if item['unpack']:
            with tarfile.open(blob) as tar:
                try:
                    tar.extractall(target, filter='data')
                except TypeError:  # Python before 3.12 has no extraction filters
                    tar.extractall(target)
            os.remove(blob)
        open(mark, 'w').close()
        took = max(time.time() - t, 0.001)
        say(f'从 Drive 拉取 {item["name"]}（{int(item["size"]) / 1e6:.1f} MB，{took:.1f} 秒）')
    return 0


def cmd_get(cfg, name, dest, sha256=None):
    for meta in cached(cfg, name):
        if sha256 and meta.get('sha256Checksum') not in (None, sha256):
            continue
        t = time.time()
        if download(cfg['api'], meta['id'], dest, meta.get('size'), sha256 or meta.get('sha256Checksum')):
            say(f'用 Drive 缓存的 {name}（{int(meta.get("size", 0)) / 1e6:.0f} MB，{time.time() - t:.1f} 秒）')
            return 0
    return 1


def cmd_pack(folder, entry, out):
    """folder/entry as a zstd-compressed tar in `out`: what cmd_unpack takes. Level 3 on every core:
    1.2 GB of Blender in 7 s on a T4's two cores, 493 MB (measured 2026-12-15)."""
    try:
        import zstandard
    except ImportError:
        return 1
    part = out + '.part'
    tar = subprocess.Popen(['tar', '-cf', '-', '-C', folder, entry], stdout=subprocess.PIPE)
    try:
        with open(part, 'wb') as f:
            zstandard.ZstdCompressor(level=3, threads=-1).copy_stream(tar.stdout, f, read_size=4 * BLOCK,
                                                                     write_size=4 * BLOCK)
        if tar.wait() != 0:
            raise OSError(f'tar ended with {tar.returncode}')
        os.replace(part, out)
        return 0
    finally:
        if tar.poll() is None:
            tar.kill()
            tar.wait()
        if os.path.exists(part):
            os.remove(part)


def cmd_unpack(cfg, name, dest, tries=2):
    """Stream a .tar.zst from the cache through zstd into tar: no file in between, and download,
    decompression and writing overlap. The download is checked against the size and sha256 that Drive
    keeps for the file, and only then does anything appear in `dest` (unpacked next to it, then renamed)."""
    try:
        import zstandard
    except ImportError:
        return 1
    os.makedirs(dest, exist_ok=True)
    for meta in cached(cfg, name):
        for attempt in range(tries):
            t = time.time()
            tmp = tempfile.mkdtemp(prefix='.unpack-', dir=dest)
            tar = subprocess.Popen(['tar', '-xf', '-', '-C', tmp], stdin=subprocess.PIPE)
            try:  # a 1 MiB pipe instead of 64 KiB: 12 s instead of 20 on a T4's two cores (measured)
                fcntl.fcntl(tar.stdin.fileno(), getattr(fcntl, 'F_SETPIPE_SZ', 1031), BLOCK)
            except OSError:
                pass
            h, got, inflate = hashlib.sha256(), 0, zstandard.ZstdDecompressor().decompressobj()
            try:
                status, _, r = call('GET', f"{cfg['api']}/drive/v3/files/{meta['id']}?alt=media", timeout=300)
                if status != 200:
                    raise OSError(f'HTTP {status}: {r.read()[:200]!r}')
                for block in iter(lambda: r.read(BLOCK), b''):
                    h.update(block)
                    got += len(block)
                    tar.stdin.write(inflate.decompress(block))
                tar.stdin.close()
                if tar.wait() != 0:
                    raise OSError(f'tar ended with {tar.returncode}')
                if got != int(meta.get('size', got)) or meta.get('sha256Checksum') not in (None, h.hexdigest()):
                    raise OSError(f'校验不对（{got} 字节，sha256 {h.hexdigest()[:12]}…）')
                for entry in os.listdir(tmp):
                    shutil.rmtree(os.path.join(dest, entry), ignore_errors=True)
                    os.rename(os.path.join(tmp, entry), os.path.join(dest, entry))
                say(f'用 Drive 缓存的 {name}（{got / 1e6:.0f} MB，边下边解 {time.time() - t:.1f} 秒）')
                return 0
            except (OSError, ValueError, http.client.HTTPException, zstandard.ZstdError) as e:
                say(f'从 Drive 解 {name} 第 {attempt + 1} 次失败：{type(e).__name__}: {e}')
            finally:
                if tar.poll() is None:
                    tar.kill()
                    tar.wait()
                shutil.rmtree(tmp, ignore_errors=True)
    return 1


def cmd_put(cfg, name, src, remove=False, replace=False):
    try:
        size, sha = os.path.getsize(src), sha256_of(src)
        if any(m.get('sha256Checksum') in (None, sha) for m in cached(cfg, name)):
            return 0
        status, h, r = call('POST', f"{cfg['api']}/upload/drive/v3/files?uploadType=resumable"
                                    '&fields=id,size,sha256Checksum,createdTime',
                            json.dumps({'name': name, 'parents': [cfg['cache']]}).encode(),
                            {'content-type': 'application/json', 'x-upload-content-length': str(size)})
        r.read()
        if status >= 400:
            raise OSError(f'HTTP {status}')
        session, sent, failures = h['location'], 0, 0
        with open(src, 'rb') as f:
            while True:
                f.seek(sent)
                piece = f.read(CHUNK)
                rng = f'bytes {sent}-{sent + len(piece) - 1}/{size}' if piece else f'bytes */{size}'
                try:
                    status, h, r = call('PUT', session, piece, {'content-range': rng}, timeout=600)
                    raw = r.read()
                    if status >= 400:
                        raise OSError(f'HTTP {status}: {raw[:200]!r}')
                except (OSError, http.client.HTTPException) as e:
                    failures += 1
                    if failures > 5:
                        raise
                    say(f'往 Drive 缓存 {name} 出错（{e}），续传')
                    time.sleep(2 ** failures)
                    status, h, r = call('PUT', session, b'', {'content-range': f'bytes */{size}'})
                    raw = r.read()
                if status != 308:
                    break
                sent = int(h['range'].rsplit('-', 1)[1]) + 1 if h.get('range') else 0
        meta = json.loads(raw)
        if meta.get('sha256Checksum', sha) != sha:
            call('DELETE', f"{cfg['api']}/drive/v3/files/{meta['id']}")[2].read()
            raise OSError('Drive 上的副本校验不对，已删掉')
        if replace:
            # A file that grows (the shader cache) keeps one name: drop the copies made before this one.
            # Only older ones, so two runtimes saving at once still leave the newest.
            for old in cached(cfg, name):
                if old['id'] != meta['id'] and old.get('createdTime', '') < meta.get('createdTime', ''):
                    call('DELETE', f"{cfg['api']}/drive/v3/files/{old['id']}")[2].read()
        say(f'{name} 已存进 Drive 缓存，下次开机直接用')
        return 0
    finally:
        if remove:
            try:
                os.remove(src)
            except OSError:
                pass


def main(argv):
    if not argv or argv[0] not in ('pull', 'get', 'put', 'pack', 'unpack'):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if argv[0] == 'pack':
            return cmd_pack(*argv[1:4])
        cfg = config()
        if argv[0] == 'unpack':
            return cmd_unpack(cfg, *argv[1:3])
        if argv[0] == 'pull':
            return cmd_pull(cfg)
        if argv[0] == 'get':
            return cmd_get(cfg, *argv[1:4])
        return cmd_put(cfg, argv[1], argv[2], '--remove' in argv[3:], '--replace' in argv[3:])
    except NotSetUp:
        return 2
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as e:
        say(f'Drive {argv[0]} 出错：{type(e).__name__}: {e}')
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
