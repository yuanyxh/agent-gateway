# T8 H2/段落拆 claim 隔离评测

结论：796 份全量预演 0 丢弃、0 错误，claims 从 796 增至 7128；命中率与定位粒度不劣化，1 条双词查询的次要词未进前 5，生产替换待用户确认。

## 隔离条件

- 环境：生产笔记根只读一致副本（含 `.git`、迁移备份、回填后的 `wiki` 与 `.wiki-cache`），宿主 gateway `.venv` 与隔离 `NOTES_DIR`；生产原件未动。
- 范围：仅隔离预演与评测，未对生产执行 `reconcile_claim_granularity(dry_run=False)`。

## 全量预演

| 指标 | 结果 |
| --- | --- |
| 批次 / 文件 | 40 批 / 796 份 |
| claims | 796 → 7128，每页 ≤ 64 |
| 丢弃 / 错误 | 0 / 0 |
| truncated 标记 | 40 项，均为显式标注的页级渲染预算合并或单元硬切 |
| 备份 | `.bak-wiki-claim-split-<时间戳>-<随机后缀>`，含 `wiki/` 与 `.wiki-cache/` |

## 检索评测

24 条合成中性查询覆盖标题词、段内事实与跨段事实，`wiki_search` 取前 5。

| 指标 | 拆分前 | 拆分后 |
| --- | --- | --- |
| 命中率 | 1.0000 | 1.0000 |
| 平均返回正文字符 | 4398.4 | 361.6 |
| 双词查询词覆盖率 | 1.0000 | 0.9792 |

`notes extract` 的 `extract` 未进前 5；拆分后含该词的 active claim 从 61 增至 138，数据未丢失，属粒度变细后的前 5 排序差异。

## 验证与门禁

- 单元测试：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_wiki_claim_split -v`，8/8 OK（L1）。
- 隔离全量预演与 24 条查询评测：40 批 796 份 0 错误、0 丢弃（L2）。
- 全量门禁：gateway unittest、ruff format/check、mypy 608 files、contracts、check_docs 55 files、check_overfitting 818 files 0 findings，全 rc=0（L1）。

## 待确认

- 是否接受上述前 5 排序差异并授权生产替换；未获授权前生产保持 796 条 claim 不变。
