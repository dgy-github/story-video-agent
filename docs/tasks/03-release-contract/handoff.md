# Handoff：生视频 Agent 独立发布契约

目标：补齐 README、版本策略、兼容性、请求示例、安全边界和 CI；不提交模型密钥，不声明未经验证的真实 API。

写入范围：`README.md`、`pyproject.toml`、`contracts/`、`.github/`、`tests/`。验收：测试和 GitHub Actions 全绿，仓库无 secret、受保护素材和 `*.egg-info`。

状态：`completed（本地可验证范围，未部署；远端 CI 待修复）`。版本：`0.1.0a1`；README 与 `docs/USAGE.md` 已补充兼容性、请求边界、安全、自托管 ComfyUI、workflow 模板、Rust capability bridge、观测→场景 bundle、动作单元、模拟和本地 FFmpeg 执行示例；CI：`.github/workflows/test.yml`（Python 3.11/3.12 矩阵、schema/secret/产物审计）。本项目本地测试：66 passed；`compileall`、全部 JSON schema 检查和 `git diff --check` 已通过。最新已知 GitHub Actions 远端运行在 Python 3.11 的单测步骤失败，原因是 `tests/test_contract_parity.py` 硬编码了本机 `D:/github_dgy/microcodex-short-drama-studio` 路径；Python 3.12 矩阵因失败而取消。因此尚无远端全绿证据。未决：修复或显式隔离跨仓契约一致性测试、获得远端绿灯 URL、GPU 部署、真实 API/质量模型和真实 Rust 进程接入需由发布环境提供。
