# 模型目录与思考等级

managed 模式的 `GET /v1/models` 同时返回 OpenAI 兼容的 `data` 和 Codex 的 `models`，两者使用完全相同的虚拟 Key 目录范围。目录读取不查询服务商、不解密后转发服务商凭据，也不发起分类或业务模型请求。已有服务商、映射、白名单和虚拟 Key 授权语义不变。

对外每个映射只展示一次：`data.id` / `models.slug` 和 `display_name` 均为客户端模型名，`owned_by` 统一为 `auto-llm`。不返回内部服务商 ID、名称、地址或服务商前缀；`client_version` 查询参数不会改变这条边界。管理接口仍可向受信管理员展示内部连接。自动优选仍提供候选共同思考等级，普通模型按其真实上游模型查询能力。每个 Codex 目录项都会声明 `request_user_input_async`、`send_user_message_async`（旧版 Codex 兼容别名）和 `send_message_to_user_async`（均为标准 Responses 函数工具），使 Codex 默认模式可以弹出交互式问题卡片并在任务进行中推送异步状态消息，同时保持与多厂商上游及 `自动优选` 的兼容性。

管理页「模型名单及映射」按已添加模型的上游名称匹配厂商：OpenAI 标签固定，Google 等标签按需出现。「全部」保留所有映射；未匹配或厂商冲突的模型不会归到 OpenAI。切换标签不会改变草稿、协议、白名单或路由。

## 上游以 Gemini 型号后缀表示思考等级

在「模型名单及映射 → 从上游批量添加」读取清单时，`gemini-4-neon-low`、`gemini-4-neon-high` 等已知后缀会折叠为一条 `gemini-4-neon`。勾选基础名即可；点击「保存配置」后，一条映射记录基础名和清单实际返回的等级（`upstream_efforts`），不补齐未发现的等级，也不修改已有映射。`gemini-4-argon-low` 归入 `gemini-4-argon`；`gemini-4-hydrogen-tiered-high/xhigh` 归入独立的 `gemini-4-hydrogen-tiered`，不会路由到普通 Hydrogen。Tiered 可参考 Hydrogen 的厂商和报价，结算只使用具体后缀或 Tiered 基础名的费率。其他未识别的后缀（如 `-sonar`）保持原样。

客户端以基础名和 `reasoning.effort` 提交；代理选择带后缀的上游型号，只消费 `effort`，保留 `reasoning.summary` 和其他字段。未指定等级时优先使用可用的 `medium`，否则使用可用的最低档；工具续轮沿用首轮型号及连接。目录只展示配置与已授权服务商白名单共同允许的等级。映射仍是类型全局的：等级来自读取时所选服务商的清单，不代表其他未设置白名单的同类型服务商一定支持相同型号。

历史单独保存的后缀映射仍兼容：客户端名称与上游名称相同且没有已配置的同名基础映射（含内部 ID）时，目录可将其合并展示。完整后缀名仍可请求；目录勾选仅控制展示，实际出站仍检查具体后缀型号的服务商白名单。

## 官方来源与更新

- Codex 等级及客户端默认值：[OpenAI Codex models.json](https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json)。
- API 接受值与 API 默认值：逐模型读取 `https://developers.openai.com/api/docs/models/{上游模型名}` 中明确列出的固定思考等级说明（包括 `reasoning.effort supports ...` 与 `For a fixed reasoning effort, choose ...`）。无法完整识别时，不推断新值，保留此前已验证的 API 信息。
- 发布随附 `backend/model-catalog.seed.json` 有效快照。managed 进程每 24 小时匿名同步公开资料，失败后保留内存/磁盘的上次有效数据，一小时后再尝试；启动时也可从有效磁盘缓存恢复。首次后台检查至少延迟 60 秒，不阻塞服务启动或目录请求。
- 默认缓存位于配置目录旁的 `model-catalog.json`（当前为 `var/model-catalog.json`），原子写入，权限 0600。`AUTO_LLM_MODEL_CATALOG_FILE` 可指定缓存路径，`AUTO_LLM_MODEL_SYNC_ENABLED=false` 可关闭后台更新。未设置时默认开启。不会使用服务商、分类器或客户端 Key，也不会产生模型调用费用。
- 单独下载检查：`.venv/bin/python -m backend.model_catalog --output /受保护目录/model-catalog.json`。此命令只更新指定文件；已经运行的服务在其自己的后台同步成功后更新内存，命令不会自动重启服务。

### 管理员手动更新

在「模型映射 → 模型能力」点击「更新模型能力」。页面显示最近成功更新时间、官方目录型号数量和自动更新状态；点击后显示进行中，成功或失败均有明确提示。打开页面只读取状态，不触发下载。型号数量指官方能力目录，不等于虚拟 Key 可用模型数量。

手动更新与后台同步使用相同的固定官方来源、校验和原子缓存写入。成功后同时更新运行中服务的内存和磁盘缓存，后续 `/v1/models` 立即使用新数据，无需保存映射或重启服务。Codex 可能保留客户端缓存或既有会话选择，需重新加载模型列表。官方目录仍未收录的型号不会被猜测赋值，更新成功不保证所有第三方型号都有能力信息。

- `GET /api/model-catalog`：返回 `source`、`synced_at`、`model_count`、`syncing`、`auto_sync_enabled`、`refresh_interval_seconds`，以及 `default_max_context_window`、`default_fallback_context_window` 和官方 `context_windows` 摘要；不访问外网。
- `POST /api/model-catalog/sync`（空 JSON 对象）：立即更新并返回上述状态。仅 managed 管理员可调用，写操作要求同源及 CSRF；虚拟 Key 无此权限。
- 自动和手动更新共用同一互斥锁，不排队重复下载；已有更新返回 HTTP 409。每次同步总超时 60 秒，单次 HTTP 请求超时仍为 20 秒。失败返回安全的 HTTP 502，保留上次成功的数据和时间。
- `AUTO_LLM_MODEL_SYNC_ENABLED=false` 仅关闭后台自动更新，手动操作仍可用。更新不调用分类器或业务模型，不携带 API Key，不修改模型映射、授权或真实凭据。

### 上下文窗口封顶与模型级覆写

- 默认保护：未在映射中显式设置 `context_window` 时，`/v1/models` 对官方目录中高于 `272,000` 的窗口（例如官方声明为 `500,000` 的 `gpt-6.2-sol`、`gpt-6.1-sol`、`gpt-6.1-terra`）默认收敛至 `272,000`，防止未配置大上下文的 Codex 客户端在 ~90%（450K）才自动压缩而意外进入 >272K 长上下文加价区间。官方窗口 ≤ `272,000` 的模型保持原值；官方目录未收录的模型默认回退到 `128,000`。
- 模型级自定义：可在「模型名单及映射」或 `PUT /api/config` 为单条映射配置可选的 `context_window` 与 `auto_compact_token_limit`（范围 `1,000` ~ `10,000,000`，同时配置时须满足 `auto_compact_token_limit <= context_window`）。显式配置优先于默认封顶，且不会被后台同步覆写；当仅配置 `auto_compact_token_limit` 时，实际下发值会安全钳制到该映射的生效 `context_window` 以内。
- 「自动优选」聚合：自动优选条目的 `context_window` 取策略全部候选映射生效窗口的最小值；若策略中存在候选配置了 `auto_compact_token_limit`，则取其中最小值（并钳制到自动优选的生效窗口内）。客户端已打开的会话或缓存需重新加载模型列表后才会应用新的上下文配置。

客户端目录公布 Codex 等级与已知 API 等级的交集，过滤掉 Codex 专属编排模式（如 `ultra` 等非 API 思考等级）；对官方目录明确声明持续推理（`persistent`）的模型（如 `gpt-6.3-astra` 及其日期快照），仅在对应目录项的全部目标上游均支持持续推理时在 Codex `models[]` 中公布 `persistent` 选项并在 `data[]` 标记 `supports_persistent_reasoning: true`（候选混含不支持模型的「自动优选」不会暴露该选项）。请求校验同时放行 Responses API 持续推理字段 `reasoning.experimental.persistent`（不可与固定 `reasoning.effort` 并用）以及 Codex 持续推理线协议值 `reasoning.effort: "disabled"`（仅限支持持续推理的目标模型）。Codex 默认值与 API 文档默认值分别保留，不能互相代替。模型能力按映射的**真实上游名称**查找，仅精确匹配或明确日期快照继承，不通过客户端别名或模糊前缀猜测。未识别模型不编造可选等级。

`data` 项提供 `supported_reasoning_levels`、`default_reasoning_level` 及可验证时的 `api_supported_reasoning_efforts`；顶层 `model_metadata` 提供来源、同步时间戳和更新周期。API 可以接受比 Codex 选择器更多的值，例如当前 Terra/Luna API 支持 `none`，但官方 Codex 目录未将其列为选择器选项。

官方元数据不等于某个第三方上游账户的实测能力。服务商可能有额外限制；本功能不自动发起收费能力探测。远端资料未更新、不可用或未识别模型仍有不确定性。

## Codex 客户端配置

自定义服务商需设置 `model_catalog_url`；只设置 `base_url` 不能保证 Codex 读取服务商模型元数据。以下是使用环境变量的替代配置；管理页面另提供可复制的明文 Key 配置。

```toml
model_provider = "auto_llm"
model = "自动优选"

[features]
api_key_model_discovery = true

[model_providers.auto_llm]
name = "Auto LLM"
base_url = "https://auto-llm.ddww.tech/v1"
model_catalog_url = "https://auto-llm.ddww.tech/v1/models"
env_key = "AUTO_LLM_API_KEY"
wire_api = "responses"
```

`api_key_model_discovery = true` 开启 API Key 模型发现；如果配置中已有 `[features]`，在现有节中添加或更新此项，不要重复声明该节。用户已确认开启后桌面模型选择问题解决。`AUTO_LLM_API_KEY` 设置为管理员生成的虚拟 Key；不得使用服务商或 Jev/Luna Key。具体模型使用目录中的客户端模型名，例如 `loongx-flash`。旧内部映射 ID 仍可用于请求；历史 `provider_id--mapping.id` 继续绑定原连接并校验授权。新请求使用客户端模型名，由服务端选择连接；修改名称会改变目录和新客户端配置中的模型名。旧会话或固定 `model_reasoning_effort` 可能保留旧选择，应重新加载目录或选择受支持的值。

可用 `codex debug models` 验证客户端实际读取的目录，无需发起业务模型请求。Codex CLI 0.164.0 已在隔离配置、模拟服务中验证读取新格式。

如仍无法展示模型，可按实际窗口的 `model/list`、配置识别状态与 UI 过滤分层排查，见 [Codex Desktop 模型选择器诊断](codex-desktop-diagnostics.md)。

## 请求校验

直接请求按映射后的真实上游模型校验已知 API 等级；自动优选目录取全部候选的共同 Codex 等级，请求则检查本次授权/`allowed_models` 缩小后候选的共同已知 API 等级。已知不支持的值在分类或业务出站前返回 HTTP 400，错误为 `invalid_request_error / unsupported_value`，`param=reasoning.effort`，并附 `supported_values`。未知候选无法提前计算 API 交集时，在选定模型后再次检查。

未提供等级时不注入参数；合法等级、summary、工具和图片等其他字段继续原样保留。不会静默降级、删除或替换用户指定等级，也不会因元数据改变服务商授权或自动切换连接。

离线验证：

```bash
.venv/bin/python -m unittest backend.test_model_catalog backend.test_model_catalog_admin backend.test_virtual_proxy backend.test_streaming_api backend.test_global_mappings -q
```
