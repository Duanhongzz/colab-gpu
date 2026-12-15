# 给代理的规则

这个仓库是 Claude 云端会话借 Colab 显卡的工具。用它之前读 README.md 的「代理速查」一节（不带参数运行 `python3 colab_gpu.py` 打印同样的要点）；README 其余部分是参考，用到再查。

## 用这个工具

- 每条命令都在前台跑（Bash 的 timeout 设 600000），`run` 和 `wait` 带 `--for 8`。读最后一行 `SUMMARY`：`state` 是 `done` 就完成；有 `next` 就原样跑 `next`（任务没跑完时是 `wait`，照着接上，不要重跑）；没有 `next` 就照 `hint` 自己处理，处理完在回复里说一句。不用先跑 `doctor`，不用放后台，不用自己轮询。
- 目标是不打扰人：只有 `ask_human` 为 `true` 才找人，就两种情况。凭据缺失或失效（`kind: credentials`）：跑 `next`（`doctor --setup`），请人按它指出的 SETUP.md 那一步去云端环境里改，然后停下，不要拿 CPU 结果冒充。`cleanup` 里出现 `UNCONFIRMED`（`kind: unconfirmed`）：马上跑 `next`（`cancel <任务>` 再 `ls`）确认，并告诉人。
- 凭据只从 4 个环境变量读（`COLAB_CLIENT_ID`、`COLAB_CLIENT_SECRET`、`COLAB_REFRESH_TOKEN`、`COLAB_QUOTA_PROJECT`）。绝不打印、回显、写进文件或提交；不要让人把这些值发进聊天。这 4 个值不传到 Colab 实例上，实例只拿到工具送去的短期访问令牌（约 1 小时失效）。
- 计算单元上限是环境变量 `COLAB_MAX_CU`（默认 50），工具自己执行：上限以内直接跑，不用问。动画用 `--frames` 和 `{START}` `{END}` 按帧段跑，第一段量完速度工具会自动估算，预计超预算就停下（`state: budget`）：降低设置（采样、分辨率、帧数）或只渲一部分并说明剩下的要多少，不要拆成多次 run 绕过上限。
- 渲染设置还没定的时候先看预览：加 `--env PREVIEW=1`（半分辨率、四分之一采样、降噪，每帧快约 9 倍，帧存到 `<任务名>-preview`），满意了再去掉它正式渲。正式渲动画可加 `--env PERSISTENT_DATA=1`（画面不变，省两成多；爆显存就去掉）。
- 实例开着就扣计算单元：一次任务开一台，用完必删。没有 `run` 或 `wait` 跟着时，Colab 约 20 分钟后会把实例当空闲收回（`SUMMARY` 的 `reclaim_after`），所以一个回合里要接连跑 `next`；会话要结束时如实告诉人，按帧段跑的任务之后重跑同一条命令只渲还缺的帧。
- 渲染和编码默认 `--gpu L4,T4`；不要为渲染选 A100、H100（没有 NVENC 和光追核心）。Blender 任务找不到 GPU 会以退出码 12 停下，换卡重跑，不要用 `ALLOW_CPU=1` 拿 CPU 渲。
- 账号里别的会话开的任务（工具提醒“不要动它们”）不要 `cancel`，也不要在上面跑任何代码。
- 不要自己写保活脚本：`run`、`wait` 跟着任务时，工具每 4 分钟经 MCP 在这个任务自己的实例上跑一次 `pass`。
- `sweep --all-mine` 会删掉别的会话正在跑的任务，`sweep --everything` 还会删掉人自己在浏览器里开的 Colab 笔记本：都只在人明确要求时用。
- 不在实例上开 SSH、Web 服务、隧道，不挖矿，不做 Colab 条款禁止的事。

## 改这个仓库

- 这是公开仓库：不要提交凭据、Google Cloud 项目 ID、邮箱、个人信息或渲染产物。
- 改代码后跑 `python3 tests/parallel.py`（约 1 分钟，全部通过再提交，CI 跑的也是它）；只跑一部分：`python3 tests/parallel.py Frames`。`python3 -m unittest discover -s tests` 是同一套测试逐个跑，约 7 分钟。测试不连 Google，不需要凭据。
- README.md 是主版本，改了要同步 README.en.md。SETUP.md 的步骤编号被 `doctor --setup` 的输出引用，改编号要同时改 `colab_gpu.py` 和 `tests/test_setup.py`。
- `SUMMARY` 是代理读的接口：`next` 永远是能原样跑的命令，说明放 `hint`；`wait` 要能接上旧版本开的任务（`config.json` 里新加的字段都要当可选）。
- 模拟的 Colab 不等于真的：改了跟 Colab、Drive 或显卡驱动打交道的代码，账号空着时在真机上跑一次小任务（`jobs/probe.sh`，或几十帧的帧段任务），测到的数字记进 docs/measurements.md。人说了不要连 Colab 时就只跑模拟测试，并在回复里说明哪些没在真机上验证。
