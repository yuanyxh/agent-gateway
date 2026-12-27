# 定时维护与每日摘要

Agent Gateway 有两类后台能力：调度 worker 按周期执行记忆维护任务；摘要服务把近期未处理的记忆整理成笔记文章写回笔记库。两者由宿主或 `agent-gateway supervisor` 拉起。

## 定时维护任务

调度 worker 的角色模块是 `agent_gateway.services.scheduler.worker`，入口为同步 `main()`：

```bash
python -c "import sys; from agent_gateway.services.scheduler.worker import main; sys.exit(main())"
```

- 单租户进程从 `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID` 读取身份（本地租户使用 `local`）；多租户请使用 `agent-gateway supervisor run`。
- 同一租户只允许一个调度 worker 存活，启动时获取排他锁；运行状态写入租户的 `runtime/` 目录。
- 每个任务执行前先获取租约，已被占用时跳过本轮（`lease_busy`）；执行期间续租，续租失败中止当前任务并记录 `lease_lost`。任务逐次串行触发，单次失败不影响其他任务。

| 任务 | 用途 | 周期 |
| --- | --- | --- |
| `archive` | 归档记忆，将符合条件的热层条目迁出 | `memory.archive.intervalHours` 小时，配置为 0 时仅启动后执行一次 |
| `consolidation` | 每日记忆巩固（包含 `replay` 回放强化） | 24 小时 |
| `replay` | 回放序列并强化稳定路径，随每日巩固产生独立状态 | 随 `consolidation` 执行 |
| `pending_reconcile` | 重放待处理的图对账 | 1800 秒 |
| `rss_sampler` | 记录进程 RSS 峰值 | `MCP_RSS_SAMPLE_SECONDS` 秒，缺省 600，非正数时仅执行一次 |
| `warm_hot` | 启动时预热热层 | 启动后一次 |
| `auto_calibrate` | 启动时自动校准检索阈值 | 启动后一次 |
| `anchor_refresh` | 为缺失或过期的锚点摘要入队刷新 | 3600 秒 |
| `auto_rejudge` | 对有界未判定锚点事实自动重判 | 3600 秒 |
| `projection_drain` | 消费图投影队列 | 30 秒 |
| `projection_reconcile` | 图投影对账 | 120 秒 |
| `projection_scan` | 分页扫描图投影 | 60 秒 |

查看调度状态：

```bash
curl -sS http://127.0.0.1:9001/api/memory/schedules
```

```json
{
  "ok": true,
  "schedules": {
    "archive": {
      "task": "archive",
      "status": "ok",
      "enabled": true,
      "last_started_at": "2026-01-01T00:00:05.000Z",
      "last_finished_at": "2026-01-01T00:00:07.250Z",
      "last_duration_ms": 2250,
      "last_error": "",
      "last_trace_id": "rt_20260101_000005_ab12cd",
      "last_result": {"hot_archived": 3},
      "next_run_at": "2026-01-02T00:00:07.250Z",
      "interval_seconds": 86400
    }
  }
}
```

| 字段 | 说明 |
| --- | --- |
| `task` / `status` | 任务名与状态：`idle`、`running`、`ok`、`timeout`、`error`、`skipped`、`disabled` |
| `enabled` | 是否启用 |
| `last_started_at` / `last_finished_at` / `last_duration_ms` | 最近一次开始、结束时间（UTC）与耗时毫秒 |
| `last_error` / `last_trace_id` | 最近一次错误文本与追踪 ID |
| `last_result` / `next_run_at` / `interval_seconds` | 最近结果、下次预计运行时间与周期秒数 |

`archive`、`consolidation`、`replay`、`pending_reconcile` 是固定基础任务，其他任务在调度 worker 启动后出现。每次结束会写结构化 `schedule_run` 日志；`conventions` 字段给出状态取值与日志事件名。

## 每日摘要

摘要服务把近期未处理的记忆聚合、精炼为文章写入 `<notes_dir>/Extracts/`，把规则类记忆写入 `<notes_dir>/MCP/Rules/`，最后在笔记目录执行 git 提交。

触发入口为同步 `main()`，没有任何命令行参数；完整成功与提前跳过都返回退出码 0，未捕获异常返回非 0：

```bash
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

前置条件：

- `AI_API_KEY`（或 YAML `llm.apiKey`）；LLM 地址与模型通过 `llm.baseURL`/`llm.model`（环境变量 `SUMMARY_API_URL`/`SUMMARY_MODEL`）配置。
- `MEMORY_SERVER_URL` 指向可访问的网关 REST 地址，例如 `http://127.0.0.1:9001`。
- `NOTES_DIR` 或 `notes.dir` 指定笔记目录，缺省 `<GATEWAY_HOME>/notes`；目录应为 git 仓库，否则提交错误会写入错误日志。

执行流程：

1. 获取单实例锁 `<GATEWAY_HOME>/summarize.lock`，被占用时跳过；校验 AI 密钥（缺失记 `CONFIG` 并跳过）；距上次完整成功不足 6 小时（`<GATEWAY_HOME>/summarize_last_run`）时跳过。
2. 重试待补偿的冷层同步并统计死信，然后分页拉取 `/api/memories/recent`（回看 `summary.memoryDays` 天，每次 `summary.memoryLimit` 条）。
3. 过滤已处理、非 `active`、非公开、命中 `notes.excludeTags` 与未通过质量判定的记忆。
4. 聚合为分组（多轮归并），逐组生成关键词、检索已有文章、判断合并或新建并生成内容。
5. 写入或追加 `<notes_dir>/Extracts/<slug>.md`；所有分组都有明确结果且没有待同步冷层阻塞时，把消费的记忆标记为 processed 位 0。
6. 抽取规则类记忆到 `<notes_dir>/MCP/Rules/`，在 `<notes_dir>` 执行 git add/commit，流程末尾写入 `summarize_last_run` 并打印报告。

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

- 文章位于笔记目录的 `Extracts/`，规则位于 `MCP/Rules/`；标准输出包含一行 `REFINE_STATS=<json>` 统计。
- 错误日志为 `<notes_dir>/pipeline_error_log.jsonl`，每行包含 `code`、`message`、`timestamp`（UTC）。
- 成功时间记录在 `<GATEWAY_HOME>/summarize_last_run`，锁文件为 `<GATEWAY_HOME>/summarize.lock`。
- 部分分组失败时不会标记 processed，下一轮会重试未消费的记忆；git 失败不回滚已写入文章，错误写入错误日志。

手动运行示例：

```bash
export GATEWAY_HOME="$HOME/.agent-gateway"
export MEMORY_SERVER_URL="http://127.0.0.1:9001"
export AI_API_KEY="your-api-key"
export NOTES_DIR="$HOME/.agent-gateway/notes"
python -c "import sys; from agent_gateway.services.summarize.summarize import main; sys.exit(main())"
```

| 现象 | 处理 |
| --- | --- |
| 输出 `A summarize instance is already running` | 已有实例持有锁，等待或确认进程状态 |
| 输出 `AI_API_KEY not set` | 配置 `AI_API_KEY` 或 `llm.apiKey` |
| 6 小时内没有再次执行 | 固定节流窗口，需要立即重跑时删除 `summarize_last_run` |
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
