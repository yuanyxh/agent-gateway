# P3_RULES_E2E_OK

日期：2027-01-01（UTC+8）｜证据级别：L3（虚拟机隔离实跑 + 真实 LLM）

## 隔离与环境

隔离级别为虚拟机，生产数据与凭据均未进入 VM。

- 虚拟化：Lume `utility-env`（macOS 25.4.0 arm64，IP 192.168.64.14，用户 `lume`）。
- 被测：agent-gateway 当前工作树 `src/`、`scripts/migrate_claim_authority.py`、`contracts/`；Python 3.12.16（`/Users/demo-user/.config/utility/mcp-venv/bin/python3`）。
- 输入：宿主生产笔记根只读一致副本（`wiki/` 796 页、`MCP/Rules/` 7 个 `norms_*.md`、`.wiki-cache/claims.jsonl` 7128 行），传至 VM `/tmp/p3-e2e/notes`；未复制生产配置、SQLite、Qdrant、API key。
- 凭据：VM 内仅 `sk-dummy`；真实 LLM 由宿主内存桥接服务持有生产 key，经临时 SSH 反向隧道映射至 VM `127.0.0.1:19199`，生产 key 未进入 VM、仓库、日志或记忆。
- 网络：VM 默认拒绝外联，仅本地回环与隧道；宿主侧经本地代理访问真实上游。
- 全链路 `trace_id`：`rt_20270101_190000_a1b2c3`。

## 验证结果

全部验收项通过，驱动退出码 0 并输出 `P3_RULES_E2E_OK`。

驱动脚本：`evidence/vm-e2e.py`（VM 内 `/Users/lume/.config/utility/mcp-venv/bin/python3 vm-e2e.py`，退出码 0，输出 `P3_RULES_E2E_OK`）。

| 阶段 | 结果 |
|---|---|
| 基线 | 796 页 wiki、7 个规则文件、7128 行缓存 |
| 规则编译 | 1 页规则页、32 条带权威字段的 rule claim，`reason_code=""` |
| 存量迁移 | 7 批游标续跑，796 页补齐三字段，`corrupt=0`；唯一备份 799 个文件 SHA-256 与迁移前逐字节一致 |
| 三种模式 | `personal` → `claim-personal`；`authorized` → `claim-global, claim-user, claim-personal`；`global` → `claim-global, claim-user`；过期 claim 被排除 |
| 六类故障注入 | `corrupt_page=invalid_request`、`empty_rules=invalid_request`、`oversize_rules=budget_exceeded`、`scope_forbidden=scope_forbidden`、`invalid_cursor=invalid_request`、`budget_exceeded=budget_exceeded`；6 条 `storage_failure_context` 字段齐全且 `trace_id` 一致 |
| 10 倍数据 | 71600 行缓存，5 次检索耗时 `[1529.7, 1433.5, 1483.8, 1452.1, 1441.4] ms`，P95=1529.7 ms < 2000 ms，每页 20 条、游标逐页推进 |
| 编译续跑 | 25 批，797 页、7160 行缓存 |
| 自定义层级 | 隔离配置 `memory.scopes` 中 `team` 的 `order=25` 不改业务代码生效，排序 `global → team → user` |
| 备份恢复 | 按备份恢复 `wiki` 与 `.wiki-cache` 后检索命中与迁移前一致 |
| 真实 LLM | VM 内经隧道调用 `mimo-v2.6-flash` `/v1/messages`：HTTP 200，`stop_reason=end_turn`，文本 `OK`，`input_tokens=9`、`output_tokens=13` |

## 实跑发现并修复

1. `summary_rules._configured_levels`：`config.yaml_value("memory.scopes", [])` 会把 dict 项字符串化，导致 `order=25` 自定义层级无法生效；现对 `{...}` 字面量安全解析后走 dict 分支。
2. `wiki_tools` 缓存路径性能：71600 行缓存下 VM 原耗时 7.6 s 触发 2 s 超时；改为行级权威分桶预筛、流式读缓存、`_token_hash` 与 `_tokens` LRU 缓存，VM P95 降至 1487.7 ms（最终全链路 1529.7 ms）。

## 拆除与限制

- VM 临时目录移入 VM `~/.Trash`；宿主临时文件与桥接脚本移入宿主废纸篓；桥接与隧道进程停止；`lume stop utility-env`。
- 宿主生产笔记根只读，未改写、未删除；生产密钥未落 VM 或跟踪文件。
- 限制：不做真实 GUI 点击；真实模型输出存在偶发波动。
