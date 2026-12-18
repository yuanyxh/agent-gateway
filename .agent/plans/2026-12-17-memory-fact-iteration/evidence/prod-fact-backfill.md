# 生产回填记录（待用户批准写入）

日期：2026-12-17
数据库：`/Users/demo-user/.config/utility/memory_graph.sqlite`（执行 dry-run 前 sha256 `7cc718a7df60c5ec566f9946fd28e9f8d5448d7ce6a16805b29f1ac55958bdb3`）

## 已完成（只读 dry-run，未写入）

- `--dry-run --reclassify --anchor 用户 --limit 400`：`examined=388, skipped=0, estimated_llm_calls=10`（reclassify 388 条 / 每批 40 条向上取整 10 次）。
- `--dry-run --merge-entities --limit 200`：`examined=200, merged=0, candidates=554, skipped=10, estimated_llm_calls=554`。
- `--dry-run --extract --limit 200`：`eligible=7549, remaining=7349, limit_reached=true, estimated_llm_calls=20`。
- dry-run 前后 sha256 一致，`UNCHANGED`。

## 首轮执行（已获用户批准：执行首轮分类）

- 2026-12-17 16:59:47 部署后首次打开生产库自动 v5→v6 迁移，备份 `memory_graph.pre-v6-20261217165947.sqlite`。
- 2026-12-17 17:03 首次写模式尝试因 2 分钟命令超时被中断（0 条写入），留下 `memory_graph.pre-fact-backfill-20261217170332.sqlite`。
- 2026-12-17 17:06 重跑 `--reclassify --anchor 用户 --limit 400 --classify-batch 50 --concurrency 2`（用户批准首轮）：
  - 备份 `memory_graph.pre-fact-backfill-20261217170633.sqlite`，`PRAGMA quick_check = ok`。
  - 摘要：`examined=388, classified=388, skipped=0, failed=0, llm_calls=8, remaining=0`。
  - 分类分布：`task_meta 224`、`technical 115`、`preference 36`、`other 6`、`device 4`、`profile 2`、`relation 1`；slot：`preference 36`、`residence 2`、`lens 2`、`camera 2`、`spouse 1`；polarity：`positive 108`、`negative 81`、`neutral 199`。
  - 抽样：`常住地 DemoCity → profile/residence/0.95`、`居住于 DemoCity市DemoDistrict区 → profile/residence/0.95`；`打回 readonly 整体只读方案 → task_meta/negative`；`不要用 flowchart TB → preference/negative`。
  - 二次只读 dry-run：`examined=0, skipped=388, remaining=0`（幂等，不再重复分类）。

## 全量 fact 分类（已获用户批准：开始）

按轮执行 `--reclassify --classify-batch 50 --concurrency 2`（前两轮 limit=2000，后十轮 limit=1500）：

- 第 1 轮 2000（backup 17:19:57）remaining=15798；第 2 轮 2000（backup 17:29:09）remaining=13798；
- 第 3~11 轮各 1500（backup 17:39:15 / 17:45:53 / 17:52:12 / 17:58:44 / 20:02:02 / 20:09:12 / 20:15:46 / 20:22:45 / 20:28:57）remaining 逐轮降至 298；
- 第 12 轮 298（`pre-fact-backfill-20261217203541.sqlite`，即 20:35:41）remaining=0，failed=0。
- 汇总：首轮 388 + 全量 12 轮共分类写入 18182 条活跃 fact（带 `fact_classified` 标记），全库活跃 fact 18259 条；二次只读 dry-run `examined=0, skipped=18259, remaining=0`。
- 全库分布：category `technical 15573 / task_meta 2430 / device 90 / other 81 / preference 53 / relation 22 / profile 10`；slot `preference 54 / camera 4 / spouse 3 / residence 3 / lens 3 / employer 1`；polarity `neutral 11110 / positive 4288 / negative 2861`。
- 最新备份 `memory_graph.pre-fact-backfill-20261217203541.sqlite` `PRAGMA quick_check = ok`。

## 实体归并首批执行（已获用户批准：执行实体归并回填）

- 首次 `--merge-entities --limit 50`（backup `memory_graph.pre-fact-backfill-20261217204045.sqlite`）：`examined=50, merged=10, candidates=107, skipped=6`，其中 68 条 `judge_unavailable`（2 秒超时过短）。
- 处理：`ENTITY_MERGE_LLM_TIMEOUT` 2.0→8.0；`record_merge_candidate(overwrite=True)` 支持强制重判覆盖旧候选；`--force --limit 50` 重判（backup `memory_graph.pre-fact-backfill-20261217204605.sqlite`，quick_check=ok）：`examined=50, merged=6, candidates=109, skipped=7`。
- 累计：`auto=17`（含线上自动归并 1）、`candidate=316`。自动合并样例：`TCP/IP 协议栈→TCP/IP`、`.md files→.md`、`labelColor→.labelColor`、`nextCard→next_card`；存在目标质量问题（如 `LangChain→https://blog.langchain.com/rss/`、`websearch_engine→websearch`）；实体总数 36214，全量候选约 9 万次 LLM 调用，不适合一次性执行。
- 全量批次暂停，等待用户确认归并质量边界与后续范围。

## 实体归并规则收紧与核心范围执行（已获用户批准：按建议跑）

- 目标质量规则（`entity_merge.auto_merge_allowed`）：拒绝 URL、绝对/路径形态、`.` 开头、含反引号/引号/命令行参数/行号、类型冲突、target 为 source 的 ASCII 扩展；不合法候选直接记 `candidate`（`path_target`/`dot_target`/`url_target`/`type_mismatch`/`target_extends_source`），不再调用归类 LLM。
- 回滚：用户手动执行首轮回滚 10 条；核心批次第 1 批 17 条自动合并中 16 条不满足收紧规则，`--rollback-invalid-merges` 按 `pre-fact-backfill-20261217210855.sqlite` 快照回滚并写 `rollback` 审计行；当前 `rollback=26`、`suspicious=0`。
- 核心范围（active anchors + mention ≥10）分批执行 `--merge-scope core --min-mentions 10 --limit 50` 共约 20 批，最终：`effective auto=131`（与 `merged_into` 实体数 131 一致）、`candidate=3387`、`rollback=26`。
- 剩余只读 dry-run：`examined=4, skipped=4, candidates=0`（4 个无候选实体，无害）；最新备份 `memory_graph.pre-fact-backfill-20261217222305.sqlite` `PRAGMA quick_check = ok`。
- 代码：`auto_merge_allowed`、`--merge-scope/--min-mentions`、`--rollback-invalid-merges`、超时 8s、`overwrite` 重判；全量 1172 tests 通过、ruff 通过；已随用户部署到生产（部署后 MCP 线上验证见下节）。

## 历史记忆抽取试跑（已获用户批准：部署了，继续计划）

- 首次 `--extract --limit 200 --batch 10`（backup `memory_graph.pre-fact-backfill-20261217223058.sqlite`）在 10 分钟命令超时前处理 120 条（eligible 7551→7431），无损坏。
- 补跑 `--extract --limit 80 --batch 10`（backup `memory_graph.pre-fact-backfill-20261217224202.sqlite`）：`eligible=7431, processed=80, failed=0, remaining=7351, facts inserted=329, updated=6, duplicate=0`。
- 合并试跑 200 条：自 22:30:58 快照新增活跃 fact 边 809 条；分类分布 `technical 604 / task_meta 163 / preference 25 / other 6 / device 6 / profile 5`。
- 上下文污染验证：记忆 `0a50dbc1-c044-4c28-8bed-5bf41175d0f8`（fact=「用户计划 2027 年 6 月去西藏旅行，需要行程攻略。」，context 含「DemoCameraCo DemoModelB」）未出现在新增 facts 中。
- 当前剩余 `eligible=7351`（按每 10 条约 50s 串行估算约 10 小时），未继续执行，等待批准。
- 样本：`User uses auto mode preference/preference/positive 0.9`、`House Rules requires Chinese communication preference`。

## MCP 线上验证（部署后，L3）

- `anchor_get("我")` 返回 `ok=true`、`truncated=false`、`facts=418`，全量包含 `task_meta 243 / technical 123 / preference 39 / other 6 / device 5 / profile 1 / relation 1`，`personal=true 46`；前 7 条按画像排序依次为 `旅行摄影/DemoHobbyA (preference)`、`尼克尔 Z DemoLensAmm f/4 S (device/lens)`、`DemoCameraCo DemoModelA 机身 (device/camera)`、`DemoCity市DemoDistrict区 (profile/residence)`、`DemoPersonA (relation/spouse)`，之后才出现非 personal/negative 事实；每条含 `category/slot/polarity/personal/confidence/evidence_count`。
- `recall(query="我准备去西藏拍风光", keywords=["西藏","摄影","DemoCameraCo DemoModelA"], limit=5)` 返回 `status=weak_match`、5 条结果、无 errors；`anchors[0].facts` 仅注入 5 条 `personal && positive && evidence_count>0`（DemoHobbyA、旅行摄影、DemoCameraCo DemoModelA、DemoCity市DemoDistrict区、DemoPersonA），243 条 task_meta 与 negative 事实被过滤；`related` 含记忆 `0a50dbc1...`（西藏旅行计划），`retrieval` 正常，`rerank_rescued=1`。
- 结论：部署版本已包含 v6 画像输出与 recall 过滤/相关性路径（L3）；`anchor_get` 全量、`recall` 过滤行为符合契约。

## 全量历史抽取（2026-12-18 完成）

- 后台循环执行 `scripts/backfill_memory_facts.py --extract --limit 100 --batch 50 --concurrency 2`（用户批准“继续执行剩余 7351 条历史抽取”）；并发 4 因批量超时/空响应失败率高（单轮 200 条全部失败）已切回并发 2；并发 2 轮次失败（ReadTimeout/空响应）保留 eligible 由后续轮次重试，最终无未解决失败（除下方 1 条噪音）。
- 相对抽取前快照 `memory_graph.pre-fact-backfill-20261217225429.sqlite`：活跃 fact 边 19102 → 42207，新增活跃边 23102 条；去重 evidence 新增覆盖 7389 条历史记忆（含期间新写入记忆）。
- 新增边分类：`technical 18097 / task_meta 4027 / preference 588 / device 165 / other 146 / profile 71 / relation 8`；slot：`preference 528 / occupation 8 / employer 8 / residence 3 / camera 3 / birthday 2 / spouse 1`；polarity：`positive 12435 / neutral 6450 / negative 4215 / 空 2`。
- 最终剩余 `eligible=1`：节点 `8f6636e7-38e5-42d4-a96f-da118b416eb3`（fact 为乱码 `xxyyzz112233`），无法抽取任何实体/事实，记录为不可抽取噪音，不重复重试。
- 最终备份 `memory_graph.pre-fact-backfill-20261218134447.sqlite`；`PRAGMA quick_check = ok`。
- 环境备注：循环产生 155 份 `pre-fact-backfill-*.sqlite` 备份共约 26 GB；已将其余 153 份移入 `~/.Trash/memory-graph-backups-20261218/`，仅保留抽取前快照 `memory_graph.pre-fact-backfill-20261217225429.sqlite` 与最终备份 `memory_graph.pre-fact-backfill-20261218134447.sqlite`（均未物理删除）。

## 待批准动作（禁止在未获批准前执行）

1. 其余非核心实体归并（当前核心范围已收敛，全量候选约 3387 条 candidate，需确认范围/是否继续）。
2. 两仓代码与文档提交（未获明确允许，已保持未提交）。

## 回滚

1. 停 MCP 进程。
2. 将 `/Users/demo-user/.config/utility/memory_graph.sqlite*` 移入废纸篓。
3. 用对应 `/Users/demo-user/.config/utility/memory_graph.pre-fact-backfill-<stamp>.sqlite` 复制覆盖为 `memory_graph.sqlite` 后重启 MCP（抽取前快照 `20261217225429` 保留；全量抽取最终备份 `20261218134447` 保留）。
