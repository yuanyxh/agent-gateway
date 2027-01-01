# 故障注入证据（L2 行为级）

记录时间：2027-01-01（UTC+8）。隔离方式：临时 `GATEWAY_TENANT_ROOT` 与 `NOTES_DIR`，不触碰生产文件；四类故障全部实跑，脚本 `/tmp/ag_fault_injection.py`，退出码 0，输出 `ALL_FAULT_INJECTION_OK`。

| 故障 | 注入方式 | 实测结果 | 续跑/安全退出 |
| --- | --- | --- | --- |
| 超时与预算截断 | 将 `weekly` 适配层总预算置 0 | `status=ok`、`truncated=true`、`next_cursor="0"`、`trace_id=rt_fault_budget` | 按 `cursor` 续跑，不重复已执行阶段 |
| 进程中断（持锁进程 SIGKILL） | 子进程持有 `daily-state.lock` 后 `kill -9` | 持锁期间 `maintenance dry-run --adapter daily` 返回 `1` 且结构化输出 `lock_busy` | 进程被杀后同一命令返回 `0`、`status=ok` |
| 状态损坏 | `rules-state.json` 写 `{broken` | 自动改名 `.corrupt-*` 并从最近快照恢复 `cursor="3"`；发出 `maintenance.phase.fail` 事件，`reason_code=state_corrupt` | `run_maintenance("rules", dry_run=True)` 返回 `ok`，无异常 |
| 双进程竞争 | 两个并发 `maintenance run --adapter weekly` | 先启动进程 `0`/`ok`；后启动进程 `1` 并结构化输出 `lock_busy` | 后者安全退出，无堆栈、无双写 |

补充回归（单元测试，`tests/test_maintenance_protocol.py`、`tests/test_maintenance_adapters.py`、`tests/test_sleep_dreaming.py`）：

- 单阶段异常隔离为 `partial`/`error_items` 并继续执行后续阶段；日/周旧入口收到 `error_items` 时上抛 `RuntimeError`，调度器不会误记成功。
- 梦境评分阶段失败时 `dream_collect` 已暂存的批次不推进游标，下一轮正常完成晋升与文档写入。
- `dry_run` 对 `relevance_score`、`relation_sample`、`synapse_build`、`bridge_write`、`orphan_sweep`、`cluster_compress`、`replay`、`decay`、`dream_*` 均 0 写入。
- 规则编译阶段失败时 `wiki-groups.json` 缓存保留，修复后同日重试可复用分组，不因记忆已标 processed 而漏提取。
