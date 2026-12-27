# 记忆一致性自动 supersede（按主题召回 + LLM 取代判定）

## 目标

新记忆写入后（hot/cold、remember/remember_batch），在后台按主题（实体提及共享为主、向量近邻为辅）召回同一主题的 active 旧记忆全集，LLM 批量判定关系（supersedes / contradiction / duplicate / supplement / unrelated），高置信 `supersedes` 自动退役旧记忆（hot 与 cold 均支持），并完整可观测。

## 变更

1. 提示词 `contradiction` 升级为批量一致性判定：候选一次给全，返回 `relations`（含 confidence/reason）；抽取交给现有 `entity_extract`。
2. 写入检查流程：先抽取并持久化实体/事实 → 实体共享候选（hot+cold）+ 向量近邻候选 → 分批 LLM 判定 → 应用（高置信 supersedes 退役；contradiction 保留争议+较旧侧退役；protected/高重要度跳过）。
3. 冷层 supersede：Qdrant payload status/superseded_by/superseded_at + 图节点状态/投影/事实对账；冷层召回默认过滤 superseded，`include_superseded` 可回看；显式 `supersedes` 参数支持冷层 id。
4. 可观测：新增 server 渠道事件 `memory_consistency`（marker `[memory] consistency`），记录候选/批次/判定/退役/跳过/截断/剩余/延迟，不含正文与查询。
5. 测试与契约导出同步。

## 验证

- gateway：定向测试 + 全量 unittest、ruff format/check、mypy、check-contracts、check-config-schema、check_docs、check_overfitting。
- utility：check-contracts/gen-contracts、run-tests、check-docs、check_overfitting。
- VM `utility-env`：复制本机生产数据（Qdrant + memory_graph.sqlite + 配置）到隔离 VM，真实 LLM，批量真实记忆写入迭代 + 日任务，检查实际 supersede 生效与可观测日志。
