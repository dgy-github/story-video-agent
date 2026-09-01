# Handoff：五秒动作单元与观测解释

状态：`completed（确定性模拟与契约接入，未接真实模型）`。

已完成：五个经典五秒动作单元、二维关键帧/轨迹采样、动作控制 bundle 校验；新增 `motion-track/v1` source-bound 轨迹契约（actor joint、object、camera、逐点 visibility/confidence、固定重采样）；MediaPipe/OpenPose、YOLO、ByteTrack、InsightFace、Whisper 的 provider-neutral payload 归一化；带时间戳姿态、物体事件、遮挡、面部与 ASR 到 `scene-control-bundle/v2` 的确定性解释，且调用方必须声明 applicability。受控流水线使用 `video-generation-pipeline/v2`，scene/action bundle 只进入按 request hash 绑定的 companion plan，不再嵌入 Rust v1 request；未声明 control-plan capability 时执行前阻断，门禁失败会阻止精生成。`scene-control-bundle/v1` 仅保留给显式兼容调用方。

证据：`python -m unittest discover -s tests -p "test_*.py"`、`python -m compileall -q story_video_agent tests`、全部 JSON schema 检查通过；跨仓 parity 是否跳过取决于 `MICROCODEX_MAIN_CONTRACTS` 配置。

边界：当前解释器和骨架均为规则/模拟实现，不执行真实姿态识别、物体检测、遮挡跟踪、面部关键点或 ASR；真实模型权重、GPU 推理、视觉质量模型、线上 API、费用和部署仍待主项目 capability 与发布环境接入。
