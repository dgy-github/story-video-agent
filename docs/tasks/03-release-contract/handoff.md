# Handoff：生视频 Agent 独立发布契约

目标：补齐 README、版本策略、兼容性、请求示例、安全边界和 CI；不提交模型密钥，不声明未经验证的真实 API。

写入范围：`README.md`、`pyproject.toml`、`contracts/`、`.github/`、`tests/`。验收：测试和 GitHub Actions 全绿，仓库无 secret、受保护素材和 `*.egg-info`。

状态：`completed（本地可验证范围，未部署）`。版本：`0.1.0a1`；README 已补充兼容性、请求边界、安全、自托管 ComfyUI、workflow 模板、Rust capability bridge、观测→场景 bundle、模拟和本地 FFmpeg 执行示例；CI：`.github/workflows/test.yml`（Python 3.11/3.12 矩阵、schema/secret/产物审计）。本项目本地测试：66 passed；`compileall`、全部 JSON schema 检查和 `git diff --check` 已通过。本次工作树仍未提交，主项目 Rust 与 GitHub Actions 远端运行未在本轮复验。未决：GitHub 远端运行 URL、GPU 部署、真实 API/质量模型和真实 Rust 进程接入需由发布环境提供。
