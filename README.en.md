English | [中文](README.md)

# colab-gpu: rent a Colab GPU from a Claude cloud session

Claude Code cloud sessions have no GPU. This tool uses Google's official [Colab API](https://developers.google.com/colab/api/reference/rest) and its [MCP endpoint](https://developers.google.com/colab/api/reference/mcp) to start a Colab GPU runtime on demand, run a Blender or ffmpeg job on it, bring the outputs back, **and then always delete the runtime**. It uses only the Python standard library; nothing to install.

It spends compute units from a paid Colab plan (Colab Pro, or a membership that includes Colab compute units, such as Google AI Pro). A runtime uses up units for as long as it is running, so each job starts one runtime and deletes it when done.

- **Agents**: the "Agent quick reference" section below is all you need; the rest is reference to look up when needed. Running `colab_gpu.py` with no arguments prints the same essentials.
- **People**: do the [one-time setup](#one-time-setup-done-by-the-person-about-15-minutes) first.

The Chinese README.md is the primary version; this is a full translation. The tool's own messages are in Chinese.

## Agent quick reference

**Where**: the code is in `/opt/colab-gpu` (installed by the cloud environment's setup script); if it is not there, `git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /tmp/colab-gpu`. `G` below is that folder. Run commands from the repository you are working on; local paths in `--put` and `--script` are relative to the current directory.

**One rule**: run every command in the foreground (Bash timeout 600000), read the last line, `SUMMARY {...}`, and do what it says until there is no `next`:

| In `SUMMARY` | What to do |
| --- | --- |
| `state` is `done` | Finished. Outputs are in `out_dir`; the runtime in `cleanup` should be `deleted`. |
| there is a `next` | Run `next` exactly as it is. While the job is running it is `wait … --for 8`, which follows for 8 more minutes. |
| no `next` | Handle it yourself as `hint` says, and mention it in your reply. For a failed job, `log_tail` holds the last lines of its log. |
| `ask_human` is `true` | The only time to ask the person: run `next`, tell them what happened, and stop. There are two cases: missing or broken credentials (`kind: credentials`), and a runtime not confirmed deleted (`kind: unconfirmed`). |

No `doctor` first, no background commands, no polling or keep-alive of your own.

**Render a .blend animation** (in frame ranges):

```bash
G=/opt/colab-gpu
python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend --frames 1-240 \
  --frame-files 'frames/####.png' --script $G/jobs/blender.sh -- \
  scene.blend -o '{OUT}/frames/####' -s '{START}' -e '{END}' -a
```

Once the first range (5 frames) has been timed, the tool estimates the whole job; if that is over budget it stops at once (`state: budget`) instead of burning the budget on settings that cannot finish. Each range is fetched as it completes, and after an interruption the same command renders only the missing frames. When all frames are back, encode the video locally: `ffmpeg -framerate 24 -i frames/%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p out.mp4`.

**Preview first, render for real once it looks right**: add `--env PREVIEW=1` to the command above for half the resolution, a quarter of the samples and, in Cycles, a denoiser; the frames go to `renders/<name>-preview/` and never mix with the real ones. Measured about 9 times faster per frame (T4: 15.4 seconds down to 1.7), and as much cheaper in compute units. To check only the motion, use the "render in one go" form below with `-j 4` (every fourth frame). For the real render of an animation you can add `--env PERSISTENT_DATA=1`: the scene is not rebuilt between frames, the picture is the same, and it measured over a fifth faster (it uses more GPU memory; drop it if memory runs out).

**Render in one go, encode the video on the runtime, fetch only the video**:

```bash
python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend \
  --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \
  --script $G/jobs/blender.sh -- scene.blend -o '{OUT}/frames/####' -a
```

**Any command** (ffmpeg, Python…): `--put` files are in `$IN`; write outputs to `$OUT`:

```bash
python3 $G/colab_gpu.py run --for 8 --name enc --put in.mov \
  --cmd 'source "$LIB/lib.sh"; ffmpeg -i "$IN/in.mov" -c:v "$(video_encoder)" "$OUT/out.mp4"'
```

**Rules**:

- Credentials live only in environment variables: never print them, write them to a file or commit them, and never have the person paste them into the chat. These 4 values are not sent to the runtime; it only gets a short-lived access token (valid for about an hour) that the tool sends every minute, used to delete itself and to read and write the Drive cache.
- `--gpu L4,T4` is the default. Do not pick A100 or H100 for rendering or encoding (no NVENC, no ray-tracing cores).
- A job may spend at most `COLAB_MAX_CU` (default 50) compute units, and the tool enforces it: within the cap just run, without asking; do not split a job into several `run`s to get around the cap.
- Do not `cancel` other sessions' jobs on the account (the tool warns "不要动它们", leave them alone), and run no code on them. Use `sweep --all-mine` (deletes jobs other sessions are running) and `sweep --everything` (also deletes runtimes the person opened in the browser) only when the person explicitly asks.
- No keep-alive script of your own; no `ALLOW_CPU=1` to render on the CPU; no SSH, web services or tunnels on the runtime, and no mining.
- If your turn or session is about to end while a job is still running, say so honestly. With no command following it, Colab reclaims the runtime after about 20 minutes (`reclaim_after`); for a frame-range job, the same command later renders only the missing frames.

### Fields of `SUMMARY`

Whatever goes wrong in `run`, `estimate` or `wait` (missing credentials, bad arguments, even a bug in the tool), the last line is a `SUMMARY`. Empty fields are left out; the whole summary is also saved as `out_dir/summary.json`.

| Field | Meaning |
| --- | --- |
| `state` | `done` finished; `running` the job is still running on the runtime; `partial` `--max-minutes` was reached and all finished frames are fetched; `budget` not enough budget; `failed` the job itself failed; `timeout` a job without frame ranges ran out of time; `error` the tool, the network or the arguments (when the job itself had ended, `job_state` is there too); `interrupted-*` the command was interrupted |
| `job_state` | When `state` is `error` although the job itself had ended: how the job ended (`done`, `failed`…). The job is over, but not all of its outputs came home |
| `next` | The next command, runnable as it is. Absent when there is no next step |
| `hint` | One sentence on how to handle the situation |
| `ask_human` | Ask the person only when `true` |
| `kind` | What went wrong, in one word: `credentials`, `unconfirmed`, `budget`, `no_gpu`, `job_failed`, `already_running`, `too_big`, `usage`, `infra` |
| `error`, `log_tail` | The tool's error; the last lines of `job.log` when the job failed |
| `job`, `spec`, `out_dir` | The job name (for `wait` and `cancel`), the GPU used, the output folder |
| `outputs`, `outputs_count` | The fetched files (at most 10 listed) and how many there are |
| `frames` | For frame-range jobs: `requested`, `done`, `missing` |
| `projected` | The estimate for a frame-range job: `seconds_per_frame`, `frames_left`, `minutes`, `cu`, `cu_room` (budget left), `fits`, `frames_that_fit` |
| `cu` | Compute units this job has spent (a rough estimate; the exact balance is only on the Colab website) |
| `cleanup` | The clean-up result per runtime: should be `deleted`; act on `UNCONFIRMED` at once |
| `reclaim_after` | While the runtime is kept: roughly when it will be gone if no command follows it (reclaimed by Colab as idle; for a job started without `--for`, when it deletes itself for lack of a heartbeat). ISO 8601 with the UTC offset |

### What the agent does in each situation

| Situation | What to do |
| --- | --- |
| `kind: credentials` (missing variables, `invalid_grant`, `invalid_client`, token without the colaboratory scope) | **Ask the person**: run `next` (`doctor --setup`), tell them which SETUP.md step it points to, and ask them to fix the value in the cloud environment (never have them paste values into the chat). Then stop; do not pass off CPU results as the real thing. |
| `kind: unconfirmed` (`UNCONFIRMED` in `cleanup`) | Run `next` (`cancel <job>` then `ls`) right away to confirm; **tell the person** which runtime may still be using compute units. |
| `state: running` | Run `next` (`wait`) until the state is no longer `running`. |
| `state: partial` | Run `next` (the same command): it renders the missing frames. |
| `state: budget`, or an error saying the job is expected to exceed the budget (`kind: budget`) | Lower the settings (samples, resolution, frame count) and start again under another `--name`; if it still does not fit, render only part (`projected.frames_that_fit` is how many more frames fit the budget) and say in your reply how many compute units the rest needs. |
| `state: error` with a `job_state` | The job itself has ended, but not all outputs came home. If there is a `next` (`wait`), run it: it fetches again. Without `next`, follow `hint`; the outputs need a rerun. |
| `state: failed` or `timeout` | Read `log_tail` (the full log is `out_dir/job.log`), fix the job and run again; finished frames of a frame-range job are not rendered again. |
| `kind: no_gpu` | The tool has already tried the other GPUs and retried with backoff: run `next` (the same command) in a few minutes, or add `T4` to `--gpu`. |
| `kind: already_running` | The runtime this job started earlier is still there: run `next` (`wait`) to reattach, do not rerun. |
| `kind: usage` | The command line is wrong: fix it as `error` says. |
| Blender exit code 12 ("找不到 OptiX/CUDA", "在用 CPU 软渲染") | The runtime has a CPU spec or the driver is broken: rerun with `--gpu L4,T4`, and do not add `ALLOW_CPU=1`. |
| Runtime reclaimed by Colab ("实例已经不在了") | A frame-range job moves to another runtime by itself; when it cannot, run `next` (the same command). Rerun other jobs once. The same when only a `wait` finds the runtime gone: for a frame-range job `next` is the original `run` command (it renders only the missing frames), for other jobs `hint` gives the original command. |
| A job with `--for` hits an error and `next` is `wait` | The runtime is kept: reattach as it says rather than rerun. After the same error three times in a row there is no `next` any more: follow `hint`, `cancel` first and then rerun. |
| A notice that a credential was auto-corrected (extra quotes, `&scope=…`) | Carry on; mention in your reply that the person should fix it when convenient. |
| Outputs too large (`kind: too_big`) | When there are image frames the tool encodes a video on the runtime and brings that back. When it cannot, the runtime of a job with `--for` is kept: follow `hint` and run `wait <job> --get 'pattern'` to fetch only what you need, or `wait <job> --max-download-mb N` to raise the limit. |

## Installation and credentials

It works in any Claude Code cloud session, whichever repository the session is on, as long as its cloud environment meets two conditions:

1. Its **environment variables** include the 4 credentials below.
2. **It can get this code**: add one line to the environment's setup script, so every session installs it to `/opt/colab-gpu` at startup:

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

The setup script cannot read environment variables, so the credentials never enter the install step; the code contains no credentials either.

| Variable | Content |
| --- | --- |
| `COLAB_CLIENT_ID` | The OAuth client ID from your own Google Cloud project (type: Web application) |
| `COLAB_CLIENT_SECRET` | The same client's secret (starts with `GOCSPX-`) |
| `COLAB_REFRESH_TOKEN` | A refresh token with the `colaboratory` and `drive.file` scopes (starts with `1//`; it works without `drive.file`, just without the Drive relay and cache) |
| `COLAB_QUOTA_PROJECT` | The Project ID of that Google Cloud project, sent as `x-goog-user-project` |
| `COLAB_MAX_CU` (optional, not a secret) | The most compute units one job may spend, default `50`. The tool refuses to start jobs above it |
| `COLAB_CU_RATES` (optional, not a secret) | Overrides the built-in rate estimates, such as `L4=3,T4=1.2` (compute units per hour) |

Common copy-paste mistakes are corrected automatically, with a notice (the value is never printed): leading or trailing whitespace or quotes, the `&scope=&grant_type=…` tail picked up when copying the secret from the OAuth Playground request line, and URL encoding. Using an access token (starts with `ya29.`) as the refresh token gives an error that says so.

### One-time setup (done by the person, about 15 minutes)

Follow [SETUP.en.md](SETUP.en.md) (Chinese: [SETUP.md](SETUP.md)) step by step: create a Google Cloud project, enable the Colab API and the Google Drive API, publish the OAuth app, create a client, get a refresh token in the OAuth Playground, and put the values into the cloud environment. At any point you can run `python3 /opt/colab-gpu/colab_gpu.py doctor --setup`: it checks how far you have got, and when something is wrong it names the step and the fix, without showing any credential.

To revoke: remove this app's connection under [Google Account → Third-party apps & services](https://myaccount.google.com/connections); all tokens stop working at once.

## Reference

### Commands

```bash
python3 $G/colab_gpu.py                      # print the agent quick reference
python3 $G/colab_gpu.py run --for 8 …        # start runtime → upload → run → fetch → delete; follows for at most 8 minutes
python3 $G/colab_gpu.py wait [job] --for 8   # reattach to a running job: progress, outputs, delete the runtime at the end (also from a new session)
python3 $G/colab_gpu.py cancel job           # not wanted any more: delete the runtime now (the job name is required)
python3 $G/colab_gpu.py ls [--json]          # runtimes on the account and job progress (--json: one JSON line per runtime)
python3 $G/colab_gpu.py estimate …           # trial-render a few frames and report the expected cost, no full render (same arguments as run, needs --frames)
python3 $G/colab_gpu.py doctor [--setup]     # credentials, subscription tier, available GPUs, leftover runtimes; --setup checks the one-time setup
python3 $G/colab_gpu.py sweep                # delete expired runtimes this tool left behind (run also does this before it starts)
```

Add `-h` to any command for all its options.

What `run` does: clean up expired leftover runtimes → upload `--put` items over 5 MB to Google Drive first (no runtime yet, so no compute units spent) → request accelerators in `--gpu` order (move to the next one if unavailable; if none is available, back off and retry for up to `--wait-gpu 30` minutes, and never longer than `--for`) → send the remaining files to the runtime as one bundle, unpack it there and start the job (which first pulls the large files from Drive into `$IN`) → check progress (every 2 seconds at first, slowing to every 5), send a heartbeat every minute and run `pass` on the runtime through MCP every 4 minutes (so Colab does not reclaim it as idle) → fetch the files under `$OUT` (8 at a time; 64 or more at once are first packed into one tar on the runtime) → delete the runtime and confirm it is gone → delete the temporary files on Drive.

### Common `run` options

| Option | Meaning |
| --- | --- |
| `--for 8` | Return after following for at most 8 minutes (counted from the start of the command); the job runs on on the runtime and `next` is the `wait` that reattaches. Without it: follow until the job ends, which needs a background command, and an interruption deletes the runtime. It does not bound uploads: when large files that cannot go through Drive would not finish in time, the command says so before any runtime is started |
| `--name` | The job name, used in the output folder name |
| `--gpu L4,T4` | GPUs to try, in order. Use `G4` only when you need more GPU memory |
| `--put local[:path on the runtime]` | Upload a file or folder under `$IN`; repeatable; over 5 MB goes through Drive automatically |
| `--script script -- args…` | A script to run with bash on the runtime; arguments after `--` go to it |
| `--cmd 'one line of bash'` | Instead of `--script`; runs in the job folder |
| `--env K=V` | An environment variable for the job; repeatable |
| `--get glob` | Fetch only matching files under `$OUT`; repeatable |
| `--to folder` | Where to store the outputs |
| `--frames 1-2400`, `--frame-files 'frames/####.png'` | Run in frame ranges; what frame files look like (frames already present locally count as done) |
| `--max-cu N`, `--fill-budget` | This job's budget (above 0, not above `COLAB_MAX_CU`); render on even when the estimate is over budget, until the budget is used up |
| `--max-minutes 100` | The longest the job may run (at most 690), then it is stopped |
| `--drive` | Also upload the outputs to a "Claude 渲染" folder in Google Drive and return links (done by whichever command ends the job, `wait` included) |
| `--high-mem`, `--segment-minutes 10`, `--keep-minutes 30`, `--grace-minutes 10`, `--max-download-mb 3000`, `--fps 24`, `--drive-put-mb 5`, `--no-drive-cache`, `--wait-gpu 30`, `--parallel`, `--no-sweep`, `--detach` | See `run -h` |

Outputs go to `/mnt/project-files/renders/<time>-<job name>/` by default (Claude project threads have this shared folder), otherwise to `tmp/colab/<time>-<job name>/` under the current directory. With `--frames` the folder name has no time (`renders/<job name>/`), so running the same job again reuses it.

### What a job script can use

Variables: `$JOB` (the job folder), `$IN` (the `--put` files), `$OUT` (outputs), `$LIB` (the helper scripts from this repository's `jobs/`), plus `$FRAME_START` and `$FRAME_END` for frame-range jobs. `{START}` and `{END}` in the command are replaced by each range's first and last frame.

`jobs/blender.sh`: the arguments after `--` go to Blender as they are (after `-b`), with `{IN}` and `{OUT}` replaced by the input and output folders; the working directory is `$IN`.

- It always runs a GPU setup script first: it turns on OptiX, or CUDA if OptiX is missing, and makes every scene created or loaded afterwards render on the GPU (including with `--factory-startup` and scenes built by scripts); the log shows `GPU_RENDER <scene> CYCLES GPU OPTIX`.
- EEVEE and Workbench use OpenGL. Colab's image registers only Mesa with EGL, so headless Blender would fall back to CPU rasterizing (llvmpipe, 2–4 minutes per 1080p frame). `blender_bin` therefore writes `/usr/share/glvnd/egl_vendor.d/10_nvidia.json` pointing at the driver's `libEGL_nvidia.so.0`; `GPU_RENDERER NVIDIA Corporation | NVIDIA L4/PCIe/SSE2` in the log means it worked.
- If no GPU is found (no OptiX/CUDA, or EEVEE still on llvmpipe after the first frame), Blender stops with exit code 12 instead of quietly rendering on the CPU. If you really want the CPU, add `--env ALLOW_CPU=1`.
- A job script that calls `bpy.ops.wm.read_factory_settings()` also resets Cycles' device preferences: the scenes still say GPU but render on the CPU. The GPU setup script turns the devices back on after a load and before every render (`GPU_SETUP again` in the log).
- Frames already in `$OUT` are not rendered again (useful when a range is retried); to overwrite them, add `--env BLENDER_OVERWRITE=1`.
- `--env PREVIEW=1`: the preview setting. Every scene's resolution percentage is halved and its samples cut to a quarter (at least 8 in Cycles, 4 in EEVEE), Cycles denoising is turned on where it was off, and `PERSISTENT_DATA` comes with it. Samples and resolution that the job's own script sets later are scaled the same way, once, before the next render. Frame-range jobs keep their frames in `<name>-preview`; preview frames and real frames cannot share a folder, and the tool refuses to mix them.
- `--env PERSISTENT_DATA=1`: Blender's "persistent data", so geometry and textures are not rebuilt between frames; the picture is the same.
- `--env 'ENCODE=<image pattern under $OUT>:<fps>:<name.mp4>'` encodes a video on the runtime after rendering (not for frame-range jobs: encode locally once all frames are back).
- Blender is an official release with its sha256 checked, 5.1.2 by default; change it with `--env BLENDER_VERSION=…`.

`jobs/lib.sh` (`source "$LIB/lib.sh"` in a job script):

| Function | What it does |
| --- | --- |
| `blender_bin` | Installs Blender and prints the path of its executable |
| `video_encoder` | Prints `h264_nvenc` or `libx264` (NVENC only when it really works) |
| `encode_frames <image pattern> <fps> <output.mp4>` | Turns frames into web-ready H.264 |
| `cjk_fonts` | Installs CJK fonts (`fonts-noto-cjk`, `fonts-wqy-zenhei`), from Drive when cached |
| `nvidia_egl` | Points EGL at the NVIDIA driver (`blender_bin` calls it) |
| `shader_cache_on`, `shader_cache_save` | The shader cache: call one before and one after Blender (`blender.sh` does) |
| `drive_cache_get name target [sha256]`, `drive_cache_put name file` | Keep a large public download in the Drive cache, so the next runtime takes it from there |

Build a scene procedurally with a script, then render it (the whole script folder is uploaded, through Drive automatically if it is large):

```bash
python3 $G/colab_gpu.py run --for 8 --name film --put tools/my-film:my-film \
  --cmd 'source "$LIB/lib.sh" && cjk_fonts && bash "$LIB/blender.sh" --factory-startup --python-exit-code 11 -P my-film/render.py -- --out "$OUT/frames"' \
  --get 'frames/*'
```

The first time you use an account or a GPU type, you can run a health check: `python3 $G/colab_gpu.py run --for 8 --name probe --script $G/jobs/probe.sh`. It measures NVENC, Cycles with OptiX and on the CPU, and whether headless EEVEE renders on the GPU or falls back to CPU rasterizing; the result is in `probe.txt`.

### Compute unit cap and estimates

The Colab API reports neither your balance nor the rates, so the tool can only estimate: it assumes about 1.8 compute units per hour for T4, 4.8 for L4, 8.7 for G4, 11 for A100 and 15 for H100 (community measurements, rounded up; override with `COLAB_CU_RATES`). Each job's budget is `--max-cu`, which defaults to `COLAB_MAX_CU` and cannot exceed it.

- The tool turns the remaining budget into a time limit at the chosen GPU's rate and stops the job when it is reached.
- For a frame-range job, once the first range's frames are home it takes the seconds per frame from the gaps between the frame files' times and estimates the remaining frames (`projected` in `SUMMARY`). With `--frame-files` only the files it matches are timed, so a frame that writes more files (passes, previews) does not skew it. It counts the rendering only, not startup, installing Blender or compiling shaders, so it is the least the rest can cost and never a false alarm. If that is more than the budget has left, it stops at once and `state` is `budget`; with `--fill-budget` it renders on until the budget is used up. When it cannot see frame files' times, or there is no `--frame-files` and the number of files differs from the number of frames, it uses the actual speed of the second range.
- The measured speed is recorded in `.colab-gpu.json` in the output folder, and so is the spending (a runtime seen being deleted or reclaimed is charged up to that moment; one that went while nobody followed it, up to 30 minutes after it was last seen): a rerun counts against the same budget, and is refused before any runtime is started when it is expected to exceed it. A change to the command or the uploaded files discards the measured speed.
- `estimate` is the version that only estimates: same arguments as `run`; it trial-renders `--sample 3` frames from the middle of the remaining frames and reports seconds per frame, startup time, expected minutes and compute units; when the job fits, `next` is the `run` command to use. It needs a runtime of its own, so normally just `run`; use it when you want the numbers before deciding. It also takes `--for 8` and runs in the foreground: if it is not done in time it returns `running`, you run the `wait` in `next`, and the `wait` that ends it reports the estimate.

L4 is faster than T4 and also spends fewer compute units per frame (see [measurements](docs/measurements.en.md)). `--gpu L4,T4` falls back to T4 when no L4 is available; for an animation expected to run over an hour you can give `--gpu L4` alone first, and add T4 only if that still fails.

### Long jobs: frame ranges, `--for`, keep-alive

- **Frame ranges**: the watchdog on the runtime runs one range after another: the first range of 5 frames measures the speed, and each later range takes about `--segment-minutes 10` minutes. They all run on the same runtime, with no pause between ranges. Each finished range is fetched and accounted for right away; the frames of the range still rendering are left on the runtime until it is done (a file may be half written); a failed range is retried once. Running the same command again renders only the missing frames.
- **`--for` and `wait`**: a `run` with `--for` starts the job and follows it, and returns `running` when the time is up; the job runs on on the runtime and does not need the command to stay alive. The `wait` in `next` reattaches: it shows progress, fetches outputs and deletes the runtime when the job is done. Interrupting `wait` does not delete the runtime, so just `wait` again. When this machine records only one running job, `wait` can leave out the job name; a job started by another thread of the project (known only from the shared `renders/`) is picked up only when you name it, and another session's job never. `wait` also takes `--get` and `--max-download-mb` (for that fetch only). A `wait --for` that looks in on a job started without `--for` does not delete its runtime, but such a job lives on heartbeats, so keep running `next`. `cancel` always needs the job name; it also succeeds when the runtime is already gone.
- **Not reclaimed as idle**: Colab reclaims a runtime in which no code has run through Colab for about 25 minutes, however busy the GPU is. File transfers do not count, and neither does code the runtime runs in its own kernel; only code run through Colab MCP does. So while `run`, `wait` or `estimate` follows a job, it runs `pass` on **the job's own runtime** through MCP every 4 minutes, also during long fetches; other runtimes on the account are never touched. **Do not write a keep-alive script of your own.** The cost: with no command following, nothing keeps the runtime alive, and it is reclaimed after about 20 minutes (`reclaim_after` in `SUMMARY`). So within a turn, run one `next` after another; if the runtime is reclaimed after the session ends, a frame-range job continues with the same command, and other jobs are rerun.
- **Nobody fetches a finished job**: the outputs stay on the runtime for `--keep-minutes 30` minutes, then it deletes itself.
- **Rescue first on errors**: for a job without `--for`, when the driver fails (runtime not responding, network down too long), it first stops the job, spends about 90 seconds fetching the frames already rendered in `$OUT`, then deletes the runtime; the last frame may be incomplete and is discarded and rendered again. For a job with `--for`, the runtime is not deleted and the job runs on; `next` is `wait`: reattach as it says rather than rerun, or a second runtime is started; after the same error three times in a row there is no `next` any more, and `hint` says to `cancel` and then rerun. When the job has ended but not all outputs came home, `state` is `error` (not `done`) and `job_state` says how the job ended.
- **A reclaimed runtime is replaced**: if Colab reclaims the runtime midway, a frame-range job automatically moves to another runtime and renders the rest (at most twice); if every frame is already home by then, the job simply counts as done.
- **Outputs too large**: above `--max-download-mb`, the largest group of image frames is encoded into an H.264 video on the runtime (with NVENC when available) and brought back instead, leaving the frames on the runtime. Frame-range jobs are not affected, since frames come back with each range.
- **The older way, without `--for`**: `run` follows until the job ends (run it as a background command; in Claude cloud sessions those last at most 2 hours and are stopped when the turn ends). When `--max-minutes` plus startup and uploads comes to over 110 minutes, it follows for 100 minutes and then returns by itself. `run --detach` returns right after starting the job.

### Drive relay and cache

Uploading files straight to the runtime is slow (about 0.2 MB/s measured), while uploading to Google Drive is fast (about 16 MB/s measured), and the runtime pulls from Drive quickly too. So whenever the token has the `drive.file` scope and the project has the Drive API enabled, the tool does the following on its own, with no options needed:

- **Large files go through Drive**: a `--put` item (a file, or a whole folder by total size) over 5 MB is uploaded to `colab-gpu/tmp/` in Drive with a resumable upload before the runtime is started (a folder is packed into one tar first), and checked against the sha256 Drive computes. Once the runtime is up, it pulls them into `$IN` before the job starts (using the short-lived access token sent with the heartbeat) and checks size and sha256 again, so `$IN` looks the same as with a direct upload. When the job ends (successfully or not), these temporary files are deleted; any left behind by a killed driver are removed by the next `run` or `sweep`, using the deadline in their names. If pulling fails, the job ends with exit code 97 and the reason is in `job.log`; you can rerun with `--drive-put-mb 0` to upload directly instead.
- **Cold-start cache**: unpacking blender.org's `.tar.xz` is the slowest step of a runtime's start-up (31 of 43 seconds on a T4). So after the first runtime has checked the archive against the sha256 published by blender.org and unpacked it, it stores the unpacked folder as a `.tar.zst` in Drive's `colab-gpu/cache/`; later runtimes unpack that while it downloads, in 12–16 seconds on a T4. This fast copy carries the first 16 digits of blender.org's sha256 in its name (still fetched from blender.org at every start), and its bytes are checked against the sha256 Drive recorded for it; it is no longer compared byte for byte with blender.org's checksum, so what is trusted is a file this tool stored in your own Drive. If that is not good enough, `--env BLENDER_FAST_CACHE=0` goes back to unpacking the `.tar.xz` every time. A runtime without the `zstandard` module takes the old way as well: it first looks for the `.tar.xz` in the cache and still checks it against the sha256 published by blender.org, ignoring a copy that does not match; the `nvoptix.bin` that OptiX denoising needs is first looked up in the cache under a name with the driver version, saving the roughly 400 MB driver download; `cjk_fonts` first looks for the cached font package. When the cache does not have something, it is downloaded from the public source or installed with `apt-get` as before, and the runtime saves a copy to Drive in the background, so the first run is as before and later startups are fast. The cache takes about 600 MB of Drive space (the `.tar.xz` stored by earlier versions is no longer used and can be deleted, freeing 400 MB); a new Blender or driver version adds another copy. To clear it, delete the files under `colab-gpu/cache/` in Drive; it rebuilds itself next time.
- **Shader cache**: the first time EEVEE uses a material it compiles shaders through the graphics driver, about 7 minutes on L4 and 13 on T4 for a full film scene. The driver keeps compiled shaders on disk: `jobs/blender.sh` restores the copy saved last time from Drive before Blender starts (one per GPU model, driver version and Blender version), and after rendering stores it again if it grew by more than 1 MB (not above 2 GB). `--env NV_SHADER_CACHE=0` turns it off.
- **Without Drive, the old way**: no `drive.file` scope, the Drive API not enabled, or a Drive error each produce one warning in the log, and then large files are uploaded straight to the runtime (in 8 MB chunks; if any chunk fails the whole file is sent again, up to 4 times, and the size is checked afterwards), and the runtime downloads from public sources as before. The job runs to the end as usual, with no need to ask the person.

The `drive.file` scope only sees files this tool created, and cannot touch anything else in Drive. `doctor` reports whether Drive is available and what is in the cache.

### Safeguards against burning compute units

1. A job without `--for`, on a normal finish, job failure, timeout, an error in the driver itself, or SIGTERM, SIGINT or SIGHUP: the driver deletes the runtime in `finally`, and only counts it as deleted once it gets a 404.
2. A job with `--for` (or `--detach`): `run` or `wait` deletes the runtime once the job has ended and its outputs are home; when the command is interrupted or fails, nothing is deleted and the job runs on, covered by 3 and 4 below.
3. The runtime deletes itself when nobody is watching: without `--for`, if the watchdog gets no heartbeat for 10 minutes (`--grace-minutes`), it kills the job and deletes the runtime; with `--for`, it deletes itself when nobody fetches the outputs within `--keep-minutes` minutes after the job ends (by then Colab has usually reclaimed it as idle anyway). Self-delete first uses the runtime's local runtime management service (no token needed; the runtime disappears from the API within 3 seconds), and otherwise calls the API with the short-lived access token the driver sends every minute. It keeps retrying and never gives up midway. If the watchdog itself crashes, the runtime is still not left alone: the job runs on to the hard deadline, then the job is stopped and the runtime deleted.
4. In any case: the runtime id contains its deadline (`claude-d<minute>-xxxxxx`); after it passes, the watchdog deletes the runtime, and the next `run` or `sweep` also deletes expired ones (`swept` in `SUMMARY` lists what was cleaned up). It never touches runtimes the person opened in the browser (unless `sweep --everything`), nor unexpired runtimes of other jobs started by this tool (unless `sweep --all-mine`).
5. The compute unit cap: each job's budget becomes a time limit, and the job stops when it is reached; a frame-range job expected to exceed the budget stops early.

### Pitfalls

- Colab mounts the GPU driver's libraries but not `/usr/share/nvidia/nvoptix.bin`, so OptiX denoising fails with `Failed to create OptiX denoiser`. `blender_bin` first looks in the Drive cache, and otherwise fetches the official driver package matching the driver version from download.nvidia.com, extracts that file into place and saves it to the cache.
- `EGL Error (0x3009): EGL_BAD_MATCH` in the log is harmless by itself, but when it appears OpenGL has most likely landed on Mesa (llvmpipe): EEVEE then stops with exit code 12; look at `blender_bin`'s EGL message.
- The Drive relay, the cache and `--drive` all need the Google Drive API enabled in the same Google Cloud project (otherwise Drive answers `SERVICE_DISABLED`: the relay and cache fall back to the old way, `--drive` is skipped, and the outputs are still local).
- Only one runtime per GPU type at a time: while an L4 is running on the account, asking for another L4 fails with `TOO_MANY_ACTIVE_RUNTIMES`, and the tool moves to the next one in `--gpu`.
- Follow the [Colab terms](https://research.google.com/colaboratory/faq.html): no SSH, web services or tunnels on the runtime, and no mining.

## Measurements

Speeds, usage and other details measured on real runtimes are in [docs/measurements.en.md](docs/measurements.en.md). A few numbers that come up often: an L4 is ready 5–38 seconds after it is requested (12 cores, 52 GB of memory; a T4 has only 2 cores and 12 GB); with the cache, Blender is installed in about 15 seconds (T4; about 41 without the fast copy); EEVEE at 1080p and 16 samples takes about 3.7 seconds per frame on L4 and 13 on T4; every request to a runtime costs 0.1–1 second (it varies from day to day).

## Development and tests

```bash
python3 tests/parallel.py                   # all tests, several at a time, about a minute
python3 tests/parallel.py Frames            # only those with Frames in their name
python3 -m unittest discover -s tests -v    # the same tests one by one, about 7 minutes
```

No credentials needed and no connection to Google: `tests/mock_colab.py` simulates the Colab API, MCP, the runtime file API, the runtime's local unassign service, Google Drive and Google's token endpoint, following the public API documentation; the "runtime" is a local process. GitHub Actions (`.github/workflows/test.yml`) runs `tests/parallel.py` on every push and pull request. A test that fails in parallel is run once more by itself before it counts, and those are listed at the end as `retried`.

| File | Covers |
| --- | --- |
| `tests/test_colab_gpu.py` | Every exit path gives the runtime back: success, failure, timeout, kill, GPU fallback, sweep, bad credentials, the Drive relay |
| `tests/test_unattended.py` | Jobs that finish with nobody watching: budget, frame ranges, reruns that render only missing frames, `--detach` and `wait`, replacing a reclaimed runtime, `estimate` |
| `tests/test_agent_speed.py` | What an agent pays: requests to start a job, how soon its end is noticed, `--for` and `next`, the estimate inside `run`, the length of `SUMMARY` |
| `tests/test_review_fixes.py` | Regression tests for the 18 findings of the 2026-12-13 code review |
| `tests/test_review_1215.py` | Regression tests for the 20 findings of the 2026-12-15 code review |
| `tests/test_keepalive.py` | Keep-alive: the simulated Colab reclaims runtimes that ran no code through MCP |
| `tests/test_report_fixes.py` | Fixes from the EEVEE usage report: bundled fetch, EGL, the shader cache |
| `tests/test_setup.py` | Every problem `doctor --setup` can detect, without ever printing a credential |
| `tests/test_lib_sh.py` | `jobs/lib.sh`: Blender checksum, the Drive cache and the fast copy, the preview setting, exit code 12 without a GPU |
| `tests/test_preview.py` | Preview frames and real frames each keep their own folder and never pass for each other |

## License

[MIT](LICENSE).
