# Helpers for jobs on the Colab runtime. colab_gpu.py uploads this folder to $LIB on every run.
#   source "$LIB/lib.sh"

# The Drive download cache (colab-gpu/cache in the person's Drive), when colab_gpu.py set it up for
# this run. drive_cache_get <name> <dest> [sha256] copies a file out of it and fails when it is not
# there; drive_cache_put <name> <file> stores one in the background (and deletes the file afterwards),
# so the job does not wait. Without Drive both just fail quietly and callers download as before.
drive_cache_on() { [ -n "${JOB:-}" ] && [ -f "$JOB/ctl/drive.json" ] && [ -f "$LIB/drive.py" ]; }
drive_cache_get() { drive_cache_on && python3 "$LIB/drive.py" get "$@"; }
drive_cache_put() {
  if drive_cache_on; then
    # Away from stdout, or BIN=$(blender_bin) would wait for the upload to finish.
    nohup python3 "$LIB/drive.py" put "$1" "$2" --remove >>"$JOB/ctl/drive-cache.log" 2>&1 </dev/null &
  else
    rm -f "$2"
  fi
}

# Prints the path of a checksum-verified Blender, from the Drive cache or else blender.org, once per
# runtime. Returns 1 on any download, checksum or unpacking failure, so call it as
# BIN=$(blender_bin) || exit 1.
blender_bin() {
  local version="${BLENDER_VERSION:-5.1.2}" cache="${BLENDER_CACHE:-/content/blender}"
  local series="${version%.*}" tarball="blender-$version-linux-x64.tar.xz"
  local bin="$cache/blender-$version-linux-x64/blender"
  local base="https://download.blender.org/release/Blender$series" sha from=drive
  if [ ! -x "$bin" ]; then
    mkdir -p "$cache"
    # Called as BIN=$(blender_bin), where bash drops set -e: every step checks itself. The published
    # checksum decides, whichever copy we use.
    sha=$(curl -fsSL --retry 3 "$base/blender-$version.sha256" | awk -v t="$tarball" '$2 == t || $2 == "*" t {print $1}')
    [ ${#sha} = 64 ] || { echo "== 拿不到 Blender $version 的 sha256，不敢用" >&2; return 1; }
    if ! drive_cache_get "$tarball" "$cache/$tarball" "$sha" >&2; then
      from=web
      echo "== 下载 Blender $version" >&2
      curl -fsSL --retry 3 -o "$cache/$tarball" "$base/$tarball" ||
        { echo "== 下载 Blender $version 失败" >&2; rm -f "$cache/$tarball"; return 1; }
    fi
    echo "$sha  $cache/$tarball" | sha256sum -c - >&2 ||
      { echo "== Blender $version 的 sha256 校验没通过，删掉下载的文件" >&2; rm -f "$cache/$tarball"; return 1; }
    tar -xf "$cache/$tarball" -C "$cache" ||
      { echo "== 解压 Blender $version 失败" >&2; rm -rf "$cache/$tarball" "$cache/blender-$version-linux-x64"; return 1; }
    if [ "$from" = web ]; then
      drive_cache_put "$tarball" "$cache/$tarball"
    else
      rm -f "$cache/$tarball"
    fi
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
# "Failed to create OptiX denoiser". Take the file from the Drive cache, or else from the official
# driver package of the same version (about 400 MB) and cache it for next time.
optix_denoiser_weights() {
  local dest=/usr/share/nvidia/nvoptix.bin ver run tmp name
  [ -s "$dest" ] && return 0
  command -v nvidia-smi >/dev/null || return 0
  ver=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1 | tr -d ' ')
  [ -n "$ver" ] || return 1
  name="nvoptix-$ver.bin"
  mkdir -p "$(dirname "$dest")"
  if drive_cache_get "$name" "$dest.part"; then
    mv "$dest.part" "$dest"
    return 0
  fi
  echo "== 补 OptiX 降噪权重（驱动 $ver）"
  tmp=$(mktemp -d) run="NVIDIA-Linux-x86_64-$ver.run"
  curl -fsSL --retry 3 -o "$tmp/$run" "https://download.nvidia.com/XFree86/Linux-x86_64/$ver/$run" &&
    sh "$tmp/$run" --extract-only --target "$tmp/x" >/dev/null &&
    cp "$tmp/x/nvoptix.bin" "$dest"
  local ok=$?
  if [ $ok = 0 ]; then
    mv "$tmp/x/nvoptix.bin" "$tmp/$name" && drive_cache_put "$name" "$tmp/$name"
  fi
  rm -rf "$tmp/$run" "$tmp/x"
  return $ok
}

# cjk_fonts: Chinese, Japanese and Korean fonts for Blender text and subtitles (Debian packages
# fonts-noto-cjk and fonts-wqy-zenhei; CJK_FONT_PACKAGES changes the list). From the Drive cache when
# there, else apt-get, then cached as a tar of the packages' files.
cjk_fonts() {
  local pkgs="${CJK_FONT_PACKAGES:-fonts-noto-cjk fonts-wqy-zenhei}" codename name tmp mark
  codename=$(. /etc/os-release 2>/dev/null; echo "${VERSION_CODENAME:-linux}")
  name="fonts-$codename-$(echo $pkgs | tr ' ' '+').tar"
  mark="/usr/share/fonts/.claude-$name"
  [ -e "$mark" ] && return 0
  # shellcheck disable=SC2086
  if dpkg -s $pkgs >/dev/null 2>&1; then touch "$mark"; return 0; fi
  tmp=$(mktemp -d)
  mkdir -p /usr/share/fonts
  if drive_cache_get "$name" "$tmp/$name" >&2 && tar -xf "$tmp/$name" -C / >&2; then
    echo "== 中文字体来自 Drive 缓存" >&2
    rm -rf "$tmp"
  else
    echo "== 安装中文字体：$pkgs" >&2
    # shellcheck disable=SC2086
    { apt-get -qq install -y $pkgs >/dev/null 2>&1 || { apt-get -qq update && apt-get -qq install -y $pkgs >/dev/null; }; } >&2 ||
      { echo "== 安装中文字体失败" >&2; rm -rf "$tmp"; return 1; }
    # shellcheck disable=SC2086
    dpkg -L $pkgs | while read -r p; do [ -f "$p" ] || [ -L "$p" ] && echo "${p#/}"; done > "$tmp/files"
    tar -cf "$tmp/$name" -C / -T "$tmp/files" && drive_cache_put "$name" "$tmp/$name"
  fi
  fc-cache -f >/dev/null 2>&1 || true
  touch "$mark"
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
