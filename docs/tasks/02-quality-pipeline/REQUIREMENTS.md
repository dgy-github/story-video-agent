# 生视频任务 02：质量流水线

确保每个镜头都经过粗生成、裁剪、补段、质量评估；只有质量门禁通过才创建可灵精生成请求，并记录确定性返工阶段。

写入范围：`story_video_agent/quality.py`、`workflow.py`、`contracts/`、`tests/`。

验收：`python -m unittest discover -s tests -p "test_*.py"`。
