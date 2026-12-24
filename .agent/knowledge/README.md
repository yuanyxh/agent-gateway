# 知识索引

按任务主题加载，单次 1~3 篇，不整册注入。知识包来自 agent-vibe 的通用主题，与项目规则冲突时以项目规则为准。

| 主题 | 触发条件 | 来源 |
| --- | --- | --- |
| 配置化 | 新增配置项、修改优先级、配置分散 | `seeds/knowledge/configuration.md` |
| 测试策略 | 新增测试层、质量门调整、回归设计 | `seeds/knowledge/testing.md` |
| 异常与轨迹 | 需要错误码、日志字段、问题定位、设计审计或可追溯性 | `observability.md` |
| 可追溯性 | 设计审计记录、还原一次业务操作、追踪从需求到发布的变更、留存证据 | `traceability.md` |
| 安全审计 | 设计安全审计、处理敏感操作、复核权限、审计依赖或密钥 | `security-audit.md` |
| 代码设计与模式 | 复制代码增多、需要抽出公共层 | `seeds/knowledge/design-patterns.md` |
| 异步任务与队列 | 引入后台任务、重试、批量处理 | `seeds/knowledge/async-jobs.md` |
| 部署自动化 | workspace 开工、容器化 | `seeds/knowledge/deployment.md` |
| 缺陷类型与调试手段 | 排查缺陷、选择调试工具、性能分析、内存问题、死锁卡死 | `debugging-playbook.md` |
| 交互观测 | 开发交互、交互缺陷、需要端到端证据 | `interaction-observability.md` |

## 项目内沉淀

本项目已验证的模式写入 `.agent/lessons.md`，重复出现且跨项目可用时再提议晋升到种子库。
