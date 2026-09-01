# Handoff：生视频 Provider adapters

目标：补齐 Wan 粗生成和可灵精生成的请求、状态、错误映射设计；真实网络、凭据、费用、取消和 artifact 仍由主项目 Rust capability 执行。

写入范围：`contracts/`、`tests/` 和 provider 设计文档。官方依据不足时只能做 fail-closed 契约与 fake HTTP 测试。

状态：`completed（DashScope Wan + 自托管 HTTP + 模拟范围）`。依据：BugleCat `ncx-provider` 的 Wan 契约（模型、endpoint、异步请求和状态字段）、DashScope fake HTTP 集成测试及 ComfyUI 测试；未声明云 API 免费额度。测试：`python -m unittest discover -s tests -p "test_*.py"`（当前 84 passed；未配置兄弟 checkout 时 1 个跨仓 parity 用例跳过）。DashScope 取消 endpoint 未被 BugleCat 证实，Python adapter 现在 fail-closed 抛出 `NotImplementedError`。未决：真实 key/GPU 服务部署、Rust capability 生产进程接入和远端 CI 运行。
