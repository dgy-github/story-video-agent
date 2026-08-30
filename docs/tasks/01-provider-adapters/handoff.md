# Handoff：生视频 Provider adapters

目标：补齐 Wan 粗生成和可灵精生成的请求、状态、错误映射设计；真实网络、凭据、费用、取消和 artifact 仍由主项目 Rust capability 执行。

写入范围：`contracts/`、`tests/` 和 provider 设计文档。官方依据不足时只能做 fail-closed 契约与 fake HTTP 测试。

状态：`pending`。完成后记录官方依据、提交号、测试结果和未决问题。
