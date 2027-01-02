# Sandbox

- Level: process.
- Reason: Python 服务可在独立 venv 与临时 GATEWAY_HOME/GATEWAY_CACHE 下运行，无需容器。
- Isolated: 数据、端口、缓存、外部服务凭据。
- Limits: 上游模型与 MCP 客户端需 mock 或显式 allowlist，否则外联不可控。
- Last run: 2026-12-23 anchor summary isolated E2E (temporary HOME/port/synthetic v9 DB + mock LLM).

## 2026-12-22 实体合并候选治理端到端隔离实测

- Level: process；临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`QDRANT_PATH`，合成 SQLite 与合成实体；`PYTHONPATH=src` 指向工作区；无生产配置、无凭据、无网络调用。
- 路径与结果（L3 隔离进程实测，退出码 0）：
  - `review_entity_merges.py`：`summary`、`list`（kind/分页/分数过滤）、`approve`（阻断候选先拒绝后 `--allow-blocked` 放行、低置信批准迁移 alias/mention）、`reject`、`reject-blocked`（预演 matched=2/updated=0，`--apply` updated=2）全部通过。
  - `resolve_entity_async`：高置信自动合并 1 次 LLM、二次调用 0 次 LLM；高置信非同一实体写 `rejected/not_same_entity`；阻断原因写 `rejected/type_mismatch` 且 0 次 LLM。
  - `backfill_memory_facts.py --merge-entities`：沙箱 `llm_client.is_configured()=False`，写入 `judge_unavailable` 候选，二次运行不新增行（L2/L3）。
  - 生产库指纹前后一致：size 222425088、mtime_ns 1797948726839065922、sha256 前缀 `cea53b92b2dcaf68`。
- 限制：`approve` 使用 `--no-refresh-embedding` 避免嵌入模型加载与外联；LLM 判定用 mock；未启动 MCP/HTTP 服务。
- 2026-12-22 复审修复后复跑：缺失 `--db` 退出码 1 且不创建文件；`approve`/`reject`/`reject-blocked --apply` 各生成 `memory_graph.pre-merge-review-*.sqlite` 备份（共 5 个）；只读查询改只读连接；`backfill` 二次运行 `candidates=0`、无新增行；隔离实测 `E2E_RESULT PASS`、生产指纹未变。
- 拆除：临时目录随 `TemporaryDirectory` 退出清理；无仓库内测试产物。

## 2026-12-23 锚点摘要与关联画像端到端隔离实测

- Level: process；临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`QDRANT_PATH`、随机本地端口、合成 v9 `memory_graph.sqlite` 与本地 mock OpenAI 上游；无生产配置、无凭据、无外网。
- 路径与结果（L3 隔离进程实测，退出码 0）：启动真实 MCP server → `/health` → `PRAGMA user_version=10` 与 `pre-v10-*.sqlite` 备份可恢复（`integrity_check=ok`、v9、事实行完整）→ `anchor_get` 返回 3 跳 `related_profiles`（Beta/Gamma/Delta + Xeno）且首次访问异步入队、完成后返回缓存摘要 → `anchor_list` 返回摘要预览 → 新增合成 fact 后 `anchor_get(refresh=true)` 触发增量重算（2 次 LLM、内容更新含新 edge_id）→ `backfill_anchor_summaries.py --status` 与 `GET /api/memory/anchor-summaries` 可观测 → 日志含 `[anchor_summary] refresh` 且无合成事实标记。
- 限制：写入钩子触发已在单测覆盖；本 E2E 用访问兜底与显式 refresh 触发，未调用 `remember` 写入链；未跑真实 LLM。
- 拆除：临时目录退出清理，无仓库内产物。


## 2026-12-30 协议适配层隔离进程端到端实测

- Level: process；临时 `GATEWAY_HOME`/`GATEWAY_CACHE`、随机本地端口、本地 mock 上游（同时实现 Anthropic 与 OpenAI JSON/SSE 响应）；`MODEL_PROXY_PROVIDERS` 指向 mock（`api_format` 分别为 openai/anthropic），无生产配置、无凭据、无外网。
- 路径与结果（L3 隔离进程实测，退出码 0，`E2E_RESULT PASS (22/22)`）：启动真实 `token-proxy` 角色进程 → `/health` 就绪 → ① Anthropic 客户端 `tool_result` 含 `tool_reference` 经 openai provider 非流式：上游收到 `/v1/chat/completions`、别名解析 `gpt6→gpt-6.3-astra`、`max_completion_tokens=64` 且无 `max_tokens`、请求体无 `tool_reference` 且 tool 消息内容为 `[tool loaded: mcp__mino-brain__recall]`、客户端得到 Anthropic 响应 → ② 同路径流式：上游收到 `stream_options.include_usage`，客户端收到 Anthropic SSE（message_start/text_delta/`stop_reason=end_turn`/message_stop），usage 规范化为 `input_tokens=80`、`cache_read_input_tokens=20`、`output_tokens=10` → ③ OpenAI 客户端经 anthropic provider 非流式：上游 `/v1/messages`、`max_tokens=128`、developer+system 合并为 `DEV\nSYS`、自动补 `anthropic-version`、user 图片转 Anthropic base64 image 块、客户端得到 `chat.completion` → ④ 同路径流式：客户端收到 OpenAI chunks（content/finish_reason/usage `prompt_tokens=60`/`[DONE]`） → ⑤ 隔离 `token_usage.sqlite` 记录 4 条请求，含别名映射与缓存 token。
- 限制：上游为本地 mock，未接真实模型；真实上游限制见 `.agent/knowledge/anthropic-openai-protocol-diff.md` 实测记录。
- 拆除：临时目录已删除，mock 与代理进程已终止，无仓库内测试产物。

## 2026-12-30 OpenAI Responses 适配器隔离进程端到端实测

- Level: process（L3 隔离 E2E）；临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`、随机端口、本地 mock Responses 上游（JSON/SSE）、`MODEL_PROXY_PROVIDERS` 指向 `api_format: responses` provider（api_key 测试值），无生产配置/凭据/外网。
- 结果：`E2E_RESULT PASS (25/25)`：Anthropic→responses 非流式（路径 `/v1/responses`、Bearer、别名解析、instructions/reasoning.summary/store=false/max_output_tokens/扁平 tools/function_call(_output) 映射、客户端 text 与 usage 规范化 input=40 cache=60 output=10）；同路径流式（message_start/text_delta/tool_use/partial_json、stop_reason=tool_use、usage、message_stop）；上游 400 错误体透传；`/v1/responses` 直连同协议透传且 usage/sqlite 请求上下文（input_preview/actual_user_input）落库。
- 限制：上游为本地 mock；真实中转站 `/v1/responses` 返回 404，未接真实模型。
- 拆除：临时目录删除、mock 与代理进程退出，无仓库内产物。

## 2026-12-30 流式转换错误显式化隔离进程端到端实测

- Level: process（L3 隔离 E2E）；临时 HOME/GATEWAY_HOME/GATEWAY_CACHE、随机端口、本地 mock Responses 上游，无生产配置/凭据/外网。
- 结果：`E2E_RESULT PASS (4/4)`：空流、顶层 `error` 事件、`response.failed` 均返回 Anthropic `event: error`（不输出 `message_stop`/`end_turn`），且记录 3 条 `proxy_error`（stage=convert）；正常 `response.completed` 流仍正常输出文本与 `end_turn`。
- 拆除：临时目录与 mock/代理进程已清理，无仓库内产物。

## 2026-12-31 Responses 客户端互操作性隔离进程模拟（部署版 venv）

- Level: process（L3 隔离 E2E）；运行生产已装部署版 venv 的 Python 解释器，临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`NOTES_DIR`、随机本地端口、本地 mock Responses/OpenAI 上游（合成 JSON 响应）、`MODEL_PROXY_PROVIDERS` 指向 mock（`api_format` 分别为 responses/openai，测试密钥），清除生产凭据与租户环境变量，零外联、零生产数据。
- 结果：`SIM_RESULT PASS (14/14)`：规则注入与幂等、shell 输出瘦身（仅 shell，9000→8023 字节，非 shell 不变）、工具输出去重指向首次 `call_id`、响应注记追加与下轮剥离、按 provider 协议 Bearer 鉴权、连续请求前缀逐项不变与 `prompt_cache_key` 稳定、字符串 `input` 注入、混合图片输出不丢块、Responses→OpenAI 跨协议转换保留治理、`/raw` 跳过改写、隔离用量库落库 6 条。
- 限制：上游为本地 mock，未接真实模型；真实上游前缀命中率需真实流量验证。
- 拆除：临时目录随 `TemporaryDirectory` 退出清理，mock 与代理进程终止，模拟脚本移入废纸篓，无仓库内产物。

## 2027-01-02 性能待验证项隔离取证（计划）

- Level: process；临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`QDRANT_PATH`、合成 SQLite（不复制生产库）、本地 mock LLM、零外联、零生产凭据。
- 验证对象：①`prune_history` 的 DELETE vs VACUUM 持锁时长与 5s `busy_timeout` 复现；②一致性负载（LLM 等待 vs 同步 SQLite 写）对 health 探针与事件循环的影响；③轮转日志对 12-31 超时窗口取证（只读）；④ToolSearch 查询内容归因（只读）。
- 不复制生产数据、不对生产库执行迁移；临时目录位于系统 `/tmp`，结束后清理并核对无残留；VM 级无需启用（无 GUI/设备/真实打包依赖）。

## 2027-01-02 性能待验证项隔离取证（结果）

- Level: process（L3 隔离实测，零外联/零生产凭据/合成 SQLite/本地 mock LLM）；生产日志、trace 与轮转日志只读取证（L1/L2）。
- ① `prune_lock_probe2.py`（合成库 400 万/1200 万/1800 万行）：DELETE 1.684s / 4.655s / 7.042s，VACUUM 0.004s / 0.129s / 0.065s；1800 万行下竞争写者等待 5.454s 报 `database is locked`（与生产 5.45–5.55s 吻合）。证伪「VACUUM 是主锁持有者」，主体是 DELETE，5s `busy_timeout` 被击穿。
- ② `sync_write_lock_probe.py`（WAL 合成库 + `BEGIN IMMEDIATE` 持锁 + 事件循环内 `durable_connect` 同步写）：`OperationalError: database is locked`，耗时 5.23s，事件循环最大滞后 **5228ms**（> Swift 看门狗 2s 探针超时，单次即可连续击穿 3 次触发 SIGTERM）。修正上一轮「一致性检查长时间占用事件循环」的因果表述。
- ③ `consistency_health_probe.py`（真实 `hot._consistency_check` + mock LLM）：Case A 5 路 6s LLM 等待 max lag 2.92ms；Case B 10 批同步 SQLite UPDATE max lag 1.26ms；Case C 5 路并发 × 200 候选 × 10 批（50 批）elapsed 3.03s、max lag 5.32ms。证伪「异步一致性负载本身阻塞 health 探针」。
- ④ 轮转日志 `server-gateway-edge-local.log.2`：12-31 16:31 7 次 `tool.recall` 30s IPC 超时逐条证实；会话 jsonl 显示 ToolSearch 1052 次 `select:` 空转系模型反复查询已常驻白名单工具，非白名单缺失。
- ⑤ 生产 trace 日志 12-22→01-02 归因：12-26 起 expand 已 603ms，12-27/28 为 2045/2407ms；12-29 调用量 6→74（12×）且全部 arm 同步变慢（`lexical_memory` 676→2483ms、`dense_hot` 784→1724ms、`dense_cold` 12.8→954ms），而 `lexical_memory.scanned` 稳定约 11000、`dense_hot.raw` 稳定 80、`related_count` 中位 1–2。即不是查询量或候选规模导致，而是本地检索链路单位成本全线上升（嵌入推理/SQLite/向量/图扩展同受影响），生产缺引擎级埋点，无法进一步定位单一组件。
- ⑥ 不可验证边界：websearch 慢引擎/慢 URL 无引擎级埋点（代码事实：`web_search.py:29,133` 总预算 `SEARCH_BUDGET + 25s`，每页 `min(15s, remaining)`）；12-29 上游 deepseek 106×UpstreamHTTP500 属外部 provider 故障，隔离环境不可复现。
- 拆除：`/tmp/gw-verify-sandbox` 已移入 `~/.Trash/gw-verify-sandbox-20270102`（1.2MB），无残留进程与仓库内产物；未触碰 Lume 镜像。
