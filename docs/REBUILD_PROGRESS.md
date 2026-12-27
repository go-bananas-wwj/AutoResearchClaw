# 重构进度（按 docs/AUTORESEARCH_GOAL_PROMPT_CN.md 执行）

每次开始工作先读本文件、`docs/rebuild_checklist.json` 与 `git log`。

## 当前阶段

自动委托、后台恢复、实测核验与双语交付已经接通。参见[从一个方向启动](AUTOPAPER_CN.md)。工作流首先按项目证据判断能否继续，未通过的项目保留停止或失败原因，只有通过最终核验的稿件进入交付目录。

### 2026-12-27 的验证范围

- 真实运行暴露的选题中断、数据来源、审计误入训练、重复送审、非零退出与负结果区分等问题已转成框架约束。附加材料只能绑定原始节点。独立评审的上下文隔离不等于期刊评审。
- `tests/test_campaign_lifecycle.py` 使用两个离线夹具互换成功与停止角色。两种方向均覆盖交接后进程退出、阶段 13 恢复、阶段 23 成功收尾、篡改后核验失败。外部服务和实验使用替身，未作为真实科研发现。
- 真实调研与遥感项目分开记录。历史项目 `rc-20261226-173513-683601` 取得正式测量后被评审停止，没有形成录用或合格稿件。新委托 `cp-83e17eb2e1c62d3040d3` 从方向启动，对 10 篇入选全文完成证据核对并比较 3 个候选，交接至 `rc-20261227-043441-ddee77`。第一版数据方案未通过，第二版由流水线修订并经预审通过。宿主依据供应方回执核对 541 个产品、4,869 个原始文件、12,582,798,390 字节，准备阶段登记 541 个文件。这些是文件和产品数，不能据此计算有效样本量。实时状态应读取该委托记录。
- 网页服务在调研和项目执行期间独立更新，后台 worker 的启动时间始终未变。委托终止且确认队列与正式容器空闲后，worker 与网页服务均已重新加载新代码。部署后只读核对旧委托终态，未产生新作业。真实 HTTP 接口、两个 WebSocket 入口和本机 Chromium 的调研页、项目页均已核对。中文桌面与移动宽度共 11 种布局无整页或主内容区水平溢出。未操作外部共享项目。
- 全量及独立 Docker 测试结果见 `rebuild_checklist.json`。真实终稿、外部同步、历史指定项目的完整运行等条目仍需对应的独立凭据，不能由模拟测试代填。

### 阶段 10 暴露的共性问题

- `rc-20261227-043441-ddee77` 已于 11:16 UTC 结束。正式项目执行历时约 6 小时 41 分钟。控制器完成三次技术恢复，方法清单曾全部合并，但第 12 项集成修复用完 8 次实现尝试仍未通过。最后完成阶段为 9，阶段 10 失败，没有启动正式比较，没有稿件交付。独立故障模型建议重新设计。该建议不是已证实的科研结论，原委托保持失败终态。使用 `--verify` 已核对终态凭据。
- 前三次执行在生成程序骨架时收到 HTTP 400，原始报错正文未保留，无法确认服务端拒绝的唯一原因。当时的请求会重复附加大文件清单。压缩模型所见元数据后，原作业自动恢复并合并 10 项方法任务。宿主保留完整规格和清单。大规模回归分别检查 1,200 文件、12,000 条输入证据和 320 组成员标识。
- 独立审查退回的实现会进入返修。一次局部任务合并只表示相应片段已通过审查。整套断言、沙箱试跑、数据回执和独立实现审查仍可阻止正式执行。原委托的执行进程在若干修复发布前已启动，不能作为这些修复的线上通过证据。
- 旧执行进程曾按打印的数值报告试跑成功。使用新版检查器对同一份输出做只读回查时，子目录报告内仍有准入否决。该次试跑不能作为正式科研产出。新逻辑按登记结果路径区分有效观测、未解除的准入停止与格式异常，禁止用重测、替换输入或补打印掩盖否决。
- 复核期间新增的测试覆盖同一任务的并行返修、合并前后进程退出、恢复事务中断、输入文件改写、同名路径改指其他来源，以及交付后上游试跑证据变化。历史人工审定项目、外部同步与期刊评审不由这些测试代替。
- 对新委托增加实施前全域只读检查。检查时间由独立审核模型在计划批准时归类，用户方向与原文决定研究范围。仅确认未训练且未计算任何效果时，具有实测证据的前置拒绝才可进入受限的重新设计。此路径的模型答复来自测试夹具，真实 Docker 用例验证只读测量和复核，未对原项目补投任务。

### 跨项目运行与交付回归

- 版本 `3a0892f` 由 `git archive` 导出到临时工作区，在无网络、无外部凭据、未挂载 Docker 的容器内执行 `pytest -q -rs tests`。4,402 项通过，67 项跳过，35 条警告，0 项失败。真实控制面另跑 19 项相关测试全部通过，其中 18 项在隔离容器中跳过，一项是已有检查。剩余 49 项需要干预脚本（30 项）、历史项目产物（15 项）或额外模型凭据（4 项）。前端 41 项通过。
- `tests/test_campaign_runtime.py` 的两次分进程验收覆盖正式容器仍在运行、成果已收取但轮次尚未保存两种中断。恢复复用同一容器编号或同一结果回执，实际生成并读取中英文 PDF。实验是隔离 CPU 算例，候选、方法、模型回复、审稿决定、引文查询使用测试材料。
- `tests/test_formal_watch.py` 检查失去执行进程后的容器归属、并发名额与取消请求。`tests/test_evidence_followup.py` 检查只有新的、绑定同一实验的材料才能再次送审。`tests/test_submission_recovery.py` 检查跨项目重复提交、旧回执与服务端回执丢失。
- `tests/test_linear_formal.py` 在禁网 Docker 中检查协作项目的两种中断。试跑已产生否决但复核尚未封存时，恢复只核对原试跑。正式计算已返回但登记尚未完成时，恢复只读取原容器回执。两种情况均保留第一次拒绝，不能将一次否决变成下一次选优。
- `tests/test_validation_review.py` 检查额外目录、等价键名、重复键和非有限数值同时出现的停止信号。清单或文件在正式执行中变化时只保存待核对原件。没有发生输入变化的对照组正确保留停止凭据。
- 仓库技能 `$researchclaw-campaign` 经本机 Codex 的 `skills/list` 验证为已启用。研发协作者只调用委托入口、校验产物、维护框架，不负责代选科学问题或补充实测。后台历史汇总见 `researchclaw.autopaper --summary`。

## 日志
- 2026-11-03：建立进度文件与完成标准清单（19 条，全部 passes=false）。
- 2026-11-03：P0 执行底座——rc-worker 独立执行 + 看门狗自动续跑（researchclaw/worker，tests/test_worker_supervisor.py）；server.executor=worker 时 Web 只投递任务。
- 2026-11-03：阶段10 CodeAgent 蓝图/逐文件回复按提示词 SHA-256 缓存于 run_dir/.cache/codegen（恢复归档不影响），截断/空回复不缓存；删除阶段10合成 numpy main.py 静默回退；论文初稿删除 [PLACEHOLDER]，失败即阶段失败；修复 PaperCoWriter re.search 缺 pattern；HITL 指导改稿不再截前 8000 字且有截断守卫。
- 2026-11-03：真实数据方案经用户确认（docs/DATA_SELECTION_SUPERSEDED_CN.md）；data_acquisition 模块；/home/wwj/rc-data 以同路径挂载进控制面与沙箱（docker.data_mounts）。规划 8 条轨道 914 个干涉对；Planetary Computer 核实仅有 sentinel-1-grd/rtc，无 SLC/干涉图。后台获取已启动（日志 /home/wwj/rc-data/insar_landslide/acquisition.log）。
- 基线：干净 HEAD 上 5 项既有失败（test_fabrication_guards::TestStage12HardGuards×3、test_overleaf::test_setup_clones、test_rc_templates::test_returns_canonical_names），P0 后全量 3248 通过、仍为这 5 项失败，待修。

- 2026-11-03：5 项既有失败测试按本地适配修正；全量 3269 通过、0 失败。
- 2026-11-03：P1——ExperimentSpec（stage-09/experiment_spec.json）+ validate_spec；补丁式实现 PatchCodeAgent（code_agent.backend=patch，遥感预设启用），验收修复同样走补丁步骤；验收关卡改为 语法→method_checks→RC_VALIDATION dry-run→数据回执→模型审查，并清理上一轮验收输出。
- 2026-11-03：P2——experiment_tree（nodes.jsonl + git 工作区 + best.json 棘轮）；accept_final_code 每次验收记为节点并记录各关卡；阶段12 正式运行用 detached 容器（run_dir/.formal_runs，恢复时按容器名重新接上，运行期只 docker inspect/logs），formal 关卡与主指标写入节点后 promote；阶段13 候选以 best 为父节点，提升由棘轮决定，改进生成走补丁步骤。
- 数据：HyP3 914 对已提交（每对 1 credit），产物 4 路并行下载（CloudFront 实测 12.7 MB/s）；Planetary Computer DEM 很慢，改后台线程。
- 2026-11-03：P3——证据账本 writing/ledger.py（result/setting/reference/literature，均带来源位置）；阶段17初稿注入账本数字表；VerifiedRegistry 并入账本数值（修复超参被消毒为 ---）；阶段23 主张校验（数字与 \cite 均须在账本有出处，否则阶段失败并写 claim_check.json，不自动改正文）。全量 3271 通过。

- 2026-11-03：用户纠正——科研决策必须由 DeepSeek Flash 在框架内产出，协作者只设计框架（AGENTS.md 规则 3）。删除硬编码选点模块 insar_landslide.py，改为 planner（模型起草 data_plan.json + 宿主校验）+ sources（通用工具）；已下载产物迁入 /home/wwj/rc-data/shared 复用；停止并将从阶段9重新运行，由模型自行规划。
- 待办：协同（非 auto_approve）模式下 data_plan 的人工确认门控尚未接入（本次运行为用户选择的全自动）。
- 2026-11-03 06:26：真实运行中 DeepSeek Flash 自行起草数据方案，第 3 轮通过宿主校验（前两轮引文未逐字命中被退回）：白格、鸡场镇（有破坏日期）+ 鱼家营、法那、El Forn（右删失）；HyP3 burst + cop-dem-glo-30，估计 1251 credits / 31.6 GB。
- 由该方案发现的框架缺口（已改框架，作用于今后运行，不改正在运行的方案）：对象相距 < 1 km 判为不独立（鱼家营与法那约 0.7 km）；asf_insar_burst 描述写明按 target 坐标检索。未改：坐标出处尚未纳入契约（模型自述多为近似定位）。
- 2026-11-03 07:00：用户同意重启 worker 以应用两阶段获取；看门狗自动续跑，6 条轨道任务在 40 秒内一次性提交（两阶段生效）。暴露缺陷：stage-09 被恢复归档导致已通过的 data_plan 丢失、模型重新规划（新对象：鸡场镇、El Forn、Soufrière，约 1002 credits）。已修：方案存 run_dir/.cache/data_plan 并复用前重校验（对后续重启生效）。
- HyP3 额度消耗：手选方案 914 + 首个模型方案 91 + 第二个模型方案约 702（其余复用），旧手选方案的大部分任务与当前研究无关。

## 待办（P0 剩余）
- R1–R3 真机实测已通过（见清单证据）。

### 2026-11-04 阶段 9 数据校验矛盾修复
- 真实数据两阶段获取完成并通过哈希校验（SUCCEEDED 210 批次收尾），但计划校验报"本地数据未经清单验证"：提示词要求模型以 `real_data.root` 作 `kind=local` 的 path，而 `validate_plan` 只认 `datasets` 根——框架自相矛盾，模型无错。已让校验同时接受带清单的真实数据根。
- 运行清单累积了作废方案（baige/fana/yujiaying 等）的条目；`planner.execute` 现按当前方案对象清理，文件留在共享库按需重新登记。
- 重启 worker/dashboard 后经 API 从 EXPERIMENT_DESIGN 恢复同一项目。

### 2026-11-04 阶段 10 补丁步骤截断
- 阶段 9 通过（模型方案 + 真实数据清单），阶段 10 补丁式实现在 `req:M4` 连续 3 次截断失败：每次重试都用同一 `step_max_tokens=16384`，推理模型在同一上限下必然再截断，"拆小编辑"反馈不足以恢复。
- 修复：`PatchCodeAgent.step` 截断时仅把本步骤上限翻倍（封顶 `llm.reasoning_max_tokens`），下一步骤回到原上限；与 `_chat_with_prompt` 一致，不是全局下限。
- 框架缺口：正常结束的失败不会被看门狗重试，框架修复后仍需经 API 恢复（`resume_run_id` + `from_stage`）。

### 2026-11-04 沙箱依赖自动检测误判
- 截断翻倍生效：阶段 10 补丁实现 M1–M10、wire 全部完成。随后方法断言在 Phase 0 pip 即失败：上游 `_detect_pip_packages` 用正则扫 import，把 docstring 中 "from the ..." 的 `the`、标准库 `__future__`/`inspect`、宿主包 `researchclaw` 追加进沙箱 requirements.txt。该文件由沙箱在暂存目录生成，模型的两次修复看不到也改不了。
- 修复：改为 AST 解析真实 import，排除标准库（`sys.stdlib_module_names`）、相对导入、本地模块/目录和宿主包；未知第三方包仍按上游语义自动安装。

### 2026-11-04 阶段 10 修复预算按进展计
- 依赖检测修复后代码实际运行。验收修复 2 次均有进展：失败依次推进 M2 相干性 → M6/M7 强度 → M10 oracle 覆盖率 1.0 超出 [0.85,0.95]。但固定 `max_code_repairs=2` 在模型仍在推进时就终止阶段。
- 修复：`execution_contract.failure_signature`（最后一帧函数 + 异常行，不含行号）。失败签名变化即进展，不计入同一失败次数；同一签名连续 `max_code_repairs` 次才停止，总次数封顶 `max_code_repairs_total=8`。验收标准不变。

### 2026-11-04 真实数据契约缺路径规则
- 进展修复预算生效：方法断言 M1–M10 全部通过，进入 RC_VALIDATION dry-run。主指标报 not computable："wrapped phase / coherence / baseline unavailable"。原因是清单条目 path 相对顶层 `files_root`（共享库），而模型只拿到计数摘要、从未见清单结构，于是按清单目录解析，找不到任何文件。
- 修复：`manifest_summary` 增加 `files_root`、`path_rule`、按文件类型（扩展名 + 文件名小写末段，如 `wrapped_phase.tif`）计数的 `file_variants`，并给每类一个 `entry_examples`；`load_spec` 按清单现状刷新 real_data（宿主摘要，非模型决策）；规划提示词同步写明路径规则。

### 2026-11-04 补丁回复提前停止：续写而非整步重来
- 新契约下阶段 10 在 `req:M4` 失败：DeepSeek 一次在正文混入原生工具调用标记（`｜｜DSML｜｜ invoke/parameter`）后停止，另一次输出完整编辑块后缺 `<<<DONE>>>`。原逻辑整条回复作废、整步重来，同样的事情又发生。
- 修复：`complete_prefix` 截掉工具调用标记和半个块，保留最后一个完整编辑块之前的内容；`PatchCodeAgent._continue` 带上已保留的块请模型续写（最多 2 轮，按提示词哈希缓存）。SYSTEM 中说明没有可调用的工具。截断的半个块仍不接受。

### 2026-11-04 生成代码含子包时写盘失败
- 续写生效：阶段 10 的 14 个补丁步骤全部完成（15 次模型调用）。随后宿主写盘时 `FileNotFoundError: experiment/methods/__init__.py`：模型把方法组织成 `methods/` 子包，`_code_generation.py` 的 6 处与阶段 13 `_write_project` 写文件前没建父目录。
- 修复：这些位置写盘前 `parent.mkdir(parents=True)`；BUG-184 跨文件导入检查把子包与标准库视为已知模块（原先把 `fractions`、`methods` 误报为缺失）。

### 2026-11-04 补丁后端被上游整文件重写修复覆盖
- 子包写盘修复后，补丁实现完成，但验收修复报"EDIT 目标文件不存在：methods/gaussian_sum.py"。原因：生成后上游"深度质量"检查误报（把内置异常 `FloatingPointError` 当成未定义函数），触发旧式整文件重写修复，从自由文本抽出平铺文件替换工作区，丢掉 `methods/` 子包路径，也绕过了编辑块协议。
- 修复：`code_agent.backend=patch` 时跳过深度质量修复、选题对齐重生成、消融重写这三条上游 LLM 重写路径，只记录告警；由验收关卡与补丁式修复负责。

### 2026-11-04 主指标输出格式契约不明
- 修复路径打通后，method_checks 全部通过，dry-run 输出 `METRICS {"留一滑坡CRPS": 73213.69, ...}`，宿主却判"没有有限的目标科研指标"：`parse_metrics` 只认 `name: value` 等行格式，失败反馈也没说明格式。模型 3 次修复同一失败后停止（无进展判定按设计生效）。
- 修复：`parse_metrics` 接受显式契约行 `METRICS {json}`（顶层与嵌套 metrics 的有限数值）；失败反馈写明两种格式和主指标键；补丁 SYSTEM 写明输出契约。
- 观察：模型输出中 `data_gate_status=data_gate_failure`，CRPS 量级 7e4。真实数据是否被正确使用，由后续数据回执关卡与模型审查判断，宿主不替它下结论。

### 2026-11-04 数据回执关卡不认挂载的真实数据
- 指标格式修复后，dry-run 获得有效指标（留一滑坡CRPS=80407.89，success_rate=1.0）；进展式修复预算用满 8 次，每次都在推进。随后数据回执关卡失败：缺 `data_manifest.json`。该关卡按"数据复制进工作目录"的旧设计写，只接受工作目录内的相对路径，经 `docker.data_mounts` 只读挂载的真实数据必然不通过；失败信息也没说清文件位置和格式。
- 修复：kind=local 的条目可用 files_root 下的绝对路径，但必须是宿主清单登记的文件，并按清单 SHA-256 复核（篡改即拒绝），回执记录 `manifest_entry`。失败信息写明 data_manifest.json 的位置与格式。合成数据仍须写成文件、出具回执（"声明不等于存在"不变）。
- 续：恢复时 7 次已缓存修复按提示词哈希原样重放，也计入总上限 8，于是数据回执失败落在第 8 次，新反馈没机会送到模型。修复：重放的修复步骤（0 次模型调用，`REPAIR_STATS`）不计入 `max_code_repairs_total`。
- 续 2：数据回执失败仍立即终止，有两个原因：① 失败原因只打印到 stdout 和活动日志，修复反馈读的 execution.json/method_tests.json 都显示成功，模型看不到要修什么；② 方法断言通过后没有 traceback，签名退化为反馈末尾，即不变的 method_tests 通过日志，导致所有后续失败签名相同、被判为无进展。修复：失败写入 `.rc-validation/data_receipts.json` 并纳入反馈；签名改为取失败字段（failure/error）+ 最后一帧与异常行，数字归一化，不含通过的输出。

### 2026-11-04 数据回执通过；独立实现审查截断
- 签名与回执反馈修复后，模型写出 data_manifest.json，宿主按清单 SHA-256 复核通过；dry-run 指标 留一滑坡CRPS=107167.27。进入独立实现审查（模型核对代码与方法），审查调用固定 max_tokens=16384 被截断，异常未捕获，阶段失败。
- 修复：`audit_implementation` 改经 `_chat_with_prompt`，截断时只把该次上限翻倍重试（封顶 reasoning_max_tokens）；仍失败时报 ExecutionContractError，进入修复/门控，不再让阶段崩溃。
- 续：审查调用修好后，独立审查给出实质性否决（M2/M6/M8/M11 missing，并列出 12 条问题：入口没有跑基线、消融、双几何和联合风险；M11 未接入主流程；相干性观测用的是累计位移而不是增量；保留比例指标结构性恒为 1；logsumexp 未减 log M；没有失败日期泄漏重跑等）。本轮 8 次真实修复都是单个补丁步骤一次修全部问题，在审查失败和 dry-run 失败之间来回，没有收敛。
- 修复：`repair_acceptance_code` 遇审查失败时，按审查 requirements 中非 implemented 的项逐条成步（`repair:<id>:…`，只带该要求的规格与提及它的问题），再用一步处理其余问题；单条失败不影响其它条。粒度与生成阶段的 `req:<id>` 一致。
- 续 2：逐条修复后，dry-run 主指标从 ~1e5 降到 留一滑坡CRPS=149.37，依次越过方法断言、dry-run、指标格式；最后卡在数据回执（计划声明的合成数据集 `math-check-synthetic-v1` 没有落盘文件），这时 8 次真实修复已用完，其中仅方法断言一道关卡就用了 5 次。遥感预设 `max_code_repairs_total` 调为 16（"同一失败连续 2 次即停"不变）。
