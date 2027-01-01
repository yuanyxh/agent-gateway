# 定时维护与每日摘要

Agent Gateway 有两类后台能力：调度 worker 按周期执行记忆维护任务；摘要服务把近期未处理的记忆整理成笔记文章写回笔记库。两者由宿主或 `agent-gateway supervisor` 拉起，并共用统一维护协议与四个适配层（日任务、周任务、规则沉淀、记忆沉淀 wiki）。

## 定时维护任务

调度 worker 的角色模块是 `agent_gateway.services.scheduler.worker`，入口为同步 `main()`：

```bash
python -c "import sys; from agent_gateway.services.scheduler.worker import main; sys.exit(main())"
```

- 单租户进程从 `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID` 读取身份（本地租户使用 `local`）；多租户请使用 `agent-gateway supervisor run`。
- 同一租户只允许一个调度 worker 存活，启动时获取排他锁；运行状态写入租户的 `runtime/` 目录。
- 每个任务执行前先获取租约，已被占用时跳过本轮；执行期间续租，续租失败中止当前任务并记录日志。任务逐次串行触发，单次失败不影响其他任务。

| 任务 | 用途 | 周期 |
| --- | --- | --- |
| 记忆归档 | 归档记忆，将符合条件的热层条目迁出 | `memory.archive.intervalHours` 小时，配置为 0 时仅启动后执行一次 |
| 每日巩固 | 每日记忆整理（包含回放强化） | 24 小时 |
| 回放强化 | 回放序列并强化稳定路径，随每日巩固产生独立状态 | 随每日巩固执行 |
| 图对账重放 | 重放待处理的图对账 | 1800 秒 |
| 内存峰值采样 | 记录进程 RSS 峰值 | `MCP_RSS_SAMPLE_SECONDS` 秒，缺省 600，非正数时仅执行一次 |
| 热层预热 | 启动时预热热层 | 启动后一次 |
| 自动校准 | 启动时自动校准检索阈值 | 启动后一次 |
| 锚点摘要刷新 | 为缺失或过期的锚点摘要入队刷新 | 3600 秒 |
| 锚点事实重判 | 对有界未判定锚点事实自动重判 | 3600 秒 |
| 投影队列消费 | 消费图投影队列 | 30 秒 |
| 投影对账 | 图投影对账 | 120 秒 |
| 投影扫描 | 分页扫描图投影 | 60 秒 |

查看调度状态：

```bash
curl -sS http://127.0.0.1:9001/api/memory/schedules
```

接口返回各任务的启用状态、当前状态、最近开始与结束时间及耗时、最近错误与追踪标识、最近结果、下次预计运行时间与周期秒数。每次任务结束会写入结构化运行日志。

## 统一维护协议

日任务、周任务、规则沉淀、记忆沉淀 wiki 都是维护协议的适配层，由统一运行器依次执行注册的阶段。阶段按语义分为四类：`sleep` 负责整理、下调、修剪与清理（如矛盾封存、弱连接解绑、过期清理、突触衰减），`dream` 负责梦境巩固与笔记整理，`reinforce` 负责建立与加强突触连接（相关性评分、建边、桥接、聚类压缩、回放），`sediment` 负责沉淀规则与记忆文章。醒着时不断强化连接，维护时才整理有效与无效记忆；因此建边与强化不属于 `sleep` 侧。

```bash
agent-gateway maintenance run --adapter daily
agent-gateway maintenance dry-run --adapter weekly
agent-gateway maintenance step --adapter daily --phase dream_promote
agent-gateway maintenance status --adapter rules
agent-gateway maintenance rollback --adapter wiki
```

运行器按适配层共享排他租约、阶段预算、总预算、游标与可选幂等键；每个阶段产出开始、完成、跳过、失败事件，单阶段异常记录为 `partial` 并继续后续阶段，不阻断其余阶段。状态与快照保存在租户状态的 `maintenance/` 目录，状态损坏时自动改名并从最近快照恢复；`rollback` 将状态文件移入废纸篓。

## 每日摘要

摘要服务把近期未处理的记忆聚合、精炼为文章写入 `<笔记目录>/wiki/`，把规则类记忆写入 `<笔记目录>/wiki/Rules/norms_*.rules` 并编译为 `<笔记目录>/wiki/Rules/norms_*.md`，最后在笔记目录执行 git 提交。旧的 `MCP/Rules/` 已停用，不再读写；存量规则用一次性迁移命令复制到新路径、重编译规则页并把旧目录移入废纸篓：

```bash
agent-gateway maintenance migrate-rules --from <旧规则目录> --to <笔记目录>/wiki/Rules --wiki-root <笔记目录>/wiki
```

触发入口为同步 `main()`，没有任何命令行参数；租户环境变量无效返回退出码 2，其余情况返回 0 并打印维护运行器报告：

```bash
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

前置条件：

- `llm.model`（环境变量 `SUMMARY_MODEL`）；模型调用经本地模型代理路由，需启用 `server.proxy` 并配置能匹配该模型的提供方。
- `MEMORY_SERVER_URL` 指向可访问的网关 REST 地址，例如 `http://127.0.0.1:9001`。
- `NOTES_DIR` 或 `notes.dir` 指定笔记目录，缺省 `<GATEWAY_HOME>/notes`；进程从 `GATEWAY_HOME`、`GATEWAY_USER_ID`、`GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT` 等环境绑定租户身份，且不绑定活动 scope，因此始终使用 `<笔记根目录>/`（不追加 `scopes/` 子目录）；目录应为 git 仓库，否则提交错误会写入错误日志。

执行流程：

1. 校验 LLM 模型（缺失记 `CONFIG` 并跳过），随后通过统一维护协议依次运行 `wiki`、`rules` 两个适配层；`wiki` 出现异常时中止本轮，不继续 `rules`。
2. 重试待补偿的冷层同步并统计死信，然后分页拉取 `/api/memories/recent`（回看 `summary.memoryDays` 天，每次 `summary.memoryLimit` 条）。
3. 过滤已处理、非 `active`、非公开、命中 `notes.excludeTags` 与未通过质量判定的记忆。
4. 聚合为分组（多轮归并），逐组生成关键词、检索已有文章、判断合并或新建并生成内容。
5. 写入或追加 `<笔记目录>/wiki/<slug>.md`；所有分组都有明确结果且没有待同步冷层阻塞时，把消费的记忆标记为已处理。
6. 抽取规则类记忆到 `<笔记目录>/wiki/Rules/norms_*.rules` 并编译规则页，在 `<笔记目录>` 执行 git add/commit，标准输出打印 `WIKI_ADAPTER=` 与 `RULES_ADAPTER=` 报告。

常用配置（完整默认值见[配置参考](../configuration.md)）：

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `summary.memoryDays` | `3` | 回看天数 |
| `summary.memoryLimit` | `200` | 每次拉取记忆上限 |
| `summary.minContentLen` | `150` | 内容最小长度过滤 |
| `summary.gitTimeout` | `30` | git 操作超时秒数 |
| `summary.aggregateMaxRounds` | `3` | 最大归并轮数 |
| `summary.aggregateBatchThreshold` / `summary.aggregateBatchSize` | `60` | 超过阈值启用分批聚合与聚合批大小 |
| `summary.aggregateLlmTemperature` | `0.2` | 聚合调用温度 |
| `summary.keywordMaxTokens` / `summary.judgeMaxTokens` | `8192` | 关键词与判定阶段最大输出 token |
| `summary.genMaxTokens` | `16384` | 生成阶段最大输出 token |
| `summary.factsMaxChars` | `20000` | 事实文本最大字符数 |
| `summary.dupSimThreshold` | `0.7` | 去重相似度条件 |
| `summary.memoryQuality.minLen` | `15` | 记忆质量过滤最小长度 |
| `notes.dir` | 空 | 笔记根目录，空时取 `<GATEWAY_HOME>/notes`；环境变量 `NOTES_DIR` |
| `notes.excludeTags` | `[]` | 排除标签，环境变量 `SUMMARY_EXCLUDE_TAGS`（逗号分隔） |
| `notes.excludeDirs` | `[]` | 扫描时跳过的目录名，环境变量 `NOTE_EXCLUDE_DIRS`（JSON 数组） |
| `notes.extensions` | `[]` | 扫描扩展名，空时使用 `.md`；环境变量 `NOTE_EXTENSIONS`（JSON 数组） |

输出与排错：

- 文章位于笔记目录的 `wiki/`（带页面元信息头），规则源位于 `wiki/Rules/norms_*.rules`，编译产物位于 `wiki/Rules/norms_*.md`；标准输出打印 `WIKI_ADAPTER=` 与 `RULES_ADAPTER=` 的机器可读报告。
- 错误日志为 `<笔记目录>/pipeline_error_log.jsonl`，每行记录一条带 UTC 时间的错误。
- 运行器状态与快照位于租户状态的 `maintenance/` 目录，租约由其锁文件维护；回滚用 `agent-gateway maintenance rollback`。
- 部分分组失败时不会标记 processed，下一轮会重试未消费的记忆；git 失败不回滚已写入文章，错误写入错误日志。

手动运行示例：

```bash
export GATEWAY_HOME="$HOME/.agent-gateway"
export MEMORY_SERVER_URL="http://127.0.0.1:9001"
export NOTES_DIR="$HOME/.agent-gateway/notes"
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

| 现象 | 处理 |
| --- | --- |
| 输出 `lock_busy` | 已有实例持有维护租约，等待或确认进程状态 |
| 输出 `LLM model not configured` | 配置 `llm.model` 或 `SUMMARY_MODEL` |
| 状态异常需要重跑 | 使用 `agent-gateway maintenance rollback --adapter wiki` 或 `--adapter rules` 将状态移入废纸篓 |
| 提示拉取记忆失败 | 检查 `MEMORY_SERVER_URL` 与网关、记忆 worker 是否就绪 |
| 提示无新记忆或无可用记忆，或所有分组失败、内容过短 | 检查回看天数、processed 标记、排除标签、质量过滤与 LLM 配置 |
| git 提交失败 | 确认笔记目录是 git 仓库且可提交；错误写入错误日志，已写入文章保留 |

## 相关文档

- [记忆系统](memory.md)
- [质量评分](quality.md)
- [Agent Mesh](mesh.md)
- [多租户与鉴权](multi-tenant.md)
- [REST API 参考](../reference/rest-api.md)
- [配置参考](../configuration.md)
- [故障排查](../troubleshooting.md)
