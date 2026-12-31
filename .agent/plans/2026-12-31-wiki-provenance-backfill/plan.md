# Wiki 出处回填与沉淀溯源实施计划

**目标：** 按 notes git 溯源回填 wiki 出处，区分当前编造与历史质检留痕，并尽力反查热/冷层记忆记录，使可信的历史沉淀文章进入检索候选池。
**背景：** P1 迁移把 796 份无文内 `source:` 标签的 Extracts 文章判为 792 stale、29 编造，检索有效面仅 4 条；已确认根因是 `migrate_extracts.py:52-55,194-246` 溯源口径与源产物形态错配，而 783/796 份可在 notes git HEAD 逐文件溯源，29 份编造标记中 20 份为历史质检留痕（18 份与 `b836f38` 修复提交相关）。
**架构：** 在 `migrate_extracts.py` 引入分层出处解析（文内显式出处 → git commit 溯源 → 记忆记录增强），保留 `wiki_tools.py` 五重检索门禁结构，其中编造判据与迁移器同源以隔离历史留痕；提供基于唯一备份的只读预演与生产回填入口，不重建 Extracts 备份。
**技术栈：** Python ≥3.12、git CLI（`:(literal)` 字面路径规格）、现有 `LocalDocumentStore` / `compile_claims` / `Evidence` / `Claim`。
**计划状态：** 待批准
**依据：** 用户 2026-12-31 拍板「按 git 溯源回填出处，能反查到具体热/冷层记忆记录补充更全信息」；`services/storage/{migrate_extracts,wiki_tools}.py`；`services/summarize/memory.py:214-236`。

## 非目标

- T8 之前不拆 claim；T8 在 T4 回填后独立执行，是否全量替换生产由隔离检索评测结果决定（2026-12-31 用户确认追加）。
- 保持 `wiki_tools.py:438-448` 五重检索门禁结构，编造判据与迁移器共用同一 `classify_fabrication`（用户要求提升数据可溯源性，并区分已修复的历史质检留痕与当前编造声明）。
- 不添加运行时开关或配置项（gateway 常驻约束 15）。
- 不修改/删除废纸篓中的 Extracts 原件与 `.bak-extracts-migration-20261231203336-d971a802`。

## 全局约束

- 文件操作一律绝对路径；删除改为移动到废纸篓。
- 生产原件只读；生产回填须用户单独授权，且先做唯一时间戳备份。
- 私人信息与生产样本数据不得写入仓库、测试夹具、文档或提交记录；测试用合成中性样本。
- 逻辑改动同步双语文档与契约，提交前跑 `check_docs.py`、`check_overfitting.py`、全量 unittest、ruff/mypy。
- 不新增运行时开关，架构升级一次到位。

## 复杂度追踪

无。

## 假设

- 假设 A：notes git HEAD 中可查到的 commit 路径构成合格出处（`git:<sha12>:<rel>`）。若不成立，改由用户指定出处格式。
- 假设 B：含「已重写/已修复/曾/历史/修复/重写/核查」等已处置词或位于 `>` 引用块的编造标记属于历史质检留痕，不代表当前正文不可信。若用户提供反例，收窄判据并补回归用例。
- 假设 C：`_build_facts_text_v2` 不保留记忆 ID，具体热/冷层记忆记录只能通过 commit 时间窗 + 文本匹配反查，属于增强项，不阻塞 MVP。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| git 溯源出处 `confidence=0.6`，低于文内显式出处的 0.8 | 检索排序中 git 溯源条目略靠后 | 用户要求两类出处等价排序 |
| 非 git 目录（含合成测试夹具、13 份未入库 `Review/`）仍标 stale | 13 份未入库文件不进入检索 | 用户要求把未入库文件也纳入，需先补提交 |
| MVP 保留整篇一 claim，T8 再拆 | 检索粒度较粗，长文召回噪声偏高 | 用户 2026-12-31 确认追加 T8，在 T4 后独立执行 |
| 记忆记录反查仅作增强 | 无法为全部 783 份补齐记忆 ID | 沉淀链路新增记忆 ID 落盘，可直接精确关联 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 | 分层出处解析、历史编造区分、回归测试与隔离实测通过 |
| 完整版 | T1-T6 | 生产回填预演/执行入口、双语文档与契约同步、全量门禁通过 |
| 增强 | T7、T8 | T7 热/冷层记忆记录反查补充；T8 按 H2/段落拆 claim，隔离评测后再决定是否全量替换 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | `migration-report.json` 与 `claims.jsonl` 由迁移器按游标生成 |
| 有旧格式数据 | 回填前将 `{notes}/wiki` 与 `{notes}/.wiki-cache` 复制到唯一 `.bak-wiki-provenance-<时间戳>-<uuid8>`，原目录不删；旧报告保留在备份中 |
| 数据文件解码失败 | 损坏页按 `wiki.py` 既有 `quarantine_corrupt_page` 改名 `.corrupt-<秒级时间戳>-<uuid8>`，回填报告 `error_items` 记录失败项，不自动重建 |
| 旧版本程序写回 | 旧版 `parse_wiki_page` 按 19 字段读取，新增 `source` 格式仅落在 `source`/`evidence` 字符串内，不破坏读/写；旧版本写回会覆盖出处，故回填期间禁止旧版写入 |
| 旧版本读到新数据 | 旧版把 `git:<sha12>:<rel>` 当普通字符串 source，状态 active 正常显示；若旧版重新迁移会用旧口径覆盖为 stale，恢复时先把现有目录移入废纸篓：`mv <notes>/wiki ~/.Trash/wiki-rollback-<时间戳>`、`mv <notes>/.wiki-cache ~/.Trash/wiki-cache-rollback-<时间戳>`，再执行 `mv <备份>/wiki <notes>/wiki` 与 `mv <备份>/.wiki-cache <notes>/.wiki-cache`（macOS `mv` 对已存在目标会嵌套） |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单文件读取 | 2 MB | 仅取前 2 MB 参与出处解析，标记 `truncated` | 报告列出超限文件，按游标续跑不中断 | 796 份原文件均 < 2 MB |
| git commit 查询 | 每文件 1 次、子进程 2 s | 超时按无 git 溯源处理并记 `reason=git_timeout` | 返回游标，重跑仅补失败文件 | 796 份全量查询 ≤ 180 s |
| 迁移批次 | 20 文件 / 30 s | 返回 `next_cursor` 与 `truncated` | 按游标续跑直至 `next_cursor=""`，末尾校验 `claims` 行数一致 | 沿用现有 `BATCH_SIZE=20`、`TIMEOUT_SECONDS=30` |
| 记忆反查（增强） | 每文件 1 次、总 60 s | 超时跳过增强，保留 git 溯源 | 输出 `unmatched` 清单供后续补跑 | 不阻塞 MVP 回填 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/storage/migrate_extracts.py` | 修改 | 分层出处解析、历史编造分类、报告字段增补 |
| `src/agent_gateway/services/storage/wiki_tools.py` | 修改 | 五重门禁结构不变，编造判据复用 `classify_fabrication`；`compile_claims` 不变 |
| `src/agent_gateway/services/storage/provenance.py` | 新建 | git 溯源解析与记忆记录反查的纯函数，供迁移与回填复用 |
| `tests/test_wiki_provenance.py` | 新建 | git 溯源、历史编造、非 git 目录、中文路径回归 |
| `tests/test_extracts_migration.py`、`tests/test_p1_review_fixes.py` | 修改 | 按新口径补齐 git 夹具用例，保留旧口径非 git 夹具断言 |
| `tests/test_wiki_claim_split.py` | 新建 | T8 切分规则、页预算、段落级编造隔离与检索评测回归 |
| `docs/{zh,en}/guides/memory.md`、`utility/docs/{zh,en}/guides/ai-memory.md` | 修改 | 面向人的 wiki 出处与可信状态说明（两仓对应文档） |
| `.agent/status.md`、`.agent/decisions.md` | 修改 | 记录出处口径决策与进度 |

## 依赖图

```mermaid
flowchart TD
    T1[任务1: provenance 纯函数与失败测试] --> T2[任务2: 迁移器接入分层出处与编造分类]
    T2 --> T3[任务3: 回归测试与隔离实测]
    T3 --> T4[任务4: 生产回填预演与执行入口]
    T4 --> T5[任务5: 双语文档与契约同步]
    T5 --> T6[任务6: 全量门禁与生产回填授权]
    T3 -.-> T7[任务7: 记忆记录反查增强]
    T4 --> T8[任务8: H2/段落拆 claim 与隔离评测]
```

## 任务

### 任务 1：出处解析纯函数

**文件**

- 新建：`src/agent_gateway/services/storage/provenance.py`
- 测试：`tests/test_wiki_provenance.py`

**接口**

- 消费：`pathlib.Path`、`git` CLI
- 产出：`resolve_git_provenance(notes_root: Path, rel_path: str) -> tuple[str, str, str]`（返回 `source`、`commit_sha`、`error_reason`）；`classify_fabrication(text: str) -> tuple[str, str]`（返回 `current_fabrication` / `historical_marker` / `""` 与 reason）

**验收**

- [ ] 中文、空格、通配符路径经 `:(literal)` 字面规格正确命中 commit，返回 12 位 sha 与 `git:<sha12>:<rel>`
- [ ] 非 git 目录、未入库文件、git 超时均返回原因，不抛未捕获异常
- [ ] 20 份真实历史留痕判 `historical_marker`、0 份元讨论误判，正文带裸编造且无处置语境判 `current_fabrication`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_wiki_provenance -v`
- 期望：PASS

**依赖 / 规模**：无 / S

- [ ] 步骤 1：写失败测试覆盖上述三类输入
- [ ] 步骤 2：运行验证命令确认失败
- [ ] 步骤 3：实现 `provenance.py` 纯函数，所有 git 调用限 2 s 超时、只读
- [ ] 步骤 4：运行验证命令确认通过

### 任务 2：迁移器接入分层出处

**文件**

- 修改：`src/agent_gateway/services/storage/migrate_extracts.py:145-149,194-246,285-348`

**接口**

- 消费：`resolve_git_provenance`、`classify_fabrication`、`_extract_source`、`SOURCE_RE`
- 产出：`_page_for(path, rel, text, scope, diag, notes_root, provenance_rel=\"\", truncated=False) -> tuple[WikiPage, str, str, str, str, str, bool, str]`；报告新增 `historical_marker_items`、`provenance_counts`、`truncated_items`、`error_items`、`git_reasons`

**验收**

- [ ] 文内显式出处优先（0.8），git 溯源次之（0.6），两者皆无则 stale（0.0）
- [ ] `current_fabrication` 判 stale 且无 evidence，`historical_marker` 不判 stale
- [ ] 现有 20 文件/30s 游标续跑、单次唯一备份、末尾 claims 行数校验保持成立

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_extracts_migration tests.test_p1_review_fixes -v`
- 期望：PASS

**依赖 / 规模**：T1 / M

- [ ] 步骤 1：更新 `_page_for` 签名并接入 `notes_root` 与分层解析
- [ ] 步骤 2：在报告与 `MigrationResult` 增补 `historical_marker_items`
- [ ] 步骤 3：运行验证命令确认通过

### 任务 3：回归测试与隔离实测

**文件**

- 修改：`tests/test_extracts_migration.py:93-117`、`tests/test_p1_review_fixes.py:211-243`
- 测试：`tests/test_wiki_provenance.py`

**接口**

- 消费：T1/T2 产出
- 产出：覆盖 git 溯源、历史留痕、非 git 目录、中文路径的回归守卫

**验收**

- [ ] 非 git 夹具下「无 source 仍 stale」「当前编造仍 stale」断言不削弱
- [ ] 隔离临时 notes git 仓库中 3 份样本（显式出处 / git 溯源 / 历史留痕）全部 active 且可检索
- [ ] 移除 `resolve_git_provenance` 分支会使对应测试失败

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 期望：全部通过

**依赖 / 规模**：T2 / S

- [ ] 步骤 1：补 git 夹具与历史留痕用例
- [ ] 步骤 2：运行全量 unittest 确认通过

### 任务 4：生产回填预演与执行入口

**文件**

- 修改：`src/agent_gateway/services/storage/migrate_extracts.py`（新增 `reconcile_wiki_provenance`，`dry_run: bool = True`）

**接口**

- 消费：唯一备份 `.bak-extracts-migration-*`、notes git HEAD、`wiki_dir(context)`
- 产出：`ReconcileResult` 与 `.wiki-cache/provenance-reconcile-report.json`；`dry_run=True` 只写报告不改 wiki

**验收**

- [ ] 预演报告列出 796 份中 git 溯源命中数、历史留痕数、仍 stale 数（预期 13 份未入库 + 当前编造）
- [ ] `dry_run=False` 前先复制唯一时间戳备份，写入后 `claims.jsonl` 行数与 wiki 页数一致
- [ ] 不触碰废纸篓原件与 `.bak-extracts-migration-*`

**验证**

- 命令：隔离 notes 副本（含 git 历史）执行 `reconcile_wiki_provenance(dry_run=True)` 与 `dry_run=False`
- 期望：预演报告数字与生产预测一致，写入后检索命中数 > 4

**依赖 / 规模**：T3 / M

- [ ] 步骤 1：实现只读预演与报告
- [ ] 步骤 2：隔离副本实跑预演与写入，核对 claims 行数
- [ ] 步骤 3：补隔离实测用例

### 任务 5：双语文档与契约同步

**文件**

- 修改：`docs/{zh,en}/guides/memory.md`、`utility/docs/{zh,en}/guides/ai-memory.md`、`.agent/status.md`、`.agent/decisions.md`

**接口**

- 消费：T1-T4 实际行为
- 产出：面向人的 wiki 出处与可信状态说明（DOC-20，不暴露内部字段）

**验收**

- [ ] 中英文文档口径一致，说明 git 溯源与显式出处的区别
- [ ] `check_docs.py`、`check_overfitting.py` 两仓均 rc=0

**验证**

- 命令：两仓各自 `python3 scripts/check_docs.py` 与 `python3 scripts/check_overfitting.py`
- 期望：rc=0，0 findings

**依赖 / 规模**：T4 / S

### 任务 6：全量门禁与生产回填授权

**文件**

- 无新增；执行验证与生产回填（需用户单独授权）

**验收**

- [ ] gateway 全量 unittest、ruff、mypy、contracts、docs、overfitting 全 rc=0
- [ ] utility `run-tests.sh`、check-docs、check-overfitting 全 rc=0
- [ ] 用户明确授权后才对生产 `{notes}/wiki` 执行 `dry_run=False`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`.venv/bin/mypy`、`ruff check/format --check src tests scripts`、`agent-gateway --check-contracts`；utility `bash scripts/run-tests.sh`
- 期望：全 rc=0

**依赖 / 规模**：T5 / S

### 任务 7（增强）：热/冷层记忆记录反查

**文件**

- 修改：`src/agent_gateway/services/storage/provenance.py`、`migrate_extracts.py` 报告字段

**接口**

- 消费：git commit 时间窗、只读 `/api/memories/recent` 或 `memory_nodes`/`memory_edges` 只读库
- 产出：`enrich_with_memory_ids(...)`，命中时追加 `memory:<id>` 到报告与 evidence 备注，不改 status

**验收**

- [ ] 反查命中阈值明确（正文 n-gram 覆盖率 ≥ 0.6），未命中不降级、不标 stale
- [ ] 总耗时 60 s 上限，超时输出 `unmatched` 清单可续跑

**验证**

- 命令：隔离副本对合成记忆记录实跑，断言命中补充 ID、未命中保持 active
- 期望：PASS

**依赖 / 规模**：T4 / M

### 任务 8：按 H2/段落拆 claim 与隔离评测

**文件**

- 修改：`src/agent_gateway/services/storage/provenance.py`（新增 `split_claim_units`）
- 修改：`src/agent_gateway/services/storage/migrate_extracts.py`（新增 `reconcile_claim_granularity`，`dry_run: bool = True`）
- 测试：`tests/test_wiki_claim_split.py`

**接口**

- 消费：备份目录 796 份原文、T4 回填后的 wiki、`wiki.py:33-34` 页预算常量
- 产出：`split_claim_units(text: str) -> tuple[tuple[str, bool], ...]`（单元正文与 `truncated` 标记）；`reconcile_claim_granularity` 返回 `ReconcileResult` 与 `.wiki-cache/claim-split-report.json`

**切分规则**

- 有 `## ` 标题时按 H2 切，标题并入该单元；无 H2 时按空行段落切。
- 代码块（三反引号围栏）、表格、连续列表不切碎，整块归属同一单元。
- 单元 < 80 字符并入相邻单元；> 2000 字符按句界二次切，仍超限则标 `truncated` 并保留游标，不静默丢弃。
- 每页 claim 上限 64，页字符预算取 `MAX_PAGE_CHARS` 的 80%（104857 字符）预留 frontmatter 膨胀；超限合并尾部并标 `truncated`。
- 每个 claim 继承该页出处（文内显式 0.8 或 git 溯源 0.6），`evidence.excerpt` 取本单元前 400 字符；编造判定按单元执行，历史留痕段落与当前编造段落互不牵连。

**验收**

- [ ] 796 份备份全量预演：0 丢弃、0 静默截断，claims 数落在 5000–12000 区间且每页 ≤ 64 条
- [ ] 合成查询集（≥20 条，覆盖标题词、段内事实、跨段事实）在隔离副本上对比拆分前后的命中精度与定位粒度，拆分后不劣化
- [ ] 删去 H2 分支或代码块保护会使对应回归测试失败

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_wiki_claim_split -v`；隔离副本运行 `reconcile_claim_granularity(dry_run=True)` 与 `dry_run=False`
- 期望：PASS，预演报告与 claims 行数一致

**依赖 / 规模**：T4 / M

- [ ] 步骤 1：写失败测试覆盖无 H2、代码块、长段、页预算、段落级编造隔离
- [ ] 步骤 2：实现 `split_claim_units` 与 `reconcile_claim_granularity`
- [ ] 步骤 3：隔离副本全量预演与检索评测，出对比报告
- [ ] 步骤 4：评测通过后，经用户单独授权才替换生产 wiki

## 检查点

### 检查点 A（T1-T3 后）

- [ ] 分层出处与编造分类的失败测试先红后绿
- [ ] 全量 unittest 通过，旧口径守卫未削弱
- [ ] 隔离 git 仓库实测 3 类样本均可检索

### 检查点 B（T4-T6 后）

- [ ] 预演报告数字与实际 796 份对账一致
- [ ] 两仓全量门禁 rc=0
- [ ] 生产回填经用户授权后执行，回填后检索有效面 > 4 且 0 错误

### 检查点 C（T8 后）

- [ ] 796 份全量预演 0 丢弃，claims 数与页预算达标
- [ ] 合成查询集检索评测拆分后不劣化
- [ ] 生产替换经用户单独授权后才执行

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 空文件 / 只有标题 | 仍按 git 溯源回填出处，claim 为标题 | T1、T3 |
| 文件名含空格、中文或 `[]*?` | `:(literal)` 字面路径规格正确解析，不路径逃逸 | T1 |
| git 不可用或超时 | 记 `git_timeout`，按无溯源标 stale，游标续跑 | T1、T2 |
| 非 git 目录 | 保留旧口径 stale，不放宽门禁 | T3 |
| 当前正文声明编造 | stale、confidence 0、无 evidence | T3 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 生产回填覆盖已部署 wiki | 高 | 回填前复制 `.bak-wiki-provenance-<时间戳>-<uuid8>`，先 `dry_run=True` 对账 | 先 `mv <notes>/wiki ~/.Trash/wiki-rollback-<时间戳>`、`mv <notes>/.wiki-cache ~/.Trash/wiki-cache-rollback-<时间戳>`，再 `mv <备份>/wiki <notes>/wiki` 与 `mv <备份>/.wiki-cache <notes>/.wiki-cache` |
| 20 份历史留痕被误判为当前编造 | 中 | 用原 796 份备份只读预演核对分类分布，与 20/20 历史留痕、0 当前编造误判基线比对 | 收窄 `classify_fabrication` 判据后重跑预演 |
| 13 份未入库 `Review/` 仍不可检索 | 低 | 预演报告单列清单，交用户决定是否补提交 | 无需回滚，保持 stale |
| 记忆反查误关联 | 中 | 覆盖率阈值 0.6 且仅追加不覆盖 git 出处 | 关闭增强调用，按 T4 报告重编译 claims |

## 开放问题

- 无。所有阻塞问题已在规划期解决。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：
- 变更：2026-12-31 用户确认追加 T8（H2/段落拆 claim 与隔离评测），原「非目标」第 1 条与「取舍」第 3 行同步改为 T8 后独立执行。
