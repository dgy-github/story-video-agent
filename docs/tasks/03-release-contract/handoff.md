# Handoff：生视频 Agent 独立发布契约

目标：补齐 README、版本策略、兼容性、请求示例、安全边界和 CI；不提交模型密钥，不声明未经验证的真实 API。

写入范围：`README.md`、`pyproject.toml`、`contracts/`、`.github/`、`tests/`。验收：测试和 GitHub Actions 全绿，仓库无 secret、受保护素材和 `*.egg-info`。

状态：`completed（本地可验证范围，未部署；远端 CI 待确认）`。版本：`0.1.0a1`；README 与 `docs/USAGE.md` 已补充兼容性、请求边界、安全、自托管 ComfyUI、workflow 模板、Rust capability bridge、观测→场景 bundle、动作单元、模拟和本地 FFmpeg 执行示例；CI：`.github/workflows/test.yml`（Python 3.11/3.12 矩阵、schema/secret/产物审计）。共享 Rust task schema 由 `shared-contracts-lock-v1.json` 锁定规范化 digest，Rust video wire request 另由 `rust-wire-contract-lock-v1.json` 锁定；CI 检出锁定上游 revision 并做语义比对，不读取本机 `D:` 路径。本地无兄弟 checkout 时仍校验 vendored 内容，显式设置环境变量才执行跨仓比对。受控流水线使用 `video-generation-pipeline/v2` 与 hash-bound companion plan；当前 Rust revision 未声明 control-plan capability，模拟执行默认在提交前阻断，显式 token 仅是 contract-only 测试输入。当前 canonical JSON SHA-256 仅由 Python 实现；在 Rust verifier 接入前必须确定跨语言 canonicalization 规范并补 Rust/Python 测试向量。`generation-admission/v1` 是可选、advisory-only 的 pipeline 审计字段；未携带它的旧输出不变，但拒绝额外字段的严格 consumer 必须升级契约实现，不能把它误当 provider 授权。远端更新后的 GitHub Actions 尚未运行，因此尚无远端全绿证据。未决：获得远端绿灯 URL、GPU 部署、真实 API/质量模型和真实 Rust 进程接入需由发布环境提供。
