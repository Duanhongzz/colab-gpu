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


# A bpy with one OptiX device and one Cycles scene, enough for the generated GPU script to run on.
STUB_BPY = '''
import types
class Device:
    def __init__(self, type): self.type, self.name, self.use = type, 'Stub ' + type, False
class Prefs:
    def __init__(self): self.devices, self.compute_device_type = [Device('OPTIX'), Device('CPU')], 'NONE'
    def get_devices(self): pass
class Scene(dict):
    def __init__(self, engine):
        self.name = 'Scene'
        self.render = types.SimpleNamespace(engine=engine, resolution_percentage=100, resolution_x=1920,
                                            resolution_y=1080, use_overwrite=True, use_persistent_data=False)
        self.cycles = types.SimpleNamespace(device='CPU', samples=128, use_denoising=False, denoiser='OPTIX',
                                            denoising_use_gpu=False)
        self.eevee = types.SimpleNamespace(taa_render_samples=64)
class _H(list): pass
def persistent(f): return f
cycles = types.SimpleNamespace(preferences=Prefs())
context = types.SimpleNamespace(preferences=types.SimpleNamespace(addons={'cycles': cycles}))
app = types.SimpleNamespace(handlers=types.SimpleNamespace(persistent=persistent, load_post=_H(),
                            render_pre=_H(), render_init=_H(), render_post=_H()))
data = types.SimpleNamespace(scenes=[Scene('CYCLES'), Scene('BLENDER_EEVEE')])
'''


class RenderSettings(Fixture):
    """PREVIEW and PERSISTENT_DATA, and the GPU staying on when a job's script resets the preferences."""

    def run_script(self, after, **env):
        script = subprocess.run(['bash', '-c', 'source "$LIB/lib.sh"; gpu_setup_py'], env=self.env,
                                capture_output=True, text=True, timeout=30).stdout.strip()
        stub = self.root / 'stub'
        stub.mkdir(exist_ok=True)
        (stub / 'bpy.py').write_text(STUB_BPY)
        code = (f'import json, bpy\nexec(open({script!r}).read())\n'
                'cycles, eevee = bpy.data.scenes\n'
                'def fire(name):\n    [h(cycles) for h in getattr(bpy.app.handlers, name)]\n'
                'def state():\n    return dict(pct=cycles.render.resolution_percentage, samples=cycles.cycles.samples, '
                'denoise=cycles.cycles.use_denoising, keep=cycles.render.use_persistent_data, '
                'eevee=eevee.eevee.taa_render_samples, eevee_pct=eevee.render.resolution_percentage)\n'
                + after + '\nprint("RESULT", json.dumps(out))\n')
        p = subprocess.run([sys.executable, '-c', code], env=dict(self.env, PYTHONPATH=str(stub), **env),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout.split('RESULT ', 1)[1]), p.stdout

    def test_without_either_nothing_about_the_picture_changes(self):
        out, _ = self.run_script('fire("render_init"); out = state()')
        self.assertEqual(out, {'pct': 100, 'samples': 128, 'denoise': False, 'keep': False, 'eevee': 64,
                               'eevee_pct': 100})

    def test_persistent_data_only_keeps_the_scene_loaded(self):
        out, _ = self.run_script('fire("render_init"); out = state()', PERSISTENT_DATA='1')
        self.assertEqual(out, {'pct': 100, 'samples': 128, 'denoise': False, 'keep': True, 'eevee': 64,
                               'eevee_pct': 100})

    def test_preview_halves_the_size_and_quarters_the_samples_once(self):
        out, text = self.run_script('fire("render_init"); fire("render_pre"); fire("render_pre"); out = state()',
                                    PREVIEW='1')
        self.assertEqual(out, {'pct': 50, 'samples': 32, 'denoise': True, 'keep': True, 'eevee': 16,
                               'eevee_pct': 50})
        self.assertEqual(text.count('PREVIEW Scene'), 2, 'said once per scene: ' + text)

    def test_preview_scales_what_the_jobs_script_sets_later(self):
        # The job's own script runs after the GPU script and sets its samples and size: scaled at the
        # next render, once.
        out, _ = self.run_script('cycles.cycles.samples = 400; cycles.render.resolution_percentage = 80\n'
                                 'fire("render_init"); fire("render_pre"); fire("render_pre"); out = state()',
                                 PREVIEW='1')
        self.assertEqual((out['pct'], out['samples']), (40, 100))

    def test_preview_never_goes_below_a_usable_picture(self):
        out, _ = self.run_script('cycles.cycles.samples = 12; fire("render_init"); out = state()', PREVIEW='1')
        self.assertEqual(out['samples'], 8)

    def test_gpu_comes_back_after_the_jobs_script_resets_preferences(self):
        # bpy.ops.wm.read_factory_settings() resets Cycles' devices; scenes would render on the CPU.
        out, text = self.run_script(
            'prefs = bpy.context.preferences.addons["cycles"].preferences\n'
            'before = [d.use for d in prefs.devices]\n'
            'prefs.compute_device_type = "NONE"\n'
            'for d in prefs.devices: d.use = False\n'
            'fire("load_post")\n'
            'out = dict(before=before, kind=prefs.compute_device_type, use=[d.use for d in prefs.devices], '
            'device=cycles.cycles.device)')
        self.assertEqual(out, {'before': [True, False], 'kind': 'OPTIX', 'use': [True, False], 'device': 'GPU'})
        self.assertIn('GPU_SETUP again OPTIX', text)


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
    """Inherits every BlenderBin test, so a bad checksum must stop the job with Drive on as well.
    BLENDER_FAST_CACHE=0: the .tar.xz in the cache, as on a runtime without the zstandard module."""

    def setUp(self):
        super().setUp()
        self.env['BLENDER_FAST_CACHE'] = '0'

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


try:
    import zstandard  # noqa: F401 - Colab's image has it; the fast copy needs it
except ImportError:
    zstandard = None


@unittest.skipUnless(zstandard, 'needs the zstandard module (apt: python3-zstandard)')
class FastCache(DriveFixture, BlenderBin):
    """The unpacked Blender as a .tar.zst in the Drive cache: unpacking the .tar.xz is most of a runtime's
    start-up. Inherits every BlenderBin test: a bad checksum still stops the job."""

    def fast_name(self):
        return f'blender-{VERSION}-linux-x64-{self.good_sha[:16]}.tar.zst'

    def test_good_checksum_returns_the_binary(self):
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip(), f'BIN={self.cache}/blender-{VERSION}-linux-x64/blender')
        self.wait_removed(self.cache / self.fast_name())
        self.assertFalse((self.cache / TARBALL).exists(), 'tarball is removed after unpacking')

    def test_first_runtime_stores_the_unpacked_copy_and_the_next_streams_it(self):
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.wait_cached(self.fast_name())
        self.wait_removed(self.cache / self.fast_name())
        self.assertEqual(self.cached(TARBALL), [], 'one copy in Drive is enough')
        # A new runtime, and blender.org's tarball is gone: the Drive copy is enough, and it is not the .tar.xz.
        cache2 = self.root / 'cache2'
        self.env.update(BLENDER_CACHE=str(cache2), FAKE_TARBALL=str(self.root / 'missing'))
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('边下边解', p.stderr)
        self.assertEqual(self.state.drive_media, [self.fast_name()])
        blender = cache2 / f'blender-{VERSION}-linux-x64' / 'blender'
        self.assertEqual(blender.read_text(), self.fake_blender)
        self.assertTrue(os.access(blender, os.X_OK))
        self.assertEqual([x.name for x in cache2.iterdir()], [f'blender-{VERSION}-linux-x64'], 'nothing left over')
        self.assertEqual(len(self.cached(self.fast_name())), 1, 'and it is not stored again')

    def test_a_copy_for_another_release_checksum_is_not_used(self):
        # blender.org now publishes another sha256 for this version: the copy made from the old tarball
        # has another name, so the new tarball is downloaded and checked as on a first run.
        p = self.blender_bin()
        self.wait_cached(self.fast_name())
        old = self.fast_name()
        tarball = self.root / TARBALL
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:xz') as tar:
            info = tarfile.TarInfo(f'blender-{VERSION}-linux-x64/blender')
            info.mode, info.size = 0o755, len(self.fake_blender) + 1
            tar.addfile(info, io.BytesIO(self.fake_blender.encode() + b'\n'))
        tarball.write_bytes(buf.getvalue())
        self.good_sha = hashlib.sha256(buf.getvalue()).hexdigest()
        self.env.update(BLENDER_CACHE=str(self.root / 'cache2'), FAKE_SHA=self.good_sha)
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.drive_media, [], 'the old copy was downloaded')
        self.assertNotEqual(old, self.fast_name())
        self.assertEqual((self.root / 'cache2' / f'blender-{VERSION}-linux-x64' / 'blender').read_text(),
                         self.fake_blender + '\n')

    def test_a_damaged_copy_is_dropped_and_the_tarball_used(self):
        good = b'not a zstd stream'
        self.state.drive['bad'] = {'data': good, 'meta': {
            'id': 'bad', 'name': self.fast_name(), 'parents': ['cache-id'], 'createdTime': '1',
            'size': str(len(good)), 'sha256Checksum': hashlib.sha256(good).hexdigest()}}
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('失败', p.stderr)
        blender = self.cache / f'blender-{VERSION}-linux-x64' / 'blender'
        self.assertEqual(blender.read_text(), self.fake_blender, 'came from the checked tarball')
        self.assertEqual([x.name for x in self.cache.iterdir() if x.name.startswith('.unpack')], [])

    def test_a_copy_that_differs_from_what_drive_recorded_is_not_used(self):
        p = self.blender_bin()
        self.wait_cached(self.fast_name())
        entry = self.cached(self.fast_name())[0]
        entry['data'] = entry['data'][:-1] + bytes([entry['data'][-1] ^ 1])  # same size, one bit off
        cache2 = self.root / 'cache2'
        self.env.update(BLENDER_CACHE=str(cache2))
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('失败', p.stderr)
        self.assertEqual((cache2 / f'blender-{VERSION}-linux-x64' / 'blender').read_text(), self.fake_blender)

    def test_the_tarball_already_in_drive_is_used_once_then_replaced_by_the_fast_copy(self):
        self.env['BLENDER_FAST_CACHE'] = '0'   # an earlier version of this tool cached the .tar.xz
        self.assertEqual(self.blender_bin().returncode, 0)
        self.wait_cached(TARBALL)
        self.wait_removed(self.cache / TARBALL)
        self.env.update(BLENDER_FAST_CACHE='1', BLENDER_CACHE=str(self.root / 'cache2'),
                        FAKE_TARBALL=str(self.root / 'missing'))
        p = self.blender_bin()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.state.drive_media, [TARBALL])
        self.wait_cached(self.fast_name())


if __name__ == '__main__':
    unittest.main()
