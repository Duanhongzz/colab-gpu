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
| `COLAB_REFRESH_TOKEN` | 授权了 `colaboratory`（可加 `drive.file`）的 refresh token（`1//` 开头） |
| `COLAB_QUOTA_PROJECT` | 这个 Google Cloud 项目的 Project ID，作为 `x-goog-user-project` 发出 |

常见粘贴错误会自动纠正并提醒（不打印值）：首尾空白或引号、从 OAuth Playground 请求行复制密钥时带上的 `&scope=&grant_type=…`、网址编码。把 `ya29.` 开头的访问令牌当成 refresh token 会直接报错说明。

### 一次性设置（人做，约 15 分钟）

1. 在 [Google Cloud 控制台](https://console.cloud.google.com/) 新建一个项目，记下 Project ID。
2. 在这个项目里启用 [Colab API](https://console.cloud.google.com/apis/library/colaboratory.googleapis.com)；要把产物另存到 Drive，再启用 [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com)。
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
python3 $G/colab_gpu.py ls          # 列出账号下的实例
python3 $G/colab_gpu.py sweep       # 删掉本工具遗留的过期实例
```

`run` 的流程：清理过期遗留实例 → 按 `--gpu` 顺序申请（拿不到就换下一个）→ 上传 `--put` 的文件到实例的 `$IN`，`jobs/` 下的辅助脚本到 `$LIB` → 在实例上后台启动任务 → 每 15 秒看一次进度、每分钟发一次心跳 → 取回 `$OUT` 下的文件 → 销毁实例并确认已删。最后一行 `SUMMARY {...}` 是给代理读的结果：`state` 应为 `done`，`cleanup` 里每个实例都应为 `deleted`。

产物默认存到 `/mnt/project-files/renders/<时间>-<任务名>/`（Claude 项目线程里有这个共享目录），没有的话存到当前目录下的 `tmp/colab/<时间>-<任务名>/`。`--to` 指定目录，`--drive` 另传一份到 Google Drive「Claude 渲染」文件夹并返回链接。

常用参数：`--gpu L4,T4`（按顺序试）、`--high-mem`、`--put 本地[:实例上的路径]`（可多次）、`--script 脚本` 或 `--cmd '一行 bash'`、`--env K=V`、`--get 通配符`（只取部分产物）、`--max-minutes 100`（0–690）、`--grace-minutes 10`（最多 45）、`--max-download-mb 3000`。`--` 之后的参数传给任务脚本。

**上传很慢（实测约 0.2 MB/秒），下载很快。**上传按 8 MB 一块分段发，任何一块出错就整个文件重传（最多 4 次），传完核对实例上的文件大小。大文件（字体、贴图、素材包）别用 `--put`，在任务里从公开地址下载或在实例上 `apt-get` 安装；取回成品不用担心。

### 例子

渲一个 .blend（`{OUT}`、`{IN}`、`{GPU}` 会被换成实例上的输出目录、输入目录和打开 OptiX/CUDA 的脚本）：

```bash
python3 $G/colab_gpu.py run --name scene --gpu L4,T4 --put scene.blend \
  --env 'ENCODE=frames/*.png:24:scene.mp4' --get '*.mp4' \
  --script $G/jobs/blender.sh -- scene.blend -P {GPU} -o {OUT}/frames/#### -a
```

用脚本程序化建模再渲（脚本目录整个传上去，中文字体在实例上装）：

```bash
python3 $G/colab_gpu.py run --name film --gpu L4,T4 --put tools/my-film:my-film \
  --cmd 'apt-get -qq install -y fonts-wqy-zenhei >/dev/null 2>&1 || (apt-get -qq update && apt-get -qq install -y fonts-wqy-zenhei >/dev/null); bash "$LIB/blender.sh" --factory-startup --python-exit-code 11 -P my-film/render.py -- --out "$OUT/frames"' \
  --get 'frames/*'
```

剪辑或合成：素材和脚本传上去，用 `--cmd` 或自己的任务脚本跑。任务脚本里 `source "$LIB/lib.sh"` 之后，`video_encoder` 会在 NVENC 和 x264 之间自动选，`encode_frames <图片规则> <帧率> <输出.mp4>` 把帧合成网页可用的 H.264。

任务脚本能用的变量：`$JOB`（任务目录）、`$IN`、`$OUT`、`$LIB`。Blender 由 `blender_bin` 下载官方版本并校验 sha256（默认 5.1.2，`BLENDER_VERSION` 可改）。

## 防止白烧算力的四道保险

1. 正常结束、任务报错、超时：调度脚本在 `finally` 里删实例，并查到 404 才算删掉。
2. 调度脚本收到 SIGTERM / SIGINT / SIGHUP：同上，删除期间忽略后续信号。
3. 调度脚本被强杀（容器被回收）：实例上的看门程序 10 分钟（`--grace-minutes`）收不到心跳，就杀掉任务、用调度脚本每分钟送来的短期访问令牌删掉自己。送去的令牌保证在宽限期之后还能用至少 5 分钟（所以宽限期最多 45 分钟）；删除失败就一直重试，每次重读令牌，不会中途放弃。
4. 无论如何：实例 id 里写着截止时间（`claude-d<分钟>-xxxxxx`），超过 `--max-minutes` 加两倍宽限期，看门程序自删；下次任何 `run` 或 `sweep` 也会删掉过期的。不碰人自己在浏览器里开的实例（除非 `sweep --everything`）。

任务时长上限默认 100 分钟：Claude 云端的后台命令最长 2 小时，回合结束后后台命令会被停，所以长任务要在同一回合里等它跑完；更长的渲染按帧段拆开跑。

## 实测（2026-12-12，Google AI Pro，L4）

- `doctor`：订阅 `SUBSCRIPTION_TIER_PRO`；能开 T4、L4、G4、A100（标准和高内存），H100 不行；也能开 TPU v5e/v6e。接口不返回计算单元余额，余额只能在 Colab 网页看。
- 开机：L4 申请到就绪 5–38 秒。实例：12 核 CPU、52 GB 内存、`/content` 剩余 236 GB，驱动 580.82.07。
- `jobs/probe.sh`：h264/hevc/av1_nvenc 都能用（10 秒 1080p 编码 1.3–1.5 秒，libx264 3.5 秒）；Cycles OptiX、CUDA 都正常；EEVEE 无头渲染能出图（首帧 36 秒，大半是着色器编译）。
- 一部程序化建模短片，1920 宽、32 采样：L4 每帧约 4.6 秒（含建场景首帧 13 秒）；同一帧在 Claude 云端 4 核 CPU 上 141 秒，快约 30 倍。
- 选卡：渲染和编码默认 L4 再 T4。A100、H100 没有 NVENC 和光追核心，不要用来渲染。社区实测的扣费速率（会浮动）：T4 约 1.2、L4 约 1.7、G4 约 8.7 计算单元每小时。

## 坑

- Colab 挂了显卡驱动的库，但没有 `/usr/share/nvidia/nvoptix.bin`，用 OptiX 降噪会报 `Failed to create OptiX denoiser`。`lib.sh` 的 `blender_bin` 会按驱动版本从 download.nvidia.com 取官方驱动包，解出这个文件放好（约 400 MB 下载，实例上十几秒）。
- 日志里的 `EGL Error (0x3009): EGL_BAD_MATCH` 无害。
- `--drive` 要在同一个 Google Cloud 项目里另外启用 Google Drive API（没启用时报 `SERVICE_DISABLED`，产物仍在本地）。
- 遵守 [Colab 条款](https://research.google.com/colaboratory/faq.html)：不在实例上开 SSH、Web 服务、隧道，不挖矿。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

`tests/mock_colab.py` 按公开的接口文档模拟 Colab API、MCP、实例文件接口和 Google 令牌接口，"实例"就是本机进程。`tests/test_colab_gpu.py` 的 19 项测试覆盖：正常取回（含 70 MB 分块上传和下载）、分块上传时一块的回应丢了仍完整送达、只取部分文件、任务报错、超时、SIGTERM、调度脚本被 SIGKILL 后实例自毁、令牌被拒时自删持续重试直到成功、心跳令牌按宽限期提前换新、宽限期上限、换卡、不合格的卡不申请、清理只动过期的本工具实例、refresh token 失效不泄露、粘贴错误自动纠正、访问令牌填错位置、缺变量提示、doctor。`tests/test_lib_sh.py` 的 5 项测试用假的 curl 检查 `blender_bin`：sha256 不对或下载失败时报错退出、不解压、Blender 不会运行。

每次推送和拉取请求都会由 GitHub Actions（`.github/workflows/test.yml`）跑这套测试，不需要任何凭据。
