# OpenAI Responses 协议适配器

目标：在协议 & 适配层新增 `responses`（OpenAI `/v1/responses`）适配器，使 client（Anthropic Messages / OpenAI Chat Completions / Responses）与 provider（`apiFormat: responses`）间可双向转换请求、非流式响应与 SSE 流。

## 任务
- [x] T1 新增 `services/proxy/protocols/responses.py`：完整 `ProtocolAdapter`（路径/检测/请求/响应/流 decoder+encoder/usage/提取）。
- [x] T2 注册适配器并扩展跨协议路径映射（`protocols/__init__.py`、`anthropic.py`、`openai.py`）。
- [x] T3 放行 provider `apiFormat: responses`：`proxy_provider.py`、`proxy_normalize.py`、`proxy_rewrite.py`（Bearer 鉴权）、usage resolver/context（`usage_resolver.py`、`usage_extract.py`）。
- [x] T4 契约与配置面：`cli/proxy_contract.py`、`contracts/proxy.json`、utility `ProxyAPIFormat`/设置选择器/默认配置注释/双语文档与 `Sources/Gateway/proxy.json`。
- [x] T5 回归测试：`tests/test_proxy_responses.py`（双向请求/响应/流/usage/提取/回归）、`tests/test_token_proxy.py`（provider responses mock 集成）。

## 验证
- gateway：`unittest` 全量、ruff format/check、mypy、`--check-contracts`、`--check-config-schema`、`scripts/check_docs.py`、`scripts/check_overfitting.py`。
- utility：`gen-contracts --check`、`check-docs.py`、`check-overfitting.py`、`check-doc-contracts.py`、`swift build`（若可用）。
- 端到端：隔离/真实进程跑 client→responses provider；上游 relay 当前 `/v1/responses` 返回 404，真实上游不可用时用本地 mock Responses SSE 服务验证协议行为并如实标注。

## 风险与回滚
- 上游 relay 不实现 `/v1/responses` 时请求返回上游错误；保持 `apiFormat` 默认 `anthropic`，仅显式配置 `responses` 才走新路径，回滚为改回配置即可。
- 协议字段差异（`instructions`/`input`/`output`/`reasoning`/`max_output_tokens`）以官方结构为准，文档注明 `stop` 等无等价字段省略。
