# 依赖升级

最近扫描：2026-12-24
命令：`pip list --outdated --format=json`、`pip-audit`、`pip check`
范围：开发 `.venv` 直接依赖、运行时与传递依赖（对照 utility `Sources/Gateway/constraints.txt`）

## 候选项

### 本轮已执行（2026-12-24，开发 `.venv` dev-only 批次）

| 批次 | 包 | 版本变化 | 结果 |
| --- | --- | --- | --- |
| 批 1 | annotated-doc / cloudpickle / pip / pyparsing / ruff | 0.0.5→0.0.7 / 3.1.2→3.1.3 / 26.3→26.3.1 / 3.3.3→3.3.4 / 0.17.3→0.17.8 | 补丁批；已执行；1687 tests OK |
| 批 2 | CacheControl / cyclonedx-python-lib / markdown-it-py / narwhals / platformdirs / scikit-learn / typer | 0.14.4→0.15.0 / 11.12.0→11.14.0 / 4.2.0→4.4.0 / 2.28.0→2.31.0 / 4.14.5→4.16.0 / 1.9.1→1.10.0 / 0.27.3→0.29.5 | 次要批；已执行；1687 tests OK |
| 批 2 | mpmath | 1.3.0→1.4.1 回退 1.3.0 | 阻断：sympy 1.14.0 要求 `mpmath<1.4`，维持 1.3.0 并转 backlog |

### 本轮已执行（2026-12-21，开发 `.venv`）

| 批次 | 包 | 版本变化 | 变更类型 | 推荐与结果 |
| --- | --- | --- | --- | --- |
| 批 1 | filelock | 4.2.8 → 4.7.0 | 补丁（安全） | 立即；已执行，修复 30 条 GHSA |
| 批 1 | lxml-html-clean | 0.4.6 → 0.4.8 | 补丁（安全） | 立即；已执行，修复 XSS GHSA |
| 批 1 | lxml | 6.1.3 → 6.2.1 | 补丁 | 立即；已执行 |
| 批 2 | PyYAML | 6.0.3 → 6.0.5 | 补丁 | 立即；已执行 |
| 批 2 | numpy | 2.5.4 → 2.5.5 | 补丁 | 立即；已执行 |
| 批 2 | pydantic / pydantic_core | 2.14.2 → 2.14.4 / 2.50.2 → 2.50.5 | 补丁 | 立即；已执行 |
| 批 2 | qdrant-client | 1.20.0 → 1.20.1 | 补丁 | 立即；已执行 |
| 批 2 | charset-normalizer | 3.5.2 → 3.5.3 | 补丁 | 立即；已执行 |
| 批 2 | click | 8.5.0 → 8.5.1 | 补丁 | 立即；已执行 |
| 批 2 | hf-xet | 1.8.0 → 1.8.2 | 补丁 | 立即；已执行 |
| 批 2 | mmh3 | 5.3.1 → 5.3.2 | 补丁 | 立即；已执行 |
| 批 2 | python-dotenv | 未安装 → 1.2.4 | 新增（约束内） | 立即；已执行 |
| 批 2 | python-multipart | 0.0.33 → 0.0.37 | 补丁 | 立即；已执行 |
| 批 2 | SQLAlchemy | 2.1.8 → 2.1.10 | 补丁 | 立即；已执行 |
| 批 2 | tqdm | 4.70.1 → 4.70.2 | 补丁 | 立即；已执行 |
| 批 2 | typing-inspection | 0.4.4 → 0.4.5 | 补丁 | 立即；已执行 |
| 批 2 | urllib3 | 2.8.0 → 2.8.1 | 补丁 | 立即；已执行 |
| 批 3 | httpx | 0.28.1 → 0.29.0 | 次要 | 立即；已执行 |
| 批 3 | mcp / mcp-types | 2.3.0 → 2.4.0 | 次要 | 立即；已执行 |
| 批 3 | uvicorn | 0.54.0 → 0.58.0 | 次要 | 立即；已执行 |
| 批 3 | starlette | 1.10.0 → 1.11.2 | 次要 | 立即；已执行 |
| 批 3 | trafilatura | 2.3.1 → 2.4.0 | 次要 | 立即；已执行 |
| 批 3 | fastembed | 0.9.1 → 0.10.0 | 次要 | 立即；已执行 |
| 批 3 | backports.zstd | 1.8.0 → 1.9.0 | 次要 | 立即；已执行 |
| 批 3 | certifi | 2026.10.23 → 2026.11.20 | 次要 | 立即；已执行（传递依赖） |
| 批 3 | courlan | 1.4.0 → 1.5.0 | 次要 | 立即；已执行（trafilatura 2.4 要求 ≥1.5.0） |
| 批 3 | dateparser | 1.4.3 → 1.5.1 | 次要 | 立即；已执行 |
| 批 3 | grpcio | 1.85.1 → 1.86.1 | 次要 | 立即；已执行 |
| 批 3 | httpcore2 / httpx2 | 2.16.0 → 2.18.1 | 次要 | 立即；已执行 |
| 批 3 | hyperframe | 6.1.0 → 6.2.0 | 次要 | 立即；已执行 |
| 批 3 | idna | 3.20 → 3.22 | 次要 | 立即；已执行 |
| 批 3 | jiter | 0.18.0 → 0.21.0 | 次要 | 立即；已执行 |
| 批 3 | loguru | 0.7.3 → 0.8.0 | 次要 | 立即；已执行 |
| 批 3 | multidict | 7.2.1 → 7.3.0 | 次要 | 立即；已执行 |
| 批 3 | onnxruntime | 1.31.1 → 1.32.0 | 次要 | 立即；已执行 |
| 批 3 | openai | 3.45.0 → 3.74.1 | 次要 | 立即；已执行 |
| 批 3 | opentelemetry-api | 1.45.2 → 1.46.2 | 次要 | 立即；已执行 |
| 批 3 | packaging | 26.3 → 26.4 | 次要 | 立即；已执行 |
| 批 3 | pydantic-settings | 未安装 → 2.16.4 | 新增（约束内） | 立即；已执行 |
| 批 3 | portalocker | 4.4.2 → 4.5.0 | 次要 | 立即；已执行 |
| 批 3 | regex | 2026.9.29 → 2026.12.19 | 次要 | 立即；已执行 |
| 批 3 | babel | 2.18.0 → 2.19.0 | 次要 | 立即；已执行（courlan 传递依赖） |

#### 追加：主版本/上限阻断项（2026-12-21 用户追加授权，逐项验证）

| 顺序 | 包 | 版本变化 | 变更类型 | 推荐与结果 |
| --- | --- | --- | --- | --- |
| 1 | huggingface_hub | 1.33.0 → 2.8.0 | 主要 | 已执行；fastembed 0.10 声明 `huggingface-hub>=0.20,<3.0`，离线缓存与嵌入顺序/维度冒烟通过 |
| 2 | posthog | 7.83.1 → 8.19.1 | 主要 | 已执行；mem0ai 允许 `posthog>=7.14.0`，mem0 导入/初始化与遥测禁用通过 |
| 3 | cryptography | 50.0.2 → 51.0.1 | 主要 | 已执行；仅经 mcp→pyjwt[crypto] 使用，RS256/ES256 JWT 冒烟与 mcp 导入通过 |
| 4 | sse-starlette | 3.6.0 → 4.0.1 | 主要 | 已执行；mcp 仅用 EventSourceResponse，真实 MCP SSE/streamable HTTP 启停与工具列表通过 |
| 5 | flatbuffers | 25.12.19 → 26.12.11 | 主要 | 已执行；onnxruntime 传递依赖，fastembed/onnxruntime/rerank 冒烟通过 |
| 6 | tree-sitter | 0.26.0 → 0.27.0 | 主要 | 已执行；`pyproject.toml` 约束改为 `>=0.27,<0.28`，图解析与全量测试通过 |

### 保持原版本（上游约束阻断）

| 包 | 当前 → 最新 | 阻断原因 | 推荐 |
| --- | --- | --- | --- |
| protobuf | 6.33.6 → 7.37.1 | mem0ai 2.2.1 要求 `protobuf<7.0.0,>=5.29.6`（onnxruntime/qdrant-client 无此上限） | 暂缓；待 mem0ai 放宽约束后评估 |
| tokenizers | 0.23.3 → 1.0.0 | fastembed 0.10.0 要求 `tokenizers>=0.20,<1.0` | 暂缓；待 fastembed 放宽约束后评估 |

#### 移除：孤儿包（2026-12-21 用户指示）

| 包 | 版本 | 处理 | 路径 |
| --- | --- | --- | --- |
| jusText | 3.0.2 | 确认非 extra 反向依赖为空、源码无 import 后，按删除改移废纸篓规则将 `justext` 与 `justext-3.0.2.dist-info` 整体移入废纸篓（未用 pip uninstall） | `~/.Trash/justext-removal-20261221-094843/` |

### 其余待升级（仅开发环境、非生产约束）

| 包 | 当前 → 最新 | 推荐 |
| --- | --- | --- |
| annotated-doc | 0.0.5 → 0.0.7 | 下批；typer 传递依赖 |
| CacheControl | 0.14.4 → 0.15.0 | 下批；pip-audit 传递依赖（0.x 需看 release notes） |
| cloudpickle | 3.1.2 → 3.1.3 | 下批 |
| cyclonedx-python-lib | 11.12.0 → 11.14.0 | 下批；pip-audit 传递依赖 |
| markdown-it-py | 4.2.0 → 4.4.0 | 下批 |
| mpmath | 1.3.0 → 1.4.1 | 下批 |
| narwhals | 2.28.0 → 2.31.0 | 下批 |
| pip | 26.3 → 26.3.1 | 下批；工具链 |
| platformdirs | 4.14.5 → 4.16.0 | 下批；pip-audit 传递依赖 |
| pyparsing | 3.3.3 → 3.3.4 | 下批 |
| ruff | 0.17.3 → 0.17.8 | 下批；工具链 |
| scikit-learn | 1.9.1 → 1.10.0 | 下批；仅开发环境 |
| typer | 0.27.3 → 0.29.5 | 下批；mcp cli extra 未启用，当前 0.27.3 满足 `>=0.16` |

### 本轮验证（非破坏性批次，2026-12-21）

- 基线、批 1、批 2、批 3 每批后：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 均 1332 tests OK（skipped=1）；`ruff format --check` 399 files 已格式化；`ruff check` All checks passed；`check_overfitting.py` 458 files 0 findings；隔离 `agent-gateway --check` 与 `--export-contracts` + `diff -r contracts` 退出码 0；`pip check` 无破损依赖。
- 批 3 专项抽查：fastembed 0.10.0 缓存模型实际嵌入 shape (3, 384) float32，同文本余弦 1.0、不同文本 0.0837，批量与单条 allclose max_diff 0.0，`resolve_embedder_dims` = 384；qdrant-client 1.20.1 本地 `QdrantClient(path=...)` 建集合/写入/query_points/scroll 通过；trafilatura 2.4.0 真实 `extract_article` 保留标题且将相对链接绝对化；隔离启动真实 MCP server（mcp 2.4.0 + starlette 1.11.2 + uvicorn 0.58.0）：`/health` 200、`initialize` 成功、`tools/list` 24 个工具、SIGTERM 退出码 0。
- `pip-audit`：No known vulnerabilities found（本地包 agent-gateway 不在 PyPI 跳过审计）。
- 本轮未提交、未推送、未触碰生产 venv 与生产数据；无失败批次与回滚。

### 本轮验证（主版本追加，2026-12-21）

每项安装前先保存 `pip freeze --all` 回滚点（`/tmp/gw-venv-rollback-{hf,posthog,crypto,sse,flat,ts}.txt`），逐项 `pip install --no-deps <精确版本>` 后立即执行全量验证；任一项失败即回滚该项并停止后续项。6 项均通过，无失败与回滚。

- 每项公共验证：unittest 1332 tests OK（skipped=1）；ruff format/check 399 files 通过；`check_overfitting.py` 458 files 0 findings；隔离 `--check` 与 contracts diff 退出码 0；`pip check` 无破损依赖；`pip-audit` No known vulnerabilities found（本地包跳过）。
- huggingface_hub 2.8.0：`from huggingface_hub import constants, list_repo_tree, model_info, snapshot_download` 均可用；离线复制 fastembed 缓存 `HF_HUB_OFFLINE=1` 实际嵌入 shape (3, 384) float32，同文本余弦 1.0、不同文本 0.0837，批量与单条 allclose max_diff 0.0。
- posthog 8.19.1：导入 `services.mcp.server` 后 `POSTHOG_DISABLED=1`、`MEM0_TELEMETRY=False`；`from posthog import Posthog` 可用；mem0 导入成功；将 `posthog.Posthog` 替换为抛错桩后 `Memory.from_config` 初始化成功，确认未构造遥测客户端；mem0 FastEmbedEmbedding 嵌入维度 384。
- cryptography 51.0.1：PyJWT 2.15.1 使用新生成 RSA/EC 密钥完成 RS256、ES256 编码与解码；`import mcp` 成功。
- sse-starlette 4.0.1：隔离启动真实 MCP server，`/health` 200；`initialize` 200 `text/event-stream` 返回 result；`/mcp` `tools/list` 200 `text/event-stream` 返回 24 工具；仅 `Accept: text/event-stream` 返回预期 406；SIGTERM 退出码 0。
- flatbuffers 26.12.11：onnxruntime 1.32.0 + fastembed 离线嵌入 shape (2, 384)；复制 `bge-reranker-base-int8` 到临时目录设置 `GATEWAY_RERANK_MODEL_DIR` 后 `tests.test_rerank_wiring` 3 tests OK（含真实交叉编码器排序）。
- tree-sitter 0.27.0：`pyproject.toml` 改为 `tree-sitter>=0.27,<0.28` 后执行 `pip install --no-deps -e .` 刷新本包元数据（`pip freeze` 中本包安装来源由 utility 构建 wheel 变为当前仓库 editable），`pip check` 通过；语法包 `~=0.22/0.23/0.24` 经 SpecifierSet 均允许 0.27.0；python/javascript/typescript/java/kotlin/swift 6 个语法模块导入并解析成功；`tests/graph` 137 tests OK；临时目录 `graph index --root ... --json` 返回 nodes=4/symbols=3/files=1/failed_files=0；全量 unittest 1332 OK。
- 阻断项复核：mem0ai 2.2.1 元数据 `posthog>=7.14.0`、`protobuf<7.0.0,>=5.29.6`；fastembed 0.10.0 元数据 `tokenizers>=0.20,<1.0`、`huggingface-hub>=0.20,<3.0`；onnxruntime 1.32.0 仅要求 `protobuf>=4.25.8`；反向依赖中 protobuf 来自 mem0ai/onnxruntime/qdrant-client、tokenizers 来自 fastembed、jusText 无非 extra 引用。
- 最终状态：`pip check` 无破损依赖；`pip-audit` 0 已知漏洞；本轮未提交、未推送、未触碰生产 venv 与生产数据。

### 本轮验证（jusText 移除，2026-12-21）

- 移除前确认：`.venv` 中无非 extra 反向依赖引用 jusText；AST 扫描 `src`/`tests`/`scripts` 0 处 import；`project_lookup` 查询 no_match。
- 移动路径：`~/.Trash/justext-removal-20261221-094843/`，内含 `justext/`（含 `__pycache__`）与 `justext-3.0.2.dist-info/`；site-packages 中已不存在，`pip freeze` 无 justext。
- 验证：`.venv/bin/pip check` 无破损依赖；`.venv/bin/python -c "import justext"` 失败（ModuleNotFoundError，退出码 1）；trafilatura 2.4.0 真实 `extract_article` 仍保留标题并将相对链接绝对化（extract_article 只依赖 lxml）；unittest 1332 tests OK（skipped=1）；ruff format/check 399 files 通过；`check_overfitting.py` 458 files 0 findings；隔离 `--check` 与 contracts diff 退出码 0。
- 未触碰宿主生产 venv 与 utility `Sources/Gateway/constraints.txt`；1.3.12 部署后宿主会话已将生产 venv 同步到 gateway 已测版本并移除 jusText，utility constraints 待下次打包刷新。

### 本轮验证（spaCy 持久化，2026-12-21）

- `pyproject.toml` 的 `memory` extra 改为 `mem0ai[nlp]>=2.2,<3.0`；`pip install -e ".[proxy,memory,server]"` 解析并新增 spacy 3.8.21 与 16 个传递依赖（blis、catalogue、cloudpathlib、confection、cymem、Jinja2、murmurhash、preshed、smart_open、spacy-legacy、spacy-loggers、srsly、thinc、wasabi、weasel、wrapt），既有包版本零漂移。
- `requirements.lock` 按项目 `.venv` 执行 `pip freeze --exclude-editable` 重新生成：139 → 156 个包，仅新增上述 spaCy 依赖行。
- 验证：`.venv/bin/python -c "import spacy, mem0"` 输出 spacy 3.8.21 / mem0 2.2.1，`spacy.blank("en")` 可运行，`pip check` 无破损依赖；临时构建 wheel 的 METADATA 含 `Requires-Dist: mem0ai[nlp]<3.0,>=2.2; extra == 'memory'`；unittest 1445 tests OK（skipped=1）、ruff format/check、overfitting 509 files 0 findings、`--check-contracts`/`--check-config-schema`/隔离 `--check` 通过；生产 mcp-venv 未触碰（已手动安装 spacy 3.8.21 + en_core_web_sm 3.8.0）。

## 决策

| 日期 | 事项 | 决策 | 依据 |
| --- | --- | --- | --- |
| 2026-11-03 | 本轮依赖 | 延后 | 仅完成基座升级；依赖批次需用户确认后执行 |
| 2026-12-21 | 开发环境非破坏性依赖 | 分 3 批精确版本升级并通过全量验证：批 1 安全补丁、批 2 补丁、批 3 次要版本；禁止 pip 自动升级，使用 `--no-deps` + `pip check` 锁定范围 | mesh 任务 9d73748326f543d1bdeb26486b121a95；主版本项保持原版本；三批均 1332 tests OK 且契约无差异 |
| 2026-12-21 | 主版本与 dev-only minor 项 | 暂缓并登记 backlog | 本轮仅授权非破坏性依赖；主版本需单独验证，dev-only 项不在生产约束扫描范围 |
| 2026-12-21 | 主版本/上限阻断项（追加授权） | 逐项升级 huggingface_hub 2.8.0、posthog 8.19.1、cryptography 51.0.1、sse-starlette 4.0.1、flatbuffers 26.12.11、tree-sitter 0.27.0（同步 pyproject `>=0.27,<0.28`）；protobuf 6.33.6 与 tokenizers 0.23.3 维持并记录上游阻断，jusText 3.0.2 为孤儿保持不动 | mesh 任务 0de8fd4c2a374f8b80bd880a280bc3d2；每项全量验证与专项冒烟通过，无失败回滚 |
| 2026-12-21 | 孤儿包 jusText 3.0.2 | 用户指示「jusText 没用就移除」；确认无引用后将包与 dist-info 整体移入 `~/.Trash/justext-removal-20261221-094843/`，未用 pip uninstall | mesh 任务 93a112f9c3184edfad9d4842166d26c5；移除后 pip check/import 失败/trafilatura/unittest 1332 OK/ruff/overfitting/隔离 check/contracts diff 全部通过 |
| 2026-12-21 | spaCy 依赖持久化 | 将 `memory` extra 的 `mem0ai` 改为 `mem0ai[nlp]>=2.2,<3.0`，由上游 extra 约束稳定引入 `spacy>=3.7.0`；更新 `requirements.lock` 与打包依赖回归测试，不额外锁死 spaCy 版本 | mesh 任务 017d788110de4ca586cc863763f954d3；生产已手动安装 spacy/en_core_web_sm，重建 venv 需由 pyproject 稳定带入 |

| 2026-12-24 | 开发环境 dev-only 依赖 | 批 1 升级 annotated-doc 0.0.7、cloudpickle 3.1.3、pip 26.3.1、pyparsing 3.3.4、ruff 0.17.8；批 2 升级 CacheControl 0.15.0、cyclonedx-python-lib 11.14.0、markdown-it-py 4.4.0、narwhals 2.31.0、platformdirs 4.16.0、scikit-learn 1.10.0、typer 0.29.5；mpmath 1.4.1 被 sympy 1.14.0（`mpmath<1.4`）阻断回退 1.3.0；重生成 `requirements.lock`；未触碰生产 venv/constraints | 全量 1687 tests OK（skipped=1）、ruff format/check、mypy 416 files、pip check、overfitting 550 files 0、契约/schema/verify-instantiation 通过；回滚点 `/tmp/gw-dev-deps-rollback-20261224-1135.txt`；pip-audit 新发现 pillow 13.0.0 CVE-2026-137940 无修复版本已登记 backlog |

## 规则

- 记录扫描命令与日期；不得把记忆中的版本当作当前版本。
- 优先检查安全修复；高危公告不得静默延后。
- 一次只推荐一批升级；主要版本必须附风险说明并取得用户确认。
- 已采纳的推荐进入计划或待办；本文件只记录候选项与决策，不记录执行步骤。
- 每批升级后与发布前重新扫描。

## 数据升级说明

- schema v7 升级旧 `memory_graph.sqlite` 后，历史活跃事实边的 `anchor_worthy` 保持 NULL，由 `consolidation_scheduler` 小时 tick 调用 `anchor_rejudge.run_auto_rejudge` 自动有界重判（每轮上限 80 条、批 ≤40、并发 ≤2、单次调用超时走 `llm.timeout` 且后台重试总尝试 ≤2；失败保持 NULL 并按指数退避重试，新边优先；无待判或 LLM 未配置不调用）。需要手动批量恢复或游标续跑时可选运行 `scripts/backfill_memory_facts.py --db <memory_graph.sqlite> --rejudge-anchors --dry-run`，确认后去掉 `--dry-run` 执行（脚本会先用 `VACUUM INTO` 备份）。
- 自动重判处理前：锚点画像、`anchor_list` 与锚点召回不展示这些事实，只计入 `unjudged_count`；普通非锚点召回与事实冲突处理仍可用；首次召回与启动日志会告警 NULL 占比并提示自动重判按退避处理。
- 启用 `EMBEDDER_DOC_PREFIX` 或 `EMBEDDER_QUERY_PREFIX` 的部署升级后，热层此前写入的向量未带前缀；部署后需调用 `POST /api/retrieval/rebuild` 且 `target=hot` 重建热索引。两者均未启用的部署不受影响。
- 质量评分 invalid_response 日志新增固定字段 `reason`（`json_not_object`/`missing_json_keys`/`invalid_fields`/`evidence_unverified`）、`attempt/attempts` 与安全细节（缺失键/字段/gate 名），不记录正文或原始响应；`memory` extra 使用 `mem0ai[nlp]>=2.2,<3.0` 稳定带入 spaCy，`requirements.lock` 同步解析结果。
- `server.mcp.bind` 设为非回环地址时，应配置 `server.mesh.advertiseUrl` 为远程客户端访问的基址（必须带 `http://` 或 `https://`，缺 scheme 会被忽略并启动告警）；未配置会启动告警。携带有效 `server.mesh.token` 的请求在 MCP（`/`、`/mcp`）、REST 与 mesh 路由均按合法 Host 放行，但仍严格校验 Origin；回环非法 Host/Origin 仍拒绝。首启或每轮 summarize 会告警 `cold_sync.sqlite` 中的冷同步/关键词死信。
