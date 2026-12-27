# 用一个研究方向启动自动科研

本入口用于把一条研究方向委托给后台。输入方向后，由配置里的科研模型检索、阅读全文、提出候选问题、核对近邻、选题、规划和获取数据、实现方法、跑对照和实验、评审并按证据写作。宿主负责调度、隔离执行、检查产物和记录失败。科学停止和证据不足都是合法的终点。通过内部核验的稿件仍需作者审阅，不代表已投稿、已录用或达到某一期刊分区。

## 从 Codex 调用

仓库内的 [researchclaw-campaign](../.agents/skills/researchclaw-campaign/SKILL.md) 采用 [Codex 仓库技能目录](https://developers.openai.com/codex/skills/)。可以在本仓库里的 Codex 会话中使用以下请求。

- `$researchclaw-campaign 查看正在执行的科研委托和各自的真实阶段。`
- `$researchclaw-campaign 把以下研究方向交给后台完成选题、实测、评审与写作。` 在后面写入自己的方向。
- `$researchclaw-campaign 核验这个委托的终态文件，列出未解决的审查项。` 随后给出委托编号。

Codex 只操作同一条后台队列并读取凭据。检查状态不会新建立项。框架的模型、工具和计量记录仍由各项目自己的配置管理。

## 从项目中心启动

在[本机项目中心](http://localhost:8088)点击“新建研究”，输入方向。默认“开始调研”保留人工审核。勾选“全程委托”后，按钮会变成“启动全程委托”，同时提示可能发生的模型和数据处理费用。后台接收任务后页面显示委托编号，此时可以关闭浏览器。

本地遥感部署以 `server.campaign_config` 指定通用委托模板。未配置模板的部署隐藏选项。网页无法提交任意配置路径、实验代码或自定起始阶段。未启用服务令牌时，这个入口限本机同源页面。远程使用应在受控部署中配置原有认证。页面里看到的文献、候选、处理数量与审核状态均来自该项目记录。

## 从命令行启动

在仓库根目录执行。新入口使用 [通用部署模板](../config.campaign.example.yaml)。本机已安装的实验镜像提供 Python 和 GPU 环境，科研问题与方法不由镜像名称决定。模板不指定领域、研究对象、具体数据、基线或指标。普通网页新建调研仍走协作流程。

```bash
docker compose exec -T worker python -m researchclaw.autopaper --check

docker compose exec -T worker python -m researchclaw.autopaper \
  --delegate-through-paper --request-id study-001 \
  '替换为你要研究的方向'
```

`--check` 只读取本地配置、密钥是否存在、数据目录和两个镜像的可用性。不会调用模型、检查账户余额、下载数据或提交任务。检查通过不能保证数据提供方可用、显卡可用或课题可行。

启动命令输出一行 JSON 后返回。保存其中的 `campaign_id`。退出终端不会中断执行。可给后续命令和启动命令加 `--follow`，在有状态变化时打印新记录。按 Ctrl+C 仅结束跟随。启动、状态查询与取消均在挂载同一仓库和数据目录的 worker 内执行。

| 选项 | 使用约定 |
|---|---|
| `--request-id` | 建议每个新研究方向分配不同的唯一编号。相同编号和参数重复提交会找回原委托。换方向、模板或意见再用同一编号会被拒绝。省略编号时每次新建。 |
| `--paper-limit` | 可选 10、20、30，默认 10。材料不足会如实记录。 |
| `--feedback` | 对本次选题的偏好。无需写坐标、时间窗或算子实现。 |
| `--venue` | 默认 `general`，生成通用英文 article 和中文对照稿。可选 `grsl`。通用模板的页数、图数和词数是内部排版目标。 |
| `--config` | 指定另一份部署文件。新委托的稿件档案按 `--venue` 冻结。协作模式和旧项目继续使用各自已保存的设置。 |

## 观察、核验与停止

把下面变量的值换成命令返回的委托号。

```bash
docker compose exec -T worker python -m researchclaw.autopaper --list
CAMPAIGN_ID='cp-这里填实际编号'
docker compose exec -T worker python -m researchclaw.autopaper --status "$CAMPAIGN_ID"
docker compose exec -T worker python -m researchclaw.autopaper --status "$CAMPAIGN_ID" --follow
docker compose exec -T worker python -m researchclaw.autopaper --verify "$CAMPAIGN_ID"
```

网页入口在 [本机项目中心](http://localhost:8088)。左侧“调研中 / 调研记录”会区分后台委托与普通协作。调研时可直接访问 `/#ideation/<session_id>`，交接后可访问 `/#project/<run_id>/overview`。点击调研卡片只查看依据，不会重复启动。若发生转向，保留原项目，调研页可以进入当前项目。

- `survey_counts` 依次统计检索记录、有已核实全文的入选概览、精读记录与候选。论文数量不等于支持假设的证据数量。
- `current_stage` 来自当前项目心跳，`last_completed_stage` 来自受校验的检查点。正在运行的阶段尚未完成。
- 第 10 阶段可能持续较久。项目页、调研页和命令行读取相同的 `implementation` 字段。识别到本轮计划、数据卡与任务清单后，`phase` 依次反映代码骨架、方法实现、集成和整体验收，也可能回到返修或等待诊断。`merged` 统计当前合并的方法数，任务退回后会减少。所有方法合并后仍需通过整体验收。`active_tasks` 只统计正在执行的代码任务，验收期间可以为零。
- `data` 显示本项目最近保存的数据清单计数。远端已接单、本地登记和预处理三个数量分开统计。远程工具可能复用已有产品。已登记的文件数不代表独立样本数。数据校验时会重新计算文件哈希。
- `--verify` 只读核验终态凭据，找到替换、缺失或不匹配就报错，不调用模型或重新训练。成功返回表示该次记录一致。还要看返回的 `state`，停止项目也可能有完整的核验凭据。
- 项目交付以 `state=completed` 且 `--verify` 通过为准。检查 `artifacts/<run_id>/deliverables/` 中的 `paper.tex`、`paper_zh.tex`、两份 PDF、参考文献、图表、`paper_manifest.json`、`verification_report.json` 及 `claim_check.json`。如内部评审仍有次要意见，查看 `project.delivery.open_minor_comments` 与阶段 16 的报告。

### 跨项目统计

```bash
docker compose exec -T worker python -m researchclaw.autopaper --summary
```

`campaigns` 按原始委托计数，`usage.project_count` 包含委托链上的项目。两个数量可以不同。对 `completed` 项目会重新执行终态核验，文件缺失或版本不符时归入 `invalid_delivery`。同一项目重复恢复、先后转向都不会增加稿件数。默认只统计当前后台入口的委托，历史独立项目和测试夹具不参与。

`delivery_time` 只统计已核验交付且起止时间完整的任务，单位为秒，包含排队与等待。无符合条件的样本时中位数为空。调研调用按同一委托中的 `call_id` 去重，未归档或不完整的响应可能漏记。`reserved_usd` 是本地保守预算预留，不能与供应商扣费直接等同。系统没有自动采集期刊录用或引用信息。

### 管理已有委托

只在确实要停止时执行取消命令。停止本地任务不能撤回已送出的外部计算。恢复命令仅处理可恢复的监管中断和原账户恢复，不能重启科学停止、覆盖取消或跳过损坏的记录。

```bash
docker compose exec -T worker python -m researchclaw.autopaper --cancel "$CAMPAIGN_ID"
docker compose exec -T worker python -m researchclaw.autopaper --resume "$CAMPAIGN_ID"
```

上面两条命令分别用于不同状态，不应先取消再恢复。余额不足时监管进入 `awaiting_balance`，恢复前检查原账户可用性。调研恢复凭据限于同一会话、版本与失败请求。正式项目只对同一项目执行一次余额恢复。接口响应尚未持久化时发生断连，客户端可能无法判断供应商是否已计费。

## 产物与故障边界

| 步骤 | 可复核记录 | 处理方式 |
|---|---|---|
| 委托 | `artifacts/campaigns/<campaign_id>/{job,watch,outcome}.json` | 先持久化范围与预留会话。单独的监管进程等待正式项目，不占用实验并发名额。实验进程消失后仍在运行的正式容器继续占用原并发名额。 |
| 调研 | `artifacts/ideation/<session_id>/session.json`、`related work/`、`model_outputs/` | 原文按版本绑定。技术中断按版本计次。候选被拒绝、无全文、近邻检索不完整均保留原状态。 |
| 交接 | 项目下的 `ideation_origin.json`、`research_brief.json`、`ideation_evidence/` | 原始会话、版本和卡片决定唯一交接。已有编号可查，不可拿一个任意编号创建新项目。 |
| 数据与设计 | `stage-09/data_plan*.json`、`protocol_reviews/`、`stage-09/experiment_spec.json` | 工具按能力校验。通过预审只允许获取数据与实测。研究方案确实不可执行时可从原文重新构思，最多三次转向。 |
| 实施前数据检查 | `.control/readiness.json`、`stage-09/execution_coverage_*.json`、`research_loop/readiness/` | 新委托由独立复核者逐项区分可在实现前测量的输入条件和必须留待比较的条件。存在前置判据时先核查全部准备文件。 |
| 准备与实现 | `prep/dataset_card.json`、`stage-10/`、`experiment_tree/` | 先做准备脚本、数据来源和实际读取检查。实现失败不补虚构程序。正式成绩来自通过验收的精确代码版本。 |
| 试跑准入 | `.validation_trials/`、`validation_reviews/`、`stage-10/experiment/.rc-validation/` | 启动前登记沙箱位置。试跑触发准入条件时保存原始报告与复核输入。只有能逐字核对具体实现缺陷的独立意见才能授权修复。 |
| 实测与评审 | `.formal_runs/`、`research_loop/`、`scientific_stop.json` | 正式结果按项目登记路径判断。只读诊断不重训。已记录停止时，无论退出码如何都不得继续选优。 |
| 故障与补证 | `failure_reviews/`、`recovery_history/`、`research_loop/response/` | 先区分技术故障、未决材料和科学停止。技术修复受次数限制。只读补证需有对应的独立审查意见，记录已冻结的测量和变更的证据。 |
| 写作与交付 | `stage-16/paper_status.json`、`stage-22/paper_manifest.json`、`stage-23/` | 导师批准写作后按证据账本成稿。两种语言、图件、引用、主张和文件版本核验通过后交付。 |

技术失败和负结果分开。方案不可检验时允许重新设计。实测不显著、精度较低等情况不构成重训或另选样本的理由。独立评审使用新的模型上下文与绑定证据，本地部署仍是同一模型家族。数值核对、逐字引文和文件哈希不保证因果解释正确。

`review_stopped` 表示审查决定结束，`scientific_stop` 表示正式实验触发登记条件，`awaiting_new_evidence` 表示已有材料不能支撑继续。若出现 `verification_failed`、`invalid_review` 或 `interrupted`，先核对原始记录，切勿修改检查点、手动补测量或新建副本掩盖失败。

### 哪些任务可以重新设计

新提交的全程委托在提交记录中冻结 `input_review_profile`。实施计划审核时，独立模型为每个已登记条件写明核对时点与理由。明确需要等到执行后才能检查的条件继续保留在正式验收中。其余条件在生成实验程序之前核对。

科研模型根据原始判据编写只读审计程序。另一上下文先查源码，宿主再在断网沙箱中挂载本次全部准备文件，核对实际读取、去重成员、分母与比较规则。脚本只返回测量值，宿主按已冻结的比较方向和阈值计算通过状态。测量后有独立复核。测量已启动却无法恢复原始回执时暂停，不能反复测量直到通过。

原有的设计阶段转向与新增的实施前转向共用三次上限。后者只适用于原委托仍在运行、没有任何方法比较或试跑、全域只读核对确实不合格的情形。还要有独立故障诊断引用具体失败条件的原文，证据含实际值、比较符和阈值。控制器复核委托、诊断原答复与测量版本后，按原方向和已批准文献创建新调研，保留前一个项目和拒绝原因。新方案要重新审查，可能产生新的模型和数据处理费用。

代码返修耗尽、旧项目的重设计建议、试跑失败、正式实验被否决、假设未得到支持，都不能单独授权另立项目。旧委托不会因升级而获得新权限。

### 一次失败后系统如何继续

1. 宿主校对委托归属、运行编号、起始阶段、失败摘要及最后一个成功检查点。用户取消、明确的审查拒绝和正式停止优先。另一项目或另一次尝试的记录不能用于回滚。
2. 只有已全程委托的任务才会自动安排独立故障诊断。每次重排队之前写入 `recovery_history/<时间>/intent.json` 和原始作业。进程在归档中途退出时继续同一笔操作。旧摘要、代码分支、失败记录和既有批准均可追溯。
3. 数据准备、代码骨架、各独立方法、接线与整体验收分别统计重复故障。控制器对同一处技术故障最多安排 3 次重排队，写作前和写作部分各最多 8 次。并行失败对每个相关步骤计次。单次执行内部的代码编辑和验收修复另有配置上限。每次重试仍须满足原来的门槛。
4. 同一版本的失败方法只接受绑定当前任务状态、分支和诊断的授权。已审查的合并中断后，宿主核对原提交再恢复。允许不同方法并行实现，涉及整个工作区的修复须等对应方法全部合并。
5. 数据清单很大时，模型看到的是分组、字段和样例，实际沙箱仍拿到完整的只读规格。留存原文、实验计划和证据编号。需要逐条确认但材料无法完整呈现时，系统保留缺口。

### 计算时限

通用模板把单次正式实验的时间上限设为 900 秒，规划时只分配其中的 80%，留出运行余量。每次单项检查、整套方法断言分别以 `execution_check.validation_timeout_sec` 为上限。主程序试跑的上限取该值与正式运行时限中的较小值。本机模板中两种检查和主程序试跑各为 180 秒。具体数值随项目配置传给规划、编码和修复角色，准备数据、文献调研、模型响应与多轮修复另外耗时。

要区分断言或主程序超时，可查看验收目录中的 `method_tests.json` 与 `execution.json`。两者分别记录时限、实测耗时和超时状态。超时只能用于优化计算路径，不能删掉必要对照或改动准入条件。

### 指标与停止条件

对于已登记结果契约的项目，唯一正式结果入口是工作区根目录的 `results.json`。每个 `result_key` 对应原计划的检查位置。宿主还会识别误写到 `outputs/results.json` 或重复套用 `checks` 层的明确停止记录。放错位置的成功值不能用于通过验收。

小规模试跑中发生准入失败时，独立复核会区分实现错误和材料不足。审查过程中断要沿用原报告。获准修复后，宿主先检查所指文件的代码结构是否变化，再重跑检查并复核原条件。正式运行前再次核对方法断言、试跑输出、数据回执及修复意见。旧版缺少相应凭据的登记任务不能沿用旧批准直接开跑。正式实验一旦触发预设停止条件，就保留原始结果和停止凭据。假设不成立也能成为有效科研结果，前提是数据和实验均通过原有要求。

同一套规则适用于已登记契约的普通协作和全程委托项目。协作项目的第 13 阶段候选保存在 `.linear_formal/step-*/`，委托项目的逐轮记录保存在 `research_loop/rounds/`。进程重启后须恢复原节点，再考虑下一个候选。网页不能从后续阶段跳过待解决的试跑否决。

正式执行可按计划读取试跑尚未用到的文件。宿主会核对试跑实际路径、解析目标与内容，启动前检查全部已登记文件。正式报告有停止信号时还会再检查一次。输入变动、验收记录缺失，或停止信号与损坏字段同时出现时，原报告进入待复核状态。此时既不能作为已验证的科研结论，也不能自动改码重测。

送审和交付时，宿主重新核对最佳节点及其来源链。已登记项目的 `paper_manifest.json` 用 `execution_sha256` 绑定所用代码、准入检查、正式结果与数据回执。即使 PDF 没有变化，上游关键证据被替换也会使 `--verify` 失败，`--summary` 随之撤销有效稿件计数。

## 支持边界和成本

- 当前实现覆盖能够在 Docker 中完成数据准备、程序化实验和评测的项目。实验要求、方法、对照、指标及数据来源由科研模型写入本次运行目录。数据接入仍需配套工具。仅凭任意网页地址、需要登录的门户或实验室采样无法自动取得数据。
- 公开文件工具 `http_file` 要求完整 HTTPS 直链逐字出现在入选论文正文，端口 443、无凭据、无跳转、大小可核实。长文和后续论文均会进入带出处的链接索引。普通文件不要求地理坐标。空间数据工具保留自身的坐标、目录、影像对与授权检查。
- 公开数据存档工具 `zenodo_record` 只使用在已选论文原文里出现的明确版本 DOI。经 [Zenodo Records 接口](https://developers.zenodo.org/) 核实记录、公开状态、数据类型和许可标识后，由模型指定文件名列表或选择全部文件。元数据变更、下载字节数不符或发布方校验值不符会拒绝入库。概念 DOI、需要跳转或授权的受限记录不能用作已核准文件。
- 模板使用 DeepSeek Flash，关闭兜底模型与自动外发。密钥只放在宿主环境或未跟踪的 `.env`。数据目录在控制面与沙箱同路径挂载，沙箱只读。换机器时同步调整 `data_base`、`docker.data_mounts`、Compose 挂载与 `RC_HOST_REPO`。
- 当前本地配置美元上限为 0，表示不限额。日志用量含保守预留，实际费用以供应商为准。数据处理额度和容量按单个项目计划核验，转向可能产生额外用量。异步付费工具在发请求前写入本机共享记录，超时或回执丢失时先对账。不能仅凭远端列表暂时为空重复付费。
- 可用 `python -m researchclaw.worker.snapshot artifacts/RUN_ID artifacts/reports/RUN_ID --bundle` 在 worker 内导出内部核验包。包内可能含本机路径，不含原始数据与预处理数组。解压后执行 `sha256sum -c SHA256SUMS` 可核对一致性。停止记录单独保存，不写入论文交付目录。

## 复核这条流程

`tests/test_campaign_runtime.py` 使用真实的控制器与 worker 子进程，并在无网络的 Docker 中执行确定性 CPU 算例。它实际检查方法断言、数据读回、正式运行、双语编译和导出 PDF 可读性。文献、实验设计、代码与模型意见来自测试夹具。在第 13 阶段分别模拟两种中断。一个用例在正式计算进行中退出，恢复后核对原容器编号。另一个在结果读取后退出，恢复后比对同一完整回执。每个项目只启动首次实验与后续轮次各一次。仅在有本地实验及 LaTeX 镜像时运行，临时工作区结束即清理。

`tests/test_formal_receipts.py` 在容器已创建、刚启动、结果已读取、完成记录已落盘四个位置模拟中断。由 Docker 实际执行，每次只允许一次启动。程序以输入版本、容器身份、实际退出码与输出哈希为准，无法复核时保留工作区和 `formal_recovery_hold.json`。


`tests/test_campaign_lifecycle.py` 用表格预测与音频检索两个离线夹具互换角色。覆盖立项、唯一交接、交接中断、执行中断、按原主指标续跑、有图和无图交付、停止以及交付后文件被替换。模型、文献连接、实验实现和运行、研究循环决定、排版与外部引用查询由夹具替代，两个监管器在测试进程内调度。其他测试分别覆盖真实 Docker 隔离、数据回执和外部请求丢失场景。离线通过不能代替真实课题的实验及同行评议。

```bash
python -m pytest -q tests/test_campaign_lifecycle.py tests/test_campaign_supervisor.py \
  tests/test_worker_durability.py tests/test_submission_recovery.py \
  tests/test_cross_domain_contracts.py tests/test_evidence_followup.py
python -m pytest -q tests/test_campaign_runtime.py tests/test_formal_receipts.py tests/test_linear_formal.py
python -m pytest -q tests/test_worker_requeue.py tests/test_tower.py tests/test_prompt_inventory.py \
  tests/test_validation_review.py tests/test_implementation_progress.py tests/test_initial_readiness.py
node --test frontend-legacy/tests/*.test.cjs
```
