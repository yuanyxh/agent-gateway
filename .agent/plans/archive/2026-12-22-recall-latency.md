# 记忆召回延迟优化计划

**目标：** 降低 recall 全链路延迟，覆盖 trace 阶段耗时与 handler 隐藏耗时。
**背景：** 生产 trace p50 约 3.7s、p95 约 5.5s，完整工具耗时 p50 约 8.2s、p95 约 11.7s。
**架构：** 召回后的元数据更新改为 Qdrant payload 直写，mem0 查询嵌入复用共享缓存，重排线程自适应，锚点阶段与检索管线并行，扩展子阶段并行。
**技术栈：** Python 3.12、ONNX Runtime、Qdrant local、SQLite、asyncio/to_thread。
**计划状态：** 实现完成，已部署验证（L3）
**依据：** 用户任务「recall p95 4.1s 的成因分析 → 定位慢查询 → 降低记忆召回延迟」；架构文档 `.claude/docs/architecture/retrieval.md`、`.claude/docs/architecture/memory-brain.md`。

## 非目标

- 不改召回质量相关的阈值、融合权重、floor、rerank 模型与候选语义。
- 不新增配置键与对外契约字段；不修改生产数据库；不提交、不推送、不部署。

## 全局约束

- 仅改 agent-gateway 仓，验证在该仓 `.venv` 内完成。
- 行为等价：查询结果、候选集合、排序与降级语义保持不变；外部依赖异常仍降级不中断。
- 删除操作仅移入废纸篓；注释不超过 80 字；证据分级 L1/L2/L3。

## 复杂度追踪

无。

## 假设

- 假设生产 `PooledEmbedder` 路径的 mem0 `update` 确实重新嵌入全文；已由 mem0 源码与单条嵌入基准验证，若不成立则改为检查 Qdrant 写入耗时。
- 假设长度分桶不改变交叉编码器逐条分数；实际对拍否证（批宽度改变输出），已放弃分桶。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 元数据更新直接 `set_payload` 跳过 mem0 `update` | 不写 mem0 history、不刷新 `text_lemmatized`（正文未变） | 发现依赖 history 或 payload 字段变化的消费方 |
| 重排仅提高线程上限，不拆批 | 无法利用长度分桶进一步提速 | 模型更新后逐条分数与批宽无关 |
| 锚点阶段与检索管线并行 | 共享嵌入模型并发调用与 SQLite 短暂竞争 | 并发出现错误或延迟反而升高 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | 元数据更新去重嵌入、查询嵌入缓存复用、重排线程优化 | 单元测试通过、基准显示延迟下降 |
| 完整版 | 锚点并发、扩展子阶段并行、全量门禁 | 全量测试、mypy、ruff、过拟合检查通过 |
| 增强 | 部署后生产 trace 复测 | 已完成（1.3.24，warm trace 2,540 ms、hidden 8 ms；expand 仍 686 ms，p95 待更多样本） |

## 存储与迁移

无持久化格式变更；仅更新已有 Qdrant payload 字段，不新增键、不改变 schema。

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 元数据更新 | 单条 O(1) Qdrant 点查加 set_payload，无嵌入 | 异常记录 warning 返回 False | 不阻塞召回结果 | 单条更新不触发嵌入 |
| 重排线程 | min(8, CPU 数) | 线程数受 CPU 限制 | 单批次顺序处理 | 12 条输入基准 1610ms→851ms |
| 锚点并发 | 与管线同生命周期，单次线程 | 异常捕获并降级为空锚点 | 结果预算逻辑不变 | 锚点异常不打断 recall |
| 扩展并发 | 4 线程池 | 子阶段异常按原语义传播/降级 | 合并后重新排序 | 合并排序与结果集合不变 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/memory/hot.py` | 修改 | 元数据更新（含 processed bit）改为 payload 直写；查询嵌入复用共享缓存 |
| `src/agent_gateway/services/retrieval/rerank.py` | 修改 | 重排线程数自适应 |
| `src/agent_gateway/services/mcp/server_memory.py` | 修改 | 锚点阶段与召回管线并行 |
| `src/agent_gateway/services/retrieval/arms/recall.py` | 修改 | 扩展子阶段并行 |
| `tests/test_recall_latency.py` | 新建 | 延迟相关行为与等价性回归测试 |
| `tests/test_rerank_wiring.py` | 修改 | 重排分数映射与线程配置测试 |
| `tests/test_stage3_review_fixes.py` | 修改 | 查询嵌入缓存复用断言 |
| `tests/test_memory_consolidate.py` | 修改 | FakeHot 通过向量存储替身承载 payload 更新 |
| `tests/test_stage8_review_fixes.py` | 修改 | FakeHot 通过向量存储替身承载 payload 更新 |

## 任务

### 任务 1：元数据直接更新与查询嵌入缓存

**文件**：`src/agent_gateway/services/memory/hot.py`、`tests/test_recall_latency.py`

**接口**：`_update_metadata(memory_id: str, meta: dict[str, Any]) -> bool` 不再调用 mem0 `update`；无 `vector_store` 返回 False，不回退 `hot.update`，测试替身经 `vector_store` 承载 payload 更新；`set_processed_bit` 活跃点路径同样调用 `_update_metadata`。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_recall_latency tests.test_recall_quality tests.test_memory_consolidate -v`

- [x] 写测试断言 `_update_metadata` 走 `set_payload` 且身份键被过滤
- [x] 实现 payload 直写与查询缓存复用
- [x] 定向测试通过

### 任务 2：交叉编码器重排优化

**文件**：`src/agent_gateway/services/retrieval/rerank.py`、`tests/test_rerank_wiring.py`

**接口**：保持单批输入与分数映射，线程数为 `max(1, min(8, os.cpu_count() or 4))`。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_rerank_wiring -v`

- [x] 写测试断言分数映射与线程配置
- [x] 对拍确认线程数改变不影响输出（4 线程与 8 线程 maxdiff=0）
- [x] 基准 12 条混合长度输入 1610ms→851ms
- [x] 长度分桶尝试因批宽改变输出已回退

### 任务 3：锚点阶段并行与扩展优化

**文件**：`src/agent_gateway/services/mcp/server_memory.py`、`src/agent_gateway/services/retrieval/arms/recall.py`、`tests/test_recall_latency.py`

**接口**：`_handle_recall` 管线与锚点阶段经 `asyncio.gather(to_thread(...))` 并发；`expand_episodes` 四路子阶段用 4 线程池并发，合并排序不变。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_recall_latency tests.test_recall_budget tests.test_memory_episode -v`

- [x] 写测试断言锚点与管线并行且异常降级
- [x] 写测试断言扩展四路子阶段并发且排序等价
- [x] 定向测试通过

## 检查点

### 检查点 A（任务 1-3 后）

- [x] 定向测试通过
- [x] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`：1547 tests OK（skipped=1）
- [x] `ruff format --check src tests scripts`、`ruff check src tests scripts`、`.venv/bin/mypy`（386 files Success）、`python3 scripts/check_overfitting.py`（0 findings）、`--check`、`--check-config-schema` 通过
- [x] L3 部署验证（2026-12-23，Utility 1.3.24）：venv 192 个 `.py` 一致、包内 17 契约一致、9001/8613 健康、部署后日志无错误；warm trace 2,540 ms / handler 2,548 ms / hidden 8 ms（前 p50 3,760 / hidden p50 4,279 ms），冷启动 5,732 ms，expand 686 ms 未改善，p95 待更多样本

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 空 items 重排/扩展 | 返回空列表不报错 | 任务 2/3 |
| 热层点不存在 | `_update_metadata` 返回 False 不抛错 | 任务 1 |
| 锚点嵌入或 LLM 异常 | 降级为空锚点且 recall 正常 | 任务 3 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 直接 set_payload 遗漏 mem0 字段语义 | 元数据字段丢失 | 对照 mem0 payload 结构测试 | `git checkout -- src/agent_gateway/services/memory/hot.py` |
| 重排线程过多抢占 CPU | 其他请求延迟波动 | 上限 8 且实测吞吐提升 | 改回 `intra_op_num_threads = 4` 并重启 |
| 并发共享客户端竞争 | 偶发异常 | 异常降级与并发测试 | `git checkout -- src/agent_gateway/services/mcp/server_memory.py src/agent_gateway/services/retrieval/arms/recall.py` |

## 开放问题

- 无。

## 批准记录

- 状态：用户已指示直接执行（历史指令：不需要参与就直接做）
- 批准人：用户
- 批准时间：2026-12-22
