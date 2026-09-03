# 持久化与执行边界

本文记录当前仓库已经实现的本地 simulator 加固，以及未来 Rust trusted capability 的迁移边界。
它不把本地 fake provider 或状态文件描述成真实 Wan、可灵、GPU 或云端 exactly-once 执行。

## 当前不变量

在任何 simulator checkpoint、预算预留或 provider side effect 之前，执行入口必须通过纯
`validate_video_pipeline()` 预检。它要求粗生成、裁剪、补段、质量评估四阶段完整且有序，所有
`source_request_id` 指向同一粗请求，质量结果/返工历史与 `fine_request` 一致；精请求还必须保留同一
不可变图片与 story span。v2 额外要求 coarse/fine 各自的 hash-bound control plan 都可验证且携带完全相同的
controls；单个计划 hash 不能证明 fine-only replacement 保留了质量门禁实际评估的约束。阶段专属细化需要新的
版本化 refinement/re-evaluation contract。当前 wire 格式没有可验证的 prompt 派生字段，因而
不能从这个预检证明 fine prompt 的语义等价；生产 Rust capability 需要通过版本化 companion contract 补齐
该语义绑定。

预检只做内存中的验证和 deep copy。对于新建或未完成 run，畸形 pipeline 被拒绝时不得创建 simulator
task、修改预算、保存 checkpoint 或触达 provider；已完成 run 的只读 replay 仍先核对 immutable pipeline hash，
不重新协商或执行 side effect。

一次 provider 任务的本地生命周期按以下顺序落盘：

```text
budget reservation + submission_intent
        -> provider create(request_id)
        -> submitted
        -> poll attempt persisted
        -> provider result + artifact publish + budget settlement
```

取消遵循同样的意图顺序：

```text
cancel_intent -> provider cancel(request_id) -> cancelled
```

`ArtifactStore` 使用内容寻址。目标 digest 文件只在同目录临时文件完整写入、flush/fsync
后通过原子且不可覆盖的 hard-link 发布；同一 digest 的并发发布由先成功建立链接者占据名称，
后者校验已有字节，内容不同则 fail-closed。发布后清理临时硬链接；若进程恰在清理前中断，
最多留下指向同一完整内容的多余 `.tmp` 硬链接，不会成为 digest target，重试可安全复用已发布 artifact。state
snapshot 也使用唯一临时文件、flush/fsync、原子 rename、OS 文件锁和 snapshot fingerprint CAS。单机 simulator 的
submit、poll、cancel 会在 provider side effect 与结果落盘之间保持同一写者围栏，因此旧实例
不能覆盖新 task、预算或 checkpoint。

每个首次写入的 snapshot 同时固定内部 `execution_policy`：`budget_fen`、`price_fen`、
`max_retries` 和 `timeout_polls`。恢复可以省略这些构造参数并使用持久化值，但任何显式冲突都会在
provider I/O 前拒绝；非布尔整数范围、完整字段集和 `reserved_fen + spent_fen <= budget_fen` 也会
fail-closed。恢复还会将每个 task 的 `reserved_fen`（缺失旧终态字段按零）汇总，并要求它精确等于顶层
`reserved_fen`；未终态 task 必须保留固定 policy 单价，终态 task 必须为零。遇到不一致不自动重建
aggregate，以免掩盖部分写入或状态篡改；缺失预留字段只对旧终态记录兼容地视为零。若旧 snapshot 仍有
live task，则唯一的历史预留额会成为首次固定单价；显式价格冲突或多个历史价格一律拒绝，而不静默
重定价。旧 task-only snapshot 会在首次恢复时迁移这组策略并原子重发。该 policy 不属于公开
Rust/provider JSON 契约，生产实现仍须把价格目录、账本和策略版本放进 Rust 的事务边界。

恢复还会把每个 task 当作一个完整的生命周期快照校验：map key 必须与 `request_id` 一致，状态只能是
`queued`、`running`、`succeeded`、`failed` 或 `cancelled`，`poll_count`/`retry_count` 必须是受当前策略
约束的非负整数，events 只能是非空字符串列表；submission/cancel 状态、artifact、失败原因和请求/幂等
fingerprint 也必须与任务终态相容。未知状态、负/布尔计数、畸形事件或空的当前格式字段会在恢复、提交、
轮询、取消、checkpoint 写入和 state 发布前 fail-closed，不会调用 provider 或重写损坏文件。没有
`execution_policy` 和 `scheduling_policy` 的最早 task-only snapshot 仅一次性补足可推导的零计数、空 events、
空 artifact 和已提交/未取消标记；带任一持久策略的 snapshot 缺字段则不猜测性修复。
尤其是 scheduler 已存在而 execution policy 缺失时，恢复会拒绝，而不会以调用方默认预算、重试或超时策略
重绑；带任一持久策略的 retired `timed_out` token 也会被当作损坏的当前格式。带 request/idempotency
fingerprint 与 due time 的当前 task 还须保留 submission/cancel intent，并以对应 terminal state 结束 event
流。这只是最小生命周期语义校验，不替代版本化 event schema 或外部篡改检测。

### 本地 durable due-time 调度

非阻塞轮询层不扩展字段严格匹配的 `execution_policy`，而是在同一 JSON snapshot 中独立固定：

```json
{
  "scheduling_policy": {
    "poll_interval_ms": 0,
    "retry_backoff_base_ms": 0,
    "retry_backoff_cap_ms": 0
  }
}
```

三个字段均为非负非布尔整数，且 cap 不得小于 base。首次实际持久化时绑定该策略；恢复时省略构造参数会
沿用持久化值，显式冲突、字段不完整或非法值在任何 provider I/O 前 fail-closed。零默认值刻意保留历史
同步 simulator 的立即行为；`clock_ms` 是未持久化的测试时钟注入点。`timeout_polls` 仍仅表示次数上限，
本阶段没有把它改成 wall-clock deadline。只提供 `retry_backoff_base_ms` 时，cap 会固定为同一值，表示固定
间隔重试。

每个 live task 持有 `next_poll_at_epoch_ms`：submit 时写为当前 epoch 毫秒，`queued`/`running` 响应后写为
调用返回时的 `now + poll_interval_ms`，可重试错误则写为受 cap 限制的指数退避
`retry_backoff_base_ms * 2 ** (retry_count - 1)`。在 provider create/poll 之前，simulator 会先持久化本次
`poll_count` 与临时 due；普通 transport exception 返回时会从返回时间刷新 due。进程在调用中直接中止时，
只能保留临时 due 与未知 provider 结果，不能把它误称为完整的 crash-safe retry/lease 语义。终态成功、
重试耗尽的失败、取消和 poll-count timeout 都必须将 due 清为 `null`；仍可重试的错误会保留下一次 due。

公开的本地 Python API 是：

- `next_poll(request_id) -> int | None`：只读返回 durable wake-up time；terminal task 返回 `None`。它不是
  worker lease。
- `poll_if_due(request_id) -> dict | None`：在同一 state 写入围栏内检查 due；尚未到期时返回 `None`，不访问
  provider、不增加 `poll_count`、不写 state。到期时最多推进一次轮询（pending submission intent 可能先重放
  一次 `create(request_id)`）；若次数上限已达到则直接终止而不访问 provider poll。terminal task 返回其
  terminal snapshot。
- `poll(request_id) -> dict`：保留为兼容旧同步调用方的强制立即轮询，不等待 due。

取消意图优先于 due 和强制模式：若 `cancel()` 在 provider 边界失败，后续 poll 不会继续触达 provider 或计费，
必须再次调用 `cancel()` 完成对账。

调度 worker 应先观察 `next_poll()`，在围栏外自行安排唤醒，再用 `poll_if_due()` 竞争实际执行；不得在锁内
sleep。旧 snapshot 若没有 `scheduling_policy` 且所有 task 都缺 due，live due 迁移为 `0`，保持原先立即轮询；
旧 terminal 记录可继续没有该字段。task 已带 due 却缺 policy、已声明 `scheduling_policy` 的 snapshot 缺 live
due、任何 live due 非法，或 terminal due 非 `null`，均视为损坏/部分写入并拒绝恢复，不会猜测性修复或改写原文件。

### 本地 FFmpeg 工作目录

`FFmpegMediaProcessor` 不与 simulator state 混用，但同样避免以固定文件名表达“当前输出”。每个 encode
使用唯一隐藏 `.ffmpeg-*.mp4`，只有 FFmpeg 成功退出才重命名为返回路径；每次 concat 和 artifact source
副本也使用唯一临时文件，并在 finally 中清理。这样同一 `work_dir` 的并行裁剪、补段和拼接不会覆盖彼此
的输出或清单。命令以 `-nostdin` 和有限 `timeout_seconds` 执行，异常不会返回未完成输出。

这只隔离本地文件与子进程，不改变 FFmpeg concat demuxer 的限制：它要求兼容 stream，stream-copy 裁剪
可能对齐到关键帧。输入文件、媒体执行资源限制和最终 artifact 发布仍须由生产 Rust capability 另行控制。

### 恢复语义

- `submission_state: pending` 表示 intent 已持久化但 provider create 的结果未知；恢复只重放同一
  `request_id`。FakeProvider 的 create 是幂等测试契约，真实 provider 必须由 Rust capability
  验证官方 idempotency/query 语义。
- provider transport error 不会被伪写成成功或失败；已持久化的 poll 次数、预算预留和 checkpoint
  会保留。普通异常返回时 next due 会按返回时间刷新；进程在调用中停止时只保留 poll 前临时 due，下一次
  到期调用负责 reconciliation。
- 并发旧实例收到 `ConcurrentStateUpdateError` 后会先重载当前 state；调用方必须从新快照重试。
- checkpoint、任务状态和预算仍在同一个 JSON snapshot 中；没有新增第二个无事务日志。

## 外部模式与适配边界

这些项目用于验证设计方向，不作为本仓运行时依赖：

- [Temporal Activity idempotency](https://docs.temporal.io/activity-definition.md#idempotency)：
  可重试 Activity 需要稳定的外部幂等键。本仓将 `request_id` 作为 simulator 的重放键。
- [Temporal Activity scheduled history（固定源码版本）](https://github.com/temporalio/api/blob/10a041c3eb639786707e2a7f5881fee26e7a5ef5/temporal/api/history/v1/message.proto#L420-L457)：
  调度事件把 retry policy 与 timeout 属性保存在 history 中，说明恢复应以已落盘的执行策略为权威。
  本仓没有 Temporal server/history replay，因此对构造参数冲突采用更保守的本地拒绝策略。
- [Prefect flow-run state transition（固定源码版本）](https://github.com/PrefectHQ/prefect/blob/a37d448a4a6703e3c185bd397f56a7df06fb774d/src/prefect/server/models/flow_runs.py#L589-L656)：
  条件写入和行锁是 revision/fencing 的数据库实现参考。
- [Dagster run retries](https://docs.dagster.io/deployment/execution/run-retries)：已物化输出可在
  恢复时复用；本仓用 content-addressed artifact + stage receipt 保留这一路径。
- [Restate key concepts](https://docs.restate.dev/foundations/key-concepts.md)：journal、side-effect
  result 和 single-writer 是未来 Rust outbox 的参考；其 exactly-once 只适用于 Restate invocation，
  不能外推到 Wan 或可灵。
- [ComfyUI execution history（固定源码版本）](https://github.com/Comfy-Org/ComfyUI/blob/3216c62e9962c3babd28a4dfea6e5aef50b8fe16/execution.py#L619-L824)：
  说明 provider history/queue 是外部观察面，不应替代本仓的 durable run state。

未来生产实现应在 Rust trusted capability 的同一数据库事务中写入 run state、budget ledger、
outbox intent/result 和 artifact metadata；跨网络调用使用 lease/epoch 与 provider 官方幂等或
查询接口。Python simulator 的文件锁只覆盖同机、合作式调用，不适用于多机 worker 或生产密钥。
锁会跨越 fake provider 调用以验证确定性次序，因此测试 provider 必须有界超时；不要把这一
实现直接搬到需要及时取消的生产网络路径。这里的 `next_poll_at_epoch_ms` 不是 scheduler lease、
跨机器 worker 协调或 Rust/provider deadline；它尤其不能作为真实 Wan、可灵任务调度、部署或
exactly-once 的证据。

## 证据

本次加固的回归包含：原子 artifact/state 发布失败清理、create 响应丢失后的 intent 恢复、旧
快照 submit/cancel 拒绝、submit/cancel 交错、poll/cancel 交错、旧状态字段迁移，以及当前格式 task 的
未知状态、ID 不一致、负/布尔计数、畸形 events/artifact、缺失 failure detail 和非法 submission 状态在
provider 零 I/O、原 state 零改写下 fail-closed；调度层还覆盖
到期前零 provider I/O/零 state 改写、恰好到期的一次 poll、provider 返回后的 interval 与 capped
exponential backoff、transport error 后重启的 due 保留、所有 terminal 路径清理 due、legacy
迁移和损坏 snapshot 的 fail-closed 行为。验证命令：

```powershell
python -m unittest discover -s tests -p "test_*.py"
python -m compileall -q story_video_agent tests
python -c "import json,pathlib,jsonschema; [jsonschema.Draft202012Validator.check_schema(json.loads(p.read_text(encoding='utf-8'))) for p in pathlib.Path('contracts').rglob('*.json')]"
git diff --check
```

测试替身、携带 FFmpeg 的本地媒体测试和 fake HTTP server 都只能证明本地协议/状态机行为；
真实 provider、真实质量模型、Rust 进程、GPU、远端 Actions 和部署环境仍须单独验收。
