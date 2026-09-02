# 持久化与执行边界

本文记录当前仓库已经实现的本地 simulator 加固，以及未来 Rust trusted capability 的迁移边界。
它不把本地 fake provider 或状态文件描述成真实 Wan、可灵、GPU 或云端 exactly-once 执行。

## 当前不变量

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
  会保留，下一次调用负责 reconciliation。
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
实现直接搬到需要及时取消的生产网络路径。

## 证据

本次加固的回归包含：原子 artifact/state 发布失败清理、create 响应丢失后的 intent 恢复、旧
快照 submit/cancel 拒绝、submit/cancel 交错、poll/cancel 交错以及旧状态字段迁移。验证命令：

```powershell
python -m unittest discover -s tests -p "test_*.py"
python -m compileall -q story_video_agent tests
python -c "import json,pathlib,jsonschema; [jsonschema.Draft202012Validator.check_schema(json.loads(p.read_text(encoding='utf-8'))) for p in pathlib.Path('contracts').rglob('*.json')]"
git diff --check
```

测试替身、携带 FFmpeg 的本地媒体测试和 fake HTTP server 都只能证明本地协议/状态机行为；
真实 provider、真实质量模型、Rust 进程、GPU、远端 Actions 和部署环境仍须单独验收。
