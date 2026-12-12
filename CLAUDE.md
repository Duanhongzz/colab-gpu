# 给代理的规则

这个仓库是 Claude 云端会话借 Colab 显卡的工具。用法、参数和坑都在 README.md，动手前先读。

- 凭据只从 4 个环境变量读（`COLAB_CLIENT_ID`、`COLAB_CLIENT_SECRET`、`COLAB_REFRESH_TOKEN`、`COLAB_QUOTA_PROJECT`）。绝不打印、回显、写进文件或提交，也不传到 Colab 实例上；不要让人把这些值发进聊天。缺变量就请人去云端环境里填，然后停下，不要拿 CPU 结果冒充。
- 实例开着就扣计算单元：一次任务开一台，用完必删。读 `run` 最后一行 `SUMMARY`，`cleanup` 里出现 `UNCONFIRMED` 就马上 `sweep` 再 `ls` 确认，并告诉人。
- 渲染和编码默认 `--gpu L4,T4`；不要为渲染选 A100、H100（没有 NVENC 和光追核心）。预计超过 30 分钟或超过 20 个计算单元，先问人。
- 长任务用后台命令跑，在同一回合里前台反复等到 `SUMMARY` 出现，再结束回合；回合结束后后台命令会被停，实例 10 分钟收不到心跳会自删，渲染白做。
- `sweep --everything` 会删掉人自己在浏览器里开的 Colab 笔记本，只在人明确要求时用。
- 不在实例上开 SSH、Web 服务、隧道，不挖矿，不做 Colab 条款禁止的事。
- 这是公开仓库：不要提交凭据、Google Cloud 项目 ID、邮箱、个人信息或渲染产物。
- 改代码后跑 `python3 -m unittest discover -s tests`，全部通过再提交。
