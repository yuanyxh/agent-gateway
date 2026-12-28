# Claude 安全分类器本地规则引擎（可配置、可扩展）

状态：completed
更新：2026-12-28
分支：待定（当前 master）

## 目标

在 token proxy 的 `claude-classifier` 请求路径上增加本地判定引擎：命中策略即合成严格 `<severity>` 响应短路转发（零 LLM 调用、零上游请求），未命中转精简提示词 LLM；命令知识库、形状、策略、事实扩展点全部由 YAML/插件承载，核心代码不含命令名、路径和裁决常量；任何本地层异常回退原始请求，不放宽安全语义。目标把分类器周费用从约 ¥69 压到 ¥10 以下。

## 非目标

- 不引入任何本地模型（rerank / embedding / 小 LLM）。
- 不修改 Claude Code 客户端、权限模式，不引入 OS 沙箱。
- 不改动非分类器请求的代理链路、协议转换、计价与改写功能。
- 不在 Python 中写死命令白名单、危险规则或路径策略；默认规则只以随包发布的 YAML 存在，可被覆盖。
- 不保留 bashlex 或旧分类器旁路；不新增功能开关。

## 验收

- 分类器命中本地规则时直接返回 Anthropic 非流式响应并被 Claude Code 严格解析接受；无上游请求；`api_usage` 记账 0 token，记录 decision / rule_id / layer / policy_version；失败回退原请求并留事件。
- 历史语料回放（近一周 26,275 条真实 Bash 命令）：本地 `allow` 覆盖 ≥60%，补齐默认 YAML 与插件后达到 75–80%；与基线云端裁决比对，本地 `allow` 而基线 `block` 的误放行数为 0（高危样本集 + 人工抽检）。
- 修改规则/新增命令/新增形状/新增事实抽取器分别只需 YAML 或插件注册，不改核心代码；`validate` / `explain` / `replay` / `test` CLI 可用；非法规则文件拒绝加载、保留上一版并记录事件。
- 观测与契约同步：新增事件登记 `observability.py` 并重新导出契约；配置面变化按仓库规则同步默认值、schema、双语文档。
- 可观测性闭环：每条分类器请求都能在 `token_proxy` 日志/gateway_log 中按 `trace_id` 串起"本地判定或升级/上游/回退"路径；决策、规则命中、策略版本、延迟可统计；日志不含命令正文、transcript、密钥；`usage_cost` 不把本地短路行计成 unpriced。
- 验证：gateway 定向与全量 unittest、ruff format/check、mypy strict、`--check-contracts`、`--check-config-schema`、`check_docs`/`check_overfitting`；utility 相关检查；隔离 VM L3 实测（合成数据、隔离 HOME、mock 上游）证明分类器短路 0 上游请求。

## 约定

| 日期 | 约定 | 来源 |
| --- | --- | --- |
| 2026-12-28 | 解析与命令知识库底座采用 `bash-classify 0.15.0`（MIT，依赖 `tree-sitter-bash`，py.typed，含 150+ 命令 YAML）；弃用 GPLv3 且不维护的 bashlex。实测 26,275 条平均 0.64ms/条。 | 会话选型与实测 |
| 2026-12-28 | 判定链 2 层：① 本地规则引擎（解析 → 事实抽取 → 形状匹配 → 策略求值）输出 `allow / block / escalate`；② `escalate` 走精简提示词 LLM。本地层故障回退原始请求。 | 用户确认 |
| 2026-12-28 | 三个可配置面 `commands/`、`shapes/`、`policy/`（YAML）+ 一个插件面 `providers`（只产出事实、不做决策）。 | 用户要求可配置、可扩展 |
| 2026-12-28 | 规则目录：包内默认 `services/classifier/defaults/`；用户级 `gateway_home()/classifier/`；项目级 `<workspace>/.utility/classifier/` 默认仅允许收紧。无需新增功能开关；热加载按内容哈希原子替换。 | 用户要求 + 仓库不加开关约束 |
| 2026-12-28 | 组合语义固定：表达式拆为全部 invocation，逐条求值后取最严 `block > escalate > ask > allow`；`allow` 仅当所有子调用都被覆盖；未命中默认 `escalate`；`block` 与 `allow` 冲突时 `block` 优先并记录冲突事件。 | 会话设计 |
| 2026-12-28 | `block` 只用于当前置信的硬规则；`DANGEROUS` 不直接等价于拒绝，默认走 `escalate`（实测 28% 为 python/ssh 等正常操作误伤）。 | 实测 |
| 2026-12-28 | 敏感路径只采信 `spelling == literal`；读凭据类动作不下探为放行，交 `escalate`。 | 实测误报 |
| 2026-12-28 | 实现前先抓取一份真实分类器请求体确认 transcript/action 结构与 stage1/stage2 差异；抓包样本脱敏、不入库真实内容。 | 事实优先 |
| 2026-12-28 | 可观测性：事件常量只登记在 `core/observability.py`（单一来源）并导出 `contracts/observability.json`；日志只记 decision / layer / rule_id / policy_version / classification / risk / duration_ms / 计数等元数据，不记命令正文、transcript、请求体、密钥；沿用请求级 `trace_id` 与 `token_proxy` JSON 日志渠道。 | 用户要求 + 仓库观测契约 |
| 2026-12-28 | 记账口径：本地短路记录走 `api_usage`（0 token，`route_reason=local_classifier`，`upstream_model=local-classifier`，`route_detail` 带 layer/rule/policy_version），同时修正 `usage_cost` 聚合，使其不计入 unpriced 告警与总费用，并在测试中断言。 | 仓库计价语义 |
| 2026-12-28 | 影子对账只落聚合指标与脱敏样例（rule_id/decision/分类差异），真实命令内容不落仓库日志与证据；完整样例只留本机临时目录，测试 fixture 用合成命令。 | 隐私约束 |

## 可观测性设计

- **事件**（`token_proxy` 渠道，常量登记 `core/observability.py`）：
  - `classifier_local_decided`：decision（allow/block/escalate）、layer、rule_id、classification、risk、policy_version、duration_ms、subcommand_count、parse_status。
  - `classifier_local_escalated`：升级原因（rule_id/默认未命中/解析失败/插件不可用/超出预算）。
  - `classifier_local_short_circuit`：本地响应已合成并返回（含 decision、stop_reason 来源、latency_ms）；上游未调用。
  - `classifier_local_rewrite`：精简提示词改写命中（原/新 token 估算、裁剪字段、cache 命中）。
  - `classifier_policy_loaded` / `classifier_policy_invalid`：policy_version（内容 hash）、规则/形状/命令数量、加载耗时；非法文件路径与错误类别（保留上一版时标明）。
  - `classifier_local_error`：异常类别与回退动作（fallback_upstream）。
- **指标/统计**：按日/规则统计决策分布、短路率、升级率、误判回退率、P95 延迟、规则命中 topN；`explain` 与 `replay` 输出同样口径；策略版本 hash 贯穿日志与 `api_usage`，便于按版本对比。
- **隐私**：所有事件字段走现有受控字段白名单；不得记录 `command`、`argv` 原文、`input_preview`、transcript、系统提示词或密钥；单测用 sentinel 命令断言日志中不出现原文。
- **记账**：本地短路行写入 `api_usage`（0 token）供审计；`usage_cost` 过滤/零成本处理 `local-classifier`，测试覆盖按天汇总不出现 unpriced 告警、总费用不虚增。

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | 抓包确认分类器请求体结构（stage1/stage2、action 所在位置、messages/system 形态），产出脱敏 fixture | 完成（替代） | 客户端 auto mode 拦截原始抓包；改用 `token_usage.sqlite` `input_preview` 结构 + Claude Code 二进制字符串分析确认 transcript/action 形态，脱敏 fixture 见 `tests/test_classifier_local.py` |
| S2 | 依赖接入：`pyproject.toml` 增加 `bash-classify>=0.15,<0.16`、`tree-sitter-bash>=0.25,<0.26`（`tree-sitter`/`PyYAML` 已有），更新 `requirements.lock` 与 mypy overrides（如需） | 完成 | `pyproject.toml` 新增 `bash-classify>=0.15,<0.16`、`tree-sitter-bash>=0.25,<0.26`；`requirements.lock` 新增两行；host `.venv` `pip check` 通过 |
| S3 | classifier 包骨架：默认 YAML 目录与用户目录加载、JSON Schema 校验、`extends`/同 id 覆盖合并、热加载原子替换、坏文件保留上一版并记事件（policy_version + 加载/非法事件） | 完成 | classifier 包与 YAML 默认/用户目录、同 id 覆盖/`disabled: true`、内容哈希热加载、非法配置保留旧版并记事件；`tests/test_classifier_local.py` 27 tests OK，`classifier validate` 输出 policy_version 6aa5c94dd5df |
| S4 | 通用事实层：基于 bash-classify `ExpressionResult`/`iter_invocations` 抽取 typed Facts（program/argv/subcommand/env_assignments/wrappers/redirects/paths/parse_status/classification/risk/sensitive literal），不含命令策略 | 完成 | `FactsExtractor` 递归展开 bash-classify `inner_commands`，环境赋值覆盖 `env` 与 shell `-c`，敏感路径含 glob；审查后补齐绕过回归（env/command/timeout/bash -c/find -exec、敏感 glob） |
| S5 | 形状 + 策略求值器：接入 bash-classify `load_rules`/`match_expression`；实现 YAML 谓词 DSL（`all/any/not`、priority、decision）与组合语义；`explain`/`replay`/`test` CLI（输出决策分布/规则命中/延迟统计） | 完成 | shapes + policy 谓词 DSL（含 shapes/写读路径谓词）、最严决策与冲突事件；`explain`/`replay`/`test` CLI 实跑；golden 17/17 通过 |
| S6 | 插件扩展点：typed fact provider Protocol、`providers.yaml` 注册（模块路径）、内置插件 `python_heredoc`（静态扫描写入目标与危险 import，只产出事实） | 完成 | `providers.yaml` + `python_heredoc.extract`；默认不放行 heredoc（审查 P0-2），插件失败隔离且事件记录；用户规则 opt-in 测试通过 |
| S7 | token proxy 接入：`claude-classifier` profile 请求前调用本地引擎，合成严格 verdict 响应短路；记录 `api_usage`（0 token、route_reason/decision/rule_id/layer/policy_version）；登记观测事件并导出契约；修正 `usage_cost` 对 `local-classifier` 的聚合；异常回退原请求 | 完成 | `proxy_local_classifier.py` 短路/记账/观测/`usage_cost` 修正；集成测试 OK；契约导出并通过 `--check-contracts`；全量 unittest 2265 tests OK（skipped=1） |
| S8 | L4 精简提示词：`escalate` 时重写请求（去大 system prompt，仅保留精简规范 + 动作 + 最近上下文，`max_tokens` 收紧、禁 thinking），动作 hash 缓存；失败回退原始请求 | 完成 | `rewrite.py` 精简提示词、JSON 不可信数据隔离、动作超预算回退原始请求、事件记录 truncated/trace_id；集成与单测覆盖（缓存在偏移记录说明） |
| S9 | 默认 YAML 规则与 golden fixtures：commands 覆盖（git `-c/--config-env/--exec-path`、python 测试/lint 子命令、未收录命令）、shapes、policy（env 赋值与相对可执行等 guard、readonly allow、python 规则、默认 escalate）；覆盖实测绕过用例 | 完成 | 默认 YAML 12→14 条策略、7 shapes、1 provider；golden 17/17；含 wrapper/heredoc/sensitive/interpreter/transcript/raw 绕过回归 |
| S10 | 离线回放与基线对账：26,275 条语料 replay 输出覆盖率/误放清单/延迟/规则命中 topN；抓包样本与云端分类器裁决比对（聚合指标 + 脱敏样例），误放行 0 后方可切换短路 | 完成（偏差） | 26,275 条历史命令默认策略回放：allow=15,879（60.43%）、escalate=10,396、block=0、avg 1.568ms；证据 `evidence/replay-lastweek.json`。云端基线裁决无法从历史预览可靠还原（见偏移记录），改用高危绕过语料与审查回归验证误放行 0 |
| S11 | 独立 Review、双语文档与契约同步、可观测性审计（事件契约校验、trace_id 串联、日志无正文 sentinel 测试）、隔离 VM L3 实测（mock 上游、0 上游请求、记账与日志脱敏检查） | 完成 | 独立 Review 全部 P0/P1 与多数 P2 已修复（`evidence/review.md`）；双语文档、契约与 requirements.lock 同步；VM `utility-env` L3 隔离端到端 `evidence/vm-e2e.json`（隔离 HOME、mock 上游、allow/block 0 上游、rewrite/raw/日志脱敏/0 token/计价/冲突测试） |

## 偏移记录

| 日期 | 变更与类型 | 原因 | 影响与决定 |
| --- | --- | --- | --- |
| 2026-12-28 | 初始计划 | 用户确认方案并要求可配置、可扩展 | 无 |
| 2026-12-28 | S1 改用历史预览与二进制形态确认（无原始抓包） | 子 claude 抓包被 auto mode 安全拦截，不绕行 | 未落真实请求样本；测试 fixture 为合成结构，符合隐私约定 |
| 2026-12-28 | S10 云端基线对账不可得，改用回放覆盖率 + 高危绕过语料 | 历史 `input_preview` 截断至 403 字符无法还原完整 action；真实云端裁决不可重放 | 回放 allow 覆盖率 60.43%（≥60%）；高危绕过回归与 golden 0 误放行；原“与云基线误放行=0”未直接测量 |
| 2026-12-28 | 不实现项目级 `<workspace>/.utility/classifier/` 目录 | 代理请求不携带可信 workspace 路径，无法安全解析项目级规则 | 用户级 `~/.config/agent-gateway/classifier/` 覆盖/扩展已满足可配置；项目级留待有上下文协议时再议 |
| 2026-12-28 | 不实现分类器裁决/重写缓存 | 裁决依赖当前 transcript 与上下文，缓存陈旧允许风险大于收益；事件契约移除 cached | 移除无意义的 cached 字段；重写仍按请求即时生成 |
| 2026-12-28 | 自定义 provider 同步执行，不加硬超时 | 内置 provider 毫秒级；运行时不改造事件循环/线程池以控制风险 | 自定义插件需保持快速无阻塞，写在文档/交接限制中 |
| 2026-12-28 | 默认移除 `allow-python-heredoc`，heredoc 默认 escalate | 审查 P0-2 证明静态 AST 白名单不能作为安全边界 | allow 覆盖率仍为 60.43%；用户可在自有 policy 中显式 opt-in |

## 交接

- 当前位置：S1-S11 全部完成并记录证据；代码、契约、文档与依赖锁未提交（等待用户测试与明确提交授权）
- 下一步动作：用户测试与确认后按仓库规则提交；如需提升 allow 覆盖率可继续补充 YAML 策略与回放
- 未决问题：S10 云端基线裁决对账未直接测量；自定义 provider 超时预算与项目级规则目录待后续协议支持
