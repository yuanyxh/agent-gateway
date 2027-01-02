# 项目教训

## 格式

### <日期> <一句话标题>

- **场景**：发生了什么。
- **事实**：日志、测试或复现证据。
- **决策**：之后怎么做。
- **范围**：仅本项目 / 本技术栈 / 可能通用。
- **晋升**：未评估 / 已提议 / 已确认。

## 规则

- 只记录有证据的经验。
- 与已有条目重复时合并，不新增同义条目。
- 标记为“可能通用”的条目，需经用户确认才可写入种子库。

## 条目

### 2026-10-26 uvicorn 进程收到 SIGTERM 后不返回调用方

- **场景**：服务端把运行时状态文件的清理写在 `main()` 的 `try/finally`，退出后文件残留。
- **事实**：独立探针运行 `uvicorn.run(...)` 并在 finally 打印，SIGTERM 后探针从未打印；日志显示应用已优雅关闭。
- **决策**：生命周期清理放进 Starlette lifespan 的 shutdown 钩子；读取侧保留 PID 存活校验兜底。
- **范围**：可能通用（所有 uvicorn 常驻服务）。
- **晋升**：未评估。

### 2026-10-26 批量格式化会波及无关文件

- **场景**：给 `ruff format` 传入整个包目录，重排了 37 个未修改文件。
- **事实**：`git status` 出现大量与本任务无关的变更。
- **决策**：只格式化本次改动涉及的路径；批量格式化单独作为提交。
- **范围**：可能通用。
- **晋升**：未评估。

### 2026-10-30 检索工具“看起来相关”可能来自分数继承而非命中

- **场景**：`recall` 返回大量弱相关记忆，但结果里的路径/函数名足以让模型继续操作。
- **事实**：随机串 query 仍返回 0.554–0.564 的热层结果；episode 扩展把 sibling 分数写成 `seed*0.98`，实际相似度只用于排序；107 次历史 recall 中 19 次含 expanded，最多占 6/10。
- **决策**：相关性下限与扩展分数必须分别建模；扩展结果使用实际相似度并单独放入 `related`，不参与主结果排序。
- **范围**：可能通用（所有带 group expansion 的向量召回）。
- **晋升**：未评估。

### 2026-10-30 向量库分数是 numpy 标量，不能直接进 JSON

- **场景**：recall 改造部署后，冷层命中查询返回 `Object of type float32 is not JSON serializable`。
- **事实**：140 次批量调用中 27 次失败，全部来自冷层/扩展分数；`json.dumps` 不接受 `numpy.float32`。
- **决策**：Qdrant/mem0/余弦计算结果写入响应前统一 `float()`；回归测试断言返回类型是 Python `float`。
- **范围**：可能通用（所有 numpy 向量库输出）。
- **晋升**：未评估。

### 2026-10-30 检索噪声主要来自词法层的通用词命中

- **场景**：对 368 条历史 recall query 的 1496 条返回结果做相关性标注（口径：能否停止搜索）。
- **事实**：`lexical`（notes 关键词）层 742 条结果中只有 19 条相关（2.6%），236 条完全不相关（32%）；同批 `dense` 层相关率 27%。整体 precision@5 = 0.42、top1 相关率 39%、平均每条 query 只有 0.88 条相关结果。
- **决策**：notes 层的「覆盖率 ≥60%」不足以挡住通用词命中（中英 bigram 也会凑数），需要改为关键词共现或直接降权到不参与主结果。
- **范围**：可能通用（所有把关键词覆盖率当相关性判据的检索层）。
- **晋升**：未评估。

### 2026-10-30 标注可以交给子 Agent，但必须固定口径与输出结构

- **场景**：368 条 query × 5 条结果 = 1496 条判定，人工太慢。
- **事实**：拆成 8 个分片文件（每片 46 条 query，含 query、当时上下文 100 字、结果摘要 90 字），8 个子 Agent 并行，统一 prompt 给出三档定义与反例规则，各自写 JSON 到文件；合并后 368 键 / 1496 条判定全部长度校验通过，0 非法值。
- **决策**：自动标注可用于大批量评测；前提是口径写成可判定的规则（能否停止搜索 + 词面撞车反例），并让 Agent 写文件而不是在回复里贴 JSON。
- **范围**：可能通用。
- **晋升**：未评估。

### 2026-10-30 换模型后热层静默归零：混合分不能当余弦阈值

- **场景**：切到 jina-zh 并重建后，`recall` 的 `dense_hot` 恒为 0 条且 `error` 为 null，冷层与 notes 正常。
- **事实**：mem0 `search()` 的 `threshold` 作用于 `semantic_score`，但返回的 `score` 是 `(semantic + bm25) / max_possible` 的混合分。阈值过滤后只剩 1 条候选时 `max_possible` 仍为 2.0，0.7467 的余弦分被记成 0.3734；臂内二次用 `score < floor` 过滤，把唯一命中丢掉。同一查询在阈值 0.0 下混合分反而是 0.804（高于语义分 0.608），说明两者符号关系不稳定。另有两处叠加：`_build_recall_pipeline` 的 hot/cold 阈值取自常量而非 per-model 表；`delete_collection`+`create_collection` 后旧 mem0 实例在同一进程内检索失效，重启即恢复。
- **决策**：臂内一律读 `score_details.semantic_score`（`explain=True`）做过滤与排序；所有 floor 只从 `floors_for(tag)` 取；重建后必须重启服务再验证。
- **范围**：可能通用（任何在向量库混合检索之上再套余弦阈值的场景）。
- **晋升**：未评估。

### 2026-10-30 自采 gold 集不能用于跨模型对比

- **场景**：用历次 recall 结果标注出的 249 条 gold 评测换模型，jina 的 recall@5 只有 0.54，而 minilm 基线是 1.0，看起来新模型明显更差。
- **事实**：gold 的相关项本来就是从 minilm 自身结果里挑的，minilm 复现 1.0 是自证。抽查 3 条判为「缺失」的查询，jina 返回内容其实高度相关，只是 id 不在 gold 里。改为盲标（只给 query + 当时上下文 + top-5 摘要，不露模型与 gold）后，同 249 条查询：minilm precision@5 0.397 / top1 0.390 / 空返回 0%，jina 0.662 / 0.600 / 3.6%。
- **决策**：跨模型或跨管线比较必须重新盲标，或只用不依赖旧结果的绝对指标；gold 集只用于同系统回归。
- **范围**：可能通用（所有用自身输出构建评测集再比较改动的场景）。
- **晋升**：未评估。

### 2026-10-30 评测集停用：query 不等于用户意图

- **场景**：三轮盲标（严格阈值 / 放宽阈值 / 新口径提案）之后，用户判定「我的视角大部分查询与意图无关」，停止标注。
- **事实**：评测 query 由历史会话按关键词提取，与用户当时的真实意图不对应；同一串词在不同上下文里指的事可能完全不同。因此基于 query 判定的相关性，无论口径怎么切（是否把「给出正确符号名」计入相关），都只是测「和这串词的贴合度」。此前两轮 gold 还叠加了自采偏差（旧 gold 取自 minilm 自身结果）。
- **决策**：离线相关性评测停用，改为真实使用中的 case 驱动排查（用户贴出不满意的 query + 结果，用 `/api/retrieval/diagnose` 与 `/api/retrieval/stats` 定位单点）。仍可采信的只有不依赖意图的指标：不相关率（内容与 query 主题是否对得上）、空返回率、符号定位命中率。
- **范围**：可能通用（所有从历史日志提取 query 再做人工/模型标注的检索评测）。
- **晋升**：未评估。

### 2026-10-30 词法层应只做兜底，不与语义层抢位

- **场景**：notes（关键词覆盖率）命中会进入主结果，且分数 0.5-0.6 正好压在冷层下限 0.55 上。
- **事实**：976 条盲标判定里，notes 层不相关率 36.4%（242 条中 88 条），而 hot 1.5%、cold 8.2%。notes 虽只占结果 24.8%，却贡献了 72% 的不相关项。抽样 100 条验证：改成「语义层有命中时 notes 不进主结果」后，notes 占比 26.2% → 8.5%，空返回 12 条不变（语义层全空时 notes 仍兜底）。
- **决策**：`Pipeline(lexical_only_as_fallback=True)`，在 fusion 之后按层过滤；兜底命中仍走 `weak_match` 状态，不冒充语义命中。不要再靠调覆盖率阈值解决，那是把同一层内部的噪声挪来挪去。
- **范围**：可能通用（所有把词法/BM25 结果与向量结果混排、且分数区间重叠的检索层）。
- **晋升**：未评估。

### 2026-10-30 重排与查询纠正实测否决，别按方案直觉预留接口

- **场景**：检索层方案里写了 rerank 与 correct（CRAG）两个阶段，代码只留了协议和参数占位，长期没有实现。
- **事实**：实测两个都不成立。cross-encoder（`jinaai/jina-reranker-v2-base-multilingual`）常驻内存 +3402MB、20 条打分 417ms，且把不相关内容排到第一（embedding 排序本来是对的）；LLM 改写（mimo-v2.6-flash）对 4 条 no_match 查询救活 0 条，反把 2 条本来有结果的改坏，还有 2/10 输出成 markdown 段落无法使用，每次要 800 token。
- **决策**：协议与参数占位若长期没有实现，应删除而不是留着。占位会让后续判断误以为"能力已存在只是没启用"，也会让方案与代码长期对不齐。要做就一次做完并实测，否则不留。
- **范围**：可能通用（所有"先留接口以后接"的设计）。
- **晋升**：未评估。

### 2026-11-02 本地脚本抹掉生产 note 缓存：嵌入模型身份必须显式

- **场景**：验证 project_notes 时用不带 `EMBEDDER_MODEL` 的脚本打开真实缓存，默认 MiniLM 384d 与生产 jina 768d 不符，身份守卫按设计清库，utility 侧 4211 条与 gateway 侧 768d 向量被清空。
- **事实**：`_get_note_db` 在 blob 维度或 `embedder_tag` 不符时判定换模型并清库；裸脚本没有服务注入的 env，默认值恰好不同。
- **决策**：需要清库且 `EMBEDDER_MODEL` 未设置时抛错、不改数据；任何碰真实缓存的脚本必须显式传 `EMBEDDER_MODEL`（取 `mcp.embedderModel`）。重建用后台 `prewarm_project_notes`，不在前台同步验证。
- **范围**：可能通用（缓存带模型身份且缺省值与生产不同的场景）。
- **晋升**：未评估。

### 2026-11-02 project_notes 长尾不是检索慢，是查询路径在嵌入

- **场景**：历史 30 天 p90 9.3s、超过 60s 占 4.4%。原实现查询线程持全局锁并同步补齐最多 8 个文件，单文件嵌入约 8.75s，最坏 70s。
- **事实**：查询预算设为 0（查询永不嵌入）、锁改为按项目、忙时只读打开已有缓存并立即调度后台预热后，真实查询降到 66–464ms。
- **决策**：查询路径只读缓存，补缓存只能由后台预热做，按文件批次提交并记录进度；锁粒度按数据所有者（项目）划分，全局锁会让一个项目的重建拖住所有项目。
- **范围**：可能通用。
- **晋升**：未评估。

### 2026-11-11 端侧流程 500 的根因是端口上的旧进程，不是业务代码

- **场景**：VM 内 daily 巩固稳定 500（mem0 `Invalid user_id: cannot be empty`），而同一环境直接调用写记忆成功；新加的调试写文件毫无输出。
- **事实**：9015 上跑着早前脚本遗留的 MCP 进程（`ps eww` 里没有 `GATEWAY_USER_ID`），新子进程绑定失败但 `/health` 由旧进程应答；旧进程加载的还是加调试行之前的源码，所以 traceback 行号与现象自相矛盾。
- **决策**：任何长流程脚本启动前先探测端口占用并硬失败，子进程一律 try/finally 终止；排查「同环境两种结果」先看「请求到底落在哪个进程」。
- **范围**：通用（带常驻端口的端到端验证）。
- **晋升**：未评估。

### 2026-11-11 无头克隆的 macOS 无法跑 GUI 应用

- **场景**：Lume 克隆 `utility-env` 想启动 `Utility.app` 验证应用级流程。
- **事实**：首次登录停在 Setup Assistant（Apple ID 面板，创建账号触发 `NSXMLParserErrorDomain 111`）；SSH 会话不在 Aqua bootstrap 命名空间，`open`/`launchctl asuser` 均报 `OSLaunchdErrorDomain 125`；直接跑二进制无 WindowServer 连接。
- **决策**：无头克隆只做 MCP 层 L3 验证并如实标注应用级未验；要应用级流程必须先在 VNC 里完成 Setup Assistant 并登录桌面，或使用带桌面会话的宿主。
- **范围**：通用。
- **晋升**：未评估。

### 2026-11-11 事件循环阻塞会藏在「已改造函数」内部

- **场景**：daily/weekly 的调用点全部改成 `asyncio.to_thread` 后，VM 心跳仍测到 8.712 秒停顿。
- **事实**：`govern_daily` 本身是 `async`，内部 `build_candidates`、`_load_active_nodes`、`_apply_decisions` 仍是同步全量读写；`score_relevance`、`forget_expired`、`VACUUM` 同理。单测里这些函数被 mock 或数据量小，review 按调用点检查也看不出来。
- **决策**：判断是否阻塞要看「async 函数体内的每一次同步调用」，而不是外层有没有 `await`；用真实库 + 每 0.5 秒一次 health 采样做验证，max 延迟是唯一可靠指标。
- **范围**：通用（ASGI/事件循环服务）。
- **晋升**：未评估。

### 2026-11-11 默认模板的嵌套结构必须与 Codable 结构同构

- **场景**：utility `default-config.yaml` 把 neuron 配置写成嵌套 `mcp.neuron:`，Swift `MCPConfig` 用平铺属性解码。
- **事实**：YAMLDecoder 按 `key.stringValue` 精确匹配，嵌套块整块被忽略；`readConfigOrDefault` 解码失败还会静默回退到内置模板，十个配置键长期不可达，保存时嵌套块又被丢弃。
- **决策**：配置模板与解码结构必须同构，新增配置块时先写「与默认值不同」的解码测试（默认值相等会掩盖失败）；解码失败不应静默回退到别的模板。
- **范围**：通用（Swift/Yams 配置层）。
- **晋升**：未评估。

### 2026-11-12 嵌入模型切换后神经元质心仍是旧向量，冷热空间混算把图切成两半

- **场景**：memory-brain v3 接入冷层向量后，生产全量建边孤立率 21.46%（VM 基线 8.37%），822 个神经元只有 218 条边、584 个孤立。
- **事实**：现役 `embedderModel` 是 `jinaai/jina-embeddings-v2-base-zh`（768 维，冷集合 `knowledge_base_jinazh768` 1113 点）；`neurons.centroid` 里 3479 条是旧默认 `all-MiniLM-L6-v2`（384 维）时代留下的。质心只在建边/桥接使用、不参与召回，所以从未随模型切换重算；冷层 768 向量接入分组质心后，两种维度不可互相比较，图按维度分裂。
- **决策**：质心是派生物，必须与其生成时的嵌入模型绑定；换 `EMBEDDER_MODEL` 必须重算 `neurons.centroid`（`scripts/memory_centroids.py`）；建边前校验质心维度集合，混维只告警并要求重算，不做静默降级。
- **范围**：通用（任何存储嵌入派生物的系统）。
- **晋升**：未评估。
### 2026-11-19 记忆强化失败 23 次却被容错吞掉：naive/aware 时间相减

- **场景**：`[memory] reinforce after recall failed: can't subtract offset-naive and offset-aware datetimes` 从 11-12 持续到 11-19，共 23 次；每次 recall 都触发，但异常被宽泛 `except` 降级为 warning。
- **事实**：`strength.reinforce_memory` 用 `datetime.now()`，库里 `last_activated_at` 是 aware ISO；`forgetting.days_between` 直接相减。
- **决策**：所有持久化时间统一 UTC aware；`days_between` 对 naive 按 UTC 解释后再算；容错仍保留，但新增回归测试覆盖 aware 输入。
- **范围**：通用（任何存 ISO 时间戳再相减的系统）。
- **晋升**：未评估。

### 2026-11-19 孤儿 activation 由强化写入产生，清理任务只能收尸

- **场景**：`memory_activation` 出现 5→7 条 node_id 在 `memory_nodes` 中不存在的行，且十分钟内增长。
- **事实**：`reinforce_memory` 对 recall 返回的 id 直接 UPSERT，不校验节点是否仍在；`reconcile_network` 只在 weekly/daily 治理尾部运行。
- **决策**：写入端先校验节点存在，不存在返回 0.0；每日维护保留孤儿清理作为兜底。
- **范围**：通用（派生表写入必须先校验主表）。
- **晋升**：未评估。

### 2026-11-19 测试运行仍写生产日志：缓存根在 import 时固化

- **场景**：`tests/test_mcp_server_wiring.py` 注册 `__boom__` 工具，生产 `~/.cache/agent-gateway/server.log` 累积 368 条测试样例。
- **事实**：`core/log_utils._CACHE_BASE` 在 import 时读取 `GATEWAY_CACHE`；测试只隔离了 `QDRANT_PATH`，未在 import 前设置缓存根。
- **决策**：`tests/conftest.py` 在任何被测模块 import 前设置临时 `GATEWAY_CACHE`；采集器增加 `__boom__`/`Mock`/`test_` 指纹兜底。
- **范围**：通用（Python 测试隔离 logger）。
- **晋升**：未评估。

### 2026-11-20 转发响应头在 prepare() 之后设置会被静默丢弃

- **场景**：代理中间件给 `handle_proxy` 返回的响应加 `X-Trace-Id`，客户端始终收不到，单测全绿。
- **事实**：`_forward` 内部已 `await response.prepare(state.request)` 并流式写出；aiohttp 只在 prepare 时序列化头，之后再赋值不报错也不生效。
- **决策**：头写在 `StreamResponse` 创建后、`prepare()` 之前；`HTTPException` 是未 prepare 的 Response，可在 `raise` 前设置。
- **范围**：通用（aiohttp 流式响应）。
- **晋升**：未评估。

### 2026-11-20 每层各自生成 trace_id，日志与检索记录无法关联

- **场景**：trace_id 接入后，`tool_call` 日志是 A，retrieval JSONL 却是 B；单元测试只验证「有 id」，全绿。
- **事实**：`pipeline._trace_payload` 无条件 `new_trace_id()`，`record()` 见 payload 已有 id 就不覆盖；检索主路径（project_lookup/project_notes）因此永远拿不到 dispatch 绑定的 id。
- **决策**：id 只允许在请求入口（中间件 / `_dispatch_tool`）生成；下游一律 `current_or_new()`。测试必须断言「同一次调用的两处记录 id 相等」，而非「id 非空」。
- **范围**：通用（请求追踪标识的单一生成点）。
- **晋升**：未评估。

### 2026-11-28 增量建边只扫 since 锚点，存量孤立永不回补

- **场景**：生产 6696 神经元孤立 30.2%，最近 7 天新增 580 个里 67% 孤立。
- **事实**：抽样 199 个孤立神经元，top1 余弦中位 0.786、95.5% ≥0.56，只有 4.5% 真的低于门槛；日任务只把 `since` 后新建成员所在神经元作为锚点。
- **决策**：日任务追加孤立补扫（最新一半 + 最老一半，`seed_only=True`），独立小 LLM 预算（`llm_pairs // 5`），LLM 不可用时跳过。
- **范围**：通用（增量图维护必须配存量回补通道）。
- **晋升**：未评估。

### 2026-11-28 矛盾判定逐对串行调用 LLM，预算按批无法收敛

- **场景**：副本上 5 对候选耗时 61-96 s，计划预算 60 s/批不达标。
- **事实**：`detect_contradictions` 每对一次 `_check_contradiction`，无并发、无批量；耗时随候选数线性增长。
- **决策**：已改为并发 3（`CONTRADICTION_CONCURRENCY`），单对异常隔离；复测 5 对 30.1 s，达标。
- **范围**：项目特定。
- **晋升**：未评估。

### 2026-11-28 分组治理的「单条组占比」指标结构性不可达

- **场景**：检查点 B 要求全量治理后单条组占比下降 ≥10pp。
- **事实**：单条组 4897 占 85.7%；候选只覆盖多成员组 819 与 4 条近邻单条对；4 条是 `MAX_CANDIDATES=850` 减去 819 组与 27 组对后的剩余名额，不是近邻稀少（4867/4897 个单条组有合格近邻）；全量 347 条决策生效 41 条后，占比 85.67%→86.32%，split 会把多成员组拆成新的单条组；设计上限 200 对全部生效也只降 4.15pp，10pp 需 460-572 次合并。
- **决策**：gate 第三项判不通过；2026-11-28 用户决定彻底移除分组治理，分组只由写入侧 `episode_id` 决定。
- **范围**：项目特定。
- **晋升**：未评估。

### 2026-11-28 治理模拟必须带 Qdrant 副本与分组重建，否则结论反向

- **场景**：在仅复制 `memory_graph.sqlite` 的目录里跑 `group_governance_simulate.py`。
- **事实**：`_sync_mem0` 需要热层，缺 Qdrant 或 `AI_API_KEY` 时全部计入 errors 且 0 生效；不跑 `migrate_network(apply=True)` 时 `neuron_members` 仍是旧分组，split 之后占比看起来上升。
- **决策**：脚本要求 `--qdrant` 副本、先 `ensure_hot_memory()`（失败直接退出）、应用后重建分组；口径用 `load_groups` 与 gate 对齐。
- **范围**：通用（副本模拟要复现真实写入后的重建步骤）。
- **晋升**：未评估。

### 2026-12-07 全量测试少写 `-t .` 会跑成旧副本

- **场景**：`python -m unittest discover -s tests` 报 4 failures + 7 errors，涉及的模块单跑却全过。
- **事实**：省略 `-t .` 时顶层包是 `tests`，`tests/__init__.py` 不执行，其里的 `sys.path.insert(src)` 失效；先被导入的测试模块从 venv 装好的旧 `agent_gateway` 取代码，新增字段与函数在那里不存在。
- **决策**：全量测试统一 `python -m unittest discover -s tests -t .`，让 `tests/__init__.py` 先跑。
- **范围**：通用（任何带 `tests/__init__.py` 且依赖其中路径注入的项目）。
- **晋升**：未评估。

### 2026-11-28 MCP 改 SSE 后，旧脚本按 JSON 解析会直接崩

- **场景**：`scripts/memory_network_e2e.py` 在 `_call` 处 `json.loads` 报 `Expecting value`，整个 E2E 失败。
- **事实**：MCP 服务改为 `json_response=False`（SSE）后，响应体是 `data: {...}` 帧；旧客户端既没 `initialize` 也没有 `Mcp-Session-Id`。
- **决策**：客户端统一先 initialize 拿 session，按 content-type 解析 SSE，遍历 data 帧取含 `result`/`error` 的最后一个；空 body 返回 `{}`。
- **范围**：通用（MCP Streamable HTTP 客户端）。
- **晋升**：未评估。

### 2026-12-09 响应侧改写会破坏严格协议消费方

- **场景**：Claude Code auto mode 的分类器请求经 token proxy 转发后，纯文本 verdict `allow`/`safe` 被追加了响应注记，auto mode 持续判定失败。
- **事实**：`token_usage.sqlite` 近两天 216 条 `requested=claude-sonnet-5` 记录全部 msgs=2、无 `tool_names`、非流式；verdict 不是单个 JSON 对象，`is_structured_reply` 不会跳过；改用 `/raw` 跳过内容改写后不再拦截，定位到响应注记是唯一响应侧改写。
- **决策**：响应注记必须对分类器请求旁路，判据复用 `_is_classifier_candidate`，SSE 与 JSON 两条路径都跳过；正常多轮回复仍保留注记。
- **范围**：可能通用（所有在响应尾部追加展示信息、且下游按严格协议解析的代理）。
- **晋升**：未评估。

### 2026-12-14 重复出现的风险项要在写入侧设守卫

- **场景**：fact 边悬空、importance 默认 5、title 截断三项在 2026-12-13 审查中再次出现，前几期只记录未修。
- **事实**：`merge_fact` 直接按 uuid5 写边、不校验端点；`_build_metadata` 未传 importance 也固定写 5；`_title` 截断不写标记。
- **决策**：修复落到写入路径 + 回归测试 + 一次性治理脚本；溯源字段用显式来源（scored/default）而非从数值推断；存量清理前先 `VACUUM INTO` 到废纸篓。
- **范围**：通用（所有「展示字段/默认值/图边」类重复缺陷）。
- **晋升**：未评估。

### 2026-12-17 质量评分的截断信号必须同时进入输入与缓存键

- **场景**：改质量评分提示词以区分正文截断与内容过浅后，审查发现同文本的 `truncated` 标记未进缓存键，结论可能命错缓存。
- **事实**：`quality/engines.py` 新增必填 `deduction` 与 `shallow` 高分歧义重试；`service.py` 把 `truncated` 加入 `QualityInput.signals`，并纳入 `_cache_key` 与提示词指纹。
- **决策**：规则信号只要改变提示词或结论，就必须出现在缓存键；无效响应（缺字段/自相矛盾）走重试而非静默接受。
- **范围**：项目特定（质量评分服务）。
- **晋升**：未评估。

### 2026-12-22 元数据更新与模型批处理不能想当然

- **场景**：排查 recall 全链路延迟时发现完整工具耗时比 trace 多 3~7s；尝试按 token 长度分桶重排以提速。
- **事实**：mem0 `Memory.update(metadata=...)` 在 `data=None` 时仍会对全文调用嵌入模型并重建向量/BM25（单条 155/620 字 334/1349ms）；重排 ONNX 模型同一条输入在单批与分桶批下的 logit 可差 0.4，改变正负判定与排序；仅改线程数 4→8 输出逐位一致。
- **决策**：元数据更新走 Qdrant payload 直写，无 `vector_store` 直接返回 False，不回退 `hot.update`；模型性能优化必须对拍输出等价，批宽类改动先做逐条分数对拍。
- **范围**：通用（调用封装库写路径、ONNX/推理批处理优化）。
- **晋升**：未评估。

### 2027-01-02 维护 CLI 必须绑定生产环境，阶段结果不得携带向量原始数据

- **场景**：生产迁移旧规则后，工作区快照仍报 `rules_compile invalid_request`，且生产 `daily-state.json` 膨胀到 157 MB。
- **事实**：未带 `GATEWAY_HOME/GATEWAY_CONFIG` 时 `wiki_dir` 指向默认 `~/.config/agent-gateway/notes/wiki`，无规则源；`phase_relation_sample` 把 `sample_relations` 的 5000 条热层向量 `rows` 原样写入状态（91 MB 序列化）；`state.py` 的 2 MB 上限只管快照轮转。
- **决策**：生产维护 CLI 必须显式带生产四项环境变量；`phase_relation_sample` 剥离 `rows`，`write_state` 对 >2 MB 状态按阶段裁剪并标 `truncated`；热层未就绪的维护 RPC 先 `ensure_hot_memory`。
- **范围**：通用（环境绑定、状态体积护栏、惰性资源就绪守卫）。
- **晋升**：未评估。

### 2027-01-02 神经元分组迁移必须保留既有 ID 并对删除加悬空护栏

- **场景**：生产首次以 `personal:<user_id>` scope 运行 `migrate_network` 后，图库出现 4821 个带前缀的新神经元 ID，`reconcile_network` 删除旧神经元及全部 15261 条突触。
- **事实**：`migrate_network` 默认按 scope 给所有 `ep_*` 重写 ID；`reconcile_network` 只按空/零活跃成员删神经元且同步删其边，未校验待删边占比；当时从 `memory_graph.pre-maintenance.sqlite` 回滚恢复 5463 neurons / 15261 active synapses。
- **决策**：`migrate_network` 新增 `group_scope_id` 仅用于组归属，保留既有 neuron_id；`_prefixed_episode` 拒绝已带前缀 ID 降级 `solo:`；`reconcile_network` 写前只读预检潜在损失，`total_synapses>=50` 且 `at_risk/total>0.5` 时返回 `aborted=dangling_guard` 不执行删除。
- **范围**：通用（主键重写型迁移、级联删除护栏）。
- **晋升**：未评估。
