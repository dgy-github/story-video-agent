# Handoff：生视频质量流水线

目标：确保粗生成→裁剪→补段→质量评估→精生成顺序固定；只有质量门禁通过才创建可灵请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。验收：`python -m unittest discover -s tests -p "test_*.py"`。

状态：`completed（模拟编排 + 真实本地媒体处理）`。质量阈值保持 story 0.80、identity 0.85、motion 0.80、continuity 0.80、artifact-free 0.85；新增五秒动作单元和 scene-control 门禁，失败按最早可修复阶段返工并写入 `retry_history`。模拟执行验证粗生成→裁剪→补段→评估→精生成和质检拒绝路径；imageio-ffmpeg 测试真实 MP4 裁剪、补段、concat 与 artifact 回写。原始观测现在必须携带显式 applicability manifest，并生成 `scene-control-bundle/v2`：required 约束缺少证据时以 `insufficient_evidence` 阻断精生成，明确 `not_applicable` 才放行。`generation-admission/v1` 记录 RAT-lite 五因素条件路径，只有带稳定 observation reference 的可信运行时或人工观察才能写 `true`/`false`；它是 advisory-only，不改变质量门禁、返工或精生成。新字段为可选，但严格旧 consumer 必须升级 schema 才能接受带该字段的 pipeline。测试：84 passed（本地 Python 3.13；未配置兄弟 checkout 时 1 个跨仓 parity 用例跳过，配置后 84 passed）。
