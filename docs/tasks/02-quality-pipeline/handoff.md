# Handoff：生视频质量流水线

目标：确保粗生成→裁剪→补段→质量评估→精生成顺序固定；只有质量门禁通过才创建可灵请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。验收：`python -m unittest discover -s tests -p "test_*.py"`。

状态：`completed（模拟编排 + 真实本地媒体处理 + artifact 血缘合约）`。质量阈值保持 story 0.80、identity 0.85、motion 0.80、continuity 0.80、artifact-free 0.85；新增五秒动作单元和 scene-control 门禁，失败按最早可修复阶段返工并写入 `retry_history`。模拟执行验证粗生成→裁剪→补段→评估→精生成和质检拒绝路径；imageio-ffmpeg 测试真实 MP4 裁剪、补段、concat 与 artifact 回写。新增 `run_simulated_artifact_pipeline()`，用 `video-artifact/v1`、`video-execution-profile/v1`、`video-stage-receipt/v1`、`video-quality-evidence/v1` 和 `video-run/v1` 闭合每阶段输入/输出、父回执和质量门禁；预算/构建失败也写入终态回执，篡改 profile、质量计划或 simulated 标记会被拒绝。原始观测现在必须携带显式 applicability manifest，并生成 `scene-control-bundle/v2`：required 约束缺少证据时以 `insufficient_evidence` 阻断精生成，明确 `not_applicable` 才放行。受控 request 使用严格 Rust v1 + companion plan；模拟器默认无 control-plan capability 并在提交前阻断，显式测试 token 仅代表 contract-only 模拟。`generation-admission/v1` 记录 RAT-lite 五因素条件路径，只有带稳定 observation reference 的可信运行时或人工观察才能写 `true`/`false`；它是 advisory-only，不改变质量门禁、返工或精生成。新字段为可选，但严格旧 consumer 必须升级 schema 才能接受带该字段的 pipeline。测试结果以当前命令输出为准，未配置兄弟 checkout 时 parity 用例跳过。
