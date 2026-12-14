#!/usr/bin/env bash
# Render with Blender on the Colab GPU. Everything after -- goes to Blender after `-b`, with
# {IN}, {OUT} and {GPU} replaced by the input folder, the output folder and a script that turns on
# OptiX/CUDA. Run from the Claude session (G = the folder of this repo), for example:
#
#   python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend \
#       --script $G/jobs/blender.sh -- scene.blend -o {OUT}/frames/#### -a
#
#   python3 $G/colab_gpu.py run --for 8 --name film --put tools/my-film:my-film \
#       --put fonts/NotoSerifSC.ttf --env ENCODE=frames/wide/%04d.png:12:wide.mp4 \
#       --script $G/jobs/blender.sh -- \
#       --factory-startup --python-exit-code 11 -P my-film/render.py -- --film --out {OUT}/frames ...
#
# The GPU script always runs first ({GPU} is still accepted): Blender exits with 12 instead of rendering
# on the CPU (no OptiX/CUDA, or EEVEE on llvmpipe), unless ALLOW_CPU=1. blender_bin points EGL at the
# NVIDIA driver so EEVEE uses the GPU, and NVIDIA's shader cache comes from and goes back to Drive, so a
# new runtime skips EEVEE's shader compile. Frames already in {OUT} are skipped unless BLENDER_OVERWRITE=1.
# With colab_gpu.py --frames, put -s {START} -e {END} before -a.
#
# Env: BLENDER_VERSION (default 5.1.2); ENCODE=<pattern under OUT>:<fps>:<name.mp4> cuts a video afterwards
# (not per frame segment: with --frames, encode once all frames are home).
set -euo pipefail
source "$LIB/lib.sh"
if ! command -v nvidia-smi >/dev/null && [ "${ALLOW_CPU:-}" != 1 ]; then
  echo "== 错误：这台实例没有 NVIDIA GPU（是不是开成了 CPU 规格？）。确实要用 CPU，加 --env ALLOW_CPU=1。" >&2
  exit 12
fi
BIN=$(blender_bin) || exit 1
GPU=$(gpu_setup_py)
shader_cache_on || echo "== 警告：着色器缓存没开起来，EEVEE 照常编译着色器" >&2
args=()
for a in "$@"; do
  a="${a//\{OUT\}/$OUT}"; a="${a//\{IN\}/$IN}"; a="${a//\{GPU\}/$GPU}"
  args+=("$a")
done
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader 2>/dev/null || echo "（没有 NVIDIA GPU）"
cd "$IN"
start=$(date +%s)
"$BIN" -b -P "$GPU" "${args[@]}"
echo "== Blender 用时 $(( $(date +%s) - start )) 秒"
shader_cache_save || echo "== 警告：着色器缓存没存进 Drive，下一台实例要重新编译" >&2
if [ -n "${ENCODE:-}" ] && [ -n "${FRAME_START:-}" ]; then
  echo "== 按帧段渲染时不在这里合成视频：帧都取回后再合成（ENCODE 跳过）"
elif [ -n "${ENCODE:-}" ]; then
  IFS=: read -r pattern fps name <<<"$ENCODE"
  encode_frames "$OUT/$pattern" "$fps" "$OUT/$name"
fi
