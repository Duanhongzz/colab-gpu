# Helpers for jobs on the Colab runtime. colab_gpu.py uploads this folder to $LIB on every run.
#   source "$LIB/lib.sh"

# Prints the path of a checksum-verified Blender, downloading it once per runtime. Returns 1 on any
# download, checksum or unpacking failure, so call it as BIN=$(blender_bin) || exit 1.
blender_bin() {
  local version="${BLENDER_VERSION:-5.1.2}" cache="${BLENDER_CACHE:-/content/blender}"
  local series="${version%.*}" tarball="blender-$version-linux-x64.tar.xz"
  local bin="$cache/blender-$version-linux-x64/blender"
  local base="https://download.blender.org/release/Blender$series"
  if [ ! -x "$bin" ]; then
    mkdir -p "$cache"
    echo "== 下载 Blender $version" >&2
    # Called as BIN=$(blender_bin), where bash drops set -e: every step checks itself.
    curl -fsSL --retry 3 -o "$cache/$tarball" "$base/$tarball" ||
      { echo "== 下载 Blender $version 失败" >&2; rm -f "$cache/$tarball"; return 1; }
    (cd "$cache" && curl -fsSL --retry 3 "$base/blender-$version.sha256" | grep " $tarball\$" | sha256sum -c - >&2) ||
      { echo "== Blender $version 的 sha256 校验没通过，删掉下载的文件" >&2; rm -f "$cache/$tarball"; return 1; }
    tar -xf "$cache/$tarball" -C "$cache" ||
      { echo "== 解压 Blender $version 失败" >&2; rm -rf "$cache/$tarball" "$cache/blender-$version-linux-x64"; return 1; }
    rm -f "$cache/$tarball"
  fi
  local missing
  missing=$(ldd "$bin" | awk '/not found/ {print $1}' | tr '\n' ' ')
  if [ -n "$missing" ]; then
    echo "== 补系统库：$missing" >&2
    { apt-get -qq update && apt-get -qq install -y libxi6 libxkbcommon0 libsm6 libxrender1 libxxf86vm1 \
        libxfixes3 libgl1 libegl1; } >&2
  fi
  optix_denoiser_weights >&2 || echo "== 警告：没装上 OptiX 降噪权重，场景里用 OptiX 降噪会报错，可改用 OpenImageDenoise" >&2
  echo "$bin"
}

# Colab mounts the NVIDIA driver libraries but not /usr/share/nvidia/nvoptix.bin, so Cycles fails with
# "Failed to create OptiX denoiser". Take the file from the official driver package of the same version.
optix_denoiser_weights() {
  local dest=/usr/share/nvidia/nvoptix.bin ver run tmp
  [ -s "$dest" ] && return 0
  command -v nvidia-smi >/dev/null || return 0
  ver=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1 | tr -d ' ')
  [ -n "$ver" ] || return 1
  echo "== 补 OptiX 降噪权重（驱动 $ver）"
  tmp=$(mktemp -d) run="NVIDIA-Linux-x86_64-$ver.run"
  curl -fsSL --retry 3 -o "$tmp/$run" "https://download.nvidia.com/XFree86/Linux-x86_64/$ver/$run" &&
    sh "$tmp/$run" --extract-only --target "$tmp/x" >/dev/null &&
    mkdir -p "$(dirname "$dest")" && cp "$tmp/x/nvoptix.bin" "$dest"
  local ok=$?
  rm -rf "$tmp"
  return $ok
}

# Writes a Blender startup script, prints its path. It turns on OptiX (else CUDA), and exits Blender with
# code 12 when neither is there, unless ALLOW_CPU=1: a CPU render on a GPU runtime only burns compute
# units. Handlers keep every scene on the GPU, including scenes a script builds later, --factory-startup
# scenes and .blend files loaded after it. Frames already in the output folder are skipped (the segment
# is being retried), unless BLENDER_OVERWRITE=1.
gpu_setup_py() {
  local path="$JOB/gpu_setup.py"
  cat > "$path" <<'PY'
import os, sys
import bpy

prefs = bpy.context.preferences.addons['cycles'].preferences
kind = None
for candidate in ('OPTIX', 'CUDA'):
    try:
        prefs.compute_device_type = candidate
    except TypeError:
        continue
    prefs.get_devices()
    found = [d.name for d in prefs.devices if d.type == candidate]
    if found:
        for d in prefs.devices:
            d.use = d.type == candidate
        kind = candidate
        print('GPU_SETUP', kind, found, flush=True)
        break
if kind is None:
    print('GPU_SETUP none', flush=True)
    if os.environ.get('ALLOW_CPU') != '1':
        print('== 错误：Blender 找不到 OptiX/CUDA 设备，不拿 CPU 渲染冒充。'
              '确实要用 CPU，加 --env ALLOW_CPU=1。', file=sys.stderr, flush=True)
        os._exit(12)


@bpy.app.handlers.persistent
def claude_gpu_everywhere(*_args):
    for scene in bpy.data.scenes:
        if kind:
            scene.cycles.device = 'GPU'
        if os.environ.get('BLENDER_OVERWRITE') != '1':
            scene.render.use_overwrite = False


@bpy.app.handlers.persistent
def claude_gpu_report(scene, *_args):
    claude_gpu_everywhere()
    engine = scene.render.engine
    device = scene.cycles.device if engine == 'CYCLES' else 'GPU'
    print(f'GPU_RENDER {scene.name} {engine} {device} {kind or "CPU"}', flush=True)


for handlers, fn in ((bpy.app.handlers.load_post, claude_gpu_everywhere),
                     (bpy.app.handlers.render_pre, claude_gpu_everywhere),
                     (bpy.app.handlers.render_init, claude_gpu_report)):
    if fn.__name__ not in [h.__name__ for h in handlers]:
        handlers.append(fn)
claude_gpu_everywhere()
PY
  echo "$path"
}

# h264_nvenc when this GPU and this ffmpeg build can really encode with it, else libx264.
video_encoder() {
  if ffmpeg -hide_banner -loglevel error -f lavfi -i color=black:s=256x256:r=30:d=0.5 \
      -c:v h264_nvenc -f null - >/dev/null 2>&1; then
    echo h264_nvenc
  else
    echo libx264
  fi
}

# encode_frames <input pattern> <fps> <output.mp4>: frames to a web-ready H.264 file.
# The pattern is ffmpeg's (frames/%04d.png, numbered from 0-4) or a glob (frames/*.png, any numbering).
encode_frames() {
  local enc opts input=(-i "$1")
  [[ "$1" == *'*'* ]] && input=(-pattern_type glob -i "$1")
  enc=$(video_encoder)
  if [ "$enc" = h264_nvenc ]; then
    opts=(-preset p7 -tune hq -rc vbr -cq 19 -b:v 0)
  else
    opts=(-preset slow -crf 18)
  fi
  echo "== 编码 $3（$enc）" >&2
  ffmpeg -hide_banner -loglevel warning -y -framerate "$2" "${input[@]}" -c:v "$enc" "${opts[@]}" \
    -pix_fmt yuv420p -movflags +faststart "$3"
}
