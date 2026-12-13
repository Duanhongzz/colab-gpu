English | [中文](README.md)

# colab-gpu: rent a Colab GPU from a Claude cloud session

Claude Code cloud sessions have no GPU. This tool uses Google's official [Colab API](https://developers.google.com/colab/api/reference/rest) (`colaboratory.googleapis.com`, v1beta) and its [MCP endpoint](https://developers.google.com/colab/api/reference/mcp) to start a Colab GPU runtime on demand, run a Blender or ffmpeg job on it, bring the outputs back, **and then always delete the runtime**. It uses only the Python standard library; nothing to install.

It spends compute units from a paid Colab plan (Colab Pro, or a membership that includes Colab compute units, such as Google AI Pro). A runtime uses up units for as long as it is running, so each job starts one runtime and deletes it when done.

The Chinese README.md is the primary version; this is a full translation. The tool's own messages are in Chinese.

## Works anywhere

Any Claude Code cloud session can use it, whichever repository the session was started with, as long as its cloud environment has two things:

1. The 4 credentials below in its **environment variables**.
2. **Access to this code**: add one line to the environment's setup script so every session installs it to `/opt/colab-gpu` when it starts:

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

   Without a setup script, the agent can also `git clone` it into `/tmp/colab-gpu` itself.

The setup script cannot read environment variables, so the credentials never take part in the install, and the code contains no credentials.

## Environment variables (the person fills them in the cloud environment; the agent reads them and never prints them)

| Variable | Contents |
| --- | --- |
| `COLAB_CLIENT_ID` | The OAuth client ID (Web application type) from your own Google Cloud project |
| `COLAB_CLIENT_SECRET` | That client's secret (starts with `GOCSPX-`) |
| `COLAB_REFRESH_TOKEN` | A refresh token authorized for `colaboratory` and `drive.file`, starting with `1//` (works without `drive.file` too, just without the Drive relay and cache) |
| `COLAB_QUOTA_PROJECT` | That Google Cloud project's Project ID, sent as `x-goog-user-project` |

Common pasting slips are fixed automatically, with a warning that does not print the value: leading or trailing spaces or quotes, the `&scope=&grant_type=…` that comes along when the secret is copied from the OAuth Playground request line, and URL encoding. An access token (starting with `ya29.`) in place of the refresh token is rejected with an explanation.

Two optional variables are not secret; set them if you need them:

| Variable | Contents |
| --- | --- |
| `COLAB_MAX_CU` | The most compute units one job may spend; default `50`. Within the cap the agent runs jobs without asking; the tool refuses to start a job that would go over. |
| `COLAB_CU_RATES` | Overrides the built-in cost estimates, e.g. `L4=3,T4=1.2` (compute units per hour). |

### One-time setup (done by the person, about 15 minutes)

Follow [SETUP.en.md](SETUP.en.md) (Chinese: [SETUP.md](SETUP.md)) step by step: create a Google Cloud project, enable the Colab API and the Google Drive API, publish an OAuth app, create a client, get a refresh token from the OAuth Playground, and put the values into your cloud environment. At any point you can run `python3 /opt/colab-gpu/colab_gpu.py doctor --setup`: it checks how far you have got and, if something is wrong, names the step and what to fix, without showing any credential.

To revoke: remove the app under [Google Account → Third-party apps & services](https://myaccount.google.com/connections); every token stops working at once.

## Usage

Below, `G` is the directory with the code (`/opt/colab-gpu` with the setup script). Run commands from the repository you are working on; local paths in `--put` and `--script` are relative to the current directory.

```bash
G=/opt/colab-gpu
python3 $G/colab_gpu.py doctor --setup   # first time: which SETUP step is not done yet
python3 $G/colab_gpu.py doctor      # credentials, subscription tier, which GPUs you can get, leftover runtimes
python3 $G/colab_gpu.py run --name probe --gpu L4,T4 --script $G/jobs/probe.sh   # first use: run the probe
python3 $G/colab_gpu.py estimate …  # trial-render a few frames; reports expected minutes and compute units
python3 $G/colab_gpu.py run …       # start runtime → upload → run → fetch → delete runtime
python3 $G/colab_gpu.py run --detach …   # return right after starting; the job keeps running on the runtime (reattach with wait within ~20 min)
python3 $G/colab_gpu.py wait [job]  # reattach to a running job: progress, fetch outputs, delete runtime when done (works from a new session)
python3 $G/colab_gpu.py cancel job  # give up: delete the runtime now (the job name is required)
python3 $G/colab_gpu.py ls [--json]  # list runtimes on the account and job progress (--json: one JSON line per runtime)
python3 $G/colab_gpu.py sweep       # delete expired runtimes this tool left behind
```

What `run` does: clean up expired leftover runtimes → upload `--put` items over 5 MB to Google Drive first (no runtime yet, so no compute units spent) → request accelerators in `--gpu` order (move to the next one if unavailable; if none is available, back off and retry for up to `--wait-gpu 30` minutes) → upload the remaining `--put` files to the runtime's `$IN` and the helper scripts under `jobs/` to `$LIB` → start the job in the background on the runtime (it first pulls the large files from Drive into `$IN`) → check progress every 15 seconds, send a heartbeat every minute and run `pass` on the runtime through MCP every 4 minutes (so Colab does not reclaim it as idle) → fetch the files under `$OUT` (8 or more at once are first packed into one tar on the runtime, then unpacked here) → delete the runtime and confirm it is gone → delete the temporary files on Drive (in detached mode, `wait` deletes them when the job ends). The last line, `SUMMARY {...}`, is the result for the agent to read: `state` is `done` on success; every runtime in `cleanup` should be `deleted`; `next` holds the next command to run, if any; when `state` is `running`, `reclaim_after` is roughly when Colab starts to reclaim the runtime if nobody follows it; only when `ask_human` is `true` does the person need to be asked; when something went wrong, `kind` says what in one word. Whatever goes wrong in `run`, `estimate` or `wait` (missing credentials, bad arguments, even a bug in the tool), the last line is a `SUMMARY`.

`kind` in `SUMMARY`: `credentials` missing or broken credentials (`ask_human` is true); `unconfirmed` a runtime not confirmed deleted (`ask_human` is true, `next` is `cancel` plus `ls`); `budget` not enough budget; `no_gpu` no GPU available; `job_failed` the job itself failed or timed out; `already_running` this job already has a runtime (`next` is `wait`); `usage` wrong arguments; `infra` the network, the runtime or the tool itself. Times (`kept_until`, deadlines in `ls`) are ISO 8601 with the UTC offset, such as `2026-12-13T16:30+08:00`.

`state` in `SUMMARY`: `done` finished; `running` the job is still running on the runtime (detached mode), reattach with `wait` as `next` says; `partial` a frame-range job stopped at `--max-minutes`, all finished frames are fetched, and running the same command again continues; `budget` the compute unit budget ran out; `failed` the job failed (see `job.log` in the output folder); `timeout` a job without frame ranges ran out of time; `error` the driver failed (whatever outputs could be fetched were rescued).

Outputs go to `/mnt/project-files/renders/<time>-<job name>/` by default (Claude project threads have this shared folder), otherwise to `tmp/colab/<time>-<job name>/` under the current directory. With `--frames` the folder name has no time (`renders/<job name>/`), so running the same job again reuses it. `--to` picks the folder; `--drive` also uploads a copy to a "Claude 渲染" folder in Google Drive and returns links.

Common options: `--gpu L4,T4` (tried in order), `--high-mem`, `--put local[:path on the runtime]` (repeatable), `--script script` or `--cmd 'one line of bash'`, `--env K=V`, `--get glob` (fetch only some outputs), `--max-minutes 100` (0–690), `--max-cu N`, `--grace-minutes 10` (at most 45), `--keep-minutes 30`, `--max-download-mb 3000`, `--fps 24`, `--drive-put-mb 5` (a `--put` item larger than this goes through Drive; 0 = always upload straight to the runtime), `--no-drive-cache`. Arguments after `--` go to the job script.

### Drive relay and cache

Uploading files straight to the runtime is slow (about 0.2 MB/s measured), while uploading to Google Drive is fast (about 16 MB/s measured), and the runtime pulls from Drive quickly too. So whenever the token has the `drive.file` scope and the project has the Drive API enabled, the tool does the following on its own, with no options needed:

- **Large files go through Drive**: a `--put` item (a file, or a whole folder by total size) over 5 MB is uploaded to `colab-gpu/tmp/` in Drive with a resumable upload before the runtime is started (a folder is packed into one tar first), and checked against the sha256 Drive computes. Once the runtime is up, it pulls them into `$IN` before the job starts (using the short-lived access token sent with the heartbeat) and checks size and sha256 again, so `$IN` looks the same as with a direct upload. When the job ends (successfully or not), these temporary files are deleted (in detached mode, `wait` deletes them when the job ends); any left behind by a killed driver are removed by the next `run` or `sweep`, using the deadline in their names. If pulling fails, the job ends with exit code 97 and the reason is in `job.log`; you can rerun with `--drive-put-mb 0` to upload directly instead.
- **Cold-start cache**: `blender_bin` first looks for the Blender archive in Drive's `colab-gpu/cache/` and still checks it against the sha256 published by blender.org, ignoring a copy that does not match; `optix_denoiser_weights` first looks for `nvoptix-<version>.bin` named after the driver version, saving the roughly 400 MB driver download; `cjk_fonts` installs CJK fonts (`fonts-noto-cjk`, `fonts-wqy-zenhei`), first looking for the cached font package. When the cache does not have something, it is downloaded from the public source or installed with `apt-get` as before, and the runtime saves a copy to Drive in the background, so the first run is as before and later startups are fast. The cache takes about 600 MB of Drive space (Blender 5.1.2 archive 396 MB, nvoptix.bin 61 MB, font package 110 MB); a new Blender or driver version adds another copy. The shader cache takes tens to hundreds of MB more, depending on the scenes. To clear it, delete the files under `colab-gpu/cache/` in Drive; it rebuilds itself next time.
- **Shader cache**: the first time EEVEE uses a material it compiles shaders through the graphics driver, about 7 minutes on L4 and 13 on T4 for a full film scene, and used to do it again on every new runtime. The driver keeps compiled shaders on disk: `jobs/blender.sh` restores the copy saved last time from Drive before Blender starts (one per GPU model, driver version and Blender version, such as `nv-glcache-L4-580.82.07-blender-5.1.2.tar`), and after rendering stores it again if it grew by more than 1 MB (replacing the old copy; not above 2 GB). Measured on L4 on 2026-12-13: a scene with 120 different materials took 78 seconds cold and 3 seconds with the cache, also after a tar round trip. `NV_SHADER_CACHE=0` turns it off; scripts that run Blender without `blender.sh` can call `shader_cache_on` and `shader_cache_save` before and after it.
- **Without Drive, the old way**: no `drive.file` scope, the Drive API not enabled, or a Drive error each produce one warning in the log, and then large files are uploaded straight to the runtime (in 8 MB chunks; if any chunk fails the whole file is sent again, up to 4 times, and the size is checked afterwards), and the runtime downloads from public sources as before. The job runs to the end as usual, with no need to ask the person.

The `drive.file` scope only sees files this tool created, and cannot touch anything else in Drive. `doctor` reports whether Drive is available and what is in the cache. Fetching the results goes through the runtime's own file API, which is fast anyway.

### Compute unit cap

The Colab API reports neither your balance nor the rates, so the tool can only estimate: it assumes about 1.8 compute units per hour for T4, 4.8 for L4, 8.7 for G4, 11 for A100 and 15 for H100 (community measurements, rounded up; override with `COLAB_CU_RATES`). Each job's budget is `--max-cu`, which defaults to `COLAB_MAX_CU` (default 50) and cannot exceed it. The tool turns the remaining budget into a time limit at the chosen GPU's rate and stops when it is reached. When it has a measured speed (from `estimate`, or from earlier frame ranges of the same job) and the job is expected to exceed the budget, it refuses to start a runtime. For frame-range jobs, spending is recorded in `.colab-gpu.json` in the output folder, so reruns count against the same budget. `cu` in `SUMMARY` is this estimate; the exact balance is only on the Colab website.

### Long jobs: frame ranges, detach, reattach

- **Frame ranges**: `--frames 1-2400`, with `{START}` and `{END}` in the command (replaced by each range's first and last frame; scripts can also read `$FRAME_START` and `$FRAME_END`). The watchdog on the runtime runs one range after another: the first range of 5 frames measures the speed, and each later range takes about `--segment-minutes 10` minutes. They all run on the same runtime, with no restart between ranges. Each finished range is fetched and accounted for right away; a failed range is retried once. `--frame-files 'frames/####.png'` tells the tool what frame files look like, and frames already present locally count as done. Running the same command again renders only the missing frames.
- **Rescue first on errors**: when the driver fails (runtime not responding, network down too long), it first stops the job, spends about 90 seconds fetching the frames already rendered in `$OUT`, then deletes the runtime; the last frame may be incomplete and is discarded and rendered again. If Colab reclaims the runtime midway, a frame-range job automatically moves to another runtime and renders the rest (at most twice).
- **Not reclaimed as idle**: Colab reclaims a runtime in which no code has run through Colab for about 25 minutes, however busy the GPU is (measured 2026-12-13: an L4 and a T4 were both reclaimed 21–26 minutes after start, mid-render). The job runs in its own process outside the kernel, and file transfers do not count; neither does code the runtime runs in its own kernel (measured: running code in the local kernel every 4 minutes from inside the runtime, the L4 was still reclaimed at 21 minutes); code run through Colab MCP does (measured: once every 4 minutes, a T4 rendered for over 40 minutes without being reclaimed). So while `run`, `wait` or `estimate` follows a job, it runs `pass` on **the job's own runtime** through MCP every 4 minutes, also during long fetches; other runtimes on the account are never touched. **Do not write a keep-alive script of your own.** The cost: when no `run` or `wait` is following, nothing can keep the runtime alive — see detached mode below.
- **Detached mode**: `run --detach` returns right after starting. When `--max-minutes` plus startup (about 5 minutes) and direct uploads comes to over 110 minutes, detached mode is used automatically (it follows for `--for 100` minutes and then returns `running`). A detached job needs no heartbeat and keeps running if the driver stops; but with no `wait` following it nothing keeps it alive, and Colab reclaims the runtime as idle after about 20 minutes (`reclaim_after` in `SUMMARY` says from roughly when), so right after detaching, start `wait` as a background command, and run it again when it returns `running`. If the session ends and the runtime is reclaimed because nobody reattached: a frame-range job keeps every frame already fetched, and the same command again renders only the missing frames; rerun other jobs. when it finishes it keeps the outputs on the runtime for `--keep-minutes 30` minutes, and deletes itself if nobody fetches them. `wait [job]` reattaches: it shows progress, fetches outputs and deletes the runtime when the job is done; interrupting `wait` does not delete the runtime, so just `wait` again. When this machine (or the project's shared `renders/`) records only one running job, `wait` can leave out the job name; it never picks up another session's job. `cancel` always needs the job name. If following a detached job fails (say, the network is down too long), the runtime is not deleted and the job runs on; `next` in `SUMMARY` is `wait`: reattach as it says rather than rerun, or a second runtime is started.
- **Estimate**: `estimate` takes the same arguments as `run`, plus `--frames`. It trial-renders `--sample 3` frames from the middle of the remaining frames and reports seconds per frame, startup time, expected minutes and compute units, and whether the job fits under the cap; the trial frames count as done. `next` in `SUMMARY` is the `run` command to use next.
- **Outputs too large**: above `--max-download-mb`, the largest group of image frames is encoded into an H.264 video on the runtime (with NVENC when available) and brought back instead, leaving the frames on the runtime. Frame-range jobs are not affected, since frames come back with each range; for those, encode the video locally once all frames are back (`ffmpeg -framerate 24 -i frames/%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p out.mp4`).

### Examples

Render a .blend animation in frame ranges (`{OUT}` and `{IN}` become the output and input folders on the runtime):

```bash
python3 $G/colab_gpu.py estimate --name scene --gpu L4,T4 --put scene.blend --frames 1-2400 \
  --frame-files 'frames/####.png' --script $G/jobs/blender.sh -- \
  scene.blend -o '{OUT}/frames/####' -s '{START}' -e '{END}' -a
# Then, as SUMMARY's next says, replace estimate with run; you can add --detach and wait later
```

A short job rendered in one go, with the video encoded on the runtime:

```bash
python3 $G/colab_gpu.py run --name scene --gpu L4,T4 --put scene.blend \
  --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \
  --script $G/jobs/blender.sh -- scene.blend -o {OUT}/frames/#### -a
```

Build a scene procedurally with a script, then render it (upload the whole script folder, which goes through Drive automatically if it is large; install CJK fonts with `cjk_fonts`, pulled from Drive when cached):

```bash
python3 $G/colab_gpu.py run --name film --gpu L4,T4 --put tools/my-film:my-film \
  --cmd 'source "$LIB/lib.sh" && cjk_fonts && bash "$LIB/blender.sh" --factory-startup --python-exit-code 11 -P my-film/render.py -- --out "$OUT/frames"' \
  --get 'frames/*'
```

`jobs/blender.sh` always runs a GPU setup script first (the `{GPU}` placeholder still works): it turns on OptiX, or CUDA if OptiX is missing, and makes every scene created or loaded afterwards render on the GPU (including with `--factory-startup` and scenes built by scripts); the log shows `GPU_RENDER <scene> CYCLES GPU OPTIX`. EEVEE and Workbench use OpenGL: Colab's image registers only Mesa with EGL, so headless Blender would fall back to CPU rasterizing (llvmpipe, 2–4 minutes per 1080p frame). `blender_bin` therefore writes `/usr/share/glvnd/egl_vendor.d/10_nvidia.json` pointing at the driver's `libEGL_nvidia.so.0`; `GPU_RENDERER NVIDIA Corporation | NVIDIA L4/PCIe/SSE2` in the log means it worked. If no GPU is found (no OptiX/CUDA, or EEVEE still on llvmpipe after the first frame), Blender stops with exit code 12 instead of quietly rendering on the CPU; if you really want the CPU, add `--env ALLOW_CPU=1`. Frames already in `$OUT` are not rendered again (useful when a range is retried); to overwrite them, add `--env BLENDER_OVERWRITE=1`.

Editing or compositing: upload the footage and scripts, and run them with `--cmd` or your own job script. After `source "$LIB/lib.sh"` in a job script, `video_encoder` picks between NVENC and x264, and `encode_frames <image glob> <fps> <output.mp4>` turns frames into web-ready H.264.

Variables available to job scripts: `$JOB` (the job folder), `$IN`, `$OUT`, `$LIB`, plus `$FRAME_START` and `$FRAME_END` for frame-range jobs. `blender_bin` fetches an official Blender release and checks its sha256 (5.1.2 by default; change it with `BLENDER_VERSION`). `lib.sh` also has `nvidia_egl` (points EGL at the NVIDIA driver; `blender_bin` calls it), `shader_cache_on` / `shader_cache_save` (the shader cache), `cjk_fonts` (CJK fonts) and `drive_cache_get name target [sha256]` / `drive_cache_put name file`, so your own jobs can keep large public downloads in the Drive cache too.

## What the agent does in each situation

Only two situations need the person: missing or broken credentials, and cleanup that was not confirmed; then `ask_human` in `SUMMARY` is `true`. The agent handles everything else itself and mentions it in its reply afterwards.

| Situation | What the agent does |
| --- | --- |
| Missing environment variable, `invalid_grant`, `invalid_client`, token without the colaboratory scope (`kind: credentials`) | **Ask the person**: run `doctor --setup` first and tell the person which SETUP step it names; ask them to fill in or replace the values in the cloud environment (never to paste them into the chat), then stop. Do not pass off CPU results instead. |
| `UNCONFIRMED` in `cleanup` (`kind: unconfirmed`) | Immediately run `next` (`cancel <job>`, then `ls`) to confirm; **tell the person** which runtime may still be using compute units. |
| A warning that a credential was fixed automatically (extra quotes, `&scope=…`) | Carry on as normal; mention in the reply that the person may want to fix it when they have time. |
| Expected cost within `COLAB_MAX_CU` | Just run it; no need to ask. |
| `estimate` says it is over the cap, or `run` refuses to start (expected over budget) | Lower the settings (samples, resolution, frame count), pick a new `--name` and `estimate` again; if it still does not fit, render only part and say in the reply how many compute units the remaining frames need. Do not split it into several runs to get around the cap. |
| `state: budget` | Same as above: the rendered frames are kept; say what is missing and roughly how many compute units it needs. |
| `state: partial` | Run the same command again as `next` says, to render the missing frames. |
| `state: running`, interrupted (`interrupted-*`), or the session or turn is about to end | A detached job keeps running on the runtime, but reattach with `wait [job]` before `reclaim_after` (within about 20 minutes) and keep it running, or Colab reclaims the runtime as idle; `ls` shows jobs and progress. If it was reclaimed before you could reattach: run the same command again for a frame-range job, and only the missing frames are rendered. |
| Error "a runtime is already running" | It was started for the same job earlier: `wait` for it as the message says. Leave jobs from other sessions alone (the warning says not to touch them), and do not `cancel` them. |
| No GPU available (`TOO_MANY_ACTIVE_RUNTIMES`, no free accelerators) | The tool moves to the next one and backs off and retries for 30 minutes on its own; if that still fails, run again later or add `T4`. |
| `state: failed` | Read `job.log` in the output folder, fix the job and run again; finished frames of a frame-range job are not rendered again. |
| Blender exit code 12, "OptiX/CUDA not found" or "CPU rasterizing (llvmpipe)" | It got a CPU runtime or the driver has a problem: run again with `--gpu L4,T4`; do not add `ALLOW_CPU=1` to render on the CPU. For llvmpipe, first check whether `blender_bin` said in `job.log` that it could not find `libEGL_nvidia.so.0`. |
| Outputs too large | The tool encodes a video on the runtime and brings that back; use `--get` if you only need some files. |
| Colab reclaimed the runtime (`实例已经不在了`, "runtime is gone") | Frame-range jobs move to another runtime on their own (in detached mode, run the same command again: it renders only the missing frames); run other jobs once more. While `run` or `wait` follows, the tool keeps the runtime alive itself (see "Not reclaimed as idle" above): do not write a keep-alive script of your own; a reclaim most likely means no `wait` was running. |
| `error` (runtime not responding, network down) | If there is a `next`, run it (for a detached job it is `wait`). Without one: rescued outputs are in the output folder; for frame-range jobs, just run the same command again. A job without frame ranges gets a new output folder each time and its budget starts from zero, so run `ls` first to see whether the last runtime is still there. |

## Safeguards against burning compute units

1. Normal finish, job failure, timeout, an error in the driver itself: the driver deletes the runtime in `finally`, and only counts it as deleted once it gets a 404. It keeps sending heartbeats while it fetches large files or encodes a video on the runtime, so the watchdog never thinks it has been abandoned.
2. The driver receives SIGTERM, SIGINT or SIGHUP: in follow mode, the same as above (further signals are ignored while deleting); in detached mode, nothing is deleted and the job keeps running, covered by 3 and 4 below.
3. The runtime deletes itself when nobody is watching: in follow mode, if the watchdog gets no heartbeat for 10 minutes (`--grace-minutes`), it kills the job and deletes the runtime; in detached mode, it deletes itself when nobody fetches the outputs within `--keep-minutes` minutes after the job ends. Self-delete first uses the runtime's local runtime management service (the one `google.colab.runtime.unassign()` uses; no token needed; measured on 2026-12-12, the runtime disappeared from the API within 3 seconds), and otherwise calls the API with the short-lived access token the driver sends every minute. It keeps retrying and never gives up midway. If the watchdog itself crashes (a full disk, say), the runtime is still not left alone: the job runs on to the hard deadline, then the job is stopped and the runtime deleted.
4. In any case: the runtime id contains its deadline (`claude-d<minute>-xxxxxx`); after it passes, the watchdog deletes the runtime, and the next `run` or `sweep` also deletes expired ones (`swept` in `SUMMARY` lists what was cleaned up). It never touches runtimes the person opened in the browser (unless `sweep --everything`), nor unexpired runtimes of other jobs started by this tool.
5. The compute unit cap: each job's budget becomes a time limit, and the job stops when it is reached.

Background commands in Claude cloud sessions last at most 2 hours and are stopped when the turn ends: in follow mode, wait for the job in the same turn; for longer jobs, use `--frames` ranges or `--detach` plus `wait`. With no `wait` following, the runtime is reclaimed by Colab after about 20 minutes, so a long job either runs `wait` after `wait` within one turn, or runs in frame ranges and is resumed with the same command after a reclaim.

## Measurements (2026-12-12, Google AI Pro, L4)

- `doctor`: subscription `SUBSCRIPTION_TIER_PRO`; T4, L4, G4 and A100 (standard and high memory) available, H100 not; TPU v5e/v6e also available. The API does not return the compute unit balance; it is only on the Colab website.
- Transfers: about 0.2 MB/s uploading straight to the runtime; about 12–16 MB/s from the Claude cloud session to Drive, and the runtime pulls 30 MB from Drive in 1.3 seconds.
- Drive cache (T4): `blender_bin` takes 52 seconds the first time (downloading Blender and the driver package) and 41 seconds with the cache (pulling Blender 4.7 seconds, nvoptix.bin 3.1 seconds; most of the rest is unpacking xz); `cjk_fonts` drops from 14 seconds to 4.5 seconds.
- Startup: 5–38 seconds from requesting an L4 to ready. Runtime: 12 CPU cores, 52 GB RAM, 236 GB free on `/content`, driver 580.82.07.
- `jobs/probe.sh`: h264, hevc and av1 NVENC all work (10 seconds of 1080p encoded in 1.3–1.5 seconds, 3.5 seconds with libx264); Cycles OptiX and CUDA both work; headless EEVEE renders (first frame 36 seconds; it was in fact on llvmpipe then, see the 2026-12-13 measurements below).
- A procedurally built short film, 1920 wide, 32 samples: about 4.6 seconds per frame on L4 (13 seconds for the first frame, including building the scene); the same frame takes 141 seconds on the Claude cloud session's 4-core CPU, about 30 times slower.
- Choosing a GPU: L4 then T4 by default for rendering and encoding (L4 costs less than half as many compute units per frame as T4, see the 2026-12-13 measurements below). A100 and H100 have no NVENC and no ray tracing cores; do not use them for rendering. Community-measured rates vary widely and change (T4 1.2–2, L4 1.7–4.8, A100 10.6–15 compute units per hour); the tool's built-in estimates use the high end.
- Runtime self-delete: the job process sends one POST to the runtime's local unassign service, and the runtime disappears from the API within 3 seconds, with no token needed.
- Frame ranges (a small procedural scene, 640×360, 64 samples, `--factory-startup`): `estimate` measured 6.5 seconds per frame on T4; `run --detach` plus `wait` rendered the remaining 45 frames on L4 in 5 ranges, with `GPU_RENDER Scene CYCLES GPU OPTIX` in the log for every range; everything was fetched and the runtime deleted, for about 0.6 compute units in total (estimated).

## Measurements (2026-12-13, a usage report from an EEVEE film and an L4 retest)

- An EEVEE film of 1440 frames at 1080p with 16 samples: about 3.7 seconds per frame on L4 and 13 on T4; shader compilation in the first range about 7 minutes on L4 and 13 on T4 (the shader cache now spares the next runtime). The same 1440 frames take about 1.5 hours and 7 compute units on L4, about 5.2 hours and 9.4 compute units on T4: **L4 is both faster and cheaper**. Run `estimate` first for animations; `--gpu L4,T4` takes T4 when L4 is not available, so for an animation expected to run over an hour you can give only `--gpu L4` first (the tool waits up to `--wait-gpu 30` minutes by itself) and add T4 only if that fails.
- EGL: Colab's `/usr/share/glvnd/egl_vendor.d/` holds only `50_mesa.json`, the driver libraries are in `/usr/lib64-nvidia/`, and `ldconfig` does not know `libEGL_nvidia.so.0`. Adding `10_nvidia.json` alone (without `__EGL_VENDOR_LIBRARY_FILENAMES`) changes the renderer from `llvmpipe (LLVM 20.1.2)` to `NVIDIA L4/PCIe/SSE2`. In background mode Blender's `gpu.platform` only works after the first frame, so the check comes after it.
- Shader cache: the driver only uses a cache folder that exists (pointing `__GL_SHADER_DISK_CACHE_PATH` at a missing folder turns the cache off). 40 materials: 36.7 seconds cold, 1.4 seconds cached, 46.4 seconds with the cache off; 120 materials: 78 seconds against 3; still a hit after packing and unpacking. Blender's `--gpu-compilation-subprocesses 8` made no clear difference (35.3 seconds).
- End to end (L4, an EEVEE scene with 80 materials, 24 frames in frame ranges, two runtimes one after the other): the first one's first range took 60 seconds (shader compilation) and stored the 32 MB cache in Drive; the second one fetched it in 2 seconds and its first range took 7 seconds, with `GPU_RENDERER NVIDIA Corporation | NVIDIA L4/PCIe/SSE2` in the log for every range.
- Fetching: the runtime file API costs about 1 second per file (200 files of 50 KB took over 3 minutes), while its bandwidth is about 12 MB/s (one 100 MB file in 8 seconds). So 8 or more files at once are tarred on the runtime first (12 files in 6 seconds, packing included).

## Pitfalls

- Colab mounts the GPU driver's libraries but not `/usr/share/nvidia/nvoptix.bin`, so OptiX denoising fails with `Failed to create OptiX denoiser`. `blender_bin` in `lib.sh` first looks in the Drive cache, and otherwise fetches the official driver package matching the driver version from download.nvidia.com, extracts that file into place (about 400 MB to download, a dozen seconds on the runtime) and saves it to the cache.
- `EGL Error (0x3009): EGL_BAD_MATCH` in the log is harmless by itself, but when it appears OpenGL has most likely landed on Mesa (llvmpipe): EEVEE then stops with exit code 12; look at `blender_bin`'s EGL message.
- The Drive relay, the cache and `--drive` all need the Google Drive API enabled in the same Google Cloud project (otherwise Drive answers `SERVICE_DISABLED`: the relay and cache fall back to the old way, `--drive` is skipped, and the outputs are still local).
- Follow the [Colab terms](https://research.google.com/colaboratory/faq.html): no SSH, web services or tunnels on the runtime, and no mining.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

`tests/mock_colab.py` imitates the Colab API, MCP, the runtime file API, the runtime's local unassign service, Google Drive (listing files, creating folders, resumable uploads, downloads, deletes) and Google's token endpoint according to the public API documentation; the "runtime" is a local process. `tests/test_colab_gpu.py` covers: normal fetch (including a 70 MB chunked upload and download), a lost chunk response during upload, fetching only some files, job failure, timeout, SIGTERM, runtime self-delete after the driver is SIGKILLed, self-delete retrying until it succeeds, early heartbeat token renewal, the grace period cap, GPU fallback, never requesting ineligible GPUs, cleanup touching only this tool's expired runtimes, credential errors and pasting slips, and doctor; for the Drive relay: large files and folders arriving through Drive without using the slow path, uploads finishing before the runtime starts, temporary files deleted even when the job fails, resuming after a lost response to an upload piece, retrying failed pulls, falling back to direct upload when Drive is not enabled, the runtime getting the cache folder, and cleanup touching only expired temporary files. `tests/test_unattended.py` covers: frame range splitting and per-range fetching, reruns rendering only missing frames, stopping on time and giving the next step, rescuing rendered frames on errors, refusing to start when the budget is too small, rejecting `--max-cu` above the cap, turning the budget into a time limit, refusing when the expected cost exceeds the budget, not starting the same job twice, not touching other jobs, `wait` from a new process after `--detach`, `wait --for` returning early, detached jobs deleting themselves when nobody fetches the outputs, an interrupted `wait` not deleting the runtime, `cancel`, automatic detach for long jobs, GPU backoff and giving up, moving to another runtime after one is reclaimed, encoding a video when outputs are too large, `estimate`, detached jobs keeping their Drive files until `wait` finishes, and a replacement runtime pulling from Drive again. `tests/test_review_fixes.py` holds regression tests for each finding of the 2026-12-13 code review: Drive pulled only once per frame-range job, later ranges unaffected by an expired token after detaching, a body cut off halfway (`IncompleteRead`) retried instead of crashing, a `SUMMARY` after any exception, one failed fetch between ranges not ending the job, heartbeats continuing during a long fetch, `next` being `wait` when a detached job errors, the runtime deleting itself after the watchdog crashes, half-fetched files never left as finished frames, `UNCONFIRMED` giving the `cancel` command, `ask_human` and `kind`, `cancel` requiring a job name while `wait` leaves other sessions' jobs alone, a stray runtime that cannot be deleted not blocking the run, retrying the job launch, `ls --json` and times with a zone, GPU retries not cluttering `cleanup`, `estimate`'s `next` dropping `--sample=N`, and startup time counting towards automatic detach. In `tests/test_keepalive.py` the mock Colab reclaims a runtime in which no code ran through MCP for a few seconds (the real limit is about 25 minutes): without keep-alive a busy runtime is reclaimed (the behaviour before the fix), `run` keeps its runtime until the job is done, keep-alive goes on during long fetches, `wait` keeps a detached runtime alive, `SUMMARY` after detaching and after `wait --for` gives `reclaim_after`, a detached job nobody waits for is reclaimed, only the job's own runtime is touched, and one failed keep-alive does not hurt the job. `tests/test_report_fixes.py` holds regression tests for the 2026-12-13 usage report: many files fetched as one bundle (frame ranges too), falling back to one by one when packing fails, `--bundle-files 0` turning it off; `wait` keeping the runtime alive across a `--for` return and a second `wait`; `nvidia_egl` writing the EGL file, leaving EGL alone without a GPU or with `NVIDIA_EGL=0`, and warning when the driver library is missing; EEVEE on llvmpipe stopping with exit code 12 after the first frame (Cycles unaffected, `ALLOW_CPU=1` lets it through); the shader cache stored by the first runtime and restored by the next, not stored again when nothing is new, replacing the old copy when it grew, and `blender.sh` end to end. `tests/test_setup.py` covers `doctor --setup`: every SETUP step it can find broken (missing variables, wrong formats, an access token or authorization code in place of the refresh token, a project name in place of the Project ID, `invalid_client`, `unauthorized_client`, `invalid_grant`, a missing colaboratory scope, the Colab API not enabled, an unusable quota project, a free tier without GPUs), the warnings that do not block (Drive API off, a token without `drive.file`, missing quota project), and that no credential is ever printed. `tests/test_lib_sh.py` uses fake curl and nvidia-smi to check `blender_bin`'s checksum verification, and that a Blender job without a GPU stops with exit code 12; with the Drive cache on, the checksum still holds, the first runtime fills the cache and the next one works without reaching blender.org, a cached copy with the wrong sha256 is never downloaded, and `drive.py` round-trips files and stores each file only once.

Every push and pull request runs these tests on GitHub Actions (`.github/workflows/test.yml`), with no credentials needed.

## License

[MIT](LICENSE).
