中文 | [English](README.en.md)

# colab-gpu：在 Claude 云端借 Colab 显卡

Claude Code 云端会话没有显卡。这个工具用 Google 官方的 [Colab API](https://developers.google.com/colab/api/reference/rest) 和它的 [MCP 端点](https://developers.google.com/colab/api/reference/mcp)，按需开一台 Colab GPU 实例，跑完 Blender / ffmpeg 任务，取回产物，**然后一定销毁实例**。只用 Python 标准库，不装依赖。

用的是 Colab 付费档（Colab Pro，或 Google AI Pro 等附带 Colab 计算单元的会员）里的计算单元。实例开着就扣单元，所以一次任务开一台，用完就删。

- **代理**：读下面「代理速查」一节就能用，其余都是需要时再查的参考。不带参数运行 `colab_gpu.py` 也会打印同样的要点。
- **人**：第一次用先做[一次性设置](#一次性设置人做约-15-分钟)。

## 代理速查

**位置**：代码在 `/opt/colab-gpu`（云端环境的开机脚本装的）；没有就 `git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /tmp/colab-gpu`。下面 `G` 指这个目录。命令在要处理的仓库里跑，`--put`、`--script` 的本地路径相对当前目录。

**一条规则**：每条命令都在前台跑（Bash 的 timeout 设 600000），读最后一行 `SUMMARY {...}`，照它做，直到没有 `next`：

| `SUMMARY` 里 | 怎么做 |
| --- | --- |
| `state` 是 `done` | 完成。产物在 `out_dir`，`cleanup` 里实例应为 `deleted`。 |
| 有 `next` | 原样跑 `next`。任务没跑完时它是 `wait … --for 8`，再跟 8 分钟。 |
| 没有 `next` | 照 `hint` 自己处理，处理完在回复里说一句。任务失败时 `log_tail` 是日志最后几行。 |
| `ask_human` 是 `true` | 只有这时才找人：跑完 `next`，把情况告诉人，然后停下。只有两种：凭据缺失或失效（`kind: credentials`），实例没确认删掉（`kind: unconfirmed`）。 |

不用先跑 `doctor`，不用把命令放后台，不用自己写轮询或保活。

**渲 .blend 动画**（按帧段跑）：

```bash
G=/opt/colab-gpu
python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend --frames 1-240 \
  --frame-files 'frames/####.png' --script $G/jobs/blender.sh -- \
  scene.blend -o '{OUT}/frames/####' -s '{START}' -e '{END}' -a
```

第一段（5 帧）量完速度就自动估算整个任务；预计超过预算会马上停下（`state: budget`），不会把预算烧在渲不完的设置上。每段渲完就取回，中途断了重跑同一条命令只渲还缺的帧。帧都回来后在本地合成视频：`ffmpeg -framerate 24 -i frames/%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p out.mp4`。

**先预览，满意了再正式渲**：上面的命令加 `--env PREVIEW=1`，就是半分辨率、四分之一采样、Cycles 自动开降噪，帧存到 `renders/<任务名>-preview/`，不会跟正式的帧混。实测每帧快约 9 倍（T4：15.4 秒降到 1.7 秒），计算单元也省这么多。只想看动作，用下面“一次渲完”的写法再加 `-j 4`（每 4 帧渲一帧）。正式渲动画可以加 `--env PERSISTENT_DATA=1`：帧与帧之间不重建场景，画面不变，实测省两成多（更占显存，爆显存就去掉）。

**一次渲完，在实例上合成视频，只取视频**：

```bash
python3 $G/colab_gpu.py run --for 8 --name scene --put scene.blend \
  --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \
  --script $G/jobs/blender.sh -- scene.blend -o '{OUT}/frames/####' -a
```

**任意命令**（ffmpeg、Python…）：`--put` 的文件在 `$IN`，产物写到 `$OUT`：

```bash
python3 $G/colab_gpu.py run --for 8 --name enc --put in.mov \
  --cmd 'source "$LIB/lib.sh"; ffmpeg -i "$IN/in.mov" -c:v "$(video_encoder)" "$OUT/out.mp4"'
```

**规则**：

- 凭据只在环境变量里，绝不打印、写进文件或提交，也不让人把值发进聊天。这 4 个值不传到实例上；实例只拿到工具每分钟送去的短期访问令牌（约 1 小时失效），用来自删和读写 Drive 缓存。
- 默认 `--gpu L4,T4`。不要为渲染或编码选 A100、H100（没有 NVENC 和光追核心）。
- 一个任务最多花 `COLAB_MAX_CU`（默认 50）个计算单元，工具自己把关：上限以内直接跑，不用问人；不要拆成多次 `run` 绕过上限。
- 账号里别的会话的任务（工具提醒“不要动它们”）不 `cancel`，也不在上面跑代码。`sweep --all-mine`（会删掉别的会话正在跑的任务）和 `sweep --everything`（连人在浏览器里开的实例也删）只在人明确要求时用。
- 不自己写保活脚本；不用 `ALLOW_CPU=1` 拿 CPU 渲；不在实例上开 SSH、Web 服务、隧道，不挖矿。
- 回合或会话要结束而任务还在跑：如实告诉人。没有命令跟着时，Colab 约 20 分钟后会收回实例（`reclaim_after`）；按帧段跑的任务之后重跑同一条命令，只渲还缺的帧。

### `SUMMARY` 的字段

`run`、`estimate`、`wait` 不论出什么错（凭据缺失、参数写错、程序自己的异常），最后一行都是 `SUMMARY`。空的字段不出现；完整内容另存在 `out_dir/summary.json`。

| 字段 | 含义 |
| --- | --- |
| `state` | `done` 完成；`running` 任务还在实例上跑；`partial` 到了 `--max-minutes`，已渲的帧都已取回；`budget` 预算不够；`failed` 任务自己报错；`timeout` 不分帧段的任务超时；`error` 工具、网络或参数出错（任务自己已经结束的，另有 `job_state`）；`interrupted-*` 命令被打断 |
| `job_state` | `state` 是 `error` 而任务自己已经结束时，任务的结局（`done`、`failed`…）：任务跑完了，但产物没取全 |
| `next` | 下一步该跑的命令，原样可跑。没有就是没有下一步 |
| `hint` | 一句话说明该怎么处理 |
| `ask_human` | `true` 才需要找人 |
| `kind` | 出问题时用一个词分类：`credentials`、`unconfirmed`、`budget`、`no_gpu`、`job_failed`、`already_running`、`too_big`、`usage`、`infra` |
| `error`、`log_tail` | 工具的报错；任务失败时 `job.log` 的最后几行 |
| `job`、`spec`、`out_dir` | 任务名（`wait`、`cancel` 用它）、用的显卡、产物目录 |
| `outputs`、`outputs_count` | 取回的文件（最多列 10 个）和总数 |
| `frames` | 按帧段跑时：`requested`、`done`、`missing` |
| `projected` | 按帧段跑时的估算：`seconds_per_frame`、`frames_left`、`minutes`、`cu`、`cu_room`（预算还剩）、`fits`、`frames_that_fit` |
| `cu` | 这个任务花掉的计算单元（粗估，准确余额只能在 Colab 网页看） |
| `cleanup` | 每台实例的清理结果，应为 `deleted`；`UNCONFIRMED` 要马上处理 |
| `reclaim_after` | 实例还留着时：没有命令跟着的话，它大约几点起会没掉（被 Colab 当空闲收回；不带 `--for` 开的任务是心跳断了自删的时间）。带时区的 ISO 8601 |

### 遇到什么情况，代理怎么做

| 情况 | 怎么做 |
| --- | --- |
| `kind: credentials`（缺环境变量、`invalid_grant`、`invalid_client`、令牌没有 colaboratory 授权） | **找人**：跑 `next`（`doctor --setup`），把它指出的 SETUP.md 第几步告诉人，请人到云端环境里改（不要让人把值发进聊天），然后停下，不拿 CPU 结果冒充。 |
| `kind: unconfirmed`（`cleanup` 里有 `UNCONFIRMED`） | 马上跑 `next`（`cancel <任务>` 再 `ls`）确认；**告诉人**哪台实例可能还在扣计算单元。 |
| `state: running` | 跑 `next`（`wait`），一直跑到不是 `running`。 |
| `state: partial` | 跑 `next`（同一条命令），接着渲还缺的帧。 |
| `state: budget`，或报错说预计超预算（`kind: budget`） | 降低设置（采样、分辨率、帧数）换个 `--name` 重来；装不进就只渲一部分（`projected.frames_that_fit` 是预算内还能渲的帧数），在回复里说明剩下的要多少计算单元。 |
| `state: error` 且有 `job_state` | 任务自己已经结束，但产物没取全。有 `next`（`wait`）就跑，它会再取一次；没有 `next` 就照 `hint` 做，产物要重跑才有。 |
| `state: failed` 或 `timeout` | 看 `log_tail`（完整日志在 `out_dir/job.log`），改好任务再跑；按帧段跑的已完成帧不重渲。 |
| `kind: no_gpu` | 工具已经换卡、退避重试过了：过几分钟跑 `next`（同一条命令），或在 `--gpu` 里加上 `T4`。 |
| `kind: already_running` | 这个任务之前开的实例还在：跑 `next`（`wait`）接上，不要重跑。 |
| `kind: usage` | 命令写错了：照 `error` 改。 |
| Blender 退出码 12（“找不到 OptiX/CUDA”“在用 CPU 软渲染”） | 开到了 CPU 规格或驱动有问题：换 `--gpu L4,T4` 重跑，不要加 `ALLOW_CPU=1`。 |
| 实例被 Colab 收回（“实例已经不在了”） | 按帧段跑的工具自动换一台接着渲；换不动时跑 `next`（同一条命令）。其他任务重跑一次。`wait` 时才发现实例没了也一样：按帧段跑的 `next` 就是当初的 `run` 命令（只渲还缺的帧），其他任务的 `hint` 里写着当初的命令。 |
| 带 `--for` 的任务出错，`next` 是 `wait` | 实例还留着：照着接上，不要重跑。同一个错连着 3 次后不再给 `next`：照 `hint` 先 `cancel` 再重跑。 |
| 凭据被自动纠正的提醒（多了引号、`&scope=…`） | 照常用，回复里顺带提醒人有空去改。 |
| 产物太大（`kind: too_big`） | 有图片帧时工具自动在实例上合成视频带回。合不了时带 `--for` 的任务实例还留着：照 `hint` 跑 `wait <任务> --get '通配符'` 只取要的，或 `wait <任务> --max-download-mb N` 放宽上限。 |

## 安装和凭据

任何 Claude Code 云端会话都能用，跟会话选了哪个仓库无关，只要它的云端环境满足两点：

1. **环境变量**里有下面 4 个凭据。
2. **能拿到这份代码**：在环境的开机脚本（Setup script）里加一行，每个会话启动时自动装到 `/opt/colab-gpu`：

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

开机脚本读不到环境变量，所以凭据不会进入安装过程；代码里也不含任何凭据。

| 变量 | 内容 |
| --- | --- |
| `COLAB_CLIENT_ID` | 自己 Google Cloud 项目里的 OAuth 客户端 ID（Web 应用类型） |
| `COLAB_CLIENT_SECRET` | 同一个客户端的密钥（`GOCSPX-` 开头） |
| `COLAB_REFRESH_TOKEN` | 授权了 `colaboratory` 和 `drive.file` 的 refresh token（`1//` 开头；不给 `drive.file` 也能用，只是没有 Drive 中转和缓存） |
| `COLAB_QUOTA_PROJECT` | 这个 Google Cloud 项目的 Project ID，作为 `x-goog-user-project` 发出 |
| `COLAB_MAX_CU`（可选，不是机密） | 一个任务最多花多少计算单元，默认 `50`。超过的任务工具拒绝开 |
| `COLAB_CU_RATES`（可选，不是机密） | 改内置的扣费估算，如 `L4=3,T4=1.2`（每小时计算单元） |

常见粘贴错误会自动纠正并提醒（不打印值）：首尾空白或引号、从 OAuth Playground 请求行复制密钥时带上的 `&scope=&grant_type=…`、网址编码。把 `ya29.` 开头的访问令牌当成 refresh token 会直接报错说明。

### 一次性设置（人做，约 15 分钟）

按 [SETUP.md](SETUP.md)（英文 [SETUP.en.md](SETUP.en.md)）一步步做：新建 Google Cloud 项目、启用 Colab API 和 Google Drive API、发布 OAuth 应用、建客户端、在 OAuth Playground 换出 refresh token、填进云端环境。做的过程中随时可以运行 `python3 /opt/colab-gpu/colab_gpu.py doctor --setup`：它检查做到了哪一步，卡住时指出是第几步、怎么改，不显示任何凭据。

撤销：到 [Google 账号 → 第三方应用和服务](https://myaccount.google.com/connections) 删掉这个应用的连接，所有令牌立即失效。

## 参考

### 命令

```bash
python3 $G/colab_gpu.py                      # 打印代理速查
python3 $G/colab_gpu.py run --for 8 …        # 开实例 → 上传 → 跑 → 取回 → 删实例；最多跟 8 分钟
python3 $G/colab_gpu.py wait [任务] --for 8  # 接上在跑的任务：看进度、取产物、结束后删实例（新会话里也行）
python3 $G/colab_gpu.py cancel 任务          # 不要了：马上删实例（必须写任务名）
python3 $G/colab_gpu.py ls [--json]          # 账号下的实例和任务进度（--json 每个实例一行 JSON）
python3 $G/colab_gpu.py estimate …           # 只试渲几帧报预计用量，不正式渲（参数同 run，要 --frames）
python3 $G/colab_gpu.py doctor [--setup]     # 凭据、订阅档位、能用哪些卡、遗留实例；--setup 查一次性设置
python3 $G/colab_gpu.py sweep                # 删掉本工具遗留的过期实例（run 开始前也会自动做）
```

每个命令加 `-h` 看全部参数。

`run` 做的事：清理过期遗留实例 → 超过 5 MB 的 `--put` 先传到 Google Drive（这时还没开实例，不扣单元）→ 按 `--gpu` 顺序申请（拿不到就换下一个；都拿不到就退避重试，最多 `--wait-gpu 30` 分钟，且不超过 `--for`）→ 把其余要上传的文件打成一个包传到实例，在实例上解开并启动任务（先从 Drive 把大文件拉进 `$IN`）→ 看进度（刚开始每 2 秒一次，渐渐放慢到 5 秒）、每分钟发一次心跳、每 4 分钟经 MCP 在实例上跑一次 `pass`（免得 Colab 当实例空闲收回）→ 取回 `$OUT` 下的文件（8 个同时取；一次要取 64 个以上时，先在实例上打成一个 tar）→ 销毁实例并确认已删 → 删掉 Drive 上的临时文件。

### `run` 常用参数

| 参数 | 含义 |
| --- | --- |
| `--for 8` | 最多跟 8 分钟就返回（从命令开始算）；任务在实例上接着跑，`next` 是接上它的 `wait`。不写：一直跟到任务结束，要放后台跑，被打断会删实例。上传不受它限制：走不了 Drive 的大文件预计传不完时，不开实例就报错说明 |
| `--name` | 任务名，用在产物文件夹名里 |
| `--gpu L4,T4` | 按顺序试的显卡。显存不够才用 `G4` |
| `--put 本地[:实例上的路径]` | 上传文件或目录到 `$IN` 下，可多次；超过 5 MB 自动先走 Drive |
| `--script 脚本 -- 参数…` | 在实例上用 bash 跑的脚本，`--` 之后的参数传给它 |
| `--cmd '一行 bash'` | 代替 `--script`，在任务目录里执行 |
| `--env K=V` | 传给任务的环境变量，可多次 |
| `--get 通配符` | 只取回 `$OUT` 下匹配的文件，可多次 |
| `--to 目录` | 产物存到哪 |
| `--frames 1-2400`、`--frame-files 'frames/####.png'` | 按帧段跑；帧文件长什么样（本地已有的帧算完成） |
| `--max-cu N`、`--fill-budget` | 这个任务的预算（大于 0，不能超过 `COLAB_MAX_CU`）；预计超预算也照渲，渲到预算用完 |
| `--max-minutes 100` | 任务最长分钟数（最多 690），到点停 |
| `--drive` | 产物另传一份到 Google Drive「Claude 渲染」文件夹并返回链接（任务由哪条命令收尾就由哪条传，`wait` 也会） |
| `--high-mem`、`--segment-minutes 10`、`--keep-minutes 30`、`--grace-minutes 10`、`--max-download-mb 3000`、`--fps 24`、`--drive-put-mb 5`、`--no-drive-cache`、`--wait-gpu 30`、`--parallel`、`--no-sweep`、`--detach` | 见 `run -h` |

产物默认存到 `/mnt/project-files/renders/<时间>-<任务名>/`（Claude 项目线程里有这个共享目录），没有的话存到当前目录下的 `tmp/colab/<时间>-<任务名>/`；用 `--frames` 时目录名不带时间（`renders/<任务名>/`），重跑同一个任务会接着用它。

### 任务脚本能用的东西

变量：`$JOB`（任务目录）、`$IN`（`--put` 的文件）、`$OUT`（产物）、`$LIB`（本仓库 `jobs/` 下的辅助脚本），按帧段跑时还有 `$FRAME_START`、`$FRAME_END`。命令里的 `{START}` `{END}` 会换成每段的首尾帧。

`jobs/blender.sh`：`--` 之后的参数原样给 Blender（接在 `-b` 后面），其中 `{IN}`、`{OUT}` 换成输入、输出目录，工作目录是 `$IN`。

- 它总是先跑一个 GPU 设置脚本：打开 OptiX，没有就 CUDA，并让之后新建或载入的每个场景都用 GPU 渲（`--factory-startup`、脚本建的场景也算），日志里有 `GPU_RENDER 场景 CYCLES GPU OPTIX`。
- EEVEE 和 Workbench 走 OpenGL。Colab 的镜像只给 EGL 登记了 Mesa，无头 Blender 会落到 CPU 软渲染（llvmpipe，1080p 一帧要 2–4 分钟），所以 `blender_bin` 会写一个 `/usr/share/glvnd/egl_vendor.d/10_nvidia.json` 指向驱动的 `libEGL_nvidia.so.0`，日志里看到 `GPU_RENDERER NVIDIA Corporation | NVIDIA L4/PCIe/SSE2` 就对了。
- 找不到 GPU（没有 OptiX/CUDA，或 EEVEE 渲完第一帧发现还在 llvmpipe 上）时 Blender 以退出码 12 停下，不会悄悄用 CPU 渲。确实要用 CPU，加 `--env ALLOW_CPU=1`。
- 任务自己的脚本调用 `bpy.ops.wm.read_factory_settings()` 会把 Cycles 的设备设置一起清掉，场景还写着 GPU，实际却在 CPU 上渲。GPU 设置脚本会在载入后和每次渲染前把设备重新打开（日志里有 `GPU_SETUP again`）。
- `$OUT` 里已有的帧不重渲（同一段重试时有用），要覆盖加 `--env BLENDER_OVERWRITE=1`。
- `--env PREVIEW=1`：预览档。每个场景的分辨率百分比减半、采样降到四分之一（Cycles 最少 8、EEVEE 最少 4），Cycles 没开降噪的自动开，并带上 `PERSISTENT_DATA`。任务脚本之后自己设的采样和分辨率，在下一次渲染前同样按比例缩一次。按帧段跑时帧存到 `<任务名>-preview`；预览帧和正式帧不能进同一个目录，工具会拒绝。
- `--env PERSISTENT_DATA=1`：Blender 的“保留渲染数据”，帧与帧之间不重建几何和贴图，画面不变。
- `--env 'ENCODE=<$OUT 下的图片规则>:<帧率>:<文件名.mp4>'`：渲完在实例上合成视频（按帧段跑时不合成，帧都取回后在本地合）。
- Blender 取官方版本并校验 sha256，默认 5.1.2，`--env BLENDER_VERSION=…` 可改。

`jobs/lib.sh`（任务脚本里 `source "$LIB/lib.sh"`）：

| 函数 | 作用 |
| --- | --- |
| `blender_bin` | 装好 Blender，打印可执行文件路径 |
| `video_encoder` | 打印 `h264_nvenc` 或 `libx264`（NVENC 真能用才选它） |
| `encode_frames <图片规则> <帧率> <输出.mp4>` | 把帧合成网页可用的 H.264 |
| `cjk_fonts` | 装中文字体（`fonts-noto-cjk`、`fonts-wqy-zenhei`），有缓存就从 Drive 拉 |
| `nvidia_egl` | 让 EGL 用 NVIDIA 驱动（`blender_bin` 已调用） |
| `shader_cache_on`、`shader_cache_save` | 着色器缓存：Blender 前后各调一次（`blender.sh` 已调用） |
| `drive_cache_get 名字 目标 [sha256]`、`drive_cache_put 名字 文件` | 把大的公开下载存进 Drive 缓存，下一台实例直接取 |

用脚本程序化建模再渲（脚本目录整个传上去，大的话自动走 Drive）：

```bash
python3 $G/colab_gpu.py run --for 8 --name film --put tools/my-film:my-film \
  --cmd 'source "$LIB/lib.sh" && cjk_fonts && bash "$LIB/blender.sh" --factory-startup --python-exit-code 11 -P my-film/render.py -- --out "$OUT/frames"' \
  --get 'frames/*'
```

第一次用某个账号或某种卡，可以跑体检：`python3 $G/colab_gpu.py run --for 8 --name probe --script $G/jobs/probe.sh`。它测 NVENC、Cycles 用 OptiX 和用 CPU 各要多久，以及 EEVEE 无头渲染用的是显卡还是 CPU 软渲染，结果在 `probe.txt`。

### 计算单元上限和估算

Colab 接口不给余额，也不给扣费速率，只能粗估：工具内置每小时 T4 约 1.8、L4 约 4.8、G4 约 8.7、A100 约 11、H100 约 15 计算单元（社区实测往高取整，`COLAB_CU_RATES` 可改）。每个任务的预算是 `--max-cu`，默认等于 `COLAB_MAX_CU`，不能超过它。

- 工具按所选显卡的速率把剩下的预算换成时间上限，到点停下。
- 按帧段跑时，第一段的帧取回后就按帧文件的时间间隔算出每帧秒数，估算剩下的帧（`SUMMARY` 的 `projected`）。有 `--frame-files` 时只看它匹配的文件，一帧另写几个文件（通道、预览）也不会算错。只算渲染本身，不算开机、装 Blender 和编译着色器，所以是剩下至少要花的量，不会误停。它超过剩下的预算就马上停，`state` 是 `budget`；加 `--fill-budget` 则照渲到预算用完。看不到帧文件的时间，或者没写 `--frame-files` 而文件数跟帧数对不上时，用第二段的实际速度估。
- 测得的速度记在输出目录的 `.colab-gpu.json` 里，花费也记在那里（实例是看着删掉或收回的，算到那一刻；没人跟着时没掉的，算到最后一次看到它之后 30 分钟）：重跑算同一份预算，预计超预算时不开实例就拒绝。命令或上传的文件变了，测得的速度作废。
- `estimate` 是只估不渲的版本：参数跟 `run` 一样，从剩余帧中间试渲 `--sample 3` 帧，报每帧秒数、开机准备时间、预计分钟数和计算单元；装得进时 `next` 就是接下来的 `run` 命令。它要单独开一台实例，所以平时直接 `run` 就行，想先看数字再决定才用它。它也能带 `--for 8` 在前台跑：没跑完就返回 `running`，照 `next` 跑 `wait`，估算结果由收尾的那条 `wait` 报出。

L4 比 T4 快，每帧花的计算单元也更少（见 [实测](docs/measurements.md)）。`--gpu L4,T4` 拿不到 L4 时会用 T4；预计要跑一个多小时的动画可以先只给 `--gpu L4`，还拿不到再加 T4。

### 长任务：按帧段跑、`--for`、保活

- **按帧段跑**：实例上的看门程序一段一段跑：第一段 5 帧量出速度，之后每段约 `--segment-minutes 10` 分钟；同一台实例连着跑，段与段之间不等待。每段完成就取回本地并记账；还在渲的那一段的帧先不取（文件可能只写了一半）；某段报错会重试一次。再跑同一条命令只渲还缺的帧。
- **`--for` 和 `wait`**：带 `--for` 的 `run` 启动任务后跟着它，到时间就返回 `running`，任务在实例上接着跑，不需要这条命令活着；`next` 里的 `wait` 接上它，看进度、取回产物，任务结束就删实例。`wait` 被打断不会删实例，再 `wait` 一次就行。这台机器只记着一个在跑的任务时，`wait` 可以不写任务名；项目共享的 `renders/` 里别的线程开的任务，要写出任务名才接；别的会话的任务它不会去接。`wait` 也认 `--get` 和 `--max-download-mb`（只对这一次取回生效）。`wait --for` 看一眼不带 `--for` 开的任务不会删它的实例，但那种任务靠心跳活着，要接连跑 `next`。`cancel` 必须写任务名；实例已经不在了也算成功。
- **不让 Colab 当成空闲收回**：Colab 会收回约 25 分钟里没有经 Colab 跑过代码的实例，不管显卡忙不忙。文件上传下载不算，实例自己在内核里跑代码也不算，经 Colab MCP 跑的代码才算。所以 `run`、`wait`、`estimate` 跟着任务时，每 4 分钟经 MCP 在**这个任务自己的实例**上跑一次 `pass`，取回大文件期间也不停；不会碰账号里别的实例。**不要自己另写保活脚本。** 代价是：没有命令跟着时没人能保活，约 20 分钟后实例就被收回（`SUMMARY` 的 `reclaim_after`）。所以一个回合里要接连跑 `next`；会话结束后被收回的，按帧段跑的任务重跑同一条命令接着渲，其他任务重跑。
- **任务结束没人取**：产物在实例上留 `--keep-minutes 30` 分钟，没人来就自删。
- **出错先抢救**：不带 `--for` 的任务在调度出错（实例无响应、网络断太久）时，先让任务停下，用约 90 秒把 `$OUT` 里已渲好的帧取回，再删实例；最后一帧可能没写完，丢掉重渲。带 `--for` 的任务出错时实例不删、任务接着跑，`next` 是 `wait`：照着接上，不要重跑，否则会多开一台；同一个错连着 3 次就不再给 `next`，`hint` 会说先 `cancel` 再重跑。任务已经结束但产物没取全时 `state` 是 `error`（不是 `done`），`job_state` 是任务的结局。
- **被收回自动换一台**：Colab 中途收回实例时，按帧段跑的任务会自动换一台接着渲剩下的（最多两次）；那时帧都已经取回就直接算完成。
- **产物太大**：超过 `--max-download-mb` 时，把最多的一组图片帧在实例上合成 H.264 视频（能用 NVENC 就用）带回，帧留在实例上；按帧段跑的任务不受影响（帧随段取回）。
- **不带 `--for` 的老用法**：`run` 一直跟到任务结束（要用后台命令跑，Claude 云端的后台命令最长 2 小时、回合结束会被停）；`--max-minutes` 加开机和上传超过 110 分钟时自动改成跟 100 分钟就返回。`run --detach` 启动后马上返回。

### Drive 中转和缓存

直接往实例传文件很慢（实测约 0.2 MB/秒），往 Google Drive 传很快（实测约 16 MB/秒），实例从 Drive 拉也很快。所以只要令牌有 `drive.file` 授权、项目启用了 Drive API，就自动这样做，不用加参数：

- **大文件绕道 Drive**：`--put` 的一项（文件，或整个目录的总大小）超过 5 MB，就在开实例之前用断点续传传到 Drive 的 `colab-gpu/tmp/` 下（目录先打成一个 tar），核对 Drive 算出的 sha256。实例开好后，任务开始前从 Drive 拉进 `$IN`（用心跳送来的短期访问令牌），再核对一遍大小和 sha256，所以 `$IN` 里看到的跟直传一样。任务结束（不论成败）就删掉这批临时文件；调度脚本被强杀留下的，下次 `run` 或 `sweep` 按名字里的截止时间清掉。拉取失败时任务以退出码 97 结束，`job.log` 里有原因，可以加 `--drive-put-mb 0` 改走直传重跑。
- **冷启动缓存**：解 blender.org 的 `.tar.xz` 是开机准备里最慢的一步（T4 上 43 秒里占 31 秒）。所以第一台实例按 blender.org 公布的 sha256 校验、解开之后，会把解好的目录压成 `.tar.zst` 存进 Drive `colab-gpu/cache/`；之后的实例边下边解，T4 上 12–16 秒。这份快装包的名字里带着 blender.org 那个 sha256 的前 16 位（每次开机仍然先向 blender.org 取这个值），内容按 Drive 记录的 sha256 校验；它不再对着 blender.org 的校验值逐字节核对，信任的是你自己 Drive 里本工具存的文件，不放心就加 `--env BLENDER_FAST_CACHE=0` 回到每次解 `.tar.xz`。实例上没有 `zstandard` 模块时也走老路：先找缓存里的 `.tar.xz`，照样按 blender.org 的 sha256 校验，对不上的不用；OptiX 降噪要的 `nvoptix.bin` 先找按驱动版本命名的缓存，省掉约 400 MB 的驱动下载；`cjk_fonts` 先找缓存里的字体包。缓存里没有就照旧从公开地址下载或 `apt-get`，再由实例在后台存一份进 Drive，所以第一次跑和原来一样，之后的开机都快。缓存大约占 600 MB Drive 空间（以前版本存的 `.tar.xz` 不再用到，可以删掉，省 400 MB），换 Blender 版本或驱动版本会多存一份。要清就直接在 Drive 里删 `colab-gpu/cache/` 下的文件，下次会自动重建。
- **着色器缓存**：EEVEE 第一次用一个材质时要经显卡驱动编译着色器，完整场景在 L4 上约 7 分钟、T4 上约 13 分钟。驱动会把编译好的着色器存在磁盘上，`jobs/blender.sh` 在 Blender 启动前从 Drive 取回上次存的那份（按显卡型号、驱动版本、Blender 版本分开），渲完后如果多了 1 MB 以上就存回去（超过 2 GB 不存）。`--env NV_SHADER_CACHE=0` 关掉。
- **Drive 不可用就退回老路**：没授权 `drive.file`、没启用 Drive API、Drive 出错，都会在日志里提醒一句，然后大文件直传实例（按 8 MB 一块分段发，任何一块出错就整个文件重传，最多 4 次，传完核对大小），实例照旧从公开地址下载。任务照常跑完，不用来问人。

`drive.file` 授权只能看到本工具自己建的文件，碰不到 Drive 里别的东西。`doctor` 会报告 Drive 是否可用和缓存里有什么。

### 防止白烧算力的保险

1. 不带 `--for` 的任务，正常结束、任务报错、超时、调度脚本自己出错或收到 SIGTERM / SIGINT / SIGHUP：调度脚本在 `finally` 里删实例，并查到 404 才算删掉。
2. 带 `--for`（或 `--detach`）的任务：任务结束、产物取回后由 `run` 或 `wait` 删实例；命令被打断或出错时不删，任务接着跑，由下面 3、4 兜底。
3. 没人管时实例自己删：不带 `--for` 时看门程序 10 分钟（`--grace-minutes`）收不到心跳，就杀掉任务、删掉自己；带 `--for` 时任务结束后 `--keep-minutes` 分钟没人来取，也删掉自己（在那之前 Colab 多半已经把它当空闲收回了）。自删先走实例本机的运行时管理服务（不要令牌，3 秒内实例就从接口消失），不行再用调度脚本每分钟送来的短期访问令牌调接口删；一直重试，不会中途放弃。看门程序自己崩了也不会就此不管：任务接着跑到硬截止时间，然后停掉任务、删掉实例。
4. 无论如何：实例 id 里写着截止时间（`claude-d<分钟>-xxxxxx`），超过就由看门程序自删；下次任何 `run` 或 `sweep` 也会删掉过期的（`SUMMARY` 的 `swept` 列出清理了哪些）。不碰人自己在浏览器里开的实例（除非 `sweep --everything`），也不碰本工具开的、还没过期的别的任务（除非 `sweep --all-mine`）。
5. 计算单元上限：每个任务的预算换成时间上限，到点停；按帧段跑时预计超预算就提前停。

### 坑

- Colab 挂了显卡驱动的库，但没有 `/usr/share/nvidia/nvoptix.bin`，用 OptiX 降噪会报 `Failed to create OptiX denoiser`。`blender_bin` 会先找 Drive 缓存，没有就按驱动版本从 download.nvidia.com 取官方驱动包，解出这个文件放好并存进缓存。
- 日志里的 `EGL Error (0x3009): EGL_BAD_MATCH` 本身无害，但它出现时 OpenGL 多半落在了 Mesa（llvmpipe）上：EEVEE 会以退出码 12 停下，看 `blender_bin` 的 EGL 提示。
- Drive 中转、缓存和 `--drive` 都要在同一个 Google Cloud 项目里启用 Google Drive API（没启用时 Drive 返回 `SERVICE_DISABLED`：中转和缓存自动退回老路，`--drive` 跳过，产物仍在本地）。
- 同一种卡同时只能开一台：账号里已有一台 L4 在跑时，再申请 L4 会报 `TOO_MANY_ACTIVE_RUNTIMES`，工具会换 `--gpu` 里的下一种。
- 遵守 [Colab 条款](https://research.google.com/colaboratory/faq.html)：不在实例上开 SSH、Web 服务、隧道，不挖矿。

## 实测

真机上量到的速度、用量和各种细节在 [docs/measurements.md](docs/measurements.md)。几个常用的数：L4 申请到就绪 5–38 秒（12 核、52 GB 内存；T4 只有 2 核、12 GB）；有缓存时装好 Blender 约 15 秒（T4；没有快装包时约 41 秒）；1080p、16 采样的 EEVEE 在 L4 上每帧约 3.7 秒、T4 约 13 秒；往实例的每个请求 0.1–1 秒开销（各天不一样）。

## 开发和测试

```bash
python3 tests/parallel.py                   # 全部测试，并行跑，约 1 分钟
python3 tests/parallel.py Frames            # 只跑名字里带 Frames 的
python3 -m unittest discover -s tests -v    # 同一套测试逐个跑，约 7 分钟
```

不需要任何凭据，也不连 Google：`tests/mock_colab.py` 按公开的接口文档模拟 Colab API、MCP、实例文件接口、实例本机的 unassign 服务、Google Drive 和 Google 令牌接口，“实例”就是本机进程。每次推送和拉取请求都会由 GitHub Actions（`.github/workflows/test.yml`）用 `tests/parallel.py` 跑一遍。并行时失败的测试会单独再跑一次才算数，重跑过的会列在最后的 `retried` 里。

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_colab_gpu.py` | 每条退出路径都把实例还回去：正常、报错、超时、被杀、换卡、清理、凭据错误、Drive 中转 |
| `tests/test_unattended.py` | 没人看着也能跑完：预算、帧段、重跑只渲缺的帧、`--detach` 和 `wait`、被收回后换一台、`estimate` |
| `tests/test_agent_speed.py` | 代理的开销：开任务的请求数、任务结束多久被发现、`--for` 和 `next`、`run` 自带的估算、`SUMMARY` 的长短 |
| `tests/test_review_fixes.py` | 2026-12-13 代码审查 18 条问题的回归测试 |
| `tests/test_review_1215.py` | 2026-12-15 代码审查 20 条问题的回归测试 |
| `tests/test_keepalive.py` | 保活：模拟的 Colab 会收回没经 MCP 跑过代码的实例 |
| `tests/test_report_fixes.py` | EEVEE 使用报告的修复：打包取回、EGL、着色器缓存 |
| `tests/test_setup.py` | `doctor --setup` 能查出的每一步问题，且不打印凭据 |
| `tests/test_lib_sh.py` | `jobs/lib.sh`：Blender 校验、Drive 缓存和快装包、预览档、没有 GPU 时以退出码 12 停下 |
| `tests/test_preview.py` | 预览帧和正式帧各存各的目录，互不冒充 |

## 许可

[MIT](LICENSE)。
