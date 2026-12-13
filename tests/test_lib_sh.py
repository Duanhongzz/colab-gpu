"""jobs/lib.sh, jobs/blender.sh and jobs/drive.py with a fake curl: a bad checksum must stop the job before
Blender runs, and the Drive cache must only ever hand over a verified Blender.

    python3 -m unittest discover -s tests -v
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mock_colab  # noqa: E402

JOBS = Path(__file__).resolve().parents[1] / 'jobs'
VERSION = '9.9.1'
TARBALL = f'blender-{VERSION}-linux-x64.tar.xz'

# Serves the tarball for *.tar.xz, a checksum line for *.sha256 and fails like curl -f for anything else.
FAKE_CURL = r'''#!/usr/bin/env bash
out='' url=''
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) [ "$1" = --retry ] && shift; shift ;;
    *) url="$1"; shift ;;
  esac
done
case "$url" in
  *.tar.xz) cp "$FAKE_TARBALL" "$out" ;;
  *.sha256) printf '%s  %s\n' "$FAKE_SHA" "$FAKE_NAME" ;;
  *) exit 22 ;;
esac
'''

# Stands in for Blender: records its arguments.
FAKE_BLENDER = '#!/usr/bin/env bash\necho "$@" > "$OUT/blender-ran"\n'


class Fixture(unittest.TestCase):
    """A runtime job folder, a fake blender.org (curl), nvidia-smi and Blender. No tests of its own."""
    fake_blender = FAKE_BLENDER

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        bin_dir = self.root / 'fakebin'
        bin_dir.mkdir()
        (bin_dir / 'curl').write_text(FAKE_CURL)
        (bin_dir / 'curl').chmod(0o755)
        (bin_dir / 'ldd').write_text('#!/bin/sh\nexit 0\n')  # nothing missing
        (bin_dir / 'ldd').chmod(0o755)
        self.nvidia_smi = bin_dir / 'nvidia-smi'
        self.nvidia_smi.write_text('#!/bin/sh\necho "NVIDIA L4, 23034 MiB, 580.82.07"\n')
        self.nvidia_smi.chmod(0o755)
        tarball = self.root / TARBALL
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:xz') as tar:
            info = tarfile.TarInfo(f'blender-{VERSION}-linux-x64/blender')
            info.mode = 0o755
            info.size = len(self.fake_blender)
            tar.addfile(info, io.BytesIO(self.fake_blender.encode()))
        tarball.write_bytes(buf.getvalue())
        self.good_sha = hashlib.sha256(buf.getvalue()).hexdigest()
        self.cache = self.root / 'cache'
        for d in ('job', 'job/in', 'job/out'):
            (self.root / d).mkdir()
        job = self.root / 'job'
        self.env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', FAKE_TARBALL=str(tarball),
                        FAKE_NAME=TARBALL, FAKE_SHA=self.good_sha, BLENDER_VERSION=VERSION,
                        BLENDER_CACHE=str(self.cache), JOB=str(job), IN=str(job / 'in'), OUT=str(job / 'out'),
                        LIB=str(JOBS), EGL_VENDOR_DIR=str(self.root / 'egl_vendor.d'),
                        NV_SHADER_CACHE_DIR=str(self.root / 'nv-shader-cache'))

    def tearDown(self):
        self.tmp.cleanup()

    def blender_bin(self):
        # optix_denoiser_weights would reach for nvidia-smi and download.nvidia.com: not under test here.
        script = 'set -euo pipefail; source "$LIB/lib.sh"; optix_denoiser_weights() { :; }; ' \
                 'BIN=$(blender_bin) || exit 1; echo "BIN=$BIN"'
        return subprocess.run(['bash', '-c', script], env=self.env, capture_output=True, text=True, timeout=60)

    def blender_job(self):
        return subprocess.run(['bash', str(JOBS / 'blender.sh'), 'scene.blend', '-o', '{OUT}/f'],
                              env=self.env, capture_output=True, text=True, timeout=60)


class BlenderBin(Fixture):
    def test_good_checksum_returns_the_binary(self):
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip(), f'BIN={self.cache}/blender-{VERSION}-linux-x64/blender')
        self.assertFalse((self.cache / TARBALL).exists(), 'tarball is removed after unpacking')

    def test_bad_checksum_fails_and_extracts_nothing(self):
        self.env['FAKE_SHA'] = '0' * 64
        p = self.blender_bin()
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn('BIN=', p.stdout)
        self.assertIn('sha256', p.stderr)
        self.assertEqual(list(self.cache.iterdir()), [], 'nothing unpacked, bad tarball deleted')

    def test_failed_download_fails(self):
        self.env['FAKE_TARBALL'] = str(self.root / 'missing.tar.xz')
        p = self.blender_bin()
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn('BIN=', p.stdout)

    def test_blender_job_stops_on_bad_checksum(self):
        self.env['FAKE_SHA'] = '0' * 64
        p = self.blender_job()
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse((self.root / 'job' / 'out' / 'blender-ran').exists(), 'Blender ran anyway')

    def test_blender_job_runs_with_good_checksum(self):
        p = self.blender_job()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        ran = (self.root / 'job' / 'out' / 'blender-ran').read_text()
        job = self.root / 'job'
        self.assertEqual(ran.strip(), f'-b -P {job}/gpu_setup.py scene.blend -o {job / "out"}/f')

    def test_blender_job_refuses_a_runtime_without_gpu(self):
        self.nvidia_smi.unlink()
        p = self.blender_job()
        self.assertEqual(p.returncode, 12, p.stdout + p.stderr)
        self.assertIn('ALLOW_CPU=1', p.stderr)
        self.assertFalse((self.root / 'job' / 'out' / 'blender-ran').exists(), 'Blender ran on CPU')

    def test_gpu_script_stops_blender_without_gpu(self):
        # No Blender here: run the generated script against a stub bpy with no CUDA/OptiX devices.
        script = subprocess.run(['bash', '-c', 'source "$LIB/lib.sh"; gpu_setup_py'], env=self.env,
                                capture_output=True, text=True, timeout=30).stdout.strip()
        stub = self.root / 'stub'
        stub.mkdir()
        (stub / 'bpy.py').write_text(
            'import types\n'
            'class Prefs:\n    devices = []\n    compute_device_type = "NONE"\n    def get_devices(self): pass\n'
            'context = types.SimpleNamespace(preferences=types.SimpleNamespace(addons={'
            '"cycles": types.SimpleNamespace(preferences=Prefs())}))\n'
            'class _H(list): pass\n'
            'def persistent(f): return f\n'
            'app = types.SimpleNamespace(handlers=types.SimpleNamespace(persistent=persistent, load_post=_H(), '
            'render_pre=_H(), render_init=_H(), render_post=_H()))\n'
            'data = types.SimpleNamespace(scenes=[])\n')
        env = dict(self.env, PYTHONPATH=str(stub))
        p = subprocess.run(['python3', script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 12, p.stdout + p.stderr)
        self.assertIn('ALLOW_CPU=1', p.stderr)
        p = subprocess.run(['python3', script], env=dict(env, ALLOW_CPU='1'), capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class DriveFixture(Fixture):
    """Same fake blender.org, plus a mock Drive set up the way colab_gpu.py sets it up for a run."""

    def setUp(self):
        super().setUp()
        self.server, self.state, base = mock_colab.serve(self.root / 'sandbox')
        self.state.drive['cache-id'] = {'data': b'', 'meta': {
            'id': 'cache-id', 'name': 'cache', 'parents': ['root'], 'createdTime': '0',
            'mimeType': 'application/vnd.google-apps.folder'}}
        ctl = self.root / 'job' / 'ctl'
        ctl.mkdir()
        (ctl / 'drive.json').write_text(json.dumps({'api': base, 'cache': 'cache-id', 'pull': []}))
        (ctl / 'token.json').write_text(json.dumps({'api': base, 'access_token': 'mock-access'}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def cached(self, name):
        return [f for f in self.state.drive.values() if f['meta']['name'] == name]

    def wait_cached(self, name):
        for _ in range(100):
            if self.cached(name):
                return
            time.sleep(0.1)
        self.fail(f'{name} never reached the Drive cache: '
                  + (self.root / 'job' / 'ctl' / 'drive-cache.log').read_text())

    def drive_py(self, *args):
        return subprocess.run([sys.executable, str(JOBS / 'drive.py'), *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def wait_removed(self, path):
        for _ in range(100):  # the background upload deletes its copy when done
            if not path.exists():
                return
            time.sleep(0.1)
        self.fail(f'{path} was never removed')


class DriveCache(DriveFixture, BlenderBin):
    """Inherits every BlenderBin test, so a bad checksum must stop the job with Drive on as well."""

    def test_good_checksum_returns_the_binary(self):
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip(), f'BIN={self.cache}/blender-{VERSION}-linux-x64/blender')
        self.wait_removed(self.cache / TARBALL)

    def test_first_runtime_fills_the_cache_and_the_next_uses_it(self):
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.wait_cached(TARBALL)
        self.wait_removed(self.cache / TARBALL)
        # A new runtime, and blender.org is down: the Drive copy is enough.
        self.env.update(BLENDER_CACHE=str(self.root / 'cache2'), FAKE_TARBALL=str(self.root / 'missing'))
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('Drive 缓存', p.stderr)
        self.assertEqual(self.state.drive_media, [TARBALL])
        self.assertEqual(len(self.cached(TARBALL)), 1)

    def test_a_cached_copy_with_the_wrong_checksum_is_never_used(self):
        evil = b'not blender'
        self.state.drive['evil'] = {'data': evil, 'meta': {
            'id': 'evil', 'name': TARBALL, 'parents': ['cache-id'], 'createdTime': '1', 'size': str(len(evil)),
            'sha256Checksum': hashlib.sha256(evil).hexdigest()}}
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.drive_media, [], 'the bad copy was downloaded')
        self.assertTrue((self.cache / f'blender-{VERSION}-linux-x64' / 'blender').exists())

    def test_put_and_get_round_trip(self):
        src = self.root / 'nvoptix.bin'
        src.write_bytes(os.urandom(70_000_003))  # several upload pieces
        self.assertEqual(self.drive_py('put', 'nvoptix-1.bin', str(src)).returncode, 0)
        self.assertEqual(self.drive_py('put', 'nvoptix-1.bin', str(src)).returncode, 0)
        self.assertEqual(len(self.cached('nvoptix-1.bin')), 1, 'the same file is cached once')
        dest = self.root / 'got' / 'nvoptix.bin'
        p = self.drive_py('get', 'nvoptix-1.bin', str(dest))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(dest.read_bytes(), src.read_bytes())
        self.assertEqual(self.drive_py('get', 'nvoptix-2.bin', str(dest)).returncode, 1)

    def test_without_drive_it_says_so_and_does_nothing(self):
        (self.root / 'job' / 'ctl' / 'drive.json').unlink()
        self.assertEqual(self.drive_py('get', 'x', str(self.root / 'x')).returncode, 2)
        self.assertEqual(self.drive_py('pull').returncode, 2)


if __name__ == '__main__':
    unittest.main()
