# 任务计划：可观测性身份维度归属

状态：done
更新：2026-12-30
分支：master（trunk 策略）

## 目标

让日志、观测事件、检索 trace 与用量都能按 `tenant_id`、`user_id`、`scope_id`、`agent_id` 归属，企业维度映射为 `tenant_id`，指标保持低基数，local 模式行为不变。

## 非目标

- 不引入独立企业/组织层级，不做跨租户聚合视图。
- 不给 `/metrics` 增加 `tenant_id`/`user_id` 标签。
- 不修改 utility 仓的 Swift 契约消费代码（跨仓另走协同）。
- 不提交、不推送、不触碰生产配置与数据。

## 验收

- `tests/test_observability_identity.py` 通过：全部事件必含四项身份、日志 formatter 注入身份、双租户两用户日志/用量互不相交、缺身份行不计入、`/metrics` 不含身份标签。
- `agent-gateway --check-contracts` 与 `scripts/check_docs.py` 通过。
- 全量 unittest、`ruff format --check`、`ruff check`、`.venv/bin/mypy`、`scripts/check_overfitting.py` 通过。
- 隔离环境双租户两用户端到端实跑通过，local 模式独立自检通过。

## 约定

| 日期 | 约定 | 来源 |
| --- | --- | --- |
| 2026-12-30 | 企业即 `tenant_id`；身份字段无值写显式空值；指标禁身份 label | 用户要求落规则 + D2 决策 |
| 2026-12-30 | local 模式不改变正常行为，日志行仍带 `tenant_id=local` 与空用户字段 | 用户 /goal |

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | T1 日志 formatter 注入身份上下文 | 完成 | `core/identity.py`、`core/log_utils.py`；`tests/test_observability_identity.py` 10/10 OK |
| S2 | T2 事件契约身份必填与校验 | 完成 | `core/observability.py` 109 事件必含四项身份，`contracts/observability.json` 已重导出 |
| S3 | T3 关键发射点补齐身份 | 完成 | `core/auth.py`、`services/retrieval/trace.py`、`services/edge/app.py`、`core/log_utils.py` |
| S4 | T4 用量与成本强制租户与身份归因 | 完成 | `services/usage/scope.py`、`services/proxy/usage_db.py` 历史行回填 local |
| S5 | T5 指标低基数不动、演练断言保持 | 完成 | `/metrics` 无 `tenant_id=`/`user_id=`，E2E 验证通过 |
| S6 | T6 门禁测试、契约导出与双语文档同步 | 完成 | `.githooks/run_checks.py` 全绿；`check_docs.py` 55 文件；双语多租户文档同步 |
| S7 | 独立 review 与修复 | 完成 | 2 阻断 + 8 应修全部修复；四路审查与复审 3 项缺陷全部闭环；全量 2491 tests OK |
| S8 | 隔离端到端验证与 local 回归 | 完成 | 双租户两用户 `OBS_E2E_OK=True`；`scripts/e2e_roles.py` ok=true；独立 `--check` passed |

## 偏移记录

| 日期 | 变更与类型 | 原因 | 影响与决定 |
| --- | --- | --- | --- |
| 2026-12-30 | 计划创建 | 用户 /goal 要求开始实施 | 无 |
| 2026-12-30 | 用量 local 模式按 `tenant_id` 过滤而非追加 `user_id` 条件 | 历史 local 行 `user_id` 为空；追加会破坏 local 正常计费 | 保持 local 与既有行为一致，命名租户以 tenant_id 隔离；规则与双语文档写明 local 不做用户级过滤 |
| 2026-12-30 | 旧库迁移回填 `tenant_id='local'` | 防止历史无身份行从 local 报表永久消失 | `usage_db.init_db` 回填并全量回归通过 |
| 2026-12-30 | 身份以绑定上下文为权威源，日志正文不可覆盖 | 修复审查 B2 身份伪造绕过 | `_IdentityFormatter` 与 `identity_for_payload` 不再接受 payload 覆盖 |
| 2026-12-30 | 文本日志格式契约同步身份前缀 | 修复审查 S3 契约漂移 | `core/conventions.py` 与 `contracts/conventions.json` 同步 |
| 2026-12-30 | `validate_event` 要求四项身份字段显式存在且非 `None`，缺失同样报错 | 满足 OBS-07 无值显式空值且不得省略字段 | 补齐 29 个发射点/测试样例；新增身份门禁用例覆盖 |

## 交接

- 当前位置：全部完成，已获用户授权提交推送
- 下一步动作：提交推送两仓；跨仓 utility Swift 契约消费校验随本次一并提交
- 未决问题：既有 `scripts/e2e_dual_tenant.py` 在本机基线即失败（缺 `members` 配置与单进程 memory-worker 限制），与本次改动无关；隔离验证用监督进程 + 显式 `members` 完成
