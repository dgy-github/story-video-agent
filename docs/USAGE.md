# Story Video Agent 使用与交接说明

本文档以当前 `main` 分支代码为准。项目是一个 provider-neutral 的视频翻译编排层：它生成可审计的请求、动作约束和场景约束，媒体执行由外部 provider 或主项目 Rust capability 负责。文中带有 `simulated` 或 `simulated_contract_only` 的结果都只是本地替身证据，不得当作真实 Wan/可灵、GPU、Rust 生产进程或线上质量模型已经运行的证明。

## 1. 能力边界

| 能力 | 当前实现 | 当前证据 | 尚未证明 |
| --- | --- | --- | --- |
| 粗到精编排 | 已实现 | 本地单元/集成测试 | 线上长任务运行 |
| Wan DashScope HTTP adapter | 已实现协议调用 | 本地 fake HTTP 测试 | 真实账号、费用、线上下载 |
| DashScope 任务取消 | fail-closed | 未验证 endpoint | 官方取消语义 |
| ComfyUI HTTP adapter | 已实现 | 本地 fake HTTP 测试 | GPU 节点和模型工作流部署 |
| FFmpeg 裁剪/补段/拼接 | 已实现本地媒体处理 | 携带 FFmpeg 的真实 MP4、并发路径隔离测试 | AI 生成素材质量 |
| artifact 血缘、预算、重试、恢复 | 已实现模拟 trusted capability 与 append-only receipt | 端到端模拟/篡改拒绝测试 | 主项目 Rust 生产进程 |
| 动作单元、骨架与 motion track | 已实现确定性参考模型和 source-bound 轨迹契约 | bundle/schema/轨迹测试 | 真实姿态模型推理 |
| 观测 → 场景约束 | 已实现 v2 证据门禁解释器 | 观测转换与缺证据拒绝测试 | MediaPipe、YOLO、ByteTrack 等真实模型输出 |
| 视觉质量模型 | 只有指标门禁 | fail-closed 测试 | 真实质量检测模型 |
| GitHub Actions | workflow 已提交并推送 | 本地配置检查；最新远端运行未全绿 | GitHub 远端运行结果 |

本仓库未部署 GPU 服务，也未在仓库内保存密钥。提交、推送和远端 CI 的当前状态必须以 `git` 与 GitHub Actions 的实际记录为准，不能由本文档推断。

## 2. 安装与验证

```powershell
python -m pip install --editable ".[test]"
python -m unittest discover -s tests -p "test_*.py"
python -m compileall -q story_video_agent tests
python -c "import json,pathlib,jsonschema; [jsonschema.Draft202012Validator.check_schema(json.loads(p.read_text(encoding='utf-8'))) for p in pathlib.Path('contracts').rglob('*.json')]"
git diff --check
```

测试不需要真实 API key，不会产生云端费用。跨仓 Rust parity 在未配置
`MICROCODEX_MAIN_CONTRACTS` 时会跳过；配置后才会比较锁定 revision。测试数量和结果以命令输出为准。

## 3. 最小视频编排

```python
from story_video_agent import VideoPromptWorkflow

workflow = VideoPromptWorkflow("episode-01")
pipeline = workflow.build_pipeline(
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

`pipeline["stages"]` 固定包含：

1. `coarse_generation`：默认路由 `aliyun/wan` / `wan`。
2. `crop`：限制在粗片段时长内的裁剪区间。
3. `supplement`：补段意图，不是已经生成的媒体。
4. `quality_assessment`：所有质量指标都达到阈值才允许精生成。

达标时 `pipeline["fine_request"]` 才非空，默认路由为 `kling/kling-video`。返回值是 intent，不是视频文件；必须交给可信 Rust capability 或显式 adapter 执行。

如果 pipeline 会跨进程存储、传输或人工编辑，应在提交前显式调用 `validate_video_pipeline(pipeline)`。执行器也会
强制执行同一预检：四个阶段必须完整有序，裁剪/补段/质量/精生成必须绑定到同一粗 request，质量通过与
`fine_request` 必须同时成立，粗/精请求必须使用同一不可变图片和 story spans。受控 v2 pipeline 还要求
所有 companion control plan 的哈希有效，且当前 v2 要求 coarse/fine controls 完全一致；阶段专属细化需先
设计新的 refinement/re-evaluation contract。预检失败时，新建或未完成模拟 run
不会写 checkpoint、预留预算或触达 fake provider；这只是本地 fail-closed 行为，不是真实 Wan、可灵或 Rust
执行的证明。

### Artifact 驱动的本地模拟执行

`run_simulated_artifact_pipeline()` 是普通模拟器的血缘增强版。新建或未完成的 run 要求显式模拟 capability
`video-execution-profile/v1`；若 pipeline 带 scene/action controls，还需要
`video-generation-control-plan/v1`。其输出是 `video-run/v1`，其中每一阶段都有
`video-stage-receipt/v1`：输入/输出 artifact、父 receipt hash、generation profile hash 和质量
evidence hash 必须闭合。fine receipt 只能消费质量 evidence 实际评估过的处理后视频，质量拒绝、
预算不足和本地执行错误都会形成终态 receipt。

所有这些记录固定标记为 `simulated_contract_only` / `simulated: true`。`video-execution-profile/v1`
中的 fine `source_video` 是未来 Rust capability 的 companion 输入，不会被塞进当前严格的 Rust
`video-generation-request/v1`。因此它不能作为已调用真实 Wan/可灵、已部署 Rust 或已运行质量模型的证据。

流水线中间状态会和 simulator 的 task/budget 状态一起写入本地状态文件，内部格式为
`simulated-video-run-checkpoint/v1`。相同 `run_id` 的后续调用会校验 pipeline hash、profile/request
hash 和已有 receipt 前缀后继续未完成阶段；已写入的 artifact 使用内容寻址，因此重复恢复不会改变其引用。
取消入口是 `cancel_simulated_artifact_pipeline(pipeline, capability, run_id=..., runtime_capabilities=...)`：
它只对 checkpoint 当前拥有的 request ID 设置 durable cancel intent；若 provider 任务已经成功、失败或
取消，任务终态优先，成功的粗生成会先写入成功 receipt，再在下一阶段收口取消。已完成的 run 重复调用
会用所给 pipeline 校验已落盘 manifest 的 hash/lineage 绑定，无需当前 runtime capability，也不重复提交、
计费、读取 artifact 或访问 provider。该 checkpoint 是 simulator 内部格式，不能
直接交给 Rust/provider；真实云端取消仍由 trusted capability 决定，DashScope Python adapter 未验证取消
endpoint 时会 fail-closed。

### 本地 FFmpeg 媒体处理边界

`FFmpegMediaProcessor` 是本地测试/工具层，不接受网络 URL，也不触发 provider。每次编码先写入唯一隐藏
临时输出，FFmpeg 成功返回后才以新文件名发布；concat 使用唯一 `ffconcat` 清单，source artifact 也使用
唯一临时副本，因而同一个 `work_dir` 的并发调用不会因固定 `out_N.mp4`、`source.mp4` 或 `concat.txt`
互相覆盖。命令追加 `-nostdin`，默认 60 秒超时（可用 `timeout_seconds` 收紧）；失败或超时会删除本次
隐藏临时输出。输入只接受有限时间、受限的合成色彩/尺寸、存在的本地文件和无控制字符 concat 路径。

concat 仍使用 FFmpeg 的 stream-copy 语义：输入文件必须具有兼容的 stream/codec/time-base，裁剪也可能受
关键帧限制；不兼容媒体会以本地 FFmpeg 错误失败，而不会伪造成功。相关 quoting 与 concat 约束参见
[FFmpeg concat demuxer 文档](https://ffmpeg.org/ffmpeg-formats.html#concat)。这不是 GPU、AI 视频质量、云端
artifact store 或生产 Rust media capability 的验证。

最小调用形态（不会访问网络）：

```python
from story_video_agent.execution import (
    cancel_simulated_artifact_pipeline, run_simulated_artifact_pipeline,
)

runtime = ("video-execution-profile/v1",)
run_simulated_artifact_pipeline(pipeline, capability, run_id="run-1",
                                runtime_capabilities=runtime)
cancel_simulated_artifact_pipeline(pipeline, capability, run_id="run-1",
                                   runtime_capabilities=runtime)
```

如果进程在 submit、poll 或本地媒体变换之间退出，恢复证据只覆盖已经原子写入 checkpoint 的阶段；
它不承诺第三方 provider 的 exactly-once 执行，也不替代真实部署下的超时、重试、取消和 artifact-store
验收。

本地 simulator 对跨 side-effect 边界采取以下顺序：先持久化 `submission_intent` 与预算预留，
再调用 `FakeProvider.create()`；先持久化 `cancel_intent`，再调用 `FakeProvider.cancel()`。create
响应丢失后，状态中的 `submission_state: pending` 只能用原 `request_id` 恢复，绝不会再建立第二笔
本地预算预留。这个重放成立的前提是 `FakeProvider.create(request_id)` 的测试契约幂等；不能据此推断
Wan、可灵或任意真实 provider 接受相同 request ID 时也具有 exactly-once 保证。

`ArtifactStore` 先将内容完整写入同目录唯一临时文件并 flush/fsync，再以原子且不可覆盖的 hard-link 发布
content-addressed digest target；并发写入同一 digest 时会校验先发布者的字节。进程可能在发布后、清理
临时硬链接前中断，留下指向同一完整内容的多余 `.tmp` 硬链接，但不会暴露未完成字节，重试仍可复用已发布 artifact。simulator state
同样写入同目录唯一临时文件，在 flush/fsync 后原子替换。对于同一台机器、同一 state file 且
遵循 simulator API 的并发写者，OS 文件锁与 snapshot fingerprint 在 create/cancel/poll 之前检测旧快照，
并抛出 `ConcurrentStateUpdateError`，同时把该实例重新载入到当前 state。调用方应从当前 state 重试；
它不是跨机器 lease、数据库事务或真实 provider 的幂等保证。

## 4. 观测结果接入场景约束

`observations_to_scene_bundle()` 不运行模型，只解释模型已经产生的 provider-neutral payload：

```python
from story_video_agent import VideoPromptWorkflow

def payload(kind, source, data):
    return {
        "schema": f"{kind}-observation/v1",
        "source": source,
        "confidence": 0.9,
        "data": data,
        "evidence_refs": [{
            "artifact_ref": "artifact://sha256/" + "b" * 64,
            "start_seconds": 0,
            "end_seconds": 1,
            "story_span": "scene:1",
        }],
    }

observations = {
    "pose": payload("pose", "mediapipe", [
        {"time_seconds": 0, "joints": {"hip_l": [0, 0], "hip_r": [0.2, 0]}},
        {"time_seconds": 1, "joints": {"hip_l": [0.3, 0], "hip_r": [0.5, 0]}},
    ]),
    "objects": payload("object", "yolo", []),
    "occlusion": payload("occlusion", "bytetrack", []),
    "face": payload("face", "insightface", []),
    "asr": payload("asr", "whisper", []),
}

# 每个约束必须显式声明：不能把空 detector payload 当作“通过”。
scene_requirements = {
    "camera_actor": "required",
    "ownership": "not_applicable",
    "interaction": "not_applicable",
    "occlusion": "not_applicable",
    "continuity": "required",
    "dialogue": "not_applicable",
    "face": "not_applicable",
}

pipeline = VideoPromptWorkflow("episode-01").build_pipeline(
    "artifact://sha256/" + "a" * 64,
    ["scene:1"],
    {"motion": "固定镜头", "facing_direction": "right", "evidence_refs": [{
        "artifact_ref": "artifact://sha256/" + "b" * 64, "start_seconds": 0, "end_seconds": 1,
    }]},
    previous_shot={"facing_direction": "right", "evidence_refs": [{
        "artifact_ref": "artifact://sha256/" + "b" * 64, "start_seconds": 0, "end_seconds": 1,
    }]},
    observations=observations,
    scene_requirements=scene_requirements,
    quality={
        "story_alignment": 0.9, "identity_consistency": 0.9,
        "motion_quality": 0.9, "continuity": 0.9, "artifact_free": 0.9,
    },
)
```

解释规则：

- pose 必须带 `0..5` 秒内严格递增的 `time_seconds`，并能从 `hip_l`/`hip_r`、`hip`、`pelvis`、`shoulder_l` 或 `head` 推导人物根轨迹；逐帧 `camera` 可选，缺省为零轨迹。
- object 观测可在条目中携带 `event`/`actor`，或使用 `events` 数组生成接触、抓握、转移、释放状态机。
- occlusion、face、ASR 数据直接进入对应约束校验；ASR 区间必须递增且不超过 5 秒。
- 原始观测入口生成 `scene-control-bundle/v2`。每个组的 `evidence.status` 是 `satisfied`、`violated`、`not_applicable` 或 `insufficient_evidence`：只有调用方显式写 `not_applicable` 才不阻断；`required` 但缺少样本、来源或内容寻址的 `artifact_ref + 时间范围` 会阻止精生成并返回最早可修复阶段。连续性要求前后镜头各提供一个 evidence reference。
- 非法来源、缺根关节、倒序时间、非有限坐标、不完整 payload 或不完整 applicability manifest 会拒绝构建，不会降级成“看起来可用”的请求。

受控流水线使用 `video-generation-pipeline/v2`：粗/精 request 只保留 Rust v1 严格字段，
各观测来源、置信度、样本数和 bundle 放在对应的 `control_plans[].plan` 中，并由
`request_sha256` / `controls_sha256` 绑定。不要把 bundle 复制回 request；没有显式
`video-generation-control-plan/v1` runtime capability 时，模拟执行也会在提交前返回 `blocked`。

## 5. 五秒动作单元

当前内置动作：`turn_and_leave_v1`、`walk_three_steps_stop_v1`、`sit_down_v1`、`pick_up_object_v1`、`hand_over_object_v1`。

```python
from story_video_agent import (
    VideoPromptWorkflow, classic_action_unit, generate_action_bundle,
)

unit = classic_action_unit("turn_and_leave_v1")
action_bundle = generate_action_bundle(unit, sample_fps=4)

pipeline = VideoPromptWorkflow("episode-01").build_pipeline(
    "artifact://sha256/" + "a" * 64, ["scene:1"], {},
    action_unit=unit,
    action_control_bundle=action_bundle,
    action_metrics={
        "pose_trajectory": 0.9, "timing": 0.9, "spatial_path": 0.9,
        "contact": 0.9, "semantics": 0.9, "camera": 0.9,
    },
    quality={
        "story_alignment": 0.9, "identity_consistency": 0.9,
        "motion_quality": 0.9, "continuity": 0.9, "artifact_free": 0.9,
    },
)
```

受控流水线也可以显式调用 `build_pipeline_v2(...)`；`build_pipeline(...)` 在这些输入生成实际
scene/action bundle 时会自动选择 v2。`build_request()` 只构造严格 Rust v1 request；需要单个受控请求时使用
`build_request_with_controls()`，其返回 `{request, control_plan}`。

如果只传入内置 `action_unit`，工作流会自动生成确定性 `action_control_bundle` 并放入 v2
companion plan；动作指标缺失或低于阈值、镜像方向、缺阶段、接触断裂等硬失败都会阻止精生成，
并记录 `action_translation` 返工阶段。

外部姿态、物体或相机检测器的结果可使用 `build_motion_track()` 封装为 `motion-track/v1`。它将
actor joint、object、camera 三类轨迹绑定到源视频 artifact，显式记录 source/render 半开时间区间、
fps、帧号、逐点可见性/置信度和固定重采样规则（linear position + nearest visibility +
relative-progress）。构建器不运行任何模型；它只是未来视频约束 capability 的可验证输入。

## 6. Provider 与密钥边界

### DashScope Wan

`DashScopeWanAdapter` 对齐 BugleCat 的 Wan 契约：

- 基础地址：`https://dashscope.aliyuncs.com/api/v1`
- 模型：`wan2.1-t2v-turbo`
- 提交：`POST /services/aigc/video-generation/video-synthesis`
- 异步头：`X-DashScope-Async: enable`
- 轮询：`GET /tasks/{task_id}`

适配器首轮立即查询，后续仍为 `PENDING`/`RUNNING` 时默认每 15 秒查询一次，最多执行
`max_polls` 次；可通过构造器或 `from_environment()` 的 `poll_interval_seconds` 调整，必须是
有限正数。这样不会在长任务期间忙轮询；测试可替换 `story_video_agent.dashscope.time.sleep`。
`base_url` 必须是无凭据、query 或 fragment 的绝对 HTTP(S) URL。为避免将 Bearer key 带到未授权
的重定向目标，适配器拒绝 HTTP 重定向；每个成功或错误响应默认最多读取 2 MiB，可通过
`max_response_bytes` 显式收紧。根 JSON、`output` 对象或 `results` 类型畸形时会 fail-closed。
这只保护 adapter 的协议边界，不替代生产 Rust capability 的 secret、代理、预算或下载策略。
推荐通过 `DashScopeWanAdapter.from_environment()` 读取环境变量，优先级为：
`DASHSCOPE_WORKSPACE_KEY` → `NANOCODEX_DASHSCOPE_WORKSPACE_KEY` → `DASHSCOPE_API_KEY` → `NANOCODEX_VL_API_KEY`。日志、prompt、artifact 中不得出现 key。BugleCat 未证实取消 endpoint，所以 `cancel()` 明确抛出 `NotImplementedError`；不要把它包装成取消成功。

### ComfyUI

MiniMax H3 质量基线（默认配置）：

```text
864×480
124 frames
24fps
20 steps
turbo=false
```

`ComfyUIAdapter` 只面向显式传入的自托管 `base_url`，调用 `/prompt`、`/history/{id}`、`/view` 和 `/interrupt`。可选 `token=` 参数会以 URL 查询参数附加到每个请求；建议从环境变量读取，代码和日志不得硬编码。`base_url` 必须是无凭据、query 或 fragment 的绝对 HTTP(S) URL，不能包含空白或控制字符；适配器拒绝重定向，因而请求不会静默离开显式配置的 ComfyUI 端点。成功和错误控制面响应均限制为默认 2 MiB，下载默认限制为 512 MiB，畸形 JSON、非对象响应和超限错误正文都会 fail-closed。

可用 `ComfyUIAdapter.from_environment()` 读取 `MINIMAX_H3_COMFYUI_BASE_URL`（必填）和
`MINIMAX_H3_COMFYUI_TOKEN`（可选）。

输出下载只接受适配器生成的规范 `/view?filename=...&subfolder=...&type=...` 引用，且会拒绝路径穿越、ComfyUI `[input]`/`[output]`/`[temp]` 注解、控制字符、Windows 设备别名和非 `output`/`temp` 命名空间。`output_reference()` 会先跨全部节点查找视频候选（旧版 `gifs`/`videos`，或当前 ComfyUI `images` 的 `animated` 标记/视频后缀），再回退到普通图片，避免预览图遮住最终视频。该规则参考固定版本的 [ComfyUI `SavedImages` UI 序列化](https://github.com/Comfy-Org/ComfyUI/blob/3216c62e9962c3babd28a4dfea6e5aef50b8fe16/comfy_api/latest/_ui.py#L44-L55)；自定义节点仍可能有非标准 history 字段。`build_minimax_h3_workflow()` 提供 MiniMax H3 T2V graph（默认 864×480、124 帧、24fps、turbo 8 步），`turbo=False` 时移除 LoRA 并使用 20 步；它只生成 payload，不证明服务器模型已安装或真实视频质量。项目不下载权重、不启动 GPU 服务。

## 7. 失败、预算与恢复

主项目的 Rust capability 负责真实网络、预算、artifact、重试、取消、超时和恢复。本仓库的 `TrustedCapabilitySimulator` 仅用于本地验证这些状态转换：

- 提交按 `request_id` 幂等，先预留预算，成功后结算。
- provider side effect 前分别记录 submission/cancel intent；响应或进程中断后的结果仍可能未知，只能
  用同一 provider idempotency/query 语义协调，不能伪造成功或取消结果。
- transient error 在 `max_retries` 内重试；耗尽则释放预留金额。
- 取消和超时是终态，重复调用保持幂等；为兼容 Rust `media-gateway-task-status/v1`，超时编码为 `state: failed`、`error: timeout`，而不是额外的 wire status。
- 成功下载必须通过 base64 解码和 SHA-256 artifact 完整性校验。
- 进程重启后从状态文件恢复未完成任务。
- 首次实际持久化的 state 固定 `execution_policy`：`budget_fen`、`price_fen`、`max_retries` 和
  `timeout_polls`。恢复时未传参数会重用它；显式冲突、非法数值或已超过该预算的 state 均在 provider
  I/O 前拒绝。恢复会重新汇总 task 的 `reserved_fen`（旧终态 task 缺失该字段视为零），并要求精确等于
   顶层 `reserved_fen`；不一致会拒绝且不改写原 state，不会由程序猜测性修复。缺少字段的旧 state
   只按首次恢复时给定值（其余使用默认值）迁移一次。未终态 task 还必须恰好预留持久化单价，终态
   task 必须为零；缺失预留字段仅对旧终态记录兼容。若旧 state 存在 live task，唯一历史预留额会
   固定首次单价；显式不同价格或多个历史价格会在 I/O 前拒绝，避免静默重定价。
- 每个 task 会作为完整生命周期快照校验：task map key 必须匹配 `request_id`，状态只能为
  `queued`/`running`/`succeeded`/`failed`/`cancelled`，poll/retry 计数必须是受策略约束的非负整数，
  events 必须是非空字符串列表；提交/取消标记、artifact、失败原因和请求 fingerprint 必须与该终态一致。
  当前格式 state 的任一不一致会在恢复或 submit/poll/cancel/checkpoint/state 写入前以零 provider I/O
  拒绝，并保留原 state 文件；最早的无执行/调度策略 task-only state 才允许一次性补足可推导的默认字段。
  已有 `scheduling_policy` 却缺 `execution_policy` 时不会按调用方默认预算、重试或超时策略重绑；任一
  持久策略下的 retired `timed_out` 状态同样会 fail-closed。带 request/idempotency fingerprint 与 due time
  的当前 task 必须保留 submission/cancel intent，terminal event 必须以该 task state 收尾；这只校验最小的
  生命周期事实，不是完整 event grammar 或 state 文件防篡改机制。

### 非阻塞轮询与 durable due time（仅本地 simulator）

`TrustedCapabilitySimulator` 的轮询节奏可通过构造参数配置：
`poll_interval_ms`、`retry_backoff_base_ms`、`retry_backoff_cap_ms`。它们会被独立保存为顶层
`scheduling_policy`，不是公开的 Rust/provider request 字段。值必须是非负的非布尔整数，且 cap 至少为
base；首次实际写入后，恢复时省略参数会使用已保存策略，显式冲突或非法策略会在 provider I/O 前拒绝。
可选的 `clock_ms` 只用于注入确定性测试时钟，不会写入 state。零默认值保持既有同步行为。
只提供 `retry_backoff_base_ms` 时，cap 会固定为同一值，表示固定间隔重试。

live task 的 `next_poll_at_epoch_ms` 是持久化的绝对 epoch 毫秒：

- `submit()` 在当前时间写入初始 due；
- provider 返回 `queued` 或 `running` 时，due 为调用返回时的 `now + poll_interval_ms`；
- 可重试错误时，due 为 `now + min(base * 2 ** (retry_count - 1), cap)`；
- 终态成功、重试耗尽的失败、取消和 `timeout_polls` 次数超时均把 due 清为 `null`；仍可重试的错误会保留 due。

在跨 provider create/poll 边界前，模拟器会先保存本次 `poll_count` 和临时 due；普通 transport exception 返回后，
会按返回时间刷新 due，避免立即形成忙重试。若进程在调用中直接停止，只能保留临时 due 与未知 provider 结果，
须在下一次到期后协调；完整的 crash-safe outbox/lease 属于生产 Rust 边界。`timeout_polls` 仍是次数上限，
不是墙钟 deadline。

```python
due = capability.next_poll("r1")       # int | None；只读，不访问 provider
result = capability.poll_if_due("r1")  # 未到期 None；到期最多一次 provider poll
result = capability.poll("r1")         # 强制立即 poll，兼容旧同步调用方
```

`poll_if_due()` 在 simulator 的本地写锁内完成到期检查与实际操作。调用早于 due 时返回 `None`，不触发
provider、不递增 `poll_count`，且 state 文件字节不变；到期（包括恰好相等）才最多推进一次轮询；若 task
仍有 pending submission intent，可能先重放一次 `create(request_id)`。若 `timeout_polls` 已达到则直接记录
timeout，不触发 provider poll。已持久化的取消意图会阻止后续 poll，直到 `cancel()` 成功对账；terminal task
再次调用会返回其终态快照，`next_poll()` 返回 `None`。worker
应在锁外依据 `next_poll()` 安排唤醒，不能在锁内 `sleep`。

兼容规则：没有 `scheduling_policy` 且所有 task 都缺 due 的旧 state，其 live due 会迁移为 `0`（立即可调度），
旧 terminal task 可继续缺字段；task 已带 due 却缺 policy、已经声明策略却缺 live due、live due 不是非负整数，
或 terminal due 不是 `null`，都会 fail-closed 且保留原 state 字节不变。

这些接口只证明同机、合作式调用的 JSON simulator 状态转换；不等同 scheduler lease、跨机器 worker、
数据库事务、真实 provider deadline/幂等或 Rust trusted capability。当前没有由此证明真实 Wan、可灵、远端
Actions、GPU、质量模型或生产部署已运行。

模拟器输出不能证明真实 provider、真实视频编码或真实质量模型可用。

### 持久化设计参考

本仓没有引入 Temporal、Prefect、Dagster 或 Restate runtime。以下仅是本地 simulator 与未来 Rust
trusted capability 的架构参考：Temporal 建议用稳定 idempotency key 重放 Activity；Prefect 用唯一键与
行锁保护 state transition；Restate 把 side effect 及其结果记入 journal 并维持单写者。对应实现应在
生产 Rust 边界中把 run state、budget ledger、outbox intent/result 放入同一事务，而不是把这个 Python
state file 当作生产存储。

- [Temporal Activity idempotency](https://docs.temporal.io/activity-definition.md#idempotency)
- [Prefect flow-run state transition（固定源码版本）](https://github.com/PrefectHQ/prefect/blob/a37d448a4a6703e3c185bd397f56a7df06fb774d/src/prefect/server/models/flow_runs.py#L589-L656)
- [Restate journal 与 single-writer 概念](https://docs.restate.dev/foundations/key-concepts.md)

### RAT-lite 条件路径诊断

`build_generation_admission()` 可生成可选的 `generation-admission/v1` 记录，并通过
`VideoPromptWorkflow.build_pipeline(..., generation_admission=record)` 附加到质量评估阶段和
流水线审计元数据。五个因素均为 `true`、`false` 或 `not_applicable`；适用因素必须有稳定的
`observation_refs`，可用证据必须有内容寻址 span 或 `source#chunk` 引用。没有可信运行时、预算、
策略或生成产物审查 trace 时应使用 `not_applicable`，不能从 prompt、来源元数据或模拟器结果推断
通过。

该记录是 advisory-only 诊断：即使其中某个因素为 `false`，也不会改变已有质量阈值、返工路由、
候选选择或 provider 请求。旧的 `video-generation-pipeline/v1` 消费者若拒绝新增可选字段，需先
升级到支持 `generation_admission` 的契约实现；不带该字段的旧流水线仍保持兼容。真实策略/预算
判定和发布门禁仍由 Rust trusted capability 负责。

## 8. 契约索引

所有公开契约位于 `contracts/media-agent/`：

- `video-generation-request-v1.json`：单次生成 intent。
- `video-generation-pipeline-v1.json`：粗→裁剪→补段→质检→精的计划。
- `video-generation-pipeline-v2.json`：严格 Rust request 与 hash 绑定 control plans 的受控计划。
- `video-generation-control-plan-v1.json` / `rust-execution-preparation-v1.json`：控制计划及 capability gate。
- `rust-wire-contract-lock-v1.json`：锁定上游 Rust `video-generation-request/v1` 的 revision 与 digest。
- `action-unit-v1.json` / `action-control-bundle-v1.json`：五秒动作与轨迹。
- `scene-control-bundle-v1.json`：兼容的相机/人物、所有权、双人因果、遮挡身份、连续性、面部和对白 bundle。
- `scene-control-bundle-v2.json`：带显式 applicability manifest 和证据状态的场景 bundle；原始观测入口使用此版本。
- `generation-admission-v1.json`：RAT-lite 五因素条件路径诊断（仅审计，不授权生成）。
- `observation-v1.json`：模型观测的统一外壳。
- `provider-*.json`、`media-gateway-*.json`：provider 和 Rust gateway 边界。

`simulated-video-run-checkpoint-v1.json` 是唯一的 simulator 内部恢复格式：它用于本地
`TrustedCapabilitySimulator` 的 append-only checkpoint，不是 Rust/provider 生产契约，也不应作为
外部 API 的稳定输入。其字段必须和 `video-stage-receipt/v1`、`video-execution-profile/v1`、
`video-quality-evidence/v1` 以及最终 `video-run/v1` 的血缘一致。

契约版本遵循 SemVer 规则：破坏性字段变更必须发布新的主版本标识。

其中 `media-gateway-task-v1.json` 和 `media-gateway-task-status-v1.json` 由 Rust
主项目共享。`shared-contracts-lock-v1.json` 记录已审核上游提交和两个 schema 的规范化
SHA-256：本地单测始终校验 vendored 文件是否与锁定内容一致，GitHub Actions 还会检出该
上游提交并做语义比对。因此格式化差异不会误报，但字段漂移、缺文件或错误上游提交会失败。
本地有主项目 checkout 时，可显式设置
`MICROCODEX_MAIN_CONTRACTS=<主项目>/contracts/media-agent` 运行同一跨仓检查；
不要把本机绝对路径写回测试。更新共享契约时，先在 Rust 主项目完成兼容性审查和提交，再在
同一变更中更新本仓锁定 revision、digest 与 vendored schema。

`rust-wire-contract-lock-v1.json` 单独锁定 Rust `video-generation-request/v1`；它当前明确不含
scene/action 字段。更新 Rust wire schema 前，必须先在主项目完成兼容性审查，再同步 revision、
digest 与本仓的严格 schema。

## 9. 交付前检查

交付或部署前必须分别确认：

1. 代码是否已提交、远端是否存在目标 commit。
2. 本地测试、schema、编译检查是否有新输出证据。
3. GitHub Actions 是否有远端 run URL 且矩阵全绿。
4. Rust capability 是否在目标环境启用价格目录、secret provider、artifact store 和取消/恢复策略。
5. GPU/模型节点、真实视觉质量模型和受保护素材是否在目标环境单独验收。

未满足的项目只能标记为“待确认”，不能从本地模拟测试推断为线上完成。
