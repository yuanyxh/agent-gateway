# Agent Health

## 2026-11-08

- Baseline created by the 1.5.0 upgrade; no steward run yet.
- Next check: 2026-11-15.
- Maintenance mode: hook.
- Scope checked: prompts, rules, skills, memory, hooks, MCP, subagents, commands, plugins, environment.

## 2026-11-25

- 首次实际执行 steward（基线 2026-11-08，报告已过期 10 天）；契约、规则、技能、记忆、钩子与 CI 已盘点。
- high：GitHub CI 自 2026-11-05 后无新 run；用户确认为其主动关闭 Actions，非平台故障，质量门当前只由本地命令承担。
- high：`ci.yml` 安装 `.[proxy,server]` 缺 memory extra，而 `server_memory.py` 模块级导入 mem0/qdrant，11-05 的失败步骤正是 `unittest discover`。
- medium：公开仓 3 个 plans 文件含本机绝对路径（2026-11-25 已替换为占位符）；报告与 `.maintenance-state` 过期（本次已更新）。
- low：backlog 三条陈旧事项、技能描述两处触发重叠、`memory/INDEX.md` 30 天未更新、plans 无归档策略、`.agent/.DS_Store` 已被 gitignore 忽略。
- keep：CLAUDE.md 125/200 行、core.md 27/120 行；规则/技能索引无断引用与重复 ID；钩子已注册且可执行；`review_by` 未过期；environment.md 当日更新。
- 已应用（经用户确认）：`ci.yml` 安装改为 `.[proxy,memory,server]`；`CLAUDE.md` 工程化卡口注明 Actions 由用户关闭；3 个 plans 文件路径替换为 `<repo>`/`<utility-repo>` 占位；`.agent/.DS_Store` 移入废纸篓；backlog 三条陈旧项更新状态与备注；8 份已完成或废弃计划移入 `.agent/plans/archive/`，decisions 两处引用同步。
- 遗留：Actions 处于用户主动关闭状态；`ci.yml` 的 memory extra 修复需在重新开启后经一次成功 run 复验。
- Next check: 2026-12-02。
- Scope checked: contracts, rules, skills, memory, hooks, MCP, subagents, commands, plugins, environment.

## 2026-12-21

- 第 3 次实际执行 steward（基线报告停在 2026-11-25，已过期 19 天；节奏 weekly、阈值 7 天）；快照：`master` 与 `origin/master` 同步、工作区干净，11-25 起 48 个提交，`SessionStart` 钩子可执行且已注册。
- 盘点：`CLAUDE.md` 158 行 + `contracts/` 5 个 JSON；rules 20 个文件、skills 10 个、memory 2 个文件（索引 9 条）、knowledge 2 篇、domains 1 篇、plans 活动目录 14 项、钩子 1 个；项目内无独立 MCP 配置、子代理、命令或插件，全局 MCP 为 mino-brain 与 yunxiao。
- 确定性检查：`CLAUDE.md` 158/200 行、`core.md` 32/120 行通过；规则与技能索引无重复 ID、无内部断引用（两处为显式 utility 仓跨仓引用）；`review_by` 未过期；记忆索引 9 条与 README 一致、无重复与缺来源条目；受跟踪 agent 资产无密钥与真实个人路径（`demo-user`/`demo-workspace` 为占位）；钩子与 `.githooks` 可执行；提交信息均符合格式；`environment.md` 于 2026-12-21 刷新、`upgrades.md` 扫描于 2026-12-21。
- medium：报告与维护状态过期（本次已更新）；`.agent/rules/documentation.md` 121 行超 120 行预算（合并 DOC-14 禁止行后 119 行）；`.agent/plans/` 活动目录 14 项仅 1 项被 status 链到，5 个 14 天以上未动且已收口计划仍在活动目录（已移入 archive 并同步归档计划内引用）；`knowledge/README.md` 未索引 `interaction-observability.md`（已补）。
- low：4 个技能描述触发词重叠（build/delegate/steward/learn，已收紧）；plans 归档策略未成文（登记 backlog todo-20261221-007）。
- 全局（非本仓库）：`~/.claude.json` 的 yunxiao MCP Authorization 仍为明文值，维持 2026-11-20 用户暂不处理决定。
- 遗留/pending：GitHub Actions 由用户主动关闭，`ci.yml` 的 memory extra 修复需重新开启后经一次成功 run 复验（登记 backlog todo-20261221-006）；`pip-audit` 进 CI 由 todo-20261103-004 跟踪。
- 已应用（经用户确认）：上述 medium/low 修复与记录写入；未触碰业务代码、未提交。
- Next check: 2026-12-28。
- Scope checked: contracts, rules, skills, memory, knowledge, hooks, MCP, subagents, commands, plugins, environment, plans.
