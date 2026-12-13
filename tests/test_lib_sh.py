"""jobs/lib.sh and jobs/blender.sh with a fake curl: a bad checksum must stop the job before Blender runs.

    python3 -m unittest discover -s tests -v
"""
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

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


class BlenderBin(unittest.TestCase):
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
            info.size = len(FAKE_BLENDER)
            tar.addfile(info, io.BytesIO(FAKE_BLENDER.encode()))
        tarball.write_bytes(buf.getvalue())
        self.good_sha = hashlib.sha256(buf.getvalue()).hexdigest()
        self.cache = self.root / 'cache'
        for d in ('job', 'job/in', 'job/out'):
            (self.root / d).mkdir()
        job = self.root / 'job'
        self.env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', FAKE_TARBALL=str(tarball),
                        FAKE_NAME=TARBALL, FAKE_SHA=self.good_sha, BLENDER_VERSION=VERSION,
                        BLENDER_CACHE=str(self.cache), JOB=str(job), IN=str(job / 'in'), OUT=str(job / 'out'),
                        LIB=str(JOBS))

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
            'render_pre=_H(), render_init=_H()))\n'
            'data = types.SimpleNamespace(scenes=[])\n')
        env = dict(self.env, PYTHONPATH=str(stub))
        p = subprocess.run(['python3', script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 12, p.stdout + p.stderr)
        self.assertIn('ALLOW_CPU=1', p.stderr)
        p = subprocess.run(['python3', script], env=dict(env, ALLOW_CPU='1'), capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == '__main__':
    unittest.main()
