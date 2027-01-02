# 2027-01-02 投影扫描与清理性能 VM 端到端证据

- 级别：virtual-machine（L3 隔离实跑）。Lume `utility-env`（macOS 26.4 arm64），独立 `/tmp/proj-perf-e2e` 工作目录与隔离 HOME；宿主原件只读、不触达宿主运行进程与端口。
- 授权：用户 /goal「开始，改完 review(两轮)，虚拟机端到端验证，生产数据复制过去，实际跑！允许 LLM 调用」。
- 被测：本轮工作树 `src/`、`tests/`、`contracts/`、`scripts/`。
- 输入：宿主生产 `memory_sync.sqlite`（SQLite 只读 backup，2.3 GB，10,060,625 行 `scan_seen`、867 个扫描）、`memory_graph.sqlite`（一致 backup，5,468 神经元 / 15,223 突触）、`qdrant_data`（198 MB）、`fastembed_cache`（700 MB）；宿主生产配置脱敏后仅保留 dummy key，真实 LLM 经宿主内存桥接反向隧道 `127.0.0.1:19199` 提供，生产密钥未落 VM 磁盘。
- 依赖覆盖层：VM 原 pydantic 2.14.2 / mcp 2.3.0 与宿主锁文件不一致会报 `differs: tools.json`；仅以宿主 `pydantic 2.14.4`、`pydantic_core 2.50.5`、`mcp 2.4.0`、`mcp_types 2.4.0` 作临时 `PYTHONPATH=overlay:src` 覆盖，未改 VM 全局环境。

## 门禁

| 命令 | 结果 |
| --- | --- |
| `ruff format --check src tests scripts` | rc=0，721 files already formatted |
| `ruff check src tests scripts` | rc=0，All checks passed |
| `mypy` | rc=0，666 source files |
| `check_docs.py` | rc=0，55 markdown / 1919 lines |
| `check_overfitting.py` | rc=0，877 files / 0 findings |
| `agent-gateway --check-contracts` / `--check-config-schema` | rc=0 |
| `check_ports.py` | rc=0 |
| `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | rc=0，2837 tests OK (skipped=1) |
| VM 定向 unittest（9 个相关测试文件） | rc=0，211 tests OK (5.894s) |

## VM 生产副本实跑（`vm_e2e.py`，rc=0，26.501s）

| 步骤 | 事实 |
| --- | --- |
| `prune_history(keep_days=5.0)` | 0.035s，删除 10,000 行 `scan_seen`，`truncated=true`、`next_cursor=0.000000:`；单轮不再产生长锁 |
| `prune_history(keep_days=0.0, max_batches=50, batch_budget_s=1.5)` 游标续跑 | 104 次调用清空 865 个过期扫描、10,036,166 行 `scan_seen`、134 行过期 outbox；单轮最大 0.278s；最终 `remaining=0`、`truncated=false`；保留 1 个 running 与 1 个最新 complete 扫描（`scans=2`、`seen=14,459`） |
| 另一连接持 `BEGIN IMMEDIATE` 时 `SyncStore._connection()` | 0.001s，未撞 5s busy_timeout |
| `record_scan_seen_batch` 512 行 | 0.003s，插入 512，重跑幂等 512 |
| 真实 LLM（`mimo-v2.6-flash` 经宿主桥接） | 回复「1+1等于2。」，`disable_thinking=True` |

## VM 真实服务与 MCP 实跑

- 隔离 HOME 启动 `memory.worker` / `scheduler.worker` / `edge.server`（端口 19051）：`/health` 200，`ready=true`，`neurons=5468`、`synapses=15223`、`llm_configured=true`、`store_ok=true`。
- MCP `recall(keywords=["记忆","神经单元"], query="记忆神经单元", limit=4)`：`is_error=false`、`status=ok`、4 条真实生产副本结果、`trace_id=rt_20270102_153111_5b4e40`。
- `memory-worker/trace/memory-worker/2027-01-02.jsonl` 中 `retrieval_trace` 记录实测 `expand_breakdown={"hot": 155.95, "cold": 8.36, "edges": 0.0, "associated": 78.16, "embed": 1.69}`（四 arm 线程内真实耗时）。
- `web_search.websearch("memory consistency", limit=3)`：返回 3 条真实结果；`[websearch] diagnostics` 输出 1 行合法 JSON，长度 ≤4096，`truncated=false`，`engine_status` 含 `bing`、`marginalia`。

## 实跑发现并修复

- VM 实跑暴露 `prune_history` 单批达到 2000 行即 `break`，导致 `max_batches=5` 实际只跑 1 批、每轮仅删 2000 行；改为按整轮 `call_started` 预算与 `max_batches` 执行多批，并以实际删除行数判定停滞。补回归测试 `test_prune_runs_multiple_batches_per_call`；修复后生产副本 104 轮清空 1003 万行、单轮 ≤0.278s。
