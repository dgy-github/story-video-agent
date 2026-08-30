# Handoff：生视频质量流水线

目标：确保粗生成→裁剪→补段→质量评估→精生成顺序固定；只有质量门禁通过才创建可灵请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。验收：`python -m unittest discover -s tests -p "test_*.py"`。

状态：`pending`。完成后记录提交号、测试结果、指标阈值和未决问题。
