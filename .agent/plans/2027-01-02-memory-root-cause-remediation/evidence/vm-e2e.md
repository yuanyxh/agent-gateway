# 2027-01-02 根因治理 VM 端到端证据

- 环境：Lume `utility-env`（macOS，SSH metadata=no，ASKPASS 直连），独立 `/tmp/memory-remediation-e2e`；生产只读一致副本（Qdrant 冷/热层、图库 324 MB、notes/wiki 与 `.wiki-cache`、脱敏配置），无生产密钥落 VM。
- 真实 LLM：单会话 SSH 反向隧道 `-R 19199:127.0.0.1:8613` 指向宿主 token-proxy，VM 内 `sk-dummy`，`mimo-v2.6-flash` `/v1/messages` HTTP 200、`input_tokens=927`、`output_tokens=21`。

## 数据修复链路（`vm_e2e.py` rc=0，`MEMORY_REMEDIATION_E2E_OK`）

| 阶段 | 冷层 `total / stale / alive_source` | anchors 维度分布 | 关键断言 |
|---|---|---|---|
| 基线 | 1971 / 849 / 0 | 3×1536B MiniLM + 262×3072B jina | 内容与元数据哈希基线 |
| 冷层 `--apply` | 1971 / 849 / 1868 | 不变 | T0=1861、T1=1、T2=6、T3 跳过 1、T4=102；`content_sha256` 与基线一致；逐点比对除 `source_file` 外 0 差异 |
| 幂等 dry-run | 1971 / 849 / 1868 | 不变 | `already_migrated=1868`、`to_update=0` |
| `--rollback` | 1971 / 849 / 0 | 不变 | 整目录恢复 + ledger 移废纸篓 |
| 重跑 `--apply` | 1971 / 849 / 1868 | 不变 | 回滚后全量 1868 可恢复 |
| anchors `--apply` | 1971 / 849 / 1868 | 265×3072B jina | 3 条 `merged` 与 `merged_into` 不变、其余 262 条字节哈希不变、`integrity_check=ok` |

VM 实跑暴露并修复一项真实缺陷：`repair_mixed_anchor_embeddings.py` 在未显式配置嵌入模型的环境中回退 `DEFAULT_MODEL_ID`（384 维）并抛出 `unexpected embedder dims: 384`；已加 `embedder_model_configured()` fail-closed，要求显式 `EMBEDDER_MODEL` 或 `GATEWAY_CONFIG`，与 12-16/12-17 混维根因闭环。

## 服务实跑（`vm_service_e2e.py` rc=0，`VM_SERVICE_E2E_OK`）

- 隔离 HOME 启动 `memory.worker` / `scheduler.worker` / `edge.server`（MCP_PORT=19051），`/health`：`status=ok`、`ready=true`、`liveness` 与 `readiness` 分离，图库 5463 neurons / 15256 synapses。
- MCP `recall` 命中 14011 字节真实生产副本结果；`expand_breakdown` 含新增 `associated_detail`：
  `{"hot":153.83,"cold":1.39,"edges":869.97,"associated":863.11,"associated_detail":{"embed":0.48,"hard_seeds":5.31,"soft_seeds":284.21,"buffer_read":2.73,"spread":56.36,"attractor":42.78,"buffer_writeback":289.51,"truncated":1.0,"members_query":3.31,"qdrant_retrieve":3.34,"activations":1.55,"score":10.57},"embed":0.01}`（ms）。
- 该项直接证实 `associated` 基线主要开销为 `soft_seeds`（284.21 ms）与 `buffer_writeback`（289.51 ms），两阶段 Qdrant retrieve 已降至 3.34 ms；与静态分析一致。

## 两轮独立 Review 与门禁

- 第一轮双路审查发现 13 项高/中危问题（协作截断自动续跑失效、零进度预算卡死、/health 契约脱节、scope 断言取错、脚本中途失败不回滚、ledger 失配等），全部修复并补回归测试。
- 第二轮对抗性核验发现 6 项残留（零进度超时死循环、deadline 后长 phase、状态压缩游标回绕、synapse cursor 文件不写回、成功子半丢弃、rollback 与 ledger 失配），全部修复并补回归测试。
- 最终门禁：gateway `ruff format --check` / `ruff check` / `mypy` / `pytest -q`（2895 passed, 1 skipped）/ `check_overfitting.py`（0 findings）/ `--check-contracts` / `--check-config-schema` / `check_docs.py` 全 rc=0；utility `swift build` / `run-tests.sh`（370 tests + 9 门）全 rc=0；两仓契约逐字节一致。

## 生产授权执行与部署观测（2027-01-02）

- 授权覆盖 notes git 提交、生产冷层与锚点写入、gateway + utility 部署、可选 T11；备份位于 `~/.config/utility/backups/memory-remediation-20270102181756/`。
- notes：`dd14108`（忽略 `.wiki-cache/` 与 `.bak-*`）、`11ad62e`（Extracts 迁移至 wiki，1614 files changed）；无 remote，未 push。
- 生产数据：冷层 `--apply` `applied=1868`（T0=1861/T1=1/T2=6），幂等 dry-run `already_migrated_uuids=1868`、`unmatched=103`；anchors `updated=3`，现 `265 × 768 维（3072B）jinaai/jina-embeddings-v2-base-zh`，`integrity_check=ok`。
- 部署：真实打包安装 `/Applications/Utility.app` 1.3.120，签名校验通过，生产 venv 339 个 `.py` 与工作树 0 diff、bundle Gateway 契约 0 mismatch，9001/8613 `/health` 均 `status=ok`、`ready=True`、`liveness.status=ok`，四角色运行。
- 生产日维护从零游标连续三轮完成：第 1 轮 `partial/truncated`（迁移 5000 节点）、第 2 轮 `partial/truncated`（5000 节点）、第 3 轮 `status=ok, truncated=False, errors=[]`（3213 节点，`remaining=0`）；`synapse_build` 每批 `reconciled.dangling_synapses=0`，`reconcile_network` 清理空/零活跃成员神经元 494+2+305 个，active synapses 15255→14245→13820 为该清理所致（同期 archived 2378 稳定、`integrity_check=ok`）；0 个 `personal:<user_id>:ep_*` 重复前缀；`replay ok 118945ms stopped=time`，无 `budget_exceeded`。
- 21 条固定查询（部署前 15:43–16:09 同批同 keywords）串行 A/B：`expand_breakdown.associated` p50 5424.79→681.28 ms、p90 13701.38→889.62 ms、max 19511.44→983.28 ms，0 工具错误；top5 与基线重合率均值 0.611。
- 部署 1.3.120（19:13）后 trace 审计：`database is locked`、`worker disconnected`、`request cancelled`、`judged=0`、`AGGREGATE_JSON`、`budget_exceeded` 均 0（历史命中均为部署前 13:39–17:36）。
- 当前 T11 未启用：1.3.120 部署后无看门狗误杀，按计划条件不启动独立进程隔离。

## 验证边界

- T7 孤立补边与 T8 fact 嵌入增量维护已在生产日维护内执行（`orphan_sweep` 200 orphans / 4 written、`bridge_write` 11 bridges、`decay` 与观测事件正常）；未单独做前后对照评测。
- gold 集 Recall@5 A/B 未取得可比基线：历史 trace 未记录 gold 标注分，且 `queries_gold.jsonl` 部分标注 ID 为旧 scheme（含 `notes:` 路径）；21 条 gold 子集当前 Recall@5=3/21 仅作现状记录，不作为劣化判据。
