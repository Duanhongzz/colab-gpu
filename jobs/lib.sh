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
#
# Unpacking blender.org's .tar.xz is most of a runtime's start-up: 31 s of the 43 s on a T4's two cores
# (measured 2026-12-15). So the first runtime also stores the unpacked folder as a .tar.zst, which the
# next one streams from Drive straight into tar in 6-8 s. That copy is named after the sha256 that
# blender.org publishes for the release, which is still fetched every time; its own bytes are checked
# against the checksum Drive keeps for it. BLENDER_FAST_CACHE=0 goes back to the .tar.xz every time.
blender_bin() {
  local version="${BLENDER_VERSION:-5.1.2}" cache="${BLENDER_CACHE:-/content/blender}"
  local series="${version%.*}" dir="blender-$version-linux-x64"
  local tarball="$dir.tar.xz" bin="$cache/$dir/blender"
  local base="https://download.blender.org/release/Blender$series" sha fast from=drive optix='' optix_log
  mkdir -p "$cache"
  if [ ! -s /usr/share/nvidia/nvoptix.bin ]; then
    # Its own download (61 MB from Drive, or 400 MB from nvidia.com), alongside Blender's.
    optix_log=$(mktemp)
    optix_denoiser_weights >"$optix_log" 2>&1 &
    optix=$!
  fi
  if [ ! -x "$bin" ]; then
    # Called as BIN=$(blender_bin), where bash drops set -e: every step checks itself. The published
    # checksum decides, whichever copy we use.
    sha=$(curl -fsSL --retry 3 "$base/blender-$version.sha256" | awk -v t="$tarball" '$2 == t || $2 == "*" t {print $1}')
    [ ${#sha} = 64 ] || { echo "== 拿不到 Blender $version 的 sha256，不敢用" >&2; return 1; }
    fast="$dir-${sha:0:16}.tar.zst"
    [ "${BLENDER_FAST_CACHE:-1}" = 1 ] && drive_cache_on || fast=''
    if [ -n "$fast" ] && python3 "$LIB/drive.py" unpack "$fast" "$cache" >&2 && [ -x "$bin" ]; then
      fast=''  # in place, nothing to store
    else
      if ! drive_cache_get "$tarball" "$cache/$tarball" "$sha" >&2; then
        from=web
        echo "== 下载 Blender $version" >&2
        curl -fsSL --retry 3 -o "$cache/$tarball" "$base/$tarball" ||
          { echo "== 下载 Blender $version 失败" >&2; rm -f "$cache/$tarball"; return 1; }
      fi
      echo "$sha  $cache/$tarball" | sha256sum -c - >&2 ||
        { echo "== Blender $version 的 sha256 校验没通过，删掉下载的文件" >&2; rm -f "$cache/$tarball"; return 1; }
      tar -xf "$cache/$tarball" -C "$cache" ||
        { echo "== 解压 Blender $version 失败" >&2; rm -rf "$cache/$tarball" "${cache:?}/$dir"; return 1; }
      if [ -n "$fast" ] && python3 "$LIB/drive.py" pack "$cache" "$dir" "$cache/$fast" >&2; then
        drive_cache_put "$fast" "$cache/$fast"  # the next runtime unpacks this one, not the .tar.xz
        rm -f "$cache/$tarball"
      elif [ "$from" = web ]; then
        drive_cache_put "$tarball" "$cache/$tarball"
      else
        rm -f "$cache/$tarball"
      fi
    fi
  fi
  local missing
  missing=$(ldd "$bin" | awk '/not found/ {print $1}' | tr '\n' ' ')
  if [ -n "$missing" ]; then
    echo "== 补系统库：$missing" >&2
    { apt-get -qq update && apt-get -qq install -y libxi6 libxkbcommon0 libsm6 libxrender1 libxxf86vm1 \
        libxfixes3 libgl1 libegl1; } >&2
  fi
  if [ -n "$optix" ]; then
    wait "$optix" || optix=failed
    cat "$optix_log" >&2
    rm -f "$optix_log"
    [ "$optix" != failed ] || echo "== 警告：没装上 OptiX 降噪权重，场景里用 OptiX 降噪会报错，可改用 OpenImageDenoise" >&2
  fi
  nvidia_egl >&2 || true
  echo "$bin"
}

# Colab mounts the NVIDIA driver libraries (/usr/lib64-nvidia) but registers only Mesa with libglvnd's
# EGL loader, so headless Blender's OpenGL (EEVEE, Workbench, the GPU compositor) lands on llvmpipe, the
# CPU: 2-4 minutes a 1080p frame instead of seconds. Register the NVIDIA library as well (10_ sorts
# before Mesa's 50_). Measured on L4 2026-12-13: renderer 'llvmpipe' before, 'NVIDIA L4/PCIe/SSE2' after,
# without __EGL_VENDOR_LIBRARY_FILENAMES. NVIDIA_EGL=0 leaves EGL alone.
nvidia_egl() {
  local dir="${EGL_VENDOR_DIR:-/usr/share/glvnd/egl_vendor.d}" lib='' d
  [ "${NVIDIA_EGL:-1}" = 1 ] || return 0
  command -v nvidia-smi >/dev/null || return 0
  [ -s "$dir/10_nvidia.json" ] && return 0
  lib=$(ldconfig -p 2>/dev/null | awk '$1 == "libEGL_nvidia.so.0" {print $NF; exit}')
  if [ -z "$lib" ]; then
    for d in ${LD_LIBRARY_PATH:+${LD_LIBRARY_PATH//:/ }} /usr/lib64-nvidia /usr/lib/x86_64-linux-gnu; do
      if [ -e "$d/libEGL_nvidia.so.0" ]; then lib="$d/libEGL_nvidia.so.0"; break; fi
    done
  fi
  if [ -z "$lib" ]; then
    echo "== 警告：找不到 libEGL_nvidia.so.0，EEVEE 会落到 CPU 软渲染（llvmpipe），Blender 渲完第一帧会以退出码 12 停下"
    return 1
  fi
  mkdir -p "$dir" &&
    printf '{"file_format_version":"1.0.0","ICD":{"library_path":"%s"}}\n' "$lib" > "$dir/10_nvidia.json" &&
    echo "== EGL 改用 NVIDIA 驱动（$lib），EEVEE 在 GPU 上渲"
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

# NVIDIA's OpenGL shader cache, kept in the Drive cache between runtimes. EEVEE compiles its shaders
# through the driver on first use: 7 minutes on L4 and 13 on T4 for a full film scene (usage report
# 2026-12-13), every new runtime. The driver keeps the compiled shaders on disk, and a copy restored on
# another runtime is used as is (measured on L4 2026-12-13: 40 materials 36.7 s cold, 1.4 s warm, also
# after a tar round trip). Keyed by GPU model, driver and Blender version.
#   shader_cache_on    before Blender: fixed cache folder (the driver only uses one that exists), and
#                      once per runtime the saved copy from Drive
#   shader_cache_save  after Blender: store the folder in Drive when it grew (NV_SHADER_CACHE_MAX_MB, 2048)
# jobs/blender.sh calls both. NV_SHADER_CACHE=0 turns it off.
shader_cache_dir() { echo "${NV_SHADER_CACHE_DIR:-/content/nv-shader-cache}"; }
shader_cache_name() {
  local gpu driver
  IFS=, read -r gpu driver < <(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -1)
  gpu=$(echo "${gpu#NVIDIA }" | tr -c 'A-Za-z0-9.\n' '-' | tr -d '\n')
  driver=$(echo "$driver" | tr -d ' ')
  [ -n "$gpu" ] && [ -n "$driver" ] || return 1
  echo "nv-glcache-$gpu-$driver-blender-${BLENDER_VERSION:-5.1.2}.tar"
}
shader_cache_on() {
  local dir name
  [ "${NV_SHADER_CACHE:-1}" = 1 ] && command -v nvidia-smi >/dev/null || return 0
  dir=$(shader_cache_dir)
  mkdir -p "$dir" || return 1
  export __GL_SHADER_DISK_CACHE=1 __GL_SHADER_DISK_CACHE_PATH="$dir" __GL_SHADER_DISK_CACHE_SKIP_CLEANUP=1 \
    __GL_SHADER_DISK_CACHE_SIZE=10737418240
  [ -e "$dir.size" ] && return 0  # restored (or tried) earlier on this runtime
  if name=$(shader_cache_name) && drive_cache_get "$name" "$dir.tar" >&2; then
    if tar -xf "$dir.tar" -C "$dir"; then
      echo "== 着色器缓存来自 Drive（$name），EEVEE 不用重新编译着色器" >&2
    fi
  fi
  rm -f "$dir.tar"
  du -sb "$dir" | cut -f1 > "$dir.size"
}
shader_cache_save() {
  local dir size before name
  [ "${NV_SHADER_CACHE:-1}" = 1 ] && command -v nvidia-smi >/dev/null && drive_cache_on || return 0
  dir=$(shader_cache_dir)
  [ -d "$dir" ] || return 0
  size=$(du -sb "$dir" | cut -f1)
  before=$(cat "$dir.size" 2>/dev/null || echo 0)
  [ "$size" -gt $(( before + (1 << 20) )) ] || return 0  # nothing new worth a copy
  if [ "$size" -gt $(( ${NV_SHADER_CACHE_MAX_MB:-2048} << 20 )) ]; then
    echo "== 着色器缓存 $(( size >> 20 )) MB，超过 NV_SHADER_CACHE_MAX_MB，不存进 Drive" >&2
    return 0
  fi
  name=$(shader_cache_name) || return 0
  # In the foreground: the runtime may be deleted soon after the job ends. Seconds at Drive speed.
  tar -cf "$dir.tar" -C "$dir" . && timeout 600 python3 "$LIB/drive.py" put "$name" "$dir.tar" --remove --replace >&2 &&
    echo "$size" > "$dir.size"
  rm -f "$dir.tar"
}

# Writes a Blender startup script, prints its path. It turns on OptiX (else CUDA), and exits Blender with
# code 12 when neither is there, or when EEVEE/Workbench rendered its first frame on llvmpipe (the CPU),
# unless ALLOW_CPU=1: a CPU render on a GPU runtime only burns compute units. Handlers keep every scene on the GPU, including scenes a script builds later, --factory-startup
# scenes and .blend files loaded after it. Frames already in the output folder are skipped (the segment
# is being retried), unless BLENDER_OVERWRITE=1.
# Two settings that cut the time per frame, for every scene the same way:
#   PERSISTENT_DATA=1  keep geometry and textures loaded between frames (same picture, more GPU memory)
#   PREVIEW=1          half resolution, a quarter of the samples, denoised, and PERSISTENT_DATA
gpu_setup_py() {
  local path="$JOB/gpu_setup.py"
  cat > "$path" <<'PY'
import os, sys
import bpy


def claude_devices():
    """Turn on OptiX (else CUDA) in Cycles' preferences. Returns the kind and the device names."""
    prefs = bpy.context.preferences.addons['cycles'].preferences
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
            return candidate, found
    return None, []


kind, found = claude_devices()
if kind:
    print('GPU_SETUP', kind, found, flush=True)
else:
    print('GPU_SETUP none', flush=True)
    if os.environ.get('ALLOW_CPU') != '1':
        print('== 错误：Blender 找不到 OptiX/CUDA 设备，不拿 CPU 渲染冒充。'
              '确实要用 CPU，加 --env ALLOW_CPU=1。', file=sys.stderr, flush=True)
        os._exit(12)


PREVIEW = os.environ.get('PREVIEW', '0') not in ('', '0')
KEEP_DATA = PREVIEW or os.environ.get('PERSISTENT_DATA') == '1'


def claude_preview(scene):
    """PREVIEW=1, a look at the animation for a fraction of the cost: half the resolution (a quarter of
    the pixels), a quarter of the samples, and for Cycles a denoiser to make up for them. What it set is
    remembered on the scene, so a value the job's own script sets later is scaled once and not again."""
    def scale(owner, attr, factor, least):
        mine = scene.get('claude_preview_' + attr)
        now = getattr(owner, attr)
        if mine is None or now != mine:
            setattr(owner, attr, max(least, int(now * factor)))
            scene['claude_preview_' + attr] = getattr(owner, attr)
            return True
        return False

    changed = scale(scene.render, 'resolution_percentage', 0.5, 1)
    if scene.render.engine == 'CYCLES':
        changed |= scale(scene.cycles, 'samples', 0.25, 8)
        if not scene.cycles.use_denoising:
            scene.cycles.use_denoising = True
            try:
                scene.cycles.denoiser = 'OPENIMAGEDENOISE'
                scene.cycles.denoising_use_gpu = bool(kind)
            except (TypeError, AttributeError):  # a build without it, or without its GPU path
                pass
    elif hasattr(scene, 'eevee') and hasattr(scene.eevee, 'taa_render_samples'):
        changed |= scale(scene.eevee, 'taa_render_samples', 0.25, 4)
    if changed:
        print(f'PREVIEW {scene.name} {scene.render.resolution_percentage}% of '
              f'{scene.render.resolution_x}x{scene.render.resolution_y}', flush=True)


@bpy.app.handlers.persistent
def claude_gpu_everywhere(*_args):
    if kind:
        # bpy.ops.wm.read_factory_settings() in the job's own script resets the preferences too, and
        # Cycles then renders on the CPU while every scene still says GPU (seen 2026-12-15: 8 frames
        # that take 100 s did not finish in 10 minutes). Turn the devices back on.
        try:
            prefs = bpy.context.preferences.addons['cycles'].preferences
            if prefs.compute_device_type != kind or not any(d.use for d in prefs.devices if d.type == kind):
                print('GPU_SETUP again', *claude_devices(), flush=True)
        except (KeyError, AttributeError):
            pass
    for scene in bpy.data.scenes:
        if kind:
            scene.cycles.device = 'GPU'
        if os.environ.get('BLENDER_OVERWRITE') != '1':
            scene.render.use_overwrite = False
        if KEEP_DATA:
            # Geometry and textures stay loaded between frames instead of being rebuilt for each one.
            scene.render.use_persistent_data = True
        if PREVIEW:
            claude_preview(scene)


@bpy.app.handlers.persistent
def claude_gpu_report(scene, *_args):
    claude_gpu_everywhere()
    engine = scene.render.engine
    device = scene.cycles.device if engine == 'CYCLES' else 'GPU'
    print(f'GPU_RENDER {scene.name} {engine} {device} {kind or "CPU"}', flush=True)


RENDERER = []


@bpy.app.handlers.persistent
def claude_gpu_renderer(scene, *_args):
    """Blender's OpenGL only starts with the first render, so look after the first frame: on llvmpipe
    (Mesa's CPU rasterizer) an EEVEE frame takes minutes instead of seconds. Stop with 12 then."""
    if RENDERER:
        return
    try:
        import gpu
        RENDERER.append(gpu.platform.renderer_get())
        vendor = gpu.platform.vendor_get()
    except Exception:  # noqa: BLE001 - not started (Cycles alone does not need it), or no such API
        return
    print(f'GPU_RENDERER {vendor} | {RENDERER[0]}', flush=True)
    soft = any(w in RENDERER[0].lower() for w in ('llvmpipe', 'softpipe', 'software'))
    if soft and scene.render.engine != 'CYCLES' and os.environ.get('ALLOW_CPU') != '1':
        print(f'== 错误：{scene.render.engine} 在用 CPU 软渲染（{RENDERER[0]}），不是 NVIDIA 显卡：EGL 没配好，'
              '见 job.log 里 blender_bin 的提示。确实要用 CPU，加 --env ALLOW_CPU=1。', file=sys.stderr, flush=True)
        os._exit(12)


for handlers, fn in ((bpy.app.handlers.load_post, claude_gpu_everywhere),
                     (bpy.app.handlers.render_pre, claude_gpu_everywhere),
                     (bpy.app.handlers.render_init, claude_gpu_report),
                     (bpy.app.handlers.render_post, claude_gpu_renderer)):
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
