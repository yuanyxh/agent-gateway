# Recall 漏召回修复（2026-12-16）

计划状态：已实施（2026-12-16，未提交）

## 目标

补齐 `memory_nodes` 全量词面候选与实体别名匹配，消除多关键词、同义词与 top 80 截断造成的记忆漏召回。

## 证据

- 2026-11-26 至 2026-12-16 共 290 次 recall，52 次无确认结果（17.9%）；其中 36 次存在调用前已活跃且覆盖 >=50% 查询词的记忆。
- `HotMemoryArm` 的字面救援只覆盖 `top_k = max(limit*8, limit+20)` 的原始候选，且 `literal_coverage=0.5` 会被同义词稀释（`retrieval/arms/recall.py:150-158,181-242`）。
- `SemanticArm` 只查 `entities.name`，不查 `entity_aliases`（`retrieval/arms/semantic.py:46-52`）。
- 用户问“老婆 妻子 配偶 wife”时返回 empty，换实体名“DemoPersonA”返回 3 条。

## 方案

1. 新增 `LexicalMemoryArm`：扫描 `memory_nodes` 活跃节点（按 hot/cold、archived/superseded、visibility 过滤），用 IDF 加权的原始关键词 + CJK bigram 匹配全量记忆；分数限制在 0.40–0.60，低于 hot floor，仅在语义候选不足时补位。
2. `_build_recall_pipeline` 把词面臂加入 memory 阶段，与 hot/cold 臂一起进融合与 reranker。
3. `SemanticArm` 同时匹配 `entity_aliases`，别名命中仍经 `entity_hit` 过滤。
4. 增加单元测试覆盖同义词低覆盖率召回、单字中文、状态/可见性过滤与别名匹配。

## 验收

- 构造“老婆/妻子/配偶/wife”查询可召回“用户的妻子DemoPersonA”记忆。
- `python -m unittest tests.test_lexical_arm tests.test_semantic_arm tests.test_recall_quality` 通过。
- 全量 unittest 与 ruff check/format 通过。

## 验证结果

- 全量测试：1115 tests OK；ruff check/format 通过；`agent-gateway --check` 通过。
- 生产图副本离线回放：52/52 条无结果历史查询均获得词面候选；“老婆 妻子 配偶 wife”返回 5 条（含 3 条DemoPersonA记忆，状态 weak_match）。
- 临时副本已移入废纸篓，未改动生产 memory_graph.sqlite。

## 风险与回滚

- 风险：词面候选增加噪声或召回耗时；分数压在 hot floor 以下，且仅在语义候选不足时补位。
- 回滚：删除 `LexicalMemoryArm` 接入并回退 `semantic.py` 两处改动即可；不改 schema、不落盘新数据。
