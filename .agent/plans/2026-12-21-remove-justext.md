# 任务计划：移除开发 .venv 孤儿包 jusText

状态：done
更新：2026-12-21
分支：当前工作树（不提交、不推送）

## 目标

按用户指示将 agent-gateway 开发 `.venv` 中无引用的孤儿包 jusText 3.0.2 移入废纸篓并完成全套验证与记录更新。

## 非目标

- 不使用 `pip uninstall` 物理删除；不触碰宿主生产 venv 与 utility `Sources/Gateway/constraints.txt`
- 不提交、不推送
- 不改动 trafilatura 或业务代码

## 验收

- 记录废纸篓路径；site-packages 中 `justext` 与 `justext-3.0.2.dist-info` 已移走
- `pip check` 通过；`python -c "import justext"` 失败；trafilatura `extract_article` 正常
- 全量 unittest 1332 OK（skipped=1）、ruff format/check、check_overfitting、隔离 `--check`、contracts diff 通过
- `.agent/backlog.md` 的 todo-20261221-005 与 upgrades/decisions/status 更新并回报

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | 确认无非 extra 反向依赖与源码无 import、定位目录 | 完成 | 反向依赖 0；AST 扫描 src/tests/scripts 0 import；project_lookup no_match；目录存在 |
| S2 | 移动到 `~/.Trash/justext-removal-20261221-<时间>/` 并记录路径 | 完成 | `~/.Trash/justext-removal-20261221-094843/` 含 `justext/` 与 `justext-3.0.2.dist-info/` |
| S3 | 验证 pip check、import 失败、trafilatura、unittest、ruff、overfitting、隔离 check、contracts diff | 完成 | pip check 通过；import ModuleNotFoundError；trafilatura 正常；1332 OK（skipped=1）；ruff 399 files；overfitting 0 findings；check/diff 0 |
| S4 | 更新 backlog/upgrades/decisions/status/plan、写记忆并 mesh 回复 | 完成 | 记录已更新，待回执已写入 |

## 交接

- 当前位置：S4 完成（全部步骤完成）
- 下一步动作：无；1.3.12 部署后宿主会话已同步宿主生产 venv，utility constraints 待下次打包刷新
- 未决问题：无
