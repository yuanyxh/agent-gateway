# 命令行参考

`agent-gateway` 提供环境自检、服务启动、契约导出、运行状态、项目图与多租户管理命令。安装后直接运行 `agent-gateway`；使用工作区源码时可运行 `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod`。

## 命令总览

| 命令 | 用途 |
| --- | --- |
| `--check` | 检查配置根目录、配置解析、Python 版本、状态目录与端口 |
| `--serve [--service <角色>]` | 启动当前配置启用的服务角色 |
| `--export-contracts [--contracts-out <目录>]` | 导出 `contracts/*.json` |
| `--check-contracts` | 校验仓库 `contracts/` 与最新导出一致 |
| `--check-config-schema` | 报告未登记的配置读取键 |
| `runtime status\|health` | 查询网关健康状态与运行状态 |
| `graph index\|status` | 建立或查看项目图 |
| `projects register\|list` | 登记与列出项目 |
| `memories promote` | 将记忆晋升到另一个 scope |
| `usage cleanup` | 按当前上限清理用量历史并回收空间 |
| `tenants validate` | 校验租户表、租户配置与成员 |
| `members list\|add\|remove` | 维护租户 JWT 成员列表 |
| `supervisor run` | 按租户监督记忆与调度 worker |
| `classifier validate\|explain\|replay\|test` | 校验、解释与回放 Claude 安全分类器规则 |

## 全局选项

| 选项 | 说明 | 退出码 |
| --- | --- | --- |
| `--check` | 校验配置根目录、配置文件解析、Python 版本、运行时目录与端口空闲或健康 | 通过 0，失败 1，租户无效 2 |
| `--serve` | 启动服务角色；与 `--service` 连用 | 见下文 |
| `--service <name>` | `all`（默认）、`gateway-edge`、`memory-worker`、`scheduler-worker` 或 `proxy` | — |
| `--export-contracts` | 导出全部契约到 `--contracts-out` 或 `./contracts` | 0 |
| `--contracts-out <dir>` | `--export-contracts` 的输出目录 | — |
| `--check-contracts` | 临时重新导出并与仓库 `contracts/` 逐字节比较，不修改文件 | 一致 0，不一致 1 |
| `--check-config-schema` | 扫描源码读取点，报告配置 schema 未登记的键 | 通过 0，缺失 1 |

不带选项运行会打印帮助并返回退出码 `2`。

## 环境自检：`--check`

```bash
agent-gateway --check
```

输出逐项 `ok` 或 `FAIL`，最后一行是 `[agent-gateway] check passed` 或 `failed`。隔离环境验证示例：

```bash
TMP=$(mktemp -d)
GATEWAY_HOME="$TMP" GATEWAY_CACHE="$TMP/cache" QDRANT_PATH="$TMP/qdrant" \
  agent-gateway --check
```

## 启动服务：`--serve`

```bash
agent-gateway --serve
agent-gateway --serve --service gateway-edge
agent-gateway --serve --service proxy
```

- 启动顺序为 `memory-worker` → `scheduler-worker` → `gateway-edge`，`proxy` 独立启动；`server.mcp.enabled` 控制前三个角色，`server.proxy.enabled` 控制 `proxy`。
- 端口取 `server.mcp.port`（默认 9001）与 `server.proxy.port`（默认 8613）；配置为 `0` 或未设置时自动选择空闲端口，实际端口与 PID 写入 `<GATEWAY_HOME>/runtime/<role>.json`。
- 全部角色就绪后前台运行；按 `Ctrl-C` 或任一子进程退出时停止全部子进程并清理状态文件。
- 端口占用、就绪等待超时或没有可启动角色时返回 `1`；租户上下文无效时返回 `2`。

## 契约与配置检查

```bash
agent-gateway --export-contracts
agent-gateway --export-contracts --contracts-out contracts
agent-gateway --check-contracts
agent-gateway --check-config-schema
```

契约清单、导出边界与消费方同步规则见[跨仓契约](contracts.md)。

## 运行状态：`runtime`

```bash
agent-gateway runtime health --json
agent-gateway runtime status --url http://127.0.0.1:9001 --json
```

| 选项 | 默认值 | 说明 |
| --- | --- | --- |
| `--json` | 关闭 | 输出 JSON；`health` 始终输出 JSON |
| `--port <n>` | `server.mcp.port` 或 9001 | 目标端口 |
| `--url <url>` | `http://127.0.0.1:<port>` | 显式基地址 |
| `--tenant-id <id>` | 空 | 携带 `X-Tenant-Id` 请求头 |
| `--token <token>` | `server.mesh.token` | 携带 `Authorization: Bearer` 令牌 |

`health` 请求 `GET /health`，`status` 请求 `GET /api/runtime/status`。服务可用或部分可用时返回 `0`，其余失败场景返回 `1`。详细状态说明见 [REST API 参考](reference/rest-api.md)。

## 项目图：`graph`

```bash
agent-gateway graph index --root /tmp/sample-app --json
agent-gateway graph status --root /tmp/sample-app --json
```

- `--root <目录>`：项目根目录，必填；项目需已登记且在租户允许路径内。
- `index` 与 `status` 均支持 `--json` 输出原始 JSON，否则输出 `[agent-gateway] graph <action>: {...}`。
- 执行成功返回 `0`，否则返回 `1`。

## 项目管理：`projects`

```bash
agent-gateway projects register --project-id sample-app --root /tmp/sample-app
agent-gateway projects list --json
```

- `register` 将 `project_id`、`root`、`tenant_id` 写入租户的 `projects.json`；`list` 以制表符分隔或 JSON 输出已登记项目。
- 本地租户未设置 `GATEWAY_USER_ID` 时使用当前系统用户。
- 路径非法、租户无效或注册表损坏时返回 `2`。

## 记忆晋升：`memories promote`

```bash
agent-gateway memories promote \
  --source-scope "personal:sample-user" \
  --target-scope "tenant:local" \
  --memory-id 0f8fad5b-d9cb-469f-a165-70867728950e \
  --reason "promote confirmed decision"
```

- `--source-scope` 与 `--target-scope` 必填；`--memory-id` 可重复传入；`--reason` 可选。
- 以本地管理员身份执行，要求源 scope 可读、目标 scope 可写。
- 成功输出晋升结果摘要（包含晋升、跳过与审计信息）；失败返回 `2`。

## 用量历史清理：`usage cleanup`

```bash
agent-gateway usage cleanup --dry-run
agent-gateway usage cleanup --tenant sample-team --no-vacuum
```

- 默认清理当前租户的用量历史：清空非核心轮次保存的用户输入，把输入预览裁剪到 1000 字符、核心用户输入裁剪到 2000 字符（超限追加 `…`），随后回收数据库空间；`--no-vacuum` 跳过空间回收。
- `--dry-run` 只统计不改写也不 `VACUUM`；重复执行幂等，成功输出清理统计 JSON，未知租户或失败返回 `2`。

## 多租户校验：`tenants validate`

```bash
agent-gateway tenants validate
```

校验严格租户表、各租户 root、认证配置与 JWT 模式成员列表，输出各租户标识、根目录与成员数量；非法时返回 `2`。

## 成员管理：`members`

```bash
agent-gateway members list --tenant sample-team
agent-gateway members add --tenant sample-team --user alice
agent-gateway members remove --tenant sample-team --user alice
```

- `--tenant <id>` 必填；`add` 与 `remove` 还需要 `--user <id>`。
- `list` 列出当前租户的成员；`add` 与 `remove` 原子更新租户配置的 `server.auth.members`，更新前写出 `agent-gateway.yaml.bak`，写入权限为 `0600`，成功后输出一条成功消息。
- 未知租户或写入失败返回 `2`。

## 租户监督：`supervisor run`

```bash
GATEWAY_TENANTS='[{"tenant_id":"sample-team","user_id":"sample-user","root":"/srv/gateway/sample-team"}]' \
  agent-gateway supervisor run --interval 0.5
```

按严格租户表为每个租户拉起并监督 `memory-worker` 与 `scheduler-worker`，进程异常退出时按指数退避重启，状态写入 `<租户根目录>/runtime/<role>.json`。`--interval` 是监督循环轮询间隔秒数，默认 `0.5`；租户表非法返回 `2`。

## 分类器规则诊断：`classifier`

```bash
agent-gateway classifier validate
agent-gateway classifier explain --tool Bash 'ls -la'
agent-gateway classifier test cases.yaml
agent-gateway classifier replay commands.jsonl --limit 100 --show-escalated 5 --json-out replay.json
```

- `validate` 加载当前规则（含用户 `commands` 文件）并列出生效的配置文件与策略版本；配置非法返回 `1`。
- `explain` 输出单个动作的本地判定、命中的规则与抽取到的事实；`--tool` 默认 `Bash`。
- `test` 运行 YAML 用例文件：顶层为 `cases` 列表，每项含 `name`、`action`、`expect`（`allow`、`ask`、`escalate` 或 `block`），可选 `tool`、`rule`；全部通过返回 `0`，否则返回 `1`。
- `replay` 逐行回放 JSONL（每行含 `command` 或 `text`，可选 `tool`、`expected`）或纯文本命令文件，输出版本、耗时、判定分布、放行覆盖率、规则命中与升级原因；`--limit` 限制条数，`--show-escalated` 打印升级样例，`--json-out` 写出 JSON 统计；输入带 `expected` 且出现误放行（期望 `block` 却本地 `allow`）时返回 `2`。
- 所有子命令支持 `--user-dir <目录>` 使用指定规则目录；默认读取内置规则与 `<GATEWAY_HOME>/classifier/` 用户规则，规则格式见[Claude 安全分类器规则](guides/classifier-rules.md)。

## 退出码汇总

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功；`runtime` 在服务可用或部分可用时也返回 0 |
| 1 | 自检失败、契约或配置 schema 不同步、端口占用、就绪超时、`graph` 结果 `ok=false`、`runtime` 目标不可用 |
| 2 | 参数或租户无效、缺少子命令、`projects`、`memories`、`usage`、`tenants`、`members` 执行失败，或 `classifier replay` 出现误放行 |

## 相关文档

- [快速开始](getting-started.md)
- [配置指南](configuration.md)
- [运维](guides/operations.md)
- [多租户与鉴权](guides/multi-tenant.md)
- [跨仓契约](contracts.md)
