"""Fixes from a usage report (2026-12-13: a full EEVEE film rendered on Colab with this tool).

- Headless EEVEE on Colab rendered on llvmpipe (the CPU) because EGL knew only Mesa: blender_bin now
  registers the NVIDIA EGL library, and Blender stops with 12 when the first frame still ran on llvmpipe.
- Fetching hundreds of frames one request each took minutes and the runtime went mid-way: many files
  are now tarred on the runtime and fetched as one.
- A long `wait` keeps the runtime alive the whole time, through `--for` returns and a second `wait`.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import time
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_lib_sh  # noqa: E402  (a module, not its classes: their tests would run again here)
from test_keepalive import IDLE  # noqa: E402
from test_unattended import Unattended  # noqa: E402

JOBS = Path(__file__).resolve().parents[1] / 'jobs'


class Bundles(Unattended):
    def remote_ctl(self, rid):
        return self.root / 'content' / 'claude-jobs' / rid / 'ctl'

    def test_many_files_come_home_as_one_bundle(self):
        script = self.job('mkdir -p "$OUT/shots/a"\n'
                          'for i in $(seq 1 30); do printf "file $i" > "$OUT/shots/a/$i.jpg"; done\n'
                          'echo log > "$OUT/notes.txt"\n')
        p, s = self.run_driver(self.run_args(script, '--bundle-files', '8'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertIn('31 个文件', p.stdout)
        self.assertIn('打成一个包取回', p.stdout)
        out = self.root / 'out'
        for i in range(1, 31):
            self.assertEqual((out / 'shots' / 'a' / f'{i}.jpg').read_text(), f'file {i}')
        self.assertEqual((out / 'notes.txt').read_text(), 'log\n')
        self.assertEqual(list(out.glob('.bundle-*')), [], 'the bundle should be unpacked and removed')
        self.assertEqual(s['outputs_count'], 31)
        self.assertEqual(list(self.remote_ctl(s['job']).glob('bundle-*')), [])
        self.assert_no_live_runtimes()

    def test_dozens_of_files_come_several_at_a_time_without_a_bundle(self):
        # Under BUNDLE_FILES (64) the files come straight from the runtime, FETCH_THREADS at a time: no
        # code execution on the runtime, of which Colab allows only a few a minute.
        script = self.job('mkdir -p "$OUT/a/b"\nfor i in $(seq 1 40); do printf "file $i" > "$OUT/a/b/$i.jpg"; done\n')
        runs = dict(self.state.kernel_runs)
        self.state.slow_files = 0.3   # one by one this would take 12 s
        started = time.time()
        p, s = self.run_driver(self.run_args(script))
        self.assertEqual((p.returncode, s['state'], s['outputs_count']), (0, 'done', 40), p.stdout + p.stderr)
        self.assertNotIn('打成一个包', p.stdout)
        for i in range(1, 41):
            self.assertEqual((self.root / 'out' / 'a' / 'b' / f'{i}.jpg').read_text(), f'file {i}')
        self.assertLess(time.time() - started, 11, p.stdout)
        self.assertEqual(sum(self.state.kernel_runs.values()) - sum(runs.values()), 1, 'only the launch ran code')
        self.assert_no_live_runtimes()

    def test_a_great_many_files_still_come_as_one_bundle(self):
        script = self.job('for i in $(seq 1 70); do printf "file $i" > "$OUT/$i.jpg"; done\n')
        p, s = self.run_driver(self.run_args(script))
        self.assertEqual((p.returncode, s['state'], s['outputs_count']), (0, 'done', 70), p.stdout + p.stderr)
        self.assertIn('打成一个包取回', p.stdout)

    def test_few_files_are_fetched_one_by_one(self):
        script = self.job('for i in 1 2 3; do echo $i > "$OUT/f$i"; done\n')
        p, s = self.run_driver(self.run_args(script))
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertNotIn('打成一个包', p.stdout)
        self.assertEqual(sorted(x.name for x in (self.root / 'out').glob('f*')), ['f1', 'f2', 'f3'])

    def test_frame_segments_come_home_in_bundles_and_are_credited(self):
        p, s = self.run_driver(self.run_args(self.frames_job(delay=0.02), '--frames', '1-40', '--first-frames', '10',
                                             '--segment-minutes', '0.01', '--frame-files', 'frames/####.png',
                                             '--bundle-files', '8'))
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertIn('打成一个包取回', p.stdout)
        self.assertEqual(s['frames']['missing'], '无')
        frames = sorted(x.name for x in (self.root / 'out' / 'frames').iterdir())
        self.assertEqual(frames, [f'{i:04d}.png' for i in range(1, 41)])
        self.assertEqual((self.root / 'out' / 'frames' / '0017.png').read_text(), 'frame 17')
        self.assertEqual(self.ledger()['done'], [[1, 40]])
        self.assertEqual(list((self.root / 'out').glob('.bundle-*')), [])
        self.assert_no_live_runtimes()

    def test_a_failed_bundle_falls_back_to_one_by_one(self):
        # The mock runs execute_code on this machine: a `tar` that always fails stands in for a runtime
        # where packing goes wrong. The files must still all come home.
        fake = self.root / 'fakebin'
        fake.mkdir()
        (fake / 'tar').write_text('#!/bin/sh\necho "tar: broken" >&2\nexit 2\n')
        (fake / 'tar').chmod(0o755)
        old = os.environ['PATH']
        os.environ['PATH'] = f'{fake}:{old}'
        try:
            script = self.job('for i in $(seq 1 12); do echo $i > "$OUT/f$i"; done\n')
            p, s = self.run_driver(self.run_args(script, '--bundle-files', '8'))
        finally:
            os.environ['PATH'] = old
        self.assertEqual((p.returncode, s['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertIn('改为逐个文件取回', p.stdout)
        self.assertEqual(len(list((self.root / 'out').glob('f*'))), 12)
        self.assertEqual((self.root / 'out' / 'f7').read_text(), '7\n')
        self.assert_no_live_runtimes()

    def test_bundling_can_be_turned_off(self):
        script = self.job('for i in $(seq 1 12); do echo $i > "$OUT/f$i"; done\n')
        p, s = self.run_driver(self.run_args(script, '--bundle-files', '0'))
        self.assertEqual(s['state'], 'done', p.stdout)
        self.assertNotIn('打成一个包', p.stdout)
        self.assertEqual(len(list((self.root / 'out').glob('f*'))), 12)


class LongWait(Unattended):
    def setUp(self):
        super().setUp()
        self.state.idle_reclaim = IDLE

    def long_job(self, seconds):
        return self.job(f'sleep {seconds}\necho made > "$OUT/result.txt"\n')

    def runs(self, name):
        return self.state.kernel_runs.get(name, 0)

    def test_wait_keeps_the_runtime_alive_across_returns(self):
        # A job much longer than Colab's idle limit. The first `wait` returns at its --for limit with the
        # job still running; a second `wait` picks it up. Colab must never reclaim the runtime.
        p, s = self.run_driver(self.run_args(self.long_job(8 * IDLE), '--detach', '--keepalive', '1'))
        self.assertEqual(s['state'], 'running', p.stdout)
        p, w = self.drive('wait', s['job'], '--for', str(3 * IDLE / 60))
        self.assertEqual(w['state'], 'running', p.stdout)
        self.assertIn(s['runtime'], self.state.runtimes)
        pings = self.runs(s['runtime'])
        self.assertGreaterEqual(pings, 3, 'wait should ping about once a second here')
        p, w = self.drive('wait', s['job'])
        self.assertEqual((p.returncode, w['state']), (0, 'done'), p.stdout + p.stderr)
        self.assertEqual((self.root / 'out' / 'result.txt').read_text(), 'made\n')
        self.assertEqual(self.state.deleted_by[s['runtime']], 'claude-colab-gpu', 'reclaimed as idle')
        self.assertGreater(self.runs(s['runtime']), pings)


class EGL(test_lib_sh.Fixture):
    """nvidia_egl in jobs/lib.sh, with a fake nvidia-smi and a fake driver library folder."""

    def nvidia_egl(self, **env):
        return subprocess.run(['bash', '-c', 'source "$LIB/lib.sh"; nvidia_egl'], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=30)

    def driver_dir(self):
        d = self.root / 'lib64-nvidia'
        d.mkdir(exist_ok=True)
        (d / 'libEGL_nvidia.so.0').write_bytes(b'')
        return d

    def vendor_json(self):
        return self.root / 'egl_vendor.d' / '10_nvidia.json'

    def test_registers_the_nvidia_library(self):
        d = self.driver_dir()
        p = self.nvidia_egl(LD_LIBRARY_PATH=str(d))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(self.vendor_json().read_text()),
                         {'file_format_version': '1.0.0', 'ICD': {'library_path': f'{d}/libEGL_nvidia.so.0'}})
        self.assertIn('EGL 改用 NVIDIA', p.stdout)
        p = self.nvidia_egl(LD_LIBRARY_PATH=str(d))  # once per runtime
        self.assertEqual((p.returncode, p.stdout), (0, ''))

    def test_blender_bin_does_it(self):
        d = self.driver_dir()
        script = 'source "$LIB/lib.sh"; optix_denoiser_weights() { :; }; BIN=$(blender_bin) || exit 1; echo "BIN=$BIN"'
        p = subprocess.run(['bash', '-c', script], env=dict(self.env, LD_LIBRARY_PATH=str(d)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(p.stdout.startswith('BIN='), p.stdout)  # the message went to stderr
        self.assertTrue(self.vendor_json().exists())

    def test_no_gpu_or_turned_off_leaves_egl_alone(self):
        d = self.driver_dir()
        p = self.nvidia_egl(LD_LIBRARY_PATH=str(d), NVIDIA_EGL='0')
        self.assertEqual(p.returncode, 0)
        self.assertFalse(self.vendor_json().exists())
        self.nvidia_smi.unlink()
        p = self.nvidia_egl(LD_LIBRARY_PATH=str(d))
        self.assertEqual(p.returncode, 0)
        self.assertFalse(self.vendor_json().exists())

    def test_missing_library_warns(self):
        # Make sure ldconfig and the standard folders cannot find a real one on this machine.
        fake = self.root / 'fakebin' / 'ldconfig'
        fake.write_text('#!/bin/sh\nexit 0\n')
        fake.chmod(0o755)
        empty = self.root / 'empty'
        empty.mkdir()
        p = subprocess.run(['bash', '-c', 'source "$LIB/lib.sh"; nvidia_egl'], env=dict(self.env, LD_LIBRARY_PATH=str(empty)),
                           capture_output=True, text=True, timeout=30)
        if Path('/usr/lib64-nvidia/libEGL_nvidia.so.0').exists() or \
                Path('/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.0').exists():
            self.skipTest('this machine has a real NVIDIA EGL library')
        self.assertEqual(p.returncode, 1)
        self.assertIn('llvmpipe', p.stdout)
        self.assertFalse(self.vendor_json().exists())


NVIDIA_SMI = ('#!/bin/sh\ncase "$*" in *name,driver_version*) echo "NVIDIA L4, 580.82.07" ;;\n'
              '*) echo "NVIDIA L4, 23034 MiB, 580.82.07" ;; esac\n')


class ShaderCache(test_lib_sh.DriveFixture):
    """shader_cache_on / shader_cache_save in jobs/lib.sh against the mock Drive: the first runtime
    compiles and stores NVIDIA's shader cache, the next one starts with it."""
    NAME = 'nv-glcache-L4-580.82.07-blender-9.9.1.tar'

    def setUp(self):
        super().setUp()
        self.nvidia_smi.write_text(NVIDIA_SMI)
        self.dir = self.root / 'nv-shader-cache'

    def runtime(self, compile_mb=0, fresh=False):
        """One Blender run on a runtime: cache on, "compile" (write compile_mb into the cache folder the
        way the driver would, if it is the folder in the environment), save. fresh: a new runtime."""
        if fresh:
            subprocess.run(['rm', '-rf', str(self.dir), f'{self.dir}.size'], check=True)
        script = ('source "$LIB/lib.sh"; shader_cache_on || exit 3; '
                  '[ "$__GL_SHADER_DISK_CACHE_PATH" = "$NV_SHADER_CACHE_DIR" ] || exit 4; '
                  f'if [ {compile_mb} -gt 0 ]; then mkdir -p "$__GL_SHADER_DISK_CACHE_PATH/GLCache/ab"; '
                  f'head -c {compile_mb}000000 /dev/urandom > "$__GL_SHADER_DISK_CACHE_PATH/GLCache/ab/$RANDOM.bin"; fi; '
                  'shader_cache_save')
        return subprocess.run(['bash', '-c', script], env=self.env, capture_output=True, text=True, timeout=60)

    def cache_files(self):
        return sorted(p.stat().st_size for p in self.dir.rglob('*.bin'))

    def test_next_runtime_starts_with_the_compiled_shaders(self):
        p = self.runtime(compile_mb=3)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.cached(self.NAME)), 1, p.stderr)
        p = self.runtime(fresh=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('着色器缓存来自 Drive', p.stderr)
        self.assertEqual(self.cache_files(), [3_000_000])

    def test_nothing_new_is_not_stored_again(self):
        self.runtime(compile_mb=3)
        p = self.runtime()  # same runtime, a later frame segment: all shaders already there
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.runtime(fresh=True)
        self.assertEqual(len(self.cached(self.NAME)), 1)
        self.assertEqual(self.state.drive_media.count(self.NAME), 1, 'restored once per runtime')

    def test_a_grown_cache_replaces_the_old_copy(self):
        self.runtime(compile_mb=2)
        p = self.runtime(compile_mb=2, fresh=True)  # restored 2 MB, compiled 2 MB more for another scene
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        copies = self.cached(self.NAME)
        self.assertEqual(len(copies), 1, 'the older copy should be gone')
        self.runtime(fresh=True)
        self.assertEqual(self.cache_files(), [2_000_000, 2_000_000])

    def test_off_without_a_gpu_or_when_turned_off(self):
        show = 'source "$LIB/lib.sh"; shader_cache_on; echo "[${__GL_SHADER_DISK_CACHE_PATH:-}]"'
        p = subprocess.run(['bash', '-c', show], env=dict(self.env, NV_SHADER_CACHE='0'),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), '[]')
        self.nvidia_smi.unlink()
        p = subprocess.run(['bash', '-c', show], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), '[]')
        self.assertFalse(self.dir.exists())


class BlenderJobShaderCache(test_lib_sh.DriveFixture):
    """jobs/blender.sh end to end, with a fake Blender that "compiles" into the cache folder it is given."""
    fake_blender = ('#!/usr/bin/env bash\necho "$@" > "$OUT/blender-ran"\n'
                    'mkdir -p "$__GL_SHADER_DISK_CACHE_PATH/GLCache" && '
                    'head -c 2000000 /dev/urandom > "$__GL_SHADER_DISK_CACHE_PATH/GLCache/s.bin"\n')

    def setUp(self):
        super().setUp()
        self.nvidia_smi.write_text(NVIDIA_SMI)

    def test_blender_job_stores_the_cache_and_the_next_runtime_restores_it(self):
        self.env['ALLOW_CPU'] = '1'  # no CUDA/OptiX in the fake Blender: nothing to check here
        p = subprocess.run(['bash', str(JOBS / 'blender.sh'), 'scene.blend'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.cached(ShaderCache.NAME)), 1, p.stdout + p.stderr)
        subprocess.run(['rm', '-rf', str(self.root / 'nv-shader-cache'), str(self.root / 'nv-shader-cache.size')])
        p = subprocess.run(['bash', str(JOBS / 'blender.sh'), 'scene.blend'], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('着色器缓存来自 Drive', p.stderr)
        self.assertEqual(len(self.cached(ShaderCache.NAME)), 1, 'nothing new: not stored again')


class SoftwareRenderer(unittest.TestCase):
    """The startup script's render_post check, against a stub bpy and gpu module."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'job').mkdir()
        env = dict(os.environ, JOB=str(self.root / 'job'), LIB=str(JOBS))
        self.script = subprocess.run(['bash', '-c', 'source "$LIB/lib.sh"; gpu_setup_py'], env=env,
                                     capture_output=True, text=True, timeout=30).stdout.strip()
        stub = self.root / 'stub'
        stub.mkdir()
        (stub / 'bpy.py').write_text(
            'import types\n'
            'class Dev:\n    type = "OPTIX"\n    name = "NVIDIA L4"\n    use = False\n'
            'class Prefs:\n    devices = [Dev()]\n    compute_device_type = "NONE"\n    def get_devices(self): pass\n'
            'context = types.SimpleNamespace(preferences=types.SimpleNamespace(addons={'
            '"cycles": types.SimpleNamespace(preferences=Prefs())}))\n'
            'class _H(list): pass\n'
            'def persistent(f): return f\n'
            'app = types.SimpleNamespace(handlers=types.SimpleNamespace(persistent=persistent, load_post=_H(), '
            'render_pre=_H(), render_init=_H(), render_post=_H()))\n'
            'data = types.SimpleNamespace(scenes=[])\n')
        (stub / 'gpu').mkdir()
        (stub / 'gpu' / '__init__.py').write_text(
            'import os, types\n'
            'platform = types.SimpleNamespace(renderer_get=lambda: os.environ["FAKE_RENDERER"], '
            'vendor_get=lambda: "Mesa")\n')
        self.env = dict(env, PYTHONPATH=str(stub))
        # Run the startup script, then fire render_post twice, as two frames would.
        self.driver = self.root / 'drive.py'
        self.driver.write_text(
            'import runpy, sys, types, bpy\n'
            'runpy.run_path(sys.argv[1])\n'
            'scene = types.SimpleNamespace(name="Scene", render=types.SimpleNamespace(engine=sys.argv[2]))\n'
            'for _ in range(2):\n'
            '    for h in bpy.app.handlers.render_post:\n'
            '        h(scene)\n'
            'print("RENDERED")\n')

    def tearDown(self):
        self.tmp.cleanup()

    def render(self, engine, renderer, **env):
        return subprocess.run([sys.executable, str(self.driver), self.script, engine],
                              env=dict(self.env, FAKE_RENDERER=renderer, **env),
                              capture_output=True, text=True, timeout=30)

    def test_eevee_on_llvmpipe_stops_with_12(self):
        p = self.render('BLENDER_EEVEE', 'llvmpipe (LLVM 20.1.2, 256 bits)')
        self.assertEqual(p.returncode, 12, p.stdout + p.stderr)
        self.assertIn('GPU_RENDERER Mesa | llvmpipe', p.stdout)
        self.assertIn('ALLOW_CPU=1', p.stderr)
        self.assertNotIn('RENDERED', p.stdout)

    def test_eevee_on_the_nvidia_driver_renders(self):
        p = self.render('BLENDER_EEVEE', 'NVIDIA L4/PCIe/SSE2')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('RENDERED', p.stdout)
        self.assertEqual(p.stdout.count('GPU_RENDERER'), 1, 'checked once, on the first frame')

    def test_cycles_is_not_stopped_by_the_opengl_renderer(self):
        p = self.render('CYCLES', 'llvmpipe (LLVM 20.1.2, 256 bits)')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_allow_cpu_lets_it_render(self):
        p = self.render('BLENDER_EEVEE', 'llvmpipe (LLVM 20.1.2, 256 bits)', ALLOW_CPU='1')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('RENDERED', p.stdout)


if __name__ == '__main__':
    unittest.main()
