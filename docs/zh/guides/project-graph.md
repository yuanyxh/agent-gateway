# 项目图

项目图使用 tree-sitter 静态解析代码仓库，建立符号定义与调用关系索引并保存在 SQLite 中。Agent 通过 MCP 工具 `project_lookup` 与 `project_impact` 查找定义位置、调用方和被调用方，在修改代码前评估影响范围，不只依赖全文搜索。

## 开始使用

### 登记项目

`project_lookup`、`project_impact` 与建图只接受当前租户已登记的项目：

```bash
agent-gateway projects register --project-id sample-app --root /tmp/sample-app
agent-gateway projects list
```

登记成功后会输出已登记项目的信息。登记表保存在租户根目录的 `projects.json`，同名 `project_id` 再次登记会覆盖根目录；也可以在租户的 `agent-gateway.yaml` 中用 `projects` 列表声明只读条目。未登记、相对路径、包含 `..`、符号链接越界以及命名租户归属不匹配的请求都会被拒绝。

### 建立索引

```bash
agent-gateway graph index --root /tmp/sample-app --json
agent-gateway graph status --root /tmp/sample-app --json
```

`graph index` 输出建图结果与文件、符号、边等统计；`graph status` 报告索引是否最新以及构建时间等元数据，数据库不存在时报告未建立索引。命令成功时退出码为 0，否则为 1。

### 项目声明配置

在项目根目录创建 `.agent-gateway/config.json`，可限定索引范围、语言和项目元信息。只接受 v2 格式：

```json
{
  "version": 2,
  "project": {"id": "sample-app", "name": "Sample App"},
  "ownership": {"tenant": "local"},
  "memory": {"scope": "personal", "retrievalMode": "personal"},
  "graph": {
    "includes": ["src/**"],
    "excludes": ["**/*.gen.py"],
    "languages": ["python", "typescript"]
  }
}
```

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `version` | 必填 `2` | 其他值视为无配置 |
| `project.id` / `project.name` | 空字符串 | 项目标识与显示名 |
| `ownership.tenant` | 空字符串 | 命名租户要求与该租户 id 一致 |
| `memory.scope` | `personal` | 项目默认记忆作用域 |
| `memory.retrievalMode` | `personal` | `personal`、`authorized` 或 `global` |
| `graph.includes` | `[]` | 包含的 gitignore 风格 glob；空表示全部 |
| `graph.excludes` | `[]` | 排除的 glob；空表示不排除 |
| `graph.languages` | `[]` | 项目语言白名单；空时回退 `graph.languages`，仍为空则使用全部内置解析器 |

- 键名含 `token`、`secret`、`password`、`authorization`、`apiKey`、`api_key`、`credential` 等凭据字样的字段会被移除并记录日志，不要把密钥写入项目配置。
- 未知字段会保留；文件变更后自动生效；JSON 损坏或版本号不是 2 时整份配置按无配置处理。

### 状态目录

图数据库、日志与锁保存在租户根目录下，默认位于 `<租户根目录>/projects/<项目根目录哈希前 16 位>/`，包含 `graph.sqlite`、`graph.log`（JSON Lines）与 `refresh.lock`。旧位置 `<项目根目录>/.agent-gateway/graph.sqlite` 不会被读取或迁移，升级后需要重新建图；项目目录内的 `.agent-gateway/` 只放声明配置 `config.json`。更多文件说明见[文件与日志](../reference/files-and-logs.md)。

## 支持语言

| 扩展名 | 语言标识 |
| --- | --- |
| `.py` | `python` |
| `.swift` | `swift` |
| `.js`、`.jsx`、`.mjs`、`.cjs` | `javascript` |
| `.ts`、`.tsx` | `typescript` |
| `.java` | `java` |
| `.kt`、`.kts` | `kotlin` |
| `.vue` | `vue` |
| `.m`、`.h` | `objc` |

索引只做静态符号解析，不执行代码。隐藏目录（名称以 `.` 开头）以及常见包管理器依赖、构建与缓存目录会被跳过；单个文件超过 1 MiB 时跳过并记录日志。

## 查询示例

两个工具都需要用 `project_id` 或已登记的绝对路径 `path` 指定项目，`project_id` 优先；查询本身不扫描项目目录。

### `project_lookup`

按符号名或文件路径查找定义位置；传 `include_callers=true` 时附带一跳调用方：

```json
{
  "name": "project_lookup",
  "arguments": {
    "project_id": "sample-app",
    "query": "greet",
    "kind": "function",
    "limit": 20
  }
}
```

- 省略 `query` 且未传 `file_path` 时返回项目图概览（文件、符号、边、语言分布与构建时间）；省略 `query` 但提供 `file_path` 时列出匹配该路径的文件。
- 返回匹配状态与结果列表，每条结果给出符号名、种类、文件位置、行列范围与调用方数量；传 `include_callers=true` 时额外给出主要调用方；文件命中的范围为第 1 行到文件末行。

### `project_impact`

查找符号、方法或文件的调用方与被调用方，评估改动影响：

```json
{
  "name": "project_impact",
  "arguments": {
    "project_id": "sample-app",
    "target": "greet",
    "direction": "callers",
    "depth": 2,
    "limit": 30,
    "includeStale": false
  }
}
```

- `target` 支持符号名、`Class.method`、文件路径或 `file:<路径>`；`direction` 取 `callers`（默认，入边）、`callees`（出边）或 `both`；`depth` 为最大跳数，默认 2。
- `includeStale` 为 `true` 时包含文件变更后标记为 stale 的旧边。

返回影响分析分组、总计、截断与陈旧标记以及覆盖率与构建时间；结果按解析可信度分组，被截断时附带建议，同名候选会一并给出。MCP 查询会为已登记项目调度一次后台刷新（约 30 秒后启动），不阻塞等待扫描；需要立即获得最新结果时手动执行 `agent-gateway graph index --root <path>`。

## 配置

| 配置键 | 默认值 | 环境变量 | 说明 |
| --- | --- | --- | --- |
| `graph.stateDir` | 空字符串 | `GATEWAY_PROJECT_DIR` | 项目状态目录，必须为租户根目录下的相对路径；空时使用 `projects/<hash>` |
| `graph.languages` | `[]` | 无 | 全局语言白名单；项目配置 `graph.languages` 为空时的回退值，空列表使用全部内置解析器 |
| `projects` | `[]` | 无 | 租户级项目条目列表，合并进项目白名单 |

`graph.stateDir` 与 `GATEWAY_PROJECT_DIR` 不接受绝对路径、`..` 逃逸或符号链接逃逸，违规时拒绝请求。

## 注意事项

- 未登记路径、相对路径、越界路径与命名租户归属不匹配都会被拒绝；`path` 可以是登记根目录下的任意绝对子路径，但解析后统一归属登记根目录。
- 图只覆盖静态可解析的符号与引用；动态引用、反射与多级再导出不在覆盖范围内，结果通过 `resolver`、`confidence` 与 `coverage` 标注可信度。
- 语法错误较多的文件可能只部分解析，并在统计中体现；解析失败不会中断整库构建。
- 项目配置文件版本不是 2、JSON 损坏或包含凭据类字段时会被忽略或清理，运行前检查日志确认配置已生效。
- 语言的扩展名映射见 [`contracts/graph.json`](../../../contracts/graph.json)。

## 相关文档

- [快速开始](../getting-started.md)
- [配置](../configuration.md)
- [架构](../architecture.md)
- [MCP 工具参考](../reference/mcp-tools.md)
- [文件与日志](../reference/files-and-logs.md)
