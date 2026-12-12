#!/usr/bin/env bash
# Render with Blender on the Colab GPU. Everything after -- goes to Blender after `-b`, with
# {IN}, {OUT} and {GPU} replaced by the input folder, the output folder and a script that turns on
# OptiX/CUDA. Run from the Claude session (G = the folder of this repo), for example:
#
#   python3 $G/colab_gpu.py run --name scene --put scene.blend \
#       --script $G/jobs/blender.sh -- scene.blend -P {GPU} -o {OUT}/frames/#### -a
#
#   python3 $G/colab_gpu.py run --name film --put tools/my-film:my-film \
#       --put fonts/NotoSerifSC.ttf --env ENCODE=frames/wide/%04d.png:12:wide.mp4 \
#       --script $G/jobs/blender.sh -- \
#       --factory-startup --python-exit-code 11 -P my-film/render.py -- --film --out {OUT}/frames ...
#
# Env: BLENDER_VERSION (default 5.1.2); ENCODE=<pattern under OUT>:<fps>:<name.mp4> cuts a video afterwards.
set -euo pipefail
source "$LIB/lib.sh"
BIN=$(blender_bin) || exit 1
GPU=$(gpu_setup_py)
args=()
for a in "$@"; do
  a="${a//\{OUT\}/$OUT}"; a="${a//\{IN\}/$IN}"; a="${a//\{GPU\}/$GPU}"
  args+=("$a")
done
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader 2>/dev/null || echo "（没有 NVIDIA GPU）"
cd "$IN"
start=$(date +%s)
"$BIN" -b "${args[@]}"
echo "== Blender 用时 $(( $(date +%s) - start )) 秒"
if [ -n "${ENCODE:-}" ]; then
  IFS=: read -r pattern fps name <<<"$ENCODE"
  encode_frames "$OUT/$pattern" "$fps" "$OUT/$name"
fi
