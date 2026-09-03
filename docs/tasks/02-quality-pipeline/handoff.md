# Handoff：生视频质量流水线

目标：确保粗生成→裁剪→补段→质量评估→精生成顺序固定；只有质量门禁通过才创建可灵请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。验收：`python -m unittest discover -s tests -p "test_*.py"`。

状态：`completed（模拟编排 + 真实本地媒体处理 + artifact 血缘合约）`。质量阈值保持 story 0.80、identity 0.85、motion 0.80、continuity 0.80、artifact-free 0.85；新增五秒动作单元和 scene-control 门禁，失败按最早可修复阶段返工并写入 `retry_history`。模拟执行验证粗生成→裁剪→补段→评估→精生成和质检拒绝路径；imageio-ffmpeg 测试真实 MP4 裁剪、补段、concat 与 artifact 回写。新增 `run_simulated_artifact_pipeline()`，用 `video-artifact/v1`、`video-execution-profile/v1`、`video-stage-receipt/v1`、`video-quality-evidence/v1` 和 `video-run/v1` 闭合每阶段输入/输出、父回执和质量门禁；预算/构建失败也写入终态回执，篡改 profile、质量计划或 simulated 标记会被拒绝。`simulated-video-run-checkpoint/v1` 把本地任务、预算和 append-only checkpoint 放入同一 simulator 状态文件；相同 `run_id` 可从已保存阶段恢复，提交、轮询和本地媒体变换中断均有回归测试，普通的未知 provider 结果不会被伪写为终态。`cancel_simulated_artifact_pipeline()` 只处理该 checkpoint 绑定的 request，终态 run 重复调用不重复提交或计费。原始观测现在必须携带显式 applicability manifest，并生成 `scene-control-bundle/v2`：required 约束缺少证据时以 `insufficient_evidence` 阻断精生成，明确 `not_applicable` 才放行。受控 request 使用严格 Rust v1 + companion plan；模拟器默认无 control-plan capability 并在提交前阻断，显式测试 token 仅代表 contract-only 模拟。`generation-admission/v1` 记录 RAT-lite 五因素条件路径，只有带稳定 observation reference 的可信运行时或人工观察才能写 `true`/`false`；它是 advisory-only，不改变质量门禁、返工或精生成。新字段为可选，但严格旧 consumer 必须升级 schema 才能接受带该字段的 pipeline。测试结果以当前命令输出为准，未配置兄弟 checkout 时 parity 用例跳过。

2026-09-02 持久化加固：`ArtifactStore.put()` 改为唯一同目录临时文件→flush/fsync→原子且不可覆盖的 hard-link 发布；同一 digest 的并发发布只保留先建立链接者并校验字节，遇到不同内容仍 fail-closed。发布后清理临时硬链接；进程若恰在清理前中断，最多留下指向同一完整内容的多余 `.tmp` 硬链接，不会成为 digest 文件，重试可安全复用已发布 artifact。`TrustedCapabilitySimulator.submit()` 先持久化预算预留与 `submission_intent`，再跨 `FakeProvider.create()` 边界；若 provider 已接受但响应丢失，恢复以相同 `request_id` 重放模拟测试契约，不重复预留预算。直接 `cancel()` 同样先写 `cancel_intent`。state snapshot 改为唯一临时文件、OS 文件锁与 raw fingerprint 围栏：同机 simulator 将 create/cancel/poll 与其结果落盘串行化；过期实例在触达 provider 前抛出 `ConcurrentStateUpdateError` 并重载当前 state，避免旧快照覆盖 task/budget/checkpoint。并发 poll 成功会先写入 artifact、结算预算并记录 succeeded，晚到的取消只在重载后看到该终态，不会留下未结算 orphan artifact。回归覆盖：artifact 发布失败不留下 digest 文件、同内容并发发布幂等、并发 digest 冲突不覆盖首个 artifact、残缺既有 digest fail-closed、create 后响应丢失的恢复、过期 writer 的 submit/cancel 均不会触达 provider、submit/cancel 和 poll/cancel 交错时的固定次序。此能力仅适用于同机、遵循 simulator API 的本地状态文件；它不是跨机器 lease、SQLite/DB 事务、Rust trusted capability、真实 provider 幂等或 exactly-once 证明。`execution.py` 是历史大型编排文件（超过 700 行）；后续应将 simulator persistence/outbox 与 pipeline state-machine 分离到有事务边界的模块或 Rust 存储层，不能再以第二个无事务日志扩展恢复能力。

2026-09-02 执行策略持久化：同一 simulator snapshot 现在固定内部 `execution_policy`（`budget_fen`、`price_fen`、`max_retries`、`timeout_polls`）。首次实际写入的新 state 会带入该策略；旧 state 缺字段时按首次恢复参数/默认值迁移并原子保存；恢复时未传参数重用策略，显式不同参数、非法配置或 `reserved_fen + spent_fen` 超过 policy budget 一律在 provider I/O 前 fail-closed。回归覆盖新 state 落盘、默认恢复、四个参数冲突、legacy task 迁移且可继续完成、负数/布尔/非整数配置以及超额 state 拒绝。该设计参考 Temporal 将 Activity retry/timeout 属性写入 scheduled history 的模式，但本仓没有 Temporal history/replay，故不宣称等同其生产调度保证；真实价格目录、预算账本、backoff/lease 和云端恢复仍属于 Rust trusted capability。

2026-09-02 账本一致性加固：恢复 state 时会计算所有 task 的 `reserved_fen` 之和，并要求其精确等于顶层 `reserved_fen`；未终态 task 的金额还必须等于固定 policy 单价、终态 task 必须为零。缺失字段只对旧终态记录兼容地视为零。若旧 snapshot 没有 policy 但仍有 live task，则其唯一历史预留额成为首次固定单价；显式不同价格或多个历史价格一律拒绝，避免默认值静默重定价。高报、低报、非法金额或协调地降低明细/汇总都会在 provider I/O 前 fail-closed，且不会自动回填、修复或改写原 snapshot。这样避免受损或被篡改的 aggregate 让新的提交绕过预算上限。回归覆盖 task 明细高于/低于顶层账本、匹配账本可继续完成、活跃任务的零/缺失/低额预留、终态残留预留、旧 live task 的价格推导/冲突/多价格拒绝，以及零预留旧终态 task 的兼容恢复。它仍是本地 JSON simulator 的不变量检查，不等同于 Rust 事务账本、真实支付或多机一致性保证。

2026-09-02 本地媒体隔离：`FFmpegMediaProcessor` 不再以计数式 `out_N.mp4`、固定 `source.mp4` 或固定 `concat.txt` 作为并发共享临时文件。每次 encode 先写唯一隐藏 `.ffmpeg-*.mp4`，成功后才发布返回路径；concat 清单与 artifact source 副本也唯一化并在 finally 中清理。命令禁用 stdin、使用有限超时，控制字符路径和不合法合成参数会拒绝；测试覆盖真实 MP4 裁剪/拼接、含单引号路径、失败/超时临时清理及同一 work_dir 的并发 concat。该实现仍是本地 FFmpeg stream-copy 工具：兼容性、关键帧裁剪、资源配额、真实媒体来源和最终 artifact 存储由生产 Rust capability 单独负责。

2026-09-02 持久化非阻塞轮询：调度策略独立于严格字段集的
`execution_policy`，在同一 JSON snapshot 顶层持久化 `scheduling_policy`：
`poll_interval_ms`、`retry_backoff_base_ms`、`retry_backoff_cap_ms`。首次实际写入时绑定策略，恢复
省略构造参数沿用已保存值；显式冲突、非法字段、`cap < base` 或损坏的 due 时间在 provider I/O 前
fail-closed。新 task 的 `next_poll_at_epoch_ms` 写为当前 epoch 毫秒；`queued`/`running` 使用调用返回时的
`now + poll_interval_ms`，可重试错误使用 capped exponential backoff；终态成功、重试耗尽的失败、取消和
`timeout_polls` 次数超时清空为 `null`，仍可重试的错误保留 due。只提供 base 时 cap 固定为 base。跨 provider
create/poll 前会先持久化 `poll_count` 与临时 due，
普通 transport exception 返回后会按返回时间刷新 due；进程在调用中停止只能保留临时 due 与未知结果。新增
`next_poll(request_id)`（只读观察）和
`poll_if_due(request_id)`（到期才最多一次 provider poll）；未到期返回 `None` 且 provider 零调用、
state 字节不变；保留 `poll(request_id)` 的强制立即兼容语义。已持久化的取消意图会阻止后续 poll，直到
`cancel()` 成功对账。调用方在锁外依据 due 自行安排唤醒，
不得在锁内 sleep。缺少调度策略且所有 task 都缺 due 的旧 live task 会迁移为 `0`，旧 terminal 可缺字段；
task 已带 due 却缺 policy、已声明策略却缺 live due 或 terminal due 非空则拒绝且不改原 state。

这仍是同机、合作式 JSON simulator 的 durable due-time 模型，不是 scheduler lease、跨机器 worker、
数据库事务、真实 provider deadline/幂等、Rust trusted capability 或 Wan/可灵/部署验证。当前调度回归、
最终提交和远端运行状态必须以写入时及后续工作树测试、Git 和 CI 的新证据为准；本条历史记录本身不替代
这些证据，也不表示已经部署。

2026-09-02 task lifecycle 恢复加固：`TrustedCapabilitySimulator` 现在将每个持久 task 作为一个完整的
生命周期快照校验：task key/request ID、状态枚举、poll/retry 非负整数与重试上限、event 列表、
submission/cancel 状态、artifact/error 终态绑定以及 request/idempotency fingerprint 均须一致。损坏的当前格式
snapshot 会在构造恢复、submit/poll/cancel、checkpoint 写入、pending create 重放和 state 发布前 fail-closed，
不触达 fake provider 且不改写原文件；provider 缺失失败文本统一存为稳定的 `provider_error`，避免写入无法恢复的
failed task。只有没有 `execution_policy` 和 `scheduling_policy` 的最早 task-only state 可一次性迁移可推导的
零计数/空 events/空 artifact/已提交且未取消标记，带任一策略的删字段则拒绝。回归覆盖未知状态、key/request ID
不一致、负/布尔计数、畸形 events、非法 artifact、缺失 error、pending+running、null submission state 与内存
篡改的零 provider-I/O/原文件不变；这仍只是同机 JSON simulator 的恢复不变量，不是 Rust 数据库事务、outbox、
lease、真实 provider 或线上 exactly-once 证明。

同轮补充的 downgrade/事件边界：已声明 `scheduling_policy` 却删除 `execution_policy` 的 state 不能以调用方
默认预算、重试或超时策略重绑；有任一持久策略的 `timed_out` 也不再静默迁移。带 request/idempotency
fingerprint 和 due 的当前 task 必须保存 submission/cancel intent，terminal event 必须以 task state 收尾，且
`poll_count` 不得超过可由 timeout 流程产生的上界。完整 event grammar、artifact 存在性/下载完整性恢复验证、
跨机器篡改检测与真正 Rust outbox 仍未实现或验证。

本次提交前的当前工作树本地验证：`python -m unittest discover -s tests -p "test_*.py"` 为 226 passed、2
skipped（未设置 `MICROCODEX_MAIN_CONTRACTS`，故跨仓 Rust contract parity 只在本地跳过；CI 会显式 checkout
并设置该路径）；`python -m compileall -q story_video_agent tests`、contracts JSON Schema 检查、Git diff
空白检查和仅文件名输出的明显 secret-assignment 扫描均通过。未运行远端 GitHub Actions，未调用真实 Wan/可灵，
未部署。

2026-09-02 执行前完整 pipeline 预检：新增纯 `validate_video_pipeline()`，在同步模拟执行、artifact
模拟执行以及 active/new run 的取消意图落盘前强制运行。它要求固定四阶段顺序，校验 crop/supplement/quality/
fine 到 coarse request 的绑定、质量门禁和 retry history、路由/tier/project、补段范围、v2 companion control
plan 以及 coarse/fine 的不可变图片与 story span 一致性。v1 根级 scene/action controls 不再以未绑定元数据
形式进入执行，必须使用 v2 hash-bound plan；v2 粗/精各自校验 hash-bound controls 且当前必须完全相同，避免
质量门禁评估的约束被 fine-only replacement 丢弃。阶段专属细化需先定义版本化 refinement/re-evaluation contract，
不能以未定义的 controls 替换绕过当前门禁。
畸形的新建或未完成 pipeline 会在 provider、预算、state/checkpoint 副作用前 fail-closed；终态 replay 保持原有
immutable pipeline hash 冲突诊断优先级。回归覆盖缺失阶段字段、错误 source link、失败质量却伪造 fine、替换
fine 的图片来源和 malformed cancel 零副作用。该验证只证明 Python 本地模拟边界，不证明真实 Wan/可灵、Rust、
质量模型、远端 CI 或部署已经运行。
2026-09-03 MiniMax H3 本地 ComfyUI 适配：新增 `build_minimax_h3_workflow()`，按部署约定生成 5 秒 480p T2V graph，支持 turbo/非 turbo；`ComfyUIAdapter` 增加可选 token 查询参数并覆盖提交、历史、取消、下载。仅以 fake HTTP/结构测试验证，未调用真实 GPU 服务、未验证公网 endpoint、未部署。
