# Handoff：生视频质量流水线

目标：确保粗生成→裁剪→补段→质量评估→精生成顺序固定；只有质量门禁通过才创建可灵请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。验收：`python -m unittest discover -s tests -p "test_*.py"`。

状态：`completed（模拟编排 + 真实本地媒体处理）`。质量阈值保持 story 0.80、identity 0.85、motion 0.80、continuity 0.80、artifact-free 0.85；新增五秒动作单元和 scene-control 门禁，失败按最早可修复阶段返工并写入 `retry_history`。模拟执行验证粗生成→裁剪→补段→评估→精生成和质检拒绝路径；imageio-ffmpeg 测试真实 MP4 裁剪、补段、concat 与 artifact 回写。观测 payload 现在可解释为场景 bundle 并随请求传递。测试：66 passed。
