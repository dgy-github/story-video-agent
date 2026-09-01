# 动作单元设计

`action-unit/v1` 是 5 秒时序契约：`phases` 必须从 0 连续覆盖到 5，`constraints` 描述不能被视频翻译改变的不变量。评估由姿态轨迹、时间节奏、空间路径、接触关系、语义和镜头六项加权组成；镜像、缺阶段、接触断裂、镜头改变属于硬失败。第一版只定义验收和返工边界，不声称已经实现人体关键点模型。

`skeleton.py` 为第一批经典动作提供归一化二维参考骨架，坐标约定为 x 向右、y 向上；包含头、肩、肘、腕、髋、膝、踝 13 个关节。模拟器可按任意 0–5 秒时间点线性采样，并使用平均/最大关节欧氏误差比较观测轨迹。参考骨架是确定性测试替身，不是姿态检测模型输出。

`generate_action_bundle()` 将动作单元转成 `action-control-bundle/v1`：包含关键帧 JSON、指定 FPS 的全轨迹采样、坐标系和动作约束 prompt；`export_action_bundle()` 以稳定排序序列化导出，便于版本控制和送入视频模型工作流。

`observations.py` 提供真实模型结果的统一输入层：MediaPipe/OpenPose 姿态、YOLO 物体、ByteTrack 遮挡跟踪、InsightFace 面部事件、Whisper ASR。每份 payload 必须带版本 schema、来源和数据；归一化后保留来源与置信度，供 `scene-control-bundle/v2` 解释器使用。调用方还必须提交七类场景约束的 applicability manifest（相机/人物、所有权、交互、遮挡、连续性、对白、面部）；其中对白和面部事件可独立声明，避免把无对白镜头误判为缺面部证据。空 detector 结果不会自动变成通过，缺证据会产生 `insufficient_evidence`。当前不在 Python 侧绑定具体模型或下载权重。
