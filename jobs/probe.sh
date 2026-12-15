#!/usr/bin/env bash
# What does this Colab runtime really offer? GPU, NVENC encoders, Blender Cycles GPU vs CPU, EEVEE.
#   python3 $G/colab_gpu.py run --for 8 --name probe --script $G/jobs/probe.sh
# Writes $OUT/probe.txt. Set PROBE_BLENDER=0 to skip the Blender part.
set -uo pipefail
source "$LIB/lib.sh"

# timed <command…>: run it quietly and say whether it worked and how long it took. TIMED_LOG=<file>
# keeps its output.
timed() {
  local t=$EPOCHREALTIME rc
  "$@" >"${TIMED_LOG:-/dev/null}" 2>&1; rc=$?
  awk -v a="$t" -v b="$EPOCHREALTIME" -v rc="$rc" 'BEGIN { printf "%s（%.1f 秒）\n", (rc == 0 ? "成功" : "失败 " rc), b - a }'
}

cat > "$JOB/probe_render.py" <<'PY'
import bpy, sys, time
device = sys.argv[sys.argv.index('--') + 1]
scene = bpy.context.scene
scene.render.engine = 'CYCLES'
scene.cycles.samples = 128
scene.render.resolution_x, scene.render.resolution_y = 1280, 720
if device != 'CPU':
    prefs = bpy.context.preferences.addons['cycles'].preferences
    try:
        prefs.compute_device_type = device
    except TypeError:
        pass
    prefs.get_devices()
    if not any(d.type == device for d in prefs.devices):
        print('PROBE', device, 'none', flush=True)
        sys.exit(0)
    for d in prefs.devices:
        d.use = d.type == device
    scene.cycles.device = 'GPU'
t = time.time()
bpy.ops.render.render()
print('PROBE', device, f'{time.time() - t:.1f}', flush=True)
PY

probe() {
  echo "== GPU"
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader 2>/dev/null || echo "（没有 NVIDIA GPU）"
  echo "== 机器"
  echo "CPU $(nproc) 核 · 内存 $(free -g | awk '/Mem/ {print $2}') GB · /content 剩余 $(df -h /content 2>/dev/null | awk 'NR==2 {print $4}')"
  echo "== $(ffmpeg -hide_banner -version | head -1)"
  ffmpeg -hide_banner -encoders 2>/dev/null | grep -E 'nvenc' || echo "（这个 ffmpeg 没编进 nvenc）"
  for enc in h264_nvenc hevc_nvenc av1_nvenc libx264; do
    printf '%-11s 编 10 秒 1080p30：' "$enc"
    timed ffmpeg -hide_banner -loglevel error -y -f lavfi -i testsrc2=s=1920x1080:r=30:d=10 -c:v "$enc" "/tmp/probe-$enc.mp4"
  done
  [ "${PROBE_BLENDER:-1}" = 1 ] || return 0
  local bin dev
  bin=$(blender_bin)
  echo "== $("$bin" --version 2>/dev/null | head -1)"
  for dev in OPTIX CUDA CPU; do
    printf 'Cycles 1280x720 128 采样 %-5s：' "$dev"
    "$bin" -b --factory-startup -P "$JOB/probe_render.py" -- "$dev" 2>/dev/null \
      | awk '/^PROBE/ { print ($3 == "none" ? "没有这种设备" : $3 " 秒") }'
  done
  # With the GPU script, as jobs/blender.sh runs Blender: it prints which OpenGL renderer EEVEE got, and
  # stops with 12 on llvmpipe (the CPU). "成功" alone would not tell a GPU frame from a slow CPU one.
  printf 'EEVEE 无头渲染一帧：'
  TIMED_LOG=/tmp/probe-eevee.log timed "$bin" -b --factory-startup -P "$(gpu_setup_py)" -E BLENDER_EEVEE -o /tmp/eevee_#### -f 1
  echo "EEVEE 用的渲染器：$(sed -n 's/^GPU_RENDERER //p' /tmp/probe-eevee.log | head -1 | grep . || echo '没有报告（看不出是不是 GPU）')"
}

probe 2>&1 | tee "$OUT/probe.txt"
