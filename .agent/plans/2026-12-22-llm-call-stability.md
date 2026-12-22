# 任务计划：LLM 调用稳定性

状态：completed
更新：2026-12-22
分支：master（trunk）

## 目标

Python `llm/client.py` 与 Swift `OpenAIClient.swift` 两个协议层统一瞬时故障分类、重试策略、超时来源与结构化日志；后台任务最多 2 次尝试，前台保持单次；补齐可观测性与失败细分且不影响既有前台语义。

## 非目标

- 不改变 token proxy 转发协议与既有 503 重试行为
- 不重新设计记忆任务业务逻辑与提示词
- 不提交、不推送、不部署

## 验收

- gateway 全量 unittest、mypy、ruff format/check、契约自检通过
- utility `swift build`、`swift test`（或项目测试入口）与契约/过拟合检查通过
- 新增测试覆盖超时/5xx/协议错误重试与不重试、后台 2 次上限、失败冷却负缓存、日志字段、Swift 错误细分与重试

## 约定

| 日期 | 约定 | 来源 |
| --- | --- | --- |
| 2026-12-22 | 重试总尝试 ≤2 次，仅后台任务开启；400/401/402/403 不重试 | 用户 |
| 2026-12-22 | Swift 与 Python 协议层同时处理；补齐可观测性、日志规范化、错误细分、架构可扩展 | 用户 |
| 2026-12-22 | 超时统一回到 llm.timeout；relevance 保留短上限并改为分阶段 httpx.Timeout 与失败冷却 | 用户确认的原方案 |

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | 重构 `llm/client.py`：错误细分、RetryPolicy、分阶段超时、统一日志 | 完成 | `FailureKind`/`RetryPolicy`/结构化日志/`httpx.Timeout` 落地；`tests/test_llm_client_stability.py` 定向通过；mypy 192 files Success、ruff clean |
| S2 | 记忆与宿主后台调用点接入统一超时/重试与失败冷却，修正重复/误导日志 | 完成 | entity_merge/anchors/consolidate/hot/entities/replay/anchor_rejudge/anchor_validation/network_build/summarize/quality/server_rest 接入后台重试与统一超时；relevance 失败冷却 30s；raw None 不再误报 invalid JSON；定向回归通过 |
| S3 | 更新 gateway 契约与文档并导出/同步 utility 副本 | 完成 | `contracts/{api,config,env,prompts}.json` 重导出并同步 utility；`--check-contracts` ok；两仓 CLAUDE/README/架构文档同步 |
| S4 | Swift `OpenAIClient` 错误细分、重试策略、结构化日志与 MCPClient 后台标记 | 完成 | `LLMCallPolicy.swift`/`OpenAIClient.swift`/`MCPClient.swift`/RSS/Translator；`swift build` 通过；`LLMCallPolicyTests` 9/9 |
| S5 | 两侧补充测试并跑全量质量门 | 完成 | gateway 全量 unittest 1508 tests OK（skipped=1）、mypy 381 source files Success、ruff 430 files/check、overfitting 514 files 0 findings、契约与 config schema ok；utility 262 tests、9/9 检查、e2e-settings 125/125；VM L3 通过 |

## 偏移记录

| 日期 | 变更与类型 | 原因 | 影响与决定 |
| --- | --- | --- | --- |
| 2026-12-22 | 初始计划 | 用户确认方案并追加 Swift 协议层与可观测性要求 | 无 |
| 2026-12-22 | host 不再注入 `SERVER_TIMEOUT` | gateway 已移除 `DEFAULT_TIMEOUT`，llm 统一走 `llm.timeout` | utility `PythonScriptRunner` 移除注入，契约 env 检查通过 |
| 2026-12-22 | 移除 `general.httpTimeout`/`general.httpRetryCount` | 用户要求移除无消费者配置项并跑 review 与 VM 隔离验证 | 两仓同步删除配置键、i18n、测试与文档；coverage 125/125 |
| 2026-12-22 | review 修复 6 项 | 独立 review 发现 summarize 重试叠加、宿主后台超时预算不足、`/api/llm/chat` 截断/空内容语义回归、文档 env/分类不一致与验证记录缺口 | summarize 外层重试点保持单次 transport attempt；`MCPClient.chatTransportTimeout` 覆盖 2 次尝试；新增 `llm_client.chat_result` 兼容旧语义并返回 `kind`；文档修正；补测试与 VM 验证 |
| 2026-12-22 | 文档契约同步、随 Utility 1.3.20 部署并由用户授权提交推送 | 用户指令 | 两仓 README/CLAUDE/config 文档与状态同步；1.3.20 部署核验通过；L3 真实 GUI/真实 LLM 仍未执行 |

## 交接

- 当前位置：S1-S5 完成 + review 修复 + 文档契约同步，L2 与 VM L3 验证通过；已随 Utility 1.3.20 部署核验，用户已授权提交推送
- 下一步动作：无；L3 真实 GUI 交互与真实 LLM 调用未执行
- 未决问题：无
