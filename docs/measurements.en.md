English | [中文](measurements.md)

# Measurements

The numbers quoted in the [README](../README.en.md) come from here. All measured on real runtimes; the dates are in the headings.

## 2026-12-12, Google AI Pro, L4

- `doctor`: subscription `SUBSCRIPTION_TIER_PRO`; T4, L4, G4 and A100 (standard and high memory) available, H100 not; TPU v5e/v6e also available. The API does not return the compute unit balance; it is only on the Colab website.
- Transfers: about 0.2 MB/s uploading straight to the runtime; about 12–16 MB/s from the Claude cloud session to Drive, and the runtime pulls 30 MB from Drive in 1.3 seconds.
- Drive cache (T4): `blender_bin` takes 52 seconds the first time (downloading Blender and the driver package) and 41 seconds with the cache (pulling Blender 4.7 seconds, nvoptix.bin 3.1 seconds; most of the rest is unpacking xz); `cjk_fonts` drops from 14 seconds to 4.5 seconds.
- Startup: 5–38 seconds from requesting an L4 to ready. Runtime: 12 CPU cores, 52 GB RAM, 236 GB free on `/content`, driver 580.82.07.
- `jobs/probe.sh`: h264, hevc and av1 NVENC all work (10 seconds of 1080p encoded in 1.3–1.5 seconds, 3.5 seconds with libx264); Cycles OptiX and CUDA both work; headless EEVEE renders (first frame 36 seconds; it was in fact on llvmpipe then, see the 2026-12-13 measurements below).
- A procedurally built short film, 1920 wide, 32 samples: about 4.6 seconds per frame on L4 (13 seconds for the first frame, including building the scene); the same frame takes 141 seconds on the Claude cloud session's 4-core CPU, about 30 times slower.
- Choosing a GPU: L4 then T4 by default for rendering and encoding (L4 costs less than half as many compute units per frame as T4, see the 2026-12-13 measurements below). A100 and H100 have no NVENC and no ray tracing cores; do not use them for rendering. Community-measured rates vary widely and change (T4 1.2–2, L4 1.7–4.8, A100 10.6–15 compute units per hour); the tool's built-in estimates use the high end.
- Runtime self-delete: the job process sends one POST to the runtime's local unassign service, and the runtime disappears from the API within 3 seconds, with no token needed.
- Frame ranges (a small procedural scene, 640×360, 64 samples, `--factory-startup`): `estimate` measured 6.5 seconds per frame on T4; `run --detach` plus `wait` rendered the remaining 45 frames on L4 in 5 ranges, with `GPU_RENDER Scene CYCLES GPU OPTIX` in the log for every range; everything was fetched and the runtime deleted, for about 0.6 compute units in total (estimated).

## 2026-12-13, a usage report from an EEVEE film and an L4 retest

- An EEVEE film of 1440 frames at 1080p with 16 samples: about 3.7 seconds per frame on L4 and 13 on T4; shader compilation in the first range about 7 minutes on L4 and 13 on T4 (the shader cache now spares the next runtime). The same 1440 frames take about 1.5 hours and 7 compute units on L4, about 5.2 hours and 9.4 compute units on T4: **L4 is both faster and cheaper**. Run `estimate` first for animations; `--gpu L4,T4` takes T4 when L4 is not available, so for an animation expected to run over an hour you can give only `--gpu L4` first (the tool waits up to `--wait-gpu 30` minutes by itself) and add T4 only if that fails.
- EGL: Colab's `/usr/share/glvnd/egl_vendor.d/` holds only `50_mesa.json`, the driver libraries are in `/usr/lib64-nvidia/`, and `ldconfig` does not know `libEGL_nvidia.so.0`. Adding `10_nvidia.json` alone (without `__EGL_VENDOR_LIBRARY_FILENAMES`) changes the renderer from `llvmpipe (LLVM 20.1.2)` to `NVIDIA L4/PCIe/SSE2`. In background mode Blender's `gpu.platform` only works after the first frame, so the check comes after it.
- Shader cache: the driver only uses a cache folder that exists (pointing `__GL_SHADER_DISK_CACHE_PATH` at a missing folder turns the cache off). 40 materials: 36.7 seconds cold, 1.4 seconds cached, 46.4 seconds with the cache off; 120 materials: 78 seconds against 3; still a hit after packing and unpacking. Blender's `--gpu-compilation-subprocesses 8` made no clear difference (35.3 seconds).
- End to end (L4, an EEVEE scene with 80 materials, 24 frames in frame ranges, two runtimes one after the other): the first one's first range took 60 seconds (shader compilation) and stored the 32 MB cache in Drive; the second one fetched it in 2 seconds and its first range took 7 seconds, with `GPU_RENDERER NVIDIA Corporation | NVIDIA L4/PCIe/SSE2` in the log for every range.
- Fetching: the runtime file API costs about 1 second per file (200 files of 50 KB took over 3 minutes), while its bandwidth is about 12 MB/s (one 100 MB file in 8 seconds). So 8 or more files at once are tarred on the runtime first (12 files in 6 seconds, packing included).

## 2026-12-14, what an agent pays (local mock, no connection to Colab)

This section is not from real runtimes: jobs were running on the account that day, so the difference was measured against `tests/mock_colab.py` only. On a real runtime every request costs about a second; one row below assumes 0.5 seconds.

| | Before | After |
| --- | --- | --- |
| What an agent reads before its first command | the skill 7.6 KB, README 33 KB, CLAUDE.md 3 KB | the README's "Agent quick reference", 7 KB, of which usage and examples are 3.3 KB |
| Requests to the runtime to start a job | 57 | 7 (5 on a real runtime, where the job folder is two levels shallower) |
| A 3-second job, from the command to `SUMMARY`, mock with no latency | 16.2 s | 5.2 s |
| The same, 0.5 s per request | 59.8 s | 21.7 s |
| From the job's end until it is noticed | up to 25 s (the runtime looked every 10 s, the driver every 15 s) | about 2 s for a job that has just started, at most 15 s for one that has run a while |
| Between frame ranges | wait for the next 10-second check | no wait |
| Commands to render an animation | `doctor`, `estimate`, `run --detach`, `wait` in the background, polling a log | `run --for 8`, then whatever `next` says |
| Estimate | a runtime of its own for a trial render | computed once the first range is timed, no extra runtime |
| The whole test suite | 139 tests, 6 min 45 s | 158 tests, about 45 s in parallel (7 min 38 s one by one) |

Sending the job's files as one bundle and unpacking it on the runtime at launch was not verified on a real runtime that day; it was on 2026-12-15 (next section).

## 2026-12-15, real-runtime checks during and after the code review (T4, L4)

- Bundled upload: `jobs/probe.sh` finished in one `run --for 8` command. On T4, 4.4 minutes from the command to `SUMMARY` and about 0.13 compute units; on L4, 3.3 minutes and about 0.22. Both asked for an L4 first: once it was granted (ready in 32 seconds), once the answer was `NO_RUNTIMES` and a T4 was used (36 seconds in all).
- A T4 runtime: 2 CPU cores, 12 GB of memory, 236 GB free in `/content`, driver 580.82.07 (an L4 has 12 cores and 52 GB). With so few cores, libx264 takes 18 seconds for 10 seconds of 1080p on a T4 (3.5 on an L4), and the Cycles CPU comparison is much slower too.
- `jobs/probe.sh` on T4: h264_nvenc 2.5 s, hevc_nvenc 1.8 s, av1_nvenc does not work (a T4 has no AV1 encoder); Cycles 1280×720 at 128 samples: OptiX 22.4 s, CUDA 19.0 s, CPU 58.5 s; one headless EEVEE frame 80 s. On L4: all three NVENC encoders work (1.4–1.5 s); Cycles OptiX 5.8 s, CUDA 3.4 s, CPU 8.8 s; one headless EEVEE frame 23 s, and the health check now prints the renderer: `NVIDIA Corporation | NVIDIA L4/PCIe/SSE2`.
- Drive cache: the Blender 5.1.2 archive (396 MB) is pulled in 5–13 seconds, `nvoptix.bin` (61 MB) in 3–4.
- A frame-range job (T4, the default scene in Cycles at 1280×720 and 256 samples, 40 frames, each frame also writing a small extra file, `--frame-files`, `--segment-minutes 0.5`, `--for 2`, `--drive`): one `run` and seven `wait` commands in a row finished it in 19 minutes for about 0.55 compute units; all 40 frames came home and the runtime was deleted. The first range of 5 frames measured 20.4 seconds per frame (two files per frame did not halve it); after that each range held a single frame and restarted Blender, so the real figure was about 25 seconds per frame, and the estimate being low is expected (it counts rendering only). The frames of the range still rendering were not fetched early. The 80 files for `--drive` were uploaded in one go by the `wait` that ended the job (about 1.4 seconds per file).
- Proxy token: a runtime's proxy token is valid for 60 minutes, and every query of the runtime returns a new one.
- After a runtime is deleted: the file interface's `files/` returns 404 at once, but `api/contents` still returns 200 for more than 30 seconds; MCP answers "Requested entity was not found." and a query through the API returns 404. So whether a runtime exists must be asked of the API, not judged from the file interface alone.

## 2026-12-15, making it faster and cheaper (T4; L4 and G4 answered `NO_RUNTIMES` all day and were not measured)

Where the time goes was measured first, then changed. The test scene: 48 Suzanne heads built by a script, subdivided twice (about 1.5 million triangles; metal, glass and diffuse materials), 1920×1080, Cycles at 128 samples without denoising. It is one scene, and the ratios will differ on another: the more samples and the heavier the scene, the more the preview setting saves.

- **The tool's own overhead is already small**: a `run` of just `nvidia-smi` takes 13 seconds from the command to `SUMMARY`, 4 of them for the T4 to be ready.
- **Transfers are much faster than measured before**: a request to a runtime takes 0.12–0.15 seconds (0.06–0.09 on a kept-open connection), not the roughly 1 second measured on 2026-12-13; a direct upload of 40 MB takes about 5 seconds (5–9 MB/s), not 0.2 MB/s; a 120 MB file comes from the runtime in 4.5 seconds (26 MB/s), or 2.2 seconds as 4 ranges at once. 40 files of 50 KB take 4.3 seconds one by one, 1.2 seconds 8 at a time, 0.8 seconds 16 at a time. Why the two days differ so much is not known, so the limit in the code that refuses slow direct uploads was not relaxed.
- **Colab limits code executions per minute**: the fifth execution through MCP within a minute was refused (`Quota exceeded … Execute Code requests per minute per user`), for the whole account. A refused call has run nothing; the tool now waits 20 seconds and sends it again, up to 4 times. The launch counts as a keep-alive, so no `pass` follows it straight away.
- **Start-up** (T4, 2 cores): 43 seconds before: the sha256 0.3 s, the `.tar.xz` (396 MB) from Drive 5 s, its checksum 1.5 s, unpacking xz 31 s (the archive is a single block, so more threads do not help), `nvoptix.bin` and EGL 3 s. The unpacked folder is 1233 MB; stored other ways: a plain tar unpacks in 14.7 s; zstd level 3 is 493 MB, 7.2 s to make and 6.2 s to unpack; zstd level 10 is 453 MB, 35 s and 5.9 s; pigz is 516 MB, 43 s and 11.7 s. A runtime has no `zstd` command but has Python's `zstandard` module (0.25.0). Streamed from Drive into tar: 19.8 s through a default pipe, 11.8 s with the pipe set to 1 MiB, 6.7 s for the download alone. After the change `blender_bin` measured 15–17 seconds (with `nvoptix.bin` downloading alongside).
- **Where a frame's time goes** (T4, frame after frame in one Blender process): 128 samples with OptiX 13.4 s, with CUDA 22.3 s; 10.3 s with persistent data; 14.2 s with a denoiser (OptiX and OpenImageDenoise alike); 9.1 s with adaptive sampling (threshold 0.05) and a denoiser; 8.2 s at 32 samples with a denoiser; 4.0 s at half the resolution as well; and still 4.0 s at a third of the resolution and 16 samples. So about 3.5 seconds of every frame of this scene go into rebuilding the scene, whatever the samples and resolution, which shows on a T4's 2 cores. A new Blender process renders its first frame in 16.7 s, a second process in 13.6 s (OptiX's cache is only 1.2 MB and is not kept in Drive).
- **The same 8 frames through `jobs/blender.sh` with `-a`** (Blender's start and the scene build included): 123 seconds as they are (15.4 s a frame); 94 seconds with `PERSISTENT_DATA=1` (11.8 s, 23% less); 13.4 seconds with `PREVIEW=1` (1.7 s, about 9 times faster, at 960×540). Side by side, the preview and the full frame match in framing, materials and lighting.
- **EEVEE** (T4, the same scene at 16 samples): the first frame 86 s (shader compilation), then 2.8–4.7 s a frame; 3.6 s with uncompressed PNG; 2.4 s at half the resolution.
- **The whole change end to end**: a 24-frame preview, `run --for 8 --frames 1-24 --env PREVIEW=1`, with a 40 MB file uploaded directly, takes 75 seconds from the command to `SUMMARY`: 4 s for the T4, 7 s to upload and launch, 33 s for the first range of 5 frames (17 of them installing Blender), 25 s for the other 19 frames (1.3 s each), 1 s for each of the two fetches, 1 s to delete the runtime.
- **A trap**: `bpy.ops.wm.read_factory_settings()` in a job's script also resets Cycles' device preferences. The scenes and the log still say GPU while the render runs on the CPU: 8 frames that take 100 seconds had not finished after 10 minutes. The GPU setup script now turns the devices back on.
- That day's measurements used about 1 compute unit (by the tool's high estimate); every runtime was deleted.
