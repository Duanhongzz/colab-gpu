# 给代理的规则

这个仓库是 Claude 云端会话借 Colab 显卡的工具。用法、参数和坑都在 README.md，动手前先读。

- 凭据只从 4 个环境变量读（`COLAB_CLIENT_ID`、`COLAB_CLIENT_SECRET`、`COLAB_REFRESH_TOKEN`、`COLAB_QUOTA_PROJECT`）。绝不打印、回显、写进文件或提交，也不传到 Colab 实例上；不要让人把这些值发进聊天。缺变量或凭据失效时先跑 `doctor --setup`，请人按它指出的 SETUP.md 那一步去云端环境里改，然后停下，不要拿 CPU 结果冒充。
- 目标是不打扰人：只有两种情况找人，凭据缺失或失效，和 `cleanup` 里出现 `UNCONFIRMED`（马上 `cancel <任务>` 再 `ls` 确认，并告诉人）。这两种情况 `SUMMARY` 的 `ask_human` 为 `true`，`next` 写着该跑的命令；`ask_human` 为 `false` 就不找人。其余按 README「遇到什么情况，代理怎么做」那张表自己处理，处理完在回复里说一句。
- 计算单元上限是环境变量 `COLAB_MAX_CU`（默认 50），工具自己执行：上限以内直接跑，不用问；超过就降低设置（采样、分辨率、帧数）或只渲一部分并说明剩下的要多少，不要拆成多次 run 绕过上限。动画先 `estimate`。
- 实例开着就扣计算单元：一次任务开一台，用完必删。读最后一行 `SUMMARY`：`state`、`cleanup`、`ask_human`、`kind`，以及 `next`（下一步该跑的命令；脱离的任务出错时是 `wait`，照着接上，不要重跑）。
- 渲染和编码默认 `--gpu L4,T4`；不要为渲染选 A100、H100（没有 NVENC 和光追核心）。Blender 任务找不到 GPU 会以退出码 12 停下，换卡重跑，不要用 `ALLOW_CPU=1` 拿 CPU 渲。
- 动画用 `--frames` 和 `{START}` `{END}` 按帧段跑；超过半小时的任务用 `run --detach`，再马上用后台命令跑 `wait` 并在同一回合里前台等 `SUMMARY`；`wait` 返回 `running` 就再跑一次。没有 `run` 或 `wait` 跟着时，Colab 约 20 分钟后会把实例当空闲收回（`SUMMARY` 的 `reclaim_after`）：会话要结束时如实告诉人，按帧段跑的任务之后重跑同一条命令只渲还缺的帧。
- 账号里别的会话开的任务（工具提醒“不要动它们”）不要 `cancel`，也不要在上面跑任何代码。
- 不要自己写保活脚本：`run`、`wait` 跟着任务时，工具每 4 分钟经 MCP 在这个任务自己的实例上跑一次 `pass`，免得 Colab 约 25 分钟后把它当空闲收回（README「不让 Colab 当成空闲收回」）。
- `sweep --everything` 会删掉人自己在浏览器里开的 Colab 笔记本，只在人明确要求时用。
- 不在实例上开 SSH、Web 服务、隧道，不挖矿，不做 Colab 条款禁止的事。
- 这是公开仓库：不要提交凭据、Google Cloud 项目 ID、邮箱、个人信息或渲染产物。
- 改代码后跑 `python3 -m unittest discover -s tests`，全部通过再提交。
