# 项目状态

## 当前目标

2026-12-18 进行双仓清理：死代码/死架构去除、文档整理、README 重写。

- 已移除：legacy `scanner/`（AST + `ast-js`）及 `astExtractor` 入口契约、`services/mcp/search_constants.py`、`anchors._legacy_merge_anchors`、`graph.remove_episode_edges`、`network.all_synapses`、`network_build.sync_episode_updates`、`mesh.transport.Transport` 协议、`quality.types.CONTENT_TYPES`、旧兼容层 `core/config_compat.py` / `core/env_compat.py` / `.utility` 项目路径回退（含 `GATEWAY_CONFIG_FORMAT`、`UTILITY_*` 与 `MODEL_PROXY_SKILL_DEDUP` 别名）以及 `tests/test_config_compat.py`
- 契约重新导出：`contracts/entries.json` 去掉 `astExtractor`，`contracts/env.json` 去掉 `PATH`；utility `Sources/Gateway/` 同步
- 保留：`services/retrieval/observe.py`、`services/summarize/api.py`（及 `tests/test_service_api.py`）、`mesh.transport.Transport` 协议等预留扩展接口
- 文档：CLAUDE.md、environment/domain/memory 索引与 README 双语同步；配置只读 `agent-gateway.yaml`，旧 `config.yaml` / `UTILITY_*` 兼容已移除

## 下一步

1. 用真实宽泛查询复测关联臂，再决定 `MEMORY_NEURON_ENABLED` 默认值（known-item 集强相关率 9.3%，主结果无退化）
2. 生产剩余 127 个单成员候选无合格边，随后续日任务孤立补扫自然重试
3. 分组只由写入侧 `episode_id` 决定；LLM split/merge 治理已于 2026-11-28 彻底移除，不恢复

## 最近完成

- 2026-12-19 架构整改完成：依赖方向（core 不 import services、领域不 import mcp）、配置入口 `core.config.raw`、数据文件契约 `core/storage.py` + `contracts/data.json`（含 mesh/summarize_last_run/runtime，archive 标记）、神经元质心 `ModelSpec.identity`（tag:维度[:前缀摘要]）与无 tag 旧库维度校验、`tests/test_architecture.py` 导入解析加固；全量 1172 tests、ruff、契约导出通过。
- 2026-12-18 记忆事实 v6 与锚点迭代完成：schema v6、`facts.py`、`entity_merge.py`、锚点过滤/相关性、提示词与 utility 副本一致；生产全量 fact 分类 18182 条、新增活跃 fact 边 23102 条、活跃 fact 19102→42207；全量 1173 tests、ruff、契约导出通过。
- 2026-12-16 质量评分 `kind`/`category`/`types`、`read_url` 付费墙失败分类与文档契约同步。
- 2026-12-11 下线知识卡片；记忆网络零活跃成员清理（12-08）；定向补边与关联臂 A/B（12-07）。
- 2026-11-29 下线 project_notes 整链；tools/list 剩 14 个内置工具（另加 mesh 工具与动态 skill）。

## 已知问题

- 关联检索臂默认开启与 `retrieval-no-fitted-thresholds` 规则存在待评测项（见 `.agent/decisions.md`）。
- 网络层部分阈值仍在代码常量，未全部走 `retrieval.*` 配置。
- `pip-audit` 已入 dev extras；`stack.lockfile: none` 为既有校验 warning。
- `rerank` 依赖模型缓存目录存在；缺失时 `get_reranker()` 返回 `None` 并退回融合排序。

## 最近验证

| 时间 | 命令 | 结果 |
| --- | --- | --- |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1172 tests OK |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 通过 |
| 2026-12-19 | `--export-contracts` | contracts 重导出（含 data.json） |
| 2026-12-19 | 隔离 server smoke（临时 HOME/端口 19877） | `/health` ok、initialize ok、tools/list 24 工具 |
| 2026-12-18 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1163 tests OK |
| 2026-12-18 | `.venv/bin/ruff format --check src tests scripts` | 368 files formatted |
| 2026-12-18 | `.venv/bin/ruff check src tests scripts` | 通过 |
| 2026-12-18 | `--export-contracts` | 契约已重导出 |
