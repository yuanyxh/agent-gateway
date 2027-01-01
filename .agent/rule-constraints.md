# 规则约束

## 程序化约束

| 规则 | 约束 | 质量门 | 最近验证 |
| --- | --- | --- | --- |
| ENG-01 格式化统一 | verify.format | ci:.github/workflows/ci.yml | 2026-12-25 |
| ENG-02 静态检查 | verify.lint | ci:.github/workflows/ci.yml | 2026-12-25 |
| ENG-03 强类型检查 | verify.typecheck | hook:.githooks/pre-commit | 2026-12-25 |
| ENG-06 本地与 CI 一致 | verify.test | ci:.github/workflows/ci.yml | 2026-12-25 |
| TST-04 质量门以命令为准 | verify.test | verify:test | 2026-12-25 |
| CLAUDE.md#架构边界 | verify.test | verify:test | 2026-12-25 |
| CLAUDE.md#跨仓契约单一来源 | verify.test | verify:test | 2026-12-25 |
| DOC-05 / DOC-06 / DOC-07 / DOC-09 文档结构、链接与双语对称 | script:scripts/check_docs.py | hook:.githooks/pre-commit | 2026-12-27 |
| DOC-14 检查进流水线 | script:scripts/check_docs.py | ci:.github/workflows/ci.yml | 2026-12-27 |
| DOC-17 配置键与对外契约同步 | script:scripts/check_docs.py | ci:.github/workflows/ci.yml | 2026-12-27 |
| PLT-01 平台差异单一收束 | script:tests/test_platform_guard.py | hook:.githooks/run_checks.py | 2026-12-30 |
| PLT-02 目标平台与统一验证 | script:.githooks/run_checks.py | ci:.github/workflows/ci.yml | 2026-12-30 |
| PLT-03 路径与安全语义跨平台一致 | script:tests/platform/test_platform_paths.py | hook:.githooks/run_checks.py | 2026-12-30 |
| PLT-04 依赖与契约平台中立 | script:scripts/check_docs.py | ci:.github/workflows/ci.yml | 2026-12-30 |
| OBS-07 可观测性按身份维度可归属 | script:tests/test_observability_identity.py | hook:.githooks/run_checks.py | 2026-12-30 |
| OBS-08 用量与成本按身份归因 | script:tests/test_observability_identity.py | hook:.githooks/run_checks.py | 2026-12-30 |
| OBS-01 / OBS-04 / OBS-05 / OBS-06 P3 规则编译、迁移与检索可观测 | script:tests/test_p3_claim_authority.py | hook:.githooks/run_checks.py | 2027-01-01 |
| OBS-07 / OBS-08 P3 身份归属与成本归因 | script:tests/test_observability_identity.py | hook:.githooks/run_checks.py | 2027-01-01 |
| DBG-02 / DBG-04 P3 失败上下文与可回放证据 | script:tests/test_p3_claim_authority.py | hook:.githooks/run_checks.py | 2027-01-01 |

## 纯文本例外

| 规则 | 理由 | 负责人 | 复核日期 | 待办 |
| --- | --- | --- | --- | --- |
| ENG-05 依赖锁定 | `verify.install` 直接由 pip 解析，尚无按 `requirements.lock` 校验的命令接入钩子或 CI | Agent | 2027-03-25 | todo-20261225-001 |
| AUD-05 可执行的安全检查 | `pip-audit` 仅在 `verify.audit` 声明，本地钩子与 CI 未运行，且 GitHub Actions 由用户关闭 | Agent | 2027-03-25 | todo-20261103-004 |
| interoperability.md (INT-01..INT-05) | 全协议等价与例外决策需按协议矩阵逐项人工审查，暂无单一自动门覆盖所有治理链路与用户决策留痕 | Agent | 2027-03-31 | todo-20261231-001 |

## 规则

- 每条已确立的规则或约定都必须出现在两张表之一，不得只停留在文本描述中。
- `规则` 使用稳定的规则编号或 `<规则文件>#<规则标题>`。
- `约束` 取 `verify.<key>`（画像命令）、`script:<path>`（可执行检查）、`hook:<path>`（钩子文件）或 `ci:<path>`（流水线文件）。
- `质量门` 取 `verify:<key>`、`hook:<path>` 或 `ci:<path>`，且必须实际运行所登记的约束。
- `最近验证` 记录该约束最近一次运行并按预期失败的日期。
- 纯文本例外记录为什么没有可执行约束、负责人、未来的 `复核日期`，以及 `.agent/backlog.md` 中跟踪转为程序化约束的未关闭待办。
- 新增约束后把规则从例外表移到约束表；`复核日期` 过期时重新转换或写入新的带日期记录。
