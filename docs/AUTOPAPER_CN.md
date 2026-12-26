# 从一个研究方向启动独立审稿流程

普通网页仍按协作模式运行。本地命令行提供单次委托入口，适用于已经同意由模型选择论文、决定方案、获取真实数据、执行实验及撰稿的用户。委托只对该研究方向生效。不会投稿，不会给编辑部发信，也不会开通额外服务。

## 启动

先保证 worker 服务已运行，控制面、GPU 实验和 LaTeX 镜像可用，并按部署模板在宿主配置好外部模型与数据服务凭据。不要把凭据作为命令行参数传入。

```bash
docker compose exec -T worker python -m researchclaw.autopaper \
  --config config.rc-remote-sensing.yaml \
  --delegate-through-paper \
  --paper-limit 10 \
  --feedback '优先具体、可证伪、具有独立验证与强基线的小问题' \
  '填写研究方向'
```

用量随任务变化。遥感预设的美元预算为 0，表示不设美元上限。模型成本日志按保守价格估算，不能当作账单。远程数据处理可能消耗额度。请求一旦提交，停止本地任务不会撤回已提交的远程计算。数据额度按每个运行目录的方案检查，同一委托可能产生多个项目。

启动命令在前台持续运行。断开终端或重启 worker 可能中断调研或委托监管。正式实验由 worker 子进程执行，只有该子进程的意外中断由 supervisor 根据检查点恢复。调研未确认方向、资料不足、模型拒绝全部方案、账户不可用等情况可留下未完成的会话。不要重复用同一方向启动新任务来掩盖已有失败。

## 从哪里看进展

- 输出 `survey is-…` 后，打开 `http://localhost:8088/#ideation/<session_id>`。核对全文、原文证据、模型用量及近邻检索状态。模型负责方案取舍，在会话的 `reviews` 中记录 `delegated_choice`。
- 输出 `project rc-…` 后，打开 `http://localhost:8088/#project/<run_id>/overview`。查看真实活动、实现状态及实验进度。委托项目不在阶段 14 暂停。
- `artifacts/<run_id>/stage-09/data_plan_review_*.json` 记录每次方案和错误。`protocol_reviews/<hash>/` 保留使用独立消息上下文的审稿。预审通过只允许申请数据和实测。
- `job.json` 是 worker 的当前状态。`failure_reviews/` 记录独立诊断。`repair_context.json` 和 `recovery_history/` 记录有依据的同阶段恢复。一次失败的原始产物不会作为新结果复用。
- `protocol_redirect.json` 指向被否决后重新构思的后续会话。沿该文件的 session_id 查看新项目。原失败记录不会改写为成功。
- 核对正式结果时同时检查 `experiment_tree/best.json`、对应的正式运行结果、数据回执、`research_loop/results.tsv` 和 `evidence_ledger.json`。编译出的 PDF 可能只是草稿。仅在最终 job 为 completed，且阶段 23 引用及主张检查通过时，才把交付目录当作待作者复核的稿件。

## 恢复和限制

保留原始研究问题、主指标和成功标准。故障诊断要求逐字匹配错误证据。技术修复仅回到失败阶段，每个相同失败环节最多 3 次、实验阶段和写作阶段各最多 8 次。阶段 9 按设计、数据规划、获取、资源检测和实施计划分别识别进展。阶段 16 区分诊断、补证、独立复核和撰稿。可信的科学停止不会因为尚有技术修复额度被重试。阶段 9 结构性不可验证时，可由模型建议重新构思，监管程序单次运行最多跟随 3 次转向。拒绝以结果不显著为由重复试验。已停止、未授权、已被另一执行者改变状态的任务不会进入技术恢复。

若前台监管进程退出，但正式项目已存在，可对最后一个明确委托的项目重新连接监管。命令会等待已有 worker 的真实终态。请保留原项目，不要手动改动实验产物。

```bash
docker compose exec -T worker python -m researchclaw.worker.campaign artifacts/<run_id>
```

模型评审的独立性来自新消息上下文与独立证据输入。当前部署仍由同一模型家族执行，不代表外部同行评议。正式发表前需要作者检查数据授权、研究诚信、结果可复现性、作者署名与目标期刊要求。系统不宣称任何稿件已达到某一分区或必然录用。

## 账户中断与本地实验快照

DeepSeek 返回 HTTP 402 时，监管命令先用官方余额接口只检查账户是否可用，不把余额问题交给付费模型诊断，不自动充值、不切换模型。账户不可用时返回 `awaiting_balance`。账户恢复后，在已有 worker 中重新连接原项目监管即可按原阶段续跑。每次监管连接至多处理一次余额恢复。已通过核验的原始实验、只读诊断和补证均按输入哈希复用。

对已存在正式结果的委托项目，可在不调用模型的情况下导出自包含的只读快照。命令会重验文件、数据清单、实测和诊断回执。将下方的 RUN_ID 替换为项目编号。

```bash
docker compose exec -T worker python -m researchclaw.worker.snapshot artifacts/RUN_ID artifacts/reports/RUN_ID --bundle
```

打开 `artifacts/reports/RUN_ID/index.html`，完整数值见相邻的 `snapshot.json`。补做对照仅来自已核实附录，不更改主结果。若旧诊断误用数组摘要格式，只有在全部文件和原始非身份判据、计数成员逐项未变，且独立复核通过的情况下，才会采用并列保存的数组身份复核回执。原停止结论仍保存在对应轮次的历史文件中。

加上 `--bundle` 可生成 `evidence.zip`。它包含正式节点源码、结果、计划与选定回执、数据清单和 SHA256SUMS。解压后可在目录内执行 `sha256sum -c SHA256SUMS` 检查一致性。包内保留本机文件路径，不含原始影像和预处理数组，只用于本地追溯。对外分享前仍应另行检查数据许可和隐私。
