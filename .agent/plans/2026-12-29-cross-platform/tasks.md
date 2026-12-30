# Tasks

- [x] T1 建立 `core/platform.py` 与依赖声明（依赖：无，规模：M）
- [x] T2a 迁移 core 与 worker 文件锁/目录（依赖：T1，规模：M）
- [x] T2b 迁移进程、权限、时区与索引标记（依赖：T2a，规模：M）
- [x] T3 IPC 端点抽象 UDS / TCP loopback（依赖：T2b，规模：M）
- [x] T4 平台能力测试集与 AST 门禁（依赖：T3，规模：M）
- [x] T5a 路径判定与越界安全边界（依赖：T4，规模：M）
- [x] T5b 命令解析与子进程编码（依赖：T5a，规模：S）
- [x] T6 脚本、钩子、契约、文档与 CI 矩阵（依赖：T5b，规模：M）
- [x] T7 三平台全量验证与独立 Review（依赖：T6，规模：S）

## 检查点 A（T1-T2b）

- [x] 全量 unittest 与 `--check` 通过，macOS 路径与行为无回归
- [x] `src/agent_gateway` 除能力层外无 `fcntl` / `resource` / `os.getuid` / `os.chmod` / `os.kill`

## 检查点 B（T3-T4）

- [x] IPC 端点抽象与 AST 门禁生效，`tests/platform/` 通过
- [x] 故意注入违规时门禁准确报错并给出 `file:line`

## 检查点 C（T5a-T6）

- [x] Windows 盘符、UNC、大小写变体与前缀混淆回归测试通过
- [x] `check_docs`、`check_overfitting`、`--check-contracts` 全部通过

## 最终验收（T7）

- [x] 三平台 CI 全量门禁通过
- [x] 隔离 `--check` 与 `--serve` smoke 通过，生产未触碰
- [x] 独立 Review 无重要级缺陷
