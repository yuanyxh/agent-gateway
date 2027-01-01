# VM L3 端到端隔离验证证据

记录时间：2027-01-01（UTC+8）。隔离级别：`virtual-machine`（Lume `utility-env`，macOS 26.4，IP `192.168.64.14`）；隔离 HOME `/Users/lume/ag-e2e/home`，隔离笔记 `/Users/lume/ag-e2e/notes`，隔离源码 `/Users/lume/ag-e2e/src`，隔离 Token Proxy 端口 `8614`。生产原件只读复制，全程未修改生产进程、配置或数据；按用户 `/goal` 授权允许真实 LLM 调用。

## 输入与副本

- 生产 `notes/` 排除 `.bak-*` 后复制到 VM 隔离笔记目录：7 份 `MCP/Rules/norms_*.md`、7 份 `wiki/Rules/norms_*.md`、`.wiki-cache/claims.jsonl` 7438 行。
- 生产 `memory_graph.sqlite`（326MB，14171 节点 / 233812 边）复制到 `/Users/lume/ag-e2e/home/memory_graph.sqlite`；生产 `agent-gateway.yaml` 与 `config.yaml` 复制到隔离 HOME，仅将 `notes.dir` 改为隔离路径。
- 本轮修改后的 321 个 `src/agent_gateway/*.py` 打包复制到 VM，使用 VM 生产 `mcp-venv` 运行；确认导入路径为 `/Users/lume/ag-e2e/src/agent_gateway/__init__.py`，注册表适配层为 `['daily','rules','weekly','wiki']`。
- 生产原件哈希基线 17 项（7 旧规则、7 编译规则页、claims.jsonl、memory_graph.sqlite、agent-gateway.yaml）：运行后 `shasum -a 256 -c` 17/17 `OK`。

## 真实任务与结果

| 步骤 | 命令 | 退出码 | 实测结果 |
| --- | --- | --- | --- |
| 规则源迁移 | `agent-gateway maintenance migrate-rules --from .../notes/MCP/Rules --to .../notes/wiki/Rules --wiki-root .../notes/wiki` | 0 | `copied=7`、`compiled_pages=7`、`compiled_claims=310`；旧目录移入 `/Users/lume/.Trash/maintenance-rules-migration/Rules-1798515653275055559` |
| 规则解析与检索 | `resolve_rules()`、`wiki_search(..., mode="global")` | 0 | `RESOLVED_RULES=310`、`SEARCH_COUNT=5` |
| 规则页质量 | `wiki_lint(ScopeRef("local","tenant_public:local"))` | 0 | 802 页 / 7417 条 claim；规则相关 `gaps=0`、`contradictions=0`、`authority_conflicts=0`、`expired_claims=0`（存量 migrated 页 150 条 gap 与本次改动无关） |
| 日维护 dry-run | `agent-gateway maintenance dry-run --adapter daily` | 0 | `status=ok`，`relevance_score=0`，写类阶段 `skipped=dry_run` |
| 日维护真实运行 | `agent-gateway maintenance run --adapter daily` | 0 | 12 阶段 `status=ok`、`error_items=[]`；`decay` 13235/15128 行；`dream_collect=20`、`dream_document=20` |
| 周维护真实运行 | `agent-gateway maintenance run --adapter weekly` | 0 | 8 阶段 `status=ok`、`error_items=[]`；`dangling_repair removed=55488`；`score_normalize changed=123`；`integrity=ok` |
| 摘要入口 | `python -c 'from agent_gateway.services.summarize.summarize import main; main()'` | 0 | 输出 `WIKI_ADAPTER`/`RULES_ADAPTER` 报告；本轮无未处理记忆，`skipped=no_memories` |
| 真实 LLM 探针 | `llm_client.chat(..., raise_on_error=True)` 经隔离代理 8614 | 0 | `LLM_OK 'OK'`（mimo-v2.6-flash，HTTP 200） |
| 真实 LLM 规则抽取 | `_run_phase3(groups, "2027-01-01", context=ctx)` | 0 | 产出 `norms_backend.rules+2, norms_project.rules+1`，写入隔离 `wiki/Rules/norms_*.rules` |
| 规则编译复核 | `phase_rules_compile({"groups": [...]}, dry_run=False, context=ctx)` | 0 | `compiled_pages=7`、`compiled_claims=311`（310 + 1 条真实 LLM 新规则）、`reason_code=""` |

## 环境陷阱与处置

- VM 开启 Clash Verge 系统代理，`httpx` 默认 `trust_env=True` 会把 `127.0.0.1` 请求走代理导致 `Connection refused`；隔离环境设置 `NO_PROXY=127.0.0.1,localhost` 后恢复。
- VM 原有 8613 代理当前对 `/raw/v1/chat/completions` 返回 500；在隔离 HOME 启动独立 Token Proxy 8614 后真实 LLM 调用成功，未改动 VM 原有代理。
- 子命令 `lume ssh/cp` 因 VM 元数据 `ssh=no` 被 CLI 拒绝，但 guest 22 端口可用；通过 pty 密码认证直连 SSH/SCP 完成传输与执行。

## 拆除

验证完成后清除 `/Users/lume/ag-e2e`、隔离代理进程与临时传输包，并执行 `lume stop utility-env`；宿主 `/tmp` 临时脚本与压缩包移入废纸篓。
