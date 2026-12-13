# colab-gpu：在 Claude 云端借 Colab 显卡

Claude Code 云端会话没有显卡。这个工具用 Google 官方的 [Colab API](https://developers.google.com/colab/api/reference/rest)（`colaboratory.googleapis.com`，v1beta）和它的 [MCP 端点](https://developers.google.com/colab/api/reference/mcp)，按需开一台 Colab GPU 实例，跑完 Blender / ffmpeg 任务，取回产物，**然后一定销毁实例**。只用 Python 标准库，不装依赖。

用的是 Colab 付费档（Colab Pro，或 Google AI Pro 等附带 Colab 计算单元的会员）里的计算单元。实例开着就扣单元，所以一次任务开一台，用完就删。

## 在哪都能用

任何 Claude Code 云端会话都能用，跟会话选了哪个仓库无关，只要它的云端环境满足两点：

1. **环境变量**里有下面 4 个凭据。
2. **能拿到这份代码**：在环境的开机脚本（Setup script）里加一行，每个会话启动时自动装到 `/opt/colab-gpu`：

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

   没有开机脚本时，代理自己 `git clone` 到 `/tmp/colab-gpu` 也行。

开机脚本读不到环境变量，所以凭据不会进入安装过程；代码里也不含任何凭据。

## 环境变量（人在云端环境里填，代理只读不打印）

| 变量 | 内容 |
| --- | --- |
| `COLAB_CLIENT_ID` | 自己 Google Cloud 项目里的 OAuth 客户端 ID（Web 应用类型） |
| `COLAB_CLIENT_SECRET` | 同一个客户端的密钥（`GOCSPX-` 开头） |
| `COLAB_REFRESH_TOKEN` | 授权了 `colaboratory` 和 `drive.file` 的 refresh token（`1//` 开头；不给 `drive.file` 也能用，只是没有 Drive 中转和缓存） |
| `COLAB_QUOTA_PROJECT` | 这个 Google Cloud 项目的 Project ID，作为 `x-goog-user-project` 发出 |

常见粘贴错误会自动纠正并提醒（不打印值）：首尾空白或引号、从 OAuth Playground 请求行复制密钥时带上的 `&scope=&grant_type=…`、网址编码。把 `ya29.` 开头的访问令牌当成 refresh token 会直接报错说明。

两个可选的变量不是机密，按需填：

| 变量 | 内容 |
| --- | --- |
| `COLAB_MAX_CU` | 一个任务最多花多少计算单元，默认 `50`。上限以内代理自己跑，不用问人；超过的任务工具拒绝开。 |
| `COLAB_CU_RATES` | 改内置的扣费估算，如 `L4=3,T4=1.2`（每小时计算单元）。 |

### 一次性设置（人做，约 15 分钟）

1. 在 [Google Cloud 控制台](https://console.cloud.google.com/) 新建一个项目，记下 Project ID。
2. 在这个项目里启用 [Colab API](https://console.cloud.google.com/apis/library/colaboratory.googleapis.com) 和 [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com)（Drive 用来中转大文件、缓存下载和另存产物；不启用也能跑，只是慢）。
3. Google Auth Platform → 品牌：填应用名、支持邮箱、应用首页、隐私政策链接和授权网域（不填的话「发布应用」按钮是灰的）。
4. 受众群体：用户类型选「外部」，把自己加为测试用户，然后**发布为正式版**。留在「测试」状态的话，refresh token 7 天就失效。品牌验证没通过不影响自己用（授权时会看到「未经验证」提示，点「高级 → 继续」）。
5. 客户端：新建「Web 应用」类型的 OAuth 客户端，已获授权的重定向 URI 填 `https://developers.google.com/oauthplayground`，记下客户端 ID 和密钥。
6. 打开 [OAuth Playground](https://developers.google.com/oauthplayground)，右上角齿轮里勾「Use your own OAuth credentials」，填上一步的 ID 和密钥；scope 填 `https://www.googleapis.com/auth/colaboratory https://www.googleapis.com/auth/drive.file`，授权后换出 refresh token。**结果页不要截图或发进聊天**，里面有明文密钥和令牌。
7. 把 4 个值填进 Claude 云端环境的环境变量，并在开机脚本里加上面那一行。新开的会话才生效。

撤销：到 [Google 账号 → 第三方应用和服务](https://myaccount.google.com/connections) 删掉这个应用的连接，所有令牌立即失效。

## 用法

下面的 `G` 指代码所在目录（装了开机脚本就是 `/opt/colab-gpu`）。命令在要处理的仓库里运行，`--put`、`--script` 的本地路径相对当前目录。

```bash
G=/opt/colab-gpu
python3 $G/colab_gpu.py doctor      # 凭据、订阅档位、能用哪些卡、有没有遗留实例
python3 $G/colab_gpu.py run --name probe --gpu L4,T4 --script $G/jobs/probe.sh   # 第一次用先体检
python3 $G/colab_gpu.py estimate …  # 试渲几帧，报预计分钟数和计算单元
python3 $G/colab_gpu.py run …       # 开实例 → 上传 → 跑 → 取回 → 删实例
python3 $G/colab_gpu.py run --detach …   # 启动后马上返回，任务在实例上接着跑
python3 $G/colab_gpu.py wait [任务]  # 接上在跑的任务：看进度、取产物、结束后删实例（新会话里也行）
python3 $G/colab_gpu.py cancel [任务]  # 不要了：马上删实例
python3 $G/colab_gpu.py ls          # 列出账号下的实例和任务进度
python3 $G/colab_gpu.py sweep       # 删掉本工具遗留的过期实例
```

`run` 的流程：清理过期遗留实例 → 超过 5 MB 的 `--put` 先传到 Google Drive（这时还没开实例，不扣单元）→ 按 `--gpu` 顺序申请（拿不到就换下一个；都拿不到就退避重试，最多 `--wait-gpu 30` 分钟）→ 上传其余 `--put` 的文件到实例的 `$IN`，`jobs/` 下的辅助脚本到 `$LIB` → 在实例上后台启动任务（先从 Drive 把大文件拉进 `$IN`） → 每 15 秒看一次进度、每分钟发一次心跳 → 取回 `$OUT` 下的文件 → 销毁实例并确认已删 → 删掉 Drive 上的临时文件（脱离模式下由 `wait` 在任务结束时删）。最后一行 `SUMMARY {...}` 是给代理读的结果：`state` 为 `done` 就成了；`cleanup` 里每个实例都应为 `deleted`；`next` 写着下一步该跑的命令（如果有）。

`SUMMARY` 的 `state`：`done` 完成；`running` 任务还在实例上跑（脱离模式），按 `next` 用 `wait` 接上；`partial` 按帧段跑到 `--max-minutes` 停了，已完成的帧都已取回，同一条命令再跑一次接着渲；`budget` 到了计算单元预算；`failed` 任务报错（看产物目录的 `job.log`）；`timeout` 不分帧段的任务超时；`error` 调度出错（已抢救回能取的产物）。

产物默认存到 `/mnt/project-files/renders/<时间>-<任务名>/`（Claude 项目线程里有这个共享目录），没有的话存到当前目录下的 `tmp/colab/<时间>-<任务名>/`；用 `--frames` 时目录名不带时间（`renders/<任务名>/`），重跑同一个任务会接着用它。`--to` 指定目录，`--drive` 另传一份到 Google Drive「Claude 渲染」文件夹并返回链接。

常用参数：`--gpu L4,T4`（按顺序试）、`--high-mem`、`--put 本地[:实例上的路径]`（可多次）、`--script 脚本` 或 `--cmd '一行 bash'`、`--env K=V`、`--get 通配符`（只取部分产物）、`--max-minutes 100`（0–690）、`--max-cu N`、`--grace-minutes 10`（最多 45）、`--keep-minutes 30`、`--max-download-mb 3000`、`--fps 24`、`--drive-put-mb 5`（`--put` 的一项超过这么大就走 Drive，0 = 一律直传实例）、`--no-drive-cache`。`--` 之后的参数传给任务脚本。

### Drive 中转和缓存

直接往实例传文件很慢（实测约 0.2 MB/秒），往 Google Drive 传很快（实测约 16 MB/秒），实例从 Drive 拉也很快。所以只要令牌有 `drive.file` 授权、项目启用了 Drive API，就自动这样做，不用加参数：

- **大文件绕道 Drive**：`--put` 的一项（文件，或整个目录的总大小）超过 5 MB，就在开实例之前用断点续传传到 Drive 的 `colab-gpu/tmp/` 下（目录先打成一个 tar），核对 Drive 算出的 sha256。实例开好后，任务开始前从 Drive 拉进 `$IN`（用心跳送来的短期访问令牌），再核对一遍大小和 sha256，所以 `$IN` 里看到的跟直传一样。任务结束（不论成败）就删掉这批临时文件（脱离模式下由 `wait` 在任务结束时删）；调度脚本被强杀留下的，下次 `run` 或 `sweep` 按名字里的截止时间清掉。拉取失败时任务以退出码 97 结束，`job.log` 里有原因，可以加 `--drive-put-mb 0` 改走直传重跑。
- **冷启动缓存**：`blender_bin` 先找 Drive `colab-gpu/cache/` 里的 Blender 压缩包，照样按 blender.org 公布的 sha256 校验，对不上的不用；`optix_denoiser_weights` 先找按驱动版本命名的 `nvoptix-<版本>.bin`，省掉约 400 MB 的驱动下载；`cjk_fonts` 装中文字体（`fonts-noto-cjk`、`fonts-wqy-zenhei`），先找缓存里的字体包。缓存里没有就照旧从公开地址下载或 `apt-get`，再由实例在后台存一份进 Drive，所以第一次跑和原来一样，之后的开机都快。缓存大约占 600 MB Drive 空间（Blender 5.1.2 压缩包 396 MB、nvoptix.bin 61 MB、字体包 110 MB），换 Blender 版本或驱动版本会多存一份；要清就直接在 Drive 里删 `colab-gpu/cache/` 下的文件，下次会自动重建。
- **Drive 不可用就退回老路**：没授权 `drive.file`、没启用 Drive API、Drive 出错，都会在日志里提醒一句，然后大文件直传实例（按 8 MB 一块分段发，任何一块出错就整个文件重传，最多 4 次，传完核对大小），实例照旧从公开地址下载。任务照常跑完，不用来问人。

`drive.file` 授权只能看到本工具自己建的文件，碰不到 Drive 里别的东西。`doctor` 会报告 Drive 是否可用和缓存里有什么。取回成品走实例自己的文件接口，本来就快。

### 计算单元上限

Colab 接口不给余额，也不给扣费速率，只能粗估：工具内置每小时 T4 约 1.8、L4 约 4.8、G4 约 8.7、A100 约 11、H100 约 15 计算单元（社区实测往高取整，`COLAB_CU_RATES` 可改）。每个任务的预算是 `--max-cu`，默认等于 `COLAB_MAX_CU`（默认 50），不能超过它。工具按所选显卡的速率把剩下的预算换成时间上限，到点停下；有测得的速度（`estimate` 或这个任务之前跑过的帧段）时，预计超过预算就直接拒绝开实例。按帧段跑的任务，花费记在输出目录的 `.colab-gpu.json` 里，重跑也算同一份预算。`SUMMARY` 里的 `cu` 是这个估算，准确余额只能在 Colab 网页看。

### 长任务：按帧段跑、脱离、接上

- **按帧段跑**：`--frames 1-2400`，命令里写 `{START}` `{END}`（换成每段的首尾帧；脚本也能读 `$FRAME_START` `$FRAME_END`）。实例上的看门程序一段一段跑：第一段 5 帧量出速度，之后每段约 `--segment-minutes 10` 分钟；同一台实例连着跑，不会每段重新开机。每段完成就取回本地并记账；某段报错会重试一次。`--frame-files 'frames/####.png'` 告诉工具帧文件长什么样：本地已有的帧算完成。再跑同一条命令只渲还缺的帧。
- **出错先抢救**：调度出错（实例无响应、网络断太久）时，先让任务停下，用约 90 秒把 `$OUT` 里已渲好的帧取回，再删实例；最后一帧可能没写完，丢掉重渲。Colab 中途收回实例时，按帧段跑的任务会自动换一台接着渲剩下的（最多两次）。
- **脱离模式**：`run --detach` 启动后马上返回；`--max-minutes` 超过 110 时自动用脱离模式（跟到 `--for 100` 分钟就返回 `running`）。脱离的任务不需要心跳，调度脚本停了、会话结束了都接着跑；跑完把产物在实例上留 `--keep-minutes 30` 分钟等人取，没人来就自删。`wait [任务]` 接上：看进度、取回产物、跑完删实例；`wait` 被打断不会删实例，再 `wait` 一次就行。账号里只有一个任务时可以不写任务名。
- **估算**：`estimate` 参数跟 `run` 一样，加 `--frames`，从剩余帧中间试渲 `--sample 3` 帧，报每帧秒数、开机准备时间、预计分钟数和计算单元，并告诉你能不能装进上限；试渲的帧算完成。`SUMMARY` 的 `next` 就是接下来该跑的 `run` 命令。
- **产物太大**：超过 `--max-download-mb` 时，把最多的一组图片帧在实例上合成 H.264 视频（能用 NVENC 就用）带回，帧留在实例上；按帧段跑的任务不受影响（帧随段取回）。按帧段跑时视频等帧都回来后在本地合成（`ffmpeg -framerate 24 -i frames/%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p out.mp4`）。

### 例子

渲一个 .blend 的动画，按帧段跑（`{OUT}`、`{IN}` 换成实例上的输出、输入目录）：

```bash
python3 $G/colab_gpu.py estimate --name scene --gpu L4,T4 --put scene.blend --frames 1-2400 \
  --frame-files 'frames/####.png' --script $G/jobs/blender.sh -- \
  scene.blend -o '{OUT}/frames/####' -s '{START}' -e '{END}' -a
# 按 SUMMARY 的 next 把 estimate 换成 run；可以加 --detach，之后 wait
```

短任务一次渲完并在实例上合成视频：

```bash
python3 $G/colab_gpu.py run --name scene --gpu L4,T4 --put scene.blend \
  --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \
  --script $G/jobs/blender.sh -- scene.blend -o {OUT}/frames/#### -a
```

用脚本程序化建模再渲（脚本目录整个传上去，大的话自动走 Drive；中文字体用 `cjk_fonts` 装，有缓存就从 Drive 拉）：

```bash
python3 $G/colab_gpu.py run --name film --gpu L4,T4 --put tools/my-film:my-film \
  --cmd 'source "$LIB/lib.sh" && cjk_fonts && bash "$LIB/blender.sh" --factory-startup --python-exit-code 11 -P my-film/render.py -- --out "$OUT/frames"' \
  --get 'frames/*'
```

`jobs/blender.sh` 总是先跑一个 GPU 设置脚本（`{GPU}` 占位符仍可用）：打开 OptiX，没有就 CUDA，并让之后新建或载入的每个场景都用 GPU 渲（`--factory-startup`、脚本建的场景也算），日志里有 `GPU_RENDER 场景 CYCLES GPU OPTIX`。找不到 GPU 时 Blender 以退出码 12 停下，不会悄悄用 CPU 渲；确实要用 CPU，加 `--env ALLOW_CPU=1`。`$OUT` 里已有的帧不重渲（同一段重试时有用），要覆盖加 `--env BLENDER_OVERWRITE=1`。

剪辑或合成：素材和脚本传上去，用 `--cmd` 或自己的任务脚本跑。任务脚本里 `source "$LIB/lib.sh"` 之后，`video_encoder` 会在 NVENC 和 x264 之间自动选，`encode_frames <图片规则> <帧率> <输出.mp4>` 把帧合成网页可用的 H.264。

任务脚本能用的变量：`$JOB`（任务目录）、`$IN`、`$OUT`、`$LIB`，按帧段跑时还有 `$FRAME_START`、`$FRAME_END`。Blender 由 `blender_bin` 取官方版本并校验 sha256（默认 5.1.2，`BLENDER_VERSION` 可改）。`lib.sh` 里还有 `cjk_fonts`（中文字体）和 `drive_cache_get 名字 目标 [sha256]` / `drive_cache_put 名字 文件`，自己的任务也可以把大的公开下载存进 Drive 缓存。

## 遇到什么情况，代理怎么做

只有两种情况要找人：凭据缺失或失效，和清理没确认。其余代理自己处理，处理完在回复里说一句。

| 情况 | 代理怎么做 |
| --- | --- |
| 缺环境变量、`invalid_grant`、`invalid_client`、令牌没有 colaboratory 授权 | **找人**：请人到云端环境里填好或换新的值（不要让人把值发进聊天），然后停下，不拿 CPU 结果冒充。 |
| `cleanup` 里有 `UNCONFIRMED` | 马上 `cancel <任务>`（`SUMMARY` 的 `job`），再 `ls` 确认；**告诉人**哪个实例可能还在扣计算单元。 |
| 凭据被自动纠正的提醒（多了引号、`&scope=…`） | 照常用，回复里顺带提醒人有空去改。 |
| 预计在 `COLAB_MAX_CU` 以内 | 直接跑，不用问。 |
| `estimate` 说超过上限，或 `run` 拒绝开（预计超预算） | 降低设置（采样、分辨率、帧数）换个 `--name` 再 `estimate`；实在装不进就只渲一部分，回复里说明剩下的帧要多少计算单元。不要拆成多次 run 绕过上限。 |
| `state: budget` | 同上：已渲的帧都在，说明还差什么、约多少计算单元。 |
| `state: partial` | 按 `next` 再跑同一条命令，接着渲还缺的帧。 |
| `state: running`、被打断（`interrupted-*`）、会话或回合要结束 | 脱离模式的任务在实例上接着跑：之后（或新会话里）`wait [任务]` 接上；`ls` 能看到任务和进度。 |
| 报错“已经有实例在跑” | 这是同一个任务之前开的：按提示 `wait` 它。别的会话的任务（提醒“不要动它们”）不用管，也不要 `cancel`。 |
| GPU 拿不到（`TOO_MANY_ACTIVE_RUNTIMES`、没空闲卡） | 工具自己换下一个、退避重试 30 分钟；还不行就过一阵再跑，或加 `T4`。 |
| `state: failed` | 看产物目录的 `job.log`，改好任务再跑；按帧段跑的已完成帧不重渲。 |
| Blender 退出码 12 / “找不到 OptiX/CUDA” | 开到了 CPU 规格或驱动有问题：换 `--gpu L4,T4` 重跑，不要加 `ALLOW_CPU=1` 去用 CPU 渲。 |
| 产物太大 | 工具自动在实例上合成视频带回；只要部分文件就用 `--get`。 |
| 实例被 Colab 收回（`实例已经不在了`） | 按帧段跑的工具自动换一台接着渲；其他任务重跑一次。 |
| `error`（实例无响应、网络断） | 已抢救的产物在输出目录里；按帧段跑的任务直接再跑同一条命令。 |

## 防止白烧算力的保险

1. 正常结束、任务报错、超时：调度脚本在 `finally` 里删实例，并查到 404 才算删掉。
2. 调度脚本收到 SIGTERM / SIGINT / SIGHUP：跟随模式同上（删除期间忽略后续信号）；脱离模式不删，任务接着跑，由下面 3、4 兜底。
3. 没人管时实例自己删：跟随模式下看门程序 10 分钟（`--grace-minutes`）收不到心跳，就杀掉任务、删掉自己；脱离模式下任务结束后 `--keep-minutes` 分钟没人来取，也删掉自己。自删先走实例本机的运行时管理服务（`google.colab.runtime.unassign()` 用的那个，不要令牌；2026-12-12 实测 3 秒内实例就从接口消失），不行再用调度脚本每分钟送来的短期访问令牌调接口删；一直重试，不会中途放弃。
4. 无论如何：实例 id 里写着截止时间（`claude-d<分钟>-xxxxxx`），超过就由看门程序自删；下次任何 `run` 或 `sweep` 也会删掉过期的（`SUMMARY` 的 `swept` 列出清理了哪些）。不碰人自己在浏览器里开的实例（除非 `sweep --everything`），也不碰本工具开的、还没过期的别的任务。
5. 计算单元上限：每个任务的预算换成时间上限，到点停。

Claude 云端的后台命令最长 2 小时、回合结束后会被停：跟随模式的任务要在同一回合里等它跑完；更长的任务用 `--frames` 分段或 `--detach` 加 `wait`。

## 实测（2026-12-12，Google AI Pro，L4）

- `doctor`：订阅 `SUBSCRIPTION_TIER_PRO`；能开 T4、L4、G4、A100（标准和高内存），H100 不行；也能开 TPU v5e/v6e。接口不返回计算单元余额，余额只能在 Colab 网页看。
- 传输：往实例直传约 0.2 MB/秒；从 Claude 云端会话往 Drive 传约 12–16 MB/秒，实例从 Drive 拉 30 MB 用 1.3 秒。
- Drive 缓存（T4）：`blender_bin` 第一次 52 秒（下 Blender 和驱动包），有缓存后 41 秒（拉 Blender 4.7 秒、nvoptix.bin 3.1 秒，剩下大多是解 xz）；`cjk_fonts` 从 14 秒降到 4.5 秒。
- 开机：L4 申请到就绪 5–38 秒。实例：12 核 CPU、52 GB 内存、`/content` 剩余 236 GB，驱动 580.82.07。
- `jobs/probe.sh`：h264/hevc/av1_nvenc 都能用（10 秒 1080p 编码 1.3–1.5 秒，libx264 3.5 秒）；Cycles OptiX、CUDA 都正常；EEVEE 无头渲染能出图（首帧 36 秒，大半是着色器编译）。
- 一部程序化建模短片，1920 宽、32 采样：L4 每帧约 4.6 秒（含建场景首帧 13 秒）；同一帧在 Claude 云端 4 核 CPU 上 141 秒，快约 30 倍。
- 选卡：渲染和编码默认 L4 再 T4。A100、H100 没有 NVENC 和光追核心，不要用来渲染。社区实测的扣费速率差别很大、还会浮动（T4 1.2–2、L4 1.7–4.8、A100 10.6–15 计算单元每小时），工具内置的估算取偏高的值。
- 实例自删：任务进程向实例本机的 unassign 服务发一个 POST，3 秒内实例就从接口消失，不需要令牌。
- 按帧段跑（程序化建模的小场景，640×360、64 采样，`--factory-startup`）：`estimate` 在 T4 上测得每帧 6.5 秒；`run --detach` 加 `wait` 在 L4 上把剩下 45 帧分 5 段渲完，日志里每段都是 `GPU_RENDER Scene CYCLES GPU OPTIX`，全部取回、实例删掉，共约 0.6 计算单元（估算）。

## 坑

- Colab 挂了显卡驱动的库，但没有 `/usr/share/nvidia/nvoptix.bin`，用 OptiX 降噪会报 `Failed to create OptiX denoiser`。`lib.sh` 的 `blender_bin` 会先找 Drive 缓存，没有就按驱动版本从 download.nvidia.com 取官方驱动包，解出这个文件放好（约 400 MB 下载，实例上十几秒）并存进缓存。
- 日志里的 `EGL Error (0x3009): EGL_BAD_MATCH` 无害。
- Drive 中转、缓存和 `--drive` 都要在同一个 Google Cloud 项目里启用 Google Drive API（没启用时 Drive 返回 `SERVICE_DISABLED`：中转和缓存自动退回老路，`--drive` 跳过，产物仍在本地）。
- 遵守 [Colab 条款](https://research.google.com/colaboratory/faq.html)：不在实例上开 SSH、Web 服务、隧道，不挖矿。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

`tests/mock_colab.py` 按公开的接口文档模拟 Colab API、MCP、实例文件接口、实例本机的 unassign 服务、Google Drive（列文件、建文件夹、断点续传、下载、删除）和 Google 令牌接口，"实例"就是本机进程。`tests/test_colab_gpu.py` 覆盖：正常取回（含 70 MB 分块上传和下载）、分块上传丢回应、只取部分文件、任务报错、超时、SIGTERM、调度脚本被 SIGKILL 后实例自毁、自删持续重试、心跳令牌提前换新、宽限期上限、换卡、不合格的卡不申请、清理只动过期的本工具实例、凭据错误和粘贴错误、doctor；Drive 中转：大文件和目录经 Drive 送达且不走慢路、开实例前就传完、任务报错也删临时文件、续传丢了回应的一块、拉取失败重试、Drive 未启用时退回直传、实例拿到缓存目录、清理只动过期的临时文件。`tests/test_unattended.py` 覆盖：帧段切分和逐段取回、重跑只渲缺的帧、到时间停下并给出下一步、出错时抢救已渲的帧、预算太小不开实例、`--max-cu` 超上限被拒、预算换成时间上限、预计超预算被拒、同一任务不重复开、别的任务不碰、`--detach` 后从新进程 `wait`、`wait --for` 先返回、脱离的任务没人取时自删、`wait` 被打断不删实例、`cancel`、长任务自动脱离、GPU 退避重试与放弃、实例被收回后换一台接着渲、产物太大合成视频、`estimate`、脱离的任务在 `wait` 结束前保留 Drive 上的文件、换的实例再从 Drive 拉一次。`tests/test_lib_sh.py` 用假的 curl 和 nvidia-smi 检查 `blender_bin` 的校验，以及没有 GPU 时 Blender 任务以退出码 12 停下；开着 Drive 缓存时校验照样成立，第一台实例存进缓存、下一台不连 blender.org 也能用，sha256 对不上的缓存副本不会被下载，`drive.py` 存取往返一致、同一文件只存一份。

每次推送和拉取请求都会由 GitHub Actions（`.github/workflows/test.yml`）跑这套测试，不需要任何凭据。
