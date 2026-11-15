# 模型目录与思考等级

managed 模式的 `GET /v1/models` 同时返回 OpenAI 兼容的 `data` 和 Codex 的 `models`，两者使用完全相同的虚拟 Key 目录范围。目录读取不查询服务商、不解密后转发服务商凭据，也不发起分类或业务模型请求。已有服务商、映射、白名单和虚拟 Key 授权语义不变。

对外每个映射只展示一次：`data.id` / `models.slug` 和 `display_name` 均为客户端模型名，`owned_by` 统一为 `auto-llm`。不返回内部服务商 ID、名称、地址或服务商前缀；`client_version` 查询参数不会改变这条边界。管理接口仍可向受信管理员展示内部连接。自动优选仍提供候选共同思考等级，普通模型按其真实上游模型查询能力。

## 官方来源与更新

- Codex 等级及客户端默认值：[OpenAI Codex models.json](https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json)。
- API 接受值与 API 默认值：逐模型读取 `https://developers.openai.com/api/docs/models/{上游模型名}` 中明确列出的 `reasoning.effort supports ...`。无法完整识别时，不推断新值，保留此前已验证的 API 信息。
- 发布随附 `backend/model-catalog.seed.json` 有效快照。managed 进程每 24 小时匿名同步公开资料，失败后保留内存/磁盘的上次有效数据，一小时后再尝试；启动时也可从有效磁盘缓存恢复。首次后台检查至少延迟 60 秒，不阻塞服务启动或目录请求。
- 默认缓存位于配置目录旁的 `model-catalog.json`（当前为 `var/model-catalog.json`），原子写入，权限 0600。`AUTO_LLM_MODEL_CATALOG_FILE` 可指定缓存路径，`AUTO_LLM_MODEL_SYNC_ENABLED=false` 可关闭后台更新。未设置时默认开启。不会使用服务商、分类器或客户端 Key，也不会产生模型调用费用。
- 单独下载检查：`.venv/bin/python -m backend.model_catalog --output /受保护目录/model-catalog.json`。此命令只更新指定文件；已经运行的服务在其自己的后台同步成功后更新内存，命令不会自动重启服务。

客户端目录只公布 Codex 等级与已知 API 等级的交集，不把 Codex 的 `ultra` 委派模式作为 API 思考等级。Codex 默认值与 API 文档默认值分别保留，不能互相代替。模型能力按映射的**真实上游名称**查找，仅精确匹配或明确日期快照继承，不通过客户端别名或模糊前缀猜测。未识别模型不编造可选等级。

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
.venv/bin/python -m unittest backend.test_model_catalog backend.test_virtual_proxy backend.test_streaming_api backend.test_global_mappings -q
```
