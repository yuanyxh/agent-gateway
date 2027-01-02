# 缓存率预警、Wiki 检索与归档保留虚拟机端到端证据

本文记录 2027-01-02 在独立 Lume 虚拟机内对 T1–T9 的 L3 实跑结果，以及两轮独立审查与手动触发验证结论。

## 隔离级别与边界

- 级别：virtual-machine，复用既有 `utility-env`（macOS 26.4、独立用户 `lume`、独立 HOME、隔离端口），未新建或删除镜像。
- 隔离对象：操作系统、用户数据、`GATEWAY_HOME`、`GATEWAY_CACHE`、`NOTES_DIR`、`server.mesh.dataDir`、端口 18613 与 19198、合成数据。
- 凭据：未向 VM 注入生产密钥；上游为 VM 内本地桩服务，不发起外联。
- 被测代码：当前工作树打包的 `src`、`scripts`、`contracts`，通过 `PYTHONPATH` 显式指向 `/tmp/cache-alert-e2e/src`；代理子进程同口径，已断言加载路径。
- 宿主 Swift 侧：`MeshNotificationBridge` 由 372 个单元测试覆盖，测试夹具已对齐真实 `MeshMessage` 的嵌套 `payload` 结构。

## 端到端结果

| 场景 | 关键观测 | 结果 |
| --- | --- | --- |
| E1 缓存率预警与注记 | 当天 25 条合成用量、20% 缓存率、稳定门槛达标；真实代理响应第二段含 `e2e-flash(缓存率<=90%)`，无计价因子时不出现费用段 | 通过 |
| E1 Mesh 投递 | 手动触发 `CacheRateMonitor` 后收件箱出现 2 个 `MeshMessage` 文件，结构与 Swift `MeshEnvelope` 一致，同日 `dedup_key` 唯一 | 通过 |
| E2 WikiArm | 仅命中 `notes:wiki/sources/e2e-claim.md`，笔记根普通文件 `plain-notes.md` 不进入结果 | 通过 |
| E3 归档与保留 | `gateway_log` 到期行生成 tar.gz 与 SHA-256 账本，`restore_archive.py --dry-run` rc=0，365 天到期项移废纸篓 | 通过 |
| E4 错误日志 | `error_log_path()` 落在 `GATEWAY_CACHE/pipeline_error_log.jsonl` 并成功写入 | 通过 |

E1 首轮请求与次轮请求差异：注记路径只读内存缓存以保证零 DB IO，缓存由用量记录后的后台监测刷新，因此第 2 次请求开始显示 `(缓存率<=90%)`。生产长驻进程在首请求后即处于热态。

## 手动触发验证

在 VM 内以 `manual_trigger.py` 独立触发，输出 `MANUAL_TRIGGER_OK`：

```text
MANUAL_ALERT_JSON 含 recipient=utility-notifier、payload.title/body/dedup_key 与 metadata.kind=cache_rate_low
MANUAL_ARCHIVE_META 含 name=gateway_log、retention_days=365、row_count=1、columns 15 项
MANUAL_PRUNE={"moved_to_trash": 0, "remaining": 1}
```

## 审查与门禁

- 第一轮独立审查：12 项发现，1–11 已修复并补回归测试；第 12 项（独立 gateway 与宿主通知目录的隐式 env 约定）记录为设计债，VM 验证时统一 `GATEWAY_HOME` 与 `server.mesh.dataDir`。
- 第二轮独立审查：1 条阻断（归档预算截断后仍全量删源）、6 条应修（文档路径、缓存键未含阈值与稳定参数、运行时注册表不随配置重建、通知忽略 `server.mesh.dataDir`、失败日志缺身份与 trace 字段、notes 检索配置残留）、1 条建议（死代码）。全部修复并补回归测试。
- 门禁（退出码均为 0）：gateway `pytest -q` 2922 passed / 1 skipped / 1599 subtests passed、`.venv/bin/mypy` 687 文件 0 错误、`ruff format/check` 742 文件、`check_docs.py` 55 文件、`check_overfitting.py` 0 findings、`--check-contracts`、`--check-config-schema`；utility `swift build`、`run-tests.sh` 372 tests 0 failures、`check-dynamic-access.py` 2 hits in 2 files（均在白名单内）、`check-docs.py` 52 文件、`check-overfitting.py` 0 findings、`gen-contracts.py --check` 8 generators。
- 实跑中发现并修复的真实缺陷：Swift `MeshNotificationBridge` 原先按扁平字段解析，与 Python `MeshMessage` 的嵌套 `payload` 不匹配，会导致真实通知被当作损坏文件移废纸篓；已改为类型化 `Codable` 解码并更新 Swift 测试夹具。

## 清理与残留

- VM 内 `/tmp/cache-alert-e2e` 移入 VM 废纸篓，端口 18613 与 19198 无监听；宿主 `/tmp/cache-alert-e2e` 与临时认证脚本移入宿主废纸篓。
- `lume stop utility-env` 成功；`utility-env` 与 `macos-base-clean` 均为 stopped 且保留。
- 未覆盖：真实 macOS 通知中心弹窗渲染与宿主 GUI 点击流程；Swift 桥接侧由宿主单元测试覆盖，未在系统通知中心做视觉确认。
