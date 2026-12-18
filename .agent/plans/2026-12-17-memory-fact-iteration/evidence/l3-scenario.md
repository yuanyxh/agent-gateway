# L3 隔离端到端场景证据

日期：2026-12-17
环境：临时 `HOME` / `GATEWAY_HOME` / `QDRANT_PATH`（不触碰生产库），本地假 OpenAI HTTP 服务提供 `fact_classify` / `entity_extract` / `anchor_relevance` 响应，脚本 `/tmp/run_fact_e2e.py`（一次性隔离脚本）。

## 场景步骤与结果

1. v5 库（`memory_edges` 旧表 + `user_version=5`）首次 `store.connect` 自动升 v6，生成 `memory_graph.pre-v6-20261217165203.sqlite`，`user_version=6`。
2. 预置「用户」锚点 5 条旧事实（无分类）+ 6 条 `memory_nodes`，其中 `m5` 的 `metadata.context` 含「用户咨询DemoCameraCo DemoModelB 是否推荐」，`metadata.fact` 为「我买了DemoCameraCo DemoModelA2」。
3. `backfill_memory_facts.py --reclassify --anchor 用户 --limit 400`：`examined=5, classified=5, failed=0, remaining=0, llm_calls=1`，生成 `pre-fact-backfill` 备份；写入四列：
   - 居住于 DemoCityDemoDistrict → `profile/residence/positive/0.9`
   - 处理 DemoCameraCo DemoModelB → `task_meta/''/positive/0.9`
   - 不喜欢 DemoDishA → `preference/preference/negative/0.9`
   - 喜欢 DemoHobbyA → `preference/preference/positive/0.9`
   - 购买 DemoCameraCo DemoModelA → `device/camera/positive/0.95`
4. `--extract --limit 10 --batch 5`：`eligible=1, processed=1, failed=0`，只处理未被活跃 fact 证据覆盖的 `m5`；`facts.inserted=1`；假 LLM 观测 3 个提示词（分类 / 抽取 / 相关性），`context` 文本未进入任何提示词（`context_leaked=false`），未新增「购买 DemoCameraCo DemoModelB」错误事实（`wrong_z5_ownership=false`）。
5. 隔离环境调用 `anchors.recall_anchors("我准备去西藏拍风光", query_text=...)`：注入 3 条事实（DemoCameraCo DemoModelA、DemoCityDemoDistrict、DemoHobbyA），排除 `task_meta` 与 `negative` 事实，`relevance_degraded=false`；`_handle_anchor_get({"anchor": "我"})` 返回 `ok=true` 且全量 5 条事实。
6. 假 LLM 总请求 3 次：`fact_classify`、`entity_extract`、`anchor_relevance` 各 1。

## 自动化验证

- 全量 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`：1168 tests OK。
- `ruff check src scripts tests` 通过；`ruff format --check` 373 文件通过。
- 5 组提示词中英共 10 文件与 utility `Sources/Gateway/prompts/` `cmp` 一致。
- `contracts/env.json` 与 utility `Sources/Gateway/env.json` 一致。
