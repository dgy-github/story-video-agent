# Story Video Agent

独立的故事视频 Agent 项目空间。MVP 将不可变图片 artifact 与故事/镜头 span 组合成
可审计的视频生成请求；真实视频 provider、费用、存储、重试、取消和事件投递由共享的
Rust trusted capability / story-runtime 承担。

默认采用粗到精的五阶段流程：粗生成候选片段、裁剪可用时间段、补充缺失镜头、执行
质量评估，评估达标后才创建精生成请求。每个生成请求都追加保存并通过 request ID 串联，
评估不达标时停止在精生成之前，避免浪费供应商预算。

质量失败会选择最早能够修复缺陷的阶段：人物身份或镜头连续性失败回到粗生成，故事
对齐失败回到裁剪，动作质量或画面伪影失败进入补段。缺失或非法指标按 fail-closed
处理，不会生成精生成请求。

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

```powershell
python -m unittest discover -s tests -p "test_*.py"
```
