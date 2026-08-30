# 生视频任务 01：Provider adapters

补齐 Wan 和可灵的请求/状态/错误映射设计。真实网络、凭据、费用、取消和 artifact 存储必须由主项目 Rust capability 执行；缺少官方依据时只能做 fail-closed 契约和 fake HTTP 测试。

写入范围：`contracts/`、`tests/`、provider 设计文档；不得把 secret 或网络代码放入 Python。
