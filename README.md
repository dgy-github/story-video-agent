# Story Video Agent

> 当前版本：`0.1.0a1`（pre-alpha）。支持 CPython 3.11 和 3.12；公开 JSON 契约使用独立 `/v1` 标识。pre-alpha Python API 可能变化，`v1` JSON 字段的破坏性变更必须发布新的契约版本。

独立的故事视频 Agent 项目空间。MVP 将不可变图片 artifact 与故事/镜头 span 组合成
可审计的视频生成请求；真实视频 provider、费用、存储、重试、取消和事件投递由共享的
Rust trusted capability / story-runtime 承担。

默认采用粗到精的五阶段流程：粗生成候选片段、裁剪可用时间段、补充缺失镜头、执行
质量评估，评估达标后才创建精生成请求。每个生成请求都追加保存并通过 request ID 串联，
评估不达标时停止在精生成之前，避免浪费供应商预算。

质量失败会选择最早能够修复缺陷的阶段：人物身份或镜头连续性失败回到粗生成，故事
对齐失败回到裁剪，动作质量或画面伪影失败进入补段。缺失或非法指标按 fail-closed
处理，不会生成精生成请求。

执行入口会先运行纯 `validate_video_pipeline()` 预检，再进行预算预留、checkpoint 写入或
provider 调用。预检固定四个阶段的顺序，验证阶段 request ID、质量门禁、粗/精请求的不可变图片与
故事 span、路由与 v2 控制计划绑定；手工篡改或不完整的 pipeline 会以零 simulator provider、预算和
checkpoint 副作用拒绝。每个 coarse/fine control plan 都独立绑定自己的 request，且当前 v2 要求两者携带
完全相同的 controls，避免质量门禁批准一套约束、精生成却执行另一套。阶段专属细化需要新的版本化
refinement/re-evaluation contract。该预检不执行媒体处理，也不代表真实 provider 或 Rust capability 已运行。

图片必须是 `artifact://sha256/<digest>` 引用，故事输入必须有至少一个稳定 span；不接收
本地路径，不覆盖已有视频产物。裁剪、补段和质量评估在这里仅形成计划，实际媒体处理、
供应商调用、费用控制和不可变产物存储仍由可信 Rust 能力执行。

默认路由计划为 `aliyun/wan` 粗生成和 `kling/kling-video` 精生成；这只是可审计的
provider intent，不代表项目内置任何 API 密钥或绕过 Rust provider。生产环境由 Rust
根据已配置、已授权且有价格目录的 route 执行。

镜头 prompt 显式保留景别、镜头运动、动作因果、情绪递进、跨镜连续性和负面约束；
这些字段只影响 provider-neutral 请求文本，不赋予 Agent 文件、网络、凭据或媒体执行权限。

补段计划也会被规范化为稳定的 `segment_id`、补段目的、0--30 秒时长、故事 span
和验收条件；它仍然是执行输入，不是已生成的视频。实际裁剪、拼接和补段由主项目的
Rust trusted media capability 执行。

## 安装与请求示例

完整的 API 用法、观测 payload 示例、动作单元、失败恢复和真实/模拟边界见
[`docs/USAGE.md`](docs/USAGE.md)。

持久化、side-effect 顺序、并发围栏及外部项目参考见
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

```powershell
python -m pip install --editable ".[test]"
```

```python
from story_video_agent import VideoPromptWorkflow

pipeline = VideoPromptWorkflow("episode-01").build_pipeline(
    "artifact://sha256/" + "a" * 64,
    ["story-package/episodes/1/scenes/2"],
    {"framing": "中景", "motion": "缓慢推近", "action": "角色推门进入"},
    quality={
        "story_alignment": 0.9,
        "identity_consistency": 0.9,
        "motion_quality": 0.9,
        "continuity": 0.9,
        "artifact_free": 0.9,
    },
)
```

返回值只是可审计计划。只有全部质量指标达标时 `fine_request` 才非空；调用方必须把它交给可信 Rust capability，不能将其视为已生成媒体。

## 本地模拟执行

集成测试可使用 `ArtifactStore`、`FakeProvider` 和 `TrustedCapabilitySimulator` 模拟完整执行链：
任务状态轮询、下载校验、预算预留/结算、重试、取消、超时、状态文件恢复，以及确定性的裁剪、
补段和拼接字节变换。模拟器用于验证编排和失败恢复，不代表真实视频编码、供应商 API 或 AI 质量模型。

需要验证媒体血缘时可使用 `run_simulated_artifact_pipeline()`。新建或未完成的 run 要求显式传入
`video-execution-profile/v1`（受控 pipeline 还需 `video-generation-control-plan/v1`），并生成
`video-artifact/v1`、`video-execution-profile/v1`、`video-stage-receipt/v1`、
`video-quality-evidence/v1` 和 `video-run/v1`。每个阶段的输入、输出、父回执和质量证据都绑定到
不可变 artifact；这仍是本地 `simulated_contract_only` 合约测试。当前锁定的 Rust v1 request
仍只有图片输入，fine profile 对处理后视频的引用是未来 capability 的 companion，不能宣称已接入
真实 Wan、可灵、Rust 执行器或质量模型。

模拟 artifact 流水线会在同一个 simulator state 文件中持久化
`simulated-video-run-checkpoint/v1`。用相同的 `run_id` 再次调用
`run_simulated_artifact_pipeline()` 可从最后一个已保存阶段继续；
`cancel_simulated_artifact_pipeline(..., run_id=...)` 会先记录 durable cancel intent，再关闭当前
阶段；若 provider 任务已经成功或失败，已落盘的任务终态优先（粗生成成功后才取消下一阶段）。
已完成 run 的重复读取或取消只校验其 manifest 与所给 pipeline 的 hash/lineage 绑定，不重新协商运行时
capability，也不访问 artifact store 或 provider；重复取消只返回原 manifest。checkpoint 只属于本地模拟器，不是 provider/Rust 生产契约，也不提供
云端任务的 exactly-once 保证；DashScope adapter 的云端 `cancel()` 仍保持 fail-closed。

例如（仅使用 fake provider，不会产生云端请求）：

```python
from story_video_agent.execution import (
    ArtifactStore, FakeProvider, TrustedCapabilitySimulator,
    cancel_simulated_artifact_pipeline, run_simulated_artifact_pipeline,
)

# capability = TrustedCapabilitySimulator(state_path, ArtifactStore(store_path), FakeProvider())
# run_simulated_artifact_pipeline(pipeline, capability,
#     runtime_capabilities=("video-execution-profile/v1",), run_id="run-1")
# cancel_simulated_artifact_pipeline(pipeline, capability,
#     runtime_capabilities=("video-execution-profile/v1",), run_id="run-1")
```

checkpoint 的 revision、receipt 前缀、profile/request hash、artifact lineage、取消和提交标记均
按 append-only 规则校验；这些本地篡改/恢复测试只能证明模拟状态机的约束，不能证明真实 provider、GPU、
Rust 进程、远端 CI 或质量模型已经部署。

模拟器的本地持久化采用了一个更明确的 side-effect 顺序：先将预算预留和
`submission_intent` 写入 state，再调用 `FakeProvider.create()`；取消同样先写
`cancel_intent`。如果模拟 provider 已接受 create 但响应丢失，恢复只会以同一
`request_id` 重放其本地幂等 create，而不会再预留一笔预算。`ArtifactStore` 先写同目录的唯一
临时文件并 flush/fsync，再通过原子且不可覆盖的 hard-link 发布 digest target；同一 digest 的
并发发布只保留先发布的完整文件并校验后者内容。进程可能在发布后、清理临时硬链接前中断，
留下指向同一完整内容的多余 `.tmp` 硬链接，但不会把半成品暴露为 digest target；重试仍可复用已发布 artifact。
state snapshot 仍先写同目录唯一临时文件、flush/fsync，再原子替换。对于同一台机器上遵循 simulator API 的并发写者，state fingerprint
和 OS 文件锁会拒绝旧快照，并在触达 create/cancel/poll 前抛出
`ConcurrentStateUpdateError`；调用方应从已刷新的 state 重试。它不是分布式 lease，也不证明
第三方 provider、Rust capability 或云端 API 的 exactly-once 语义。

首次实际写入的 simulator state 还会固定 `execution_policy`（预算、单任务价格、最大重试和
poll 次数上限）。重启时省略这些构造参数会恢复该策略；显式传入不同值、非法数值，或载入的
预算总额超过策略时都会在触达 provider 前 fail-closed。恢复还会重新汇总每个 task 的
`reserved_fen`（旧终态 task 缺失该字段时按零处理），要求与顶层 `reserved_fen` 精确一致；不一致
不会自动修复或覆盖原 state。未终态 task 的预留还必须等于持久化单价，终态 task 必须为零；只有旧
终态记录可把缺失字段兼容地视为零。含未终态任务的旧 state 会由其唯一预留金额推导首次单价；显式
冲突或多个历史预留价格会拒绝恢复，而不会静默重定价。旧 state 缺字段时只迁移一次并原子保存。
这防止本地测试进程通过重启放宽自己的费用/重试边界，不替代生产 Rust 的价格目录和事务账本。

### 持久化的非阻塞轮询（本地 simulator）

`TrustedCapabilitySimulator` 还可以把轮询节奏写入同一个 state snapshot。构造器的可选参数为
`poll_interval_ms`、`retry_backoff_base_ms` 和 `retry_backoff_cap_ms`；三者必须是非负的非布尔整数，且
`retry_backoff_cap_ms >= retry_backoff_base_ms`。首次实际写入的 state 会固定独立的顶层
`scheduling_policy`，恢复时省略参数会沿用它，显式冲突或非法持久化策略会在 provider I/O 前拒绝。
只提供 `retry_backoff_base_ms` 时，cap 会固定为同一值，表示固定间隔重试。`clock_ms` 仅用于注入可重复的
测试时钟，不会写入 state。

每个未终态 task 的 `next_poll_at_epoch_ms` 是绝对 epoch 毫秒：新提交在当前时间到期；provider 返回
`queued`/`running` 后设为调用返回时的 `now + poll_interval_ms`；可重试错误按
`base * 2 ** (retry_count - 1)` 计算并以 cap 截断。跨 provider create/poll 前，已增加的 `poll_count` 与临时 due
会先持久化；普通 transport exception 返回后，会以返回时间刷新 due，避免立即重试。若进程在调用中直接中止，
只能保留该临时 due 与未知结果，仍须由生产 Rust outbox/lease 解决。成功、失败、取消和次数超时都会把该字段
清为 `null`；仍可重试的 provider `failed`/transient error 不会清 due。`timeout_polls` 仍是轮询次数上限，
不是墙钟 deadline。

```python
due = capability.next_poll("r1")       # int | None；只读观察，不访问 provider
result = capability.poll_if_due("r1")  # 未到期为 None；到期最多执行一次 provider poll
result = capability.poll("r1")         # 兼容旧调用方的强制立即轮询
```

`poll_if_due()` 在本地单写者围栏内完成到期检查和 provider 操作；未到期调用不改 state 字节、不增加
`poll_count`、不触发 provider I/O。到期时最多推进一次轮询（若仍有 pending submission intent，可能先重放一次
`create(request_id)`）；若次数上限已达到，会直接记录 timeout 而不再触发 provider poll。调用方负责根据
`next_poll()` 自行安排唤醒，不应在 state 锁内 sleep。已持久化的取消意图会阻止后续 poll，直到 `cancel()`
成功与 provider 对账；这条路径返回/抛出的是取消待处理，而不是继续计费。
旧 snapshot 若没有 `scheduling_policy`，且所有 task 都缺 due 时，live task due 会迁移为 `0`（立即可调度），
旧 terminal task 可继续缺字段；task 已带 due 却缺 policy、已经声明策略却缺 live due，或 terminal task 带非空
due，都会 fail-closed 且不重写原文件。

这些接口只是同机 JSON simulator 的 durable due-time 模型：不是 scheduler lease、跨机器 worker 协调、
数据库事务、真实 provider 的 deadline/幂等语义，也不是 Wan、可灵、Rust trusted capability、远端 CI 或部署
已经运行的证据。

`motion-track/v1` 是动作单元之外的 source-bound 派生轨迹格式，支持 actor joint、object 和
camera tracks，并固定线性位置、最近邻可见性和 relative-progress 重采样语义。构建器只校验
外部检测结果，不调用姿态、物体或相机模型；真实模型接入和权重管理仍属于部署环境。

## 自托管开源 HTTP 后端

项目提供 `ComfyUIAdapter`，对接自托管 ComfyUI 的本地 HTTP API：提交 API workflow 到
`POST /prompt`，读取 `GET /history/{prompt_id}`，通过 `GET /view` 下载输出，并使用
`POST /interrupt` 取消任务。ComfyUI 本身是 GPL-3.0 项目；Wan2.1、LTX-Video 和 CogVideo
等模型/推理项目可作为本地工作流后端（各自许可证和模型条款必须单独审核）。本仓库不下载
模型、不启动 GPU 服务，也不声称这些开源项目提供云端免费额度。适配器的本地 fake HTTP
测试验证了请求、历史、输出引用、下载和取消路径。适配器只接受无凭据的绝对 HTTP(S)
地址，拒绝重定向，并将 `/view` 下载收敛为经编码、命名空间校验且有响应大小上限的输出引用。
历史中存在预览图与视频时，会优先选择视频候选。这不是真实 ComfyUI/GPU 部署验证。

`build_video_workflow()` 提供可参数化的 API graph 模板（prompt、负面词、帧数、尺寸、seed、
输入图片），服务器端 checkpoint 名称需由部署配置替换；模板不会假定 Wan/LTX 自定义节点已安装。

安装测试依赖后，`FFmpegMediaProcessor` 会使用 `imageio-ffmpeg` 携带的 FFmpeg 二进制真实生成
合成 MP4，并执行裁剪、补段和 concat。每次 encode、源副本和 concat 清单使用唯一临时路径，成功后才
发布输出；命令禁用 stdin、受可配置本地超时约束，并拒绝控制字符路径。测试只验证容器、并发路径隔离与
artifact 完整性，不把合成色块视频当作 AI 生成结果。

`rust_bridge.append_generation_request()` 只接受锁定 Rust `video-generation-request/v1` 的严格
字段，并生成主项目 `media-project-capability-v1` envelope；`normalize_gateway_task_status()`
对齐异步 gateway status 契约并对未知状态/缺失结果 fail-closed。受控请求不能把 bundle 塞进
Rust v1：`prepare_rust_execution()` 会校验 hash 绑定的 companion plan，未声明
`video-generation-control-plan/v1` capability 时返回 `blocked`。

`DashScopeWanAdapter` 已按 BugleCat 的 `ncx-provider` 实现对齐：默认模型为
`wan2.1-t2v-turbo`，调用 `/services/aigc/video-generation/video-synthesis`，使用异步
task polling 和 1–10 秒时长约束；轮询默认首请求立即发出，后续非终态查询间隔 15 秒，且仍受
`max_polls` 上限约束。构造器只接受无凭据、无 query/fragment 的绝对 HTTP(S) 基础地址；带 Bearer
key 的请求拒绝重定向、默认最多读取 2 MiB 响应，并对畸形 JSON/`output` fail-closed。密钥不会写
日志、prompt 或 artifact。测试使用本地 fake HTTP server，因此不会产生阿里云费用。BugleCat 当前只验证
提交与轮询契约，未验证任务取消 endpoint；因此 `cancel()` 明确抛出
`NotImplementedError`，由 Rust capability 负责持久化取消状态，避免伪造云端取消成功。

`DashScopeWanAdapter.from_environment()` 遵循 BugleCat 的安全回退顺序：
`DASHSCOPE_WORKSPACE_KEY`/`NANOCODEX_DASHSCOPE_WORKSPACE_KEY` → `DASHSCOPE_API_KEY` →
`NANOCODEX_VL_API_KEY`。BugleCat 的
`vl_api_key` 是配置文件字段，不会被本项目直接扫描或打印；安全配置加载后应显式传给构造器。

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

## Provider adapter contract

场景级约束可通过 `build_scene_control_bundle()` 生成，统一包含相机/人物轨迹、物体所有权、双人因果、遮挡身份、跨镜状态、面部事件和对白时间轴。它用于约束与验收视频翻译，不是人体或面部识别模型本身。

真实检测器可通过 `observations_to_scene_bundle()` 接入同一数据边界：MediaPipe/OpenPose 的带时间戳姿态会被解释为人物根轨迹（可选逐帧相机轨迹），YOLO 物体事件、ByteTrack 遮挡身份、InsightFace 面部事件和 Whisper ASR 会一并生成场景 bundle，并保留 `source`、`confidence` 和样本数。模型安装和权重管理属于外部运行环境；缺少时间戳、根关节或非法来源会 fail-closed。

`VideoPromptWorkflow.build_pipeline(..., observations=..., scene_requirements=..., previous_shot=...)` 会把原始观测解释为带 applicability 与证据状态的 `scene-control-bundle/v2`。只要存在场景/动作控制，流水线就使用 `video-generation-pipeline/v2`：粗/精 request 保持严格 Rust v1，控制内容只进入按 request hash 绑定的顶层 `control_plans`；不能把 plan 当作真实 Rust capability 已部署的证明。传入内置经典动作单元时会自动生成确定性动作控制 bundle；场景或动作门禁失败时不会创建精生成请求。

默认 Python 工作流仅生成 provider-neutral intent，不执行网络请求、鉴权、取消、计费或
artifact 写入。`DashScopeWanAdapter` 和 `ComfyUIAdapter` 是需要显式实例化的协议连接器，
其本地 fake HTTP 测试不等同于真实云服务验证。受支持的审计路由是 `aliyun/wan`（粗生成）和
`kling/kling-video`（精生成）。未知路由、状态或错误码均 fail-closed；Rust trusted capability
负责把 intent 映射到已授权的官方 API。
契约见 `contracts/media-agent/provider-*.json`，版本遵循 SemVer：同一主版本保持字段兼容，
破坏性变更递增主版本。

安全边界：仓库不包含模型密钥、真实请求样本、受保护素材或供应商 URL。生产部署必须通过
外部 secret 管理和价格目录注入凭据，并记录可审计 request ID。
