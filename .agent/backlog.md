# 待办

## 事项

| 编号 | 事项 | 优先级与状态 | 来源与备注 |
| --- | --- | --- | --- |
| todo-20261103-002 | 复验 502 字段 | P3；stale | 自 2026-11-03 起无 4xx/5xx 样本，无法复验；需要时重新采样后再启动 |
| todo-20261103-003 | 检索运行时与嵌入器卸载的长跑/并发回放 | P2；blocked | 阻塞原因：需长跑/并发回放环境；短时测试已 5/5 通过 |
| todo-20261103-004 | 安装 pip-audit 并执行首次漏洞扫描 | P2；open | 已装入 dev extras 且全环境审计 0 已知漏洞；CI 暂无 audit 步骤 |
| todo-20261103-006 | 按部署目标与 UI 出现再生长 ship/deploy/ui | P3；open | 当前 `deploy_target: none`、`has_ui: false` |
| todo-20261221-004 | 跟踪 protobuf 7.x / tokenizers 1.0.0 上游约束解除后评估升级 | P3；blocked | mem0ai 2.2.1 要求 `protobuf<7.0.0,>=5.29.6`；fastembed 0.10.0 要求 `tokenizers>=0.20,<1.0` |
| todo-20261221-006 | GitHub Actions 重新开启后复验 ci.yml memory extra 并评估加入 pip-audit 步骤 | P3；blocked | 用户主动关闭 Actions（2026-11-05 后无新 run）；关联 todo-20261103-004 |
| todo-20261224-001 | 跟踪 mpmath 1.4.x 升级（当前被 sympy 1.14.0 要求 `mpmath<1.4` 阻断） | P3；blocked | 2026-12-24 开发依赖升级时 1.4.1 触发 pip check 冲突，已回退 1.3.0 |
| todo-20261224-002 | pillow 13.0.0 存在 CVE-2026-137940（GHSA-rr9w-vmjp-9cg9，暂无修复版本） | P2；blocked | 2026-12-24 pip-audit 新发现；影响 ImageMath 处理恶意 TIFF 时 SIGFPE；生产 `constraints.txt` 同为 13.0.0，等上游修复后升级 |
| todo-20261225-001 | 为 `requirements.lock` 添加可执行的锁定一致性校验 | P3；open | 2026-12-25 基座 1.12.0 升级：ENG-05 纯文本例外；当前 `verify.install` 由 pip 直接解析，未按锁定文件校验 |
| todo-20261231-001 | 为互操作性规则 INT-01..INT-05 建立协议矩阵自动门（覆盖治理能力与例外决策留痕） | P2；open | 2026-12-31 用户要求互操作性入两仓规则；对应 `.agent/rule-constraints.md` 纯文本例外 |

## 规则

- 一行一个事项；编号稳定，不复用。
- 优先级：P0 阻塞发布或用户，P1 当前阶段，P2 后续阶段，P3 可选。
- 只放未排期或延后事项；当前任务步骤留在任务计划中。
- 一个事项只有一个归属；需要时链接计划，不复制其步骤。
- 完成或拒绝时更新状态，并把该行移入下方归档。

## 归档

| 编号 | 事项 | 结果 | 日期 |
| --- | --- | --- | --- |
| todo-20261221-007 | 制定 plans 归档策略（完成后或 14 天未动移入 archive） | 已完成：11 项已完成计划移入 `.agent/plans/archive/`，引用路径同步 | 2026-12-24 |
| todo-20261221-003 | 下批升级仅开发环境传递依赖/工具链（12 个小包） | 已完成 12 项（含 pip）；mpmath 被 sympy 约束阻断转 todo-20261224-001；`requirements.lock` 已重生成 | 2026-12-24 |
| todo-20261103-005 | 评估依赖锁定文件策略 | 已完成：2026-12-21 基座升级已生成并跟踪 `requirements.lock`，画像声明 `stack.lockfile: requirements.lock`，校验 warning 清零 | 2026-12-24 |
| todo-20261103-000 | 基座从 1.0.0 升级到 1.4.0 | 完成 | 2026-11-03 |
| todo-20261103-001 | 按主题提交工作区改动 | 完成（8 个 commit，未推送） | 2026-11-03 |
| todo-20261103-007 | 决定 `claude-sonnet-5` 摘要请求的处理 | 用户判定无需处理：Claude 客户端后台请求，回退符合预期 | 2026-12-18 |
| todo-20261108-001 | 分组治理离线报告增量落盘 | 分组治理已于 2026-11-28 整体移除，事项失效 | 2026-12-18 |
| todo-20261108-002 | 修复自动化链路的截断输入 | 8 处已修；fact 回填全量完成并线上验证（2026-12-18） | 2026-12-18 |
| todo-20261221-001 | 评估主版本依赖升级 | 6 项已追加授权升级并通过验证；protobuf/tokenizers 阻断转 todo-20261221-004，jusText 孤儿转 todo-20261221-005 | 2026-12-21 |
| todo-20261221-002 | tree-sitter 0.26→0.27 晋级与 pyproject 约束同步 | 已完成：0.27.0，`>=0.27,<0.28`，graph 137 tests 与全量 1332 tests 通过 | 2026-12-21 |
| todo-20261221-005 | 移除孤儿 jusText 3.0.2 | 完成：确认无非 extra 反向依赖与源码 import，包与 dist-info 已移入 `~/.Trash/justext-removal-20261221-094843/`，全量验证通过（当时生产 venv 与 utility constraints 未动；1.3.12 部署后宿主会话已同步生产 venv 并移除 jusText） | 2026-12-21 |
