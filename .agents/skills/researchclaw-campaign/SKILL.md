---
name: researchclaw-campaign
description: 在 AutoResearchClaw 仓库中把用户给定的研究方向明确委托给后台全流程，或查询、核验、取消和恢复已有科研委托。适用于用户要实际执行科研或查询运行状态的请求。仅讨论选题、流程设计或审查代码时不要启动委托。
---

# 自动科研委托

在此仓库根目录运行命令。遵守仓库的科研分工，由流水线里的模型做研究决策和撰稿。Codex 负责调用、解释状态和修复可复用的框架问题。不要手改实验、下载数据补缺、替选题模型投票或手动重启运行中的项目。

## 先区分新任务和已有委托

用 `docker compose exec -T worker python -m researchclaw.autopaper --list` 读取编号与进度。用户查询状态、提到充值或要求继续时，按上下文、方向、项目号或委托号找回已有任务。多个匹配时可以列出状态，执行取消或恢复前必须能唯一定位。“充值了，进展如何”只触发查询。没有原账户可用性回执时不宣称已经到账。只询问能否做某方向不构成付费执行授权。

用户明确要求从给定方向自动立项并执行时，先用同一入口的 `--check` 核对本地依赖。预检不验证账户余额、远端数据可用性或论文质量。新委托会消耗模型和数据处理额度，本机默认美元上限为 0，含义是不限额。已有明确授权时直接执行。只传用户提供的研究方向与偏好，避免加入具体数据集、坐标、基线和预期结果。

```bash
docker compose exec -T worker python -m researchclaw.autopaper --check
docker compose exec -T worker python -m researchclaw.autopaper --delegate-through-paper --request-id "$REQUEST_ID" -- "$DIRECTION"
```

每个新委托先生成一次唯一的请求编号，例如 `python3 -c 'import uuid; print(uuid.uuid4().hex)'`，并保留编号。把方向作为单个参数传入，可用 Python 参数数组避免将用户文本拼成 shell 代码。网络响应中断后先查已有记录，用原编号和原参数重试，不为同一次请求换编号。用户明确重新立项时再生成新编号。

## 观察与收尾

```bash
docker compose exec -T worker python -m researchclaw.autopaper --status "$CAMPAIGN_ID"
docker compose exec -T worker python -m researchclaw.autopaper --verify "$CAMPAIGN_ID"
```

启动返回 `queued` 只表示已入队。用户要求跟进时持续读取同一委托，必要时给 `--status` 加 `--follow`。区分当前阶段和上一次完成的阶段、远端接单和本地登记。缺少 current_stage 时不要用上个完成阶段加一推断进度。给出当前委托号、真实阶段、阻塞原因和对应的 [项目中心](http://localhost:8088) 链接。调研页路径是 `/#ideation/会话号`，项目页路径是 `/#project/项目号/overview`。

只有 `completed` 且 `--verify` 成功才能把 `artifacts/项目号/deliverables/` 里的稿件列为可交付。说明审查意见与证据限制。停止记录通过核验不等于生成论文。不要保证期刊分区或录用，不自动向外部投稿、同步或发送文件。

第 10 阶段若有 `implementation`，说明当前正在实现、集成、返修还是整体验收，并报告 `merged/methods`。方法合并数可以在返修时回退。所有方法合并和试跑出现分数都不代表正式实验完成。试跑出现准入停止时，依据 `validation_reviews` 中的独立复核区分可核实的技术修复与证据不足。正式停止后不得重试选优。

用户想评估多项目产出时，使用同一入口的 `--summary`。区分实际核验稿件数、正在运行的任务和停止原因。说明时间为经过时间、金额为本地预留。

用户明确要求停止时，对唯一目标执行 `--cancel "$CAMPAIGN_ID"`。用户授权继续且属于账户恢复或监管中断时，用 `--resume "$CAMPAIGN_ID"`。已取消、科学停止、复核拒绝或证据不符时保留原结论。查阅[操作说明](../../../docs/AUTOPAPER_CN.md)了解终态和凭据。发现共性缺陷时，以离线夹具复现并修复工具、校验或恢复逻辑。
