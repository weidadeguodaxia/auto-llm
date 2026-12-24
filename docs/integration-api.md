# 虚拟 Key 集成 API

仅在 managed 模式提供。管理员登录后打开 **API 设置 → 专用 API Token**，点击「生成 Token」。明文只随生成响应返回一次；服务端保存校验摘要、生成时间和用于显示的权限标记，不保存 Token 明文。轮换会替换唯一有效的 Token，撤销后没有有效 Token；两者即时生效，无需重启（不撤回已通过鉴权的请求）。

所有集成接口使用 `Authorization: Bearer <专用 API Token>`。默认权限包括读取所有虚拟 Key 的元数据和统计、查询套餐、重置额度。要发放或更新虚拟凭证，管理员须在「API 设置」勾选「允许新 Token 创建和更新虚拟凭证」并生成或轮换 Token。原有 Token 不会因升级而获得写凭证权限；轮换会使旧 Token 失效。此权限能创建可产生上游费用的业务 Key，并可修改其他凭证的授权和套餐，只授予可信系统。专用 Token 本身不能调用模型或访问管理员接口。

读取已有虚拟 API Key 的明文需要独立权限。管理员须在「API 设置」勾选「允许新 Token 读取已有虚拟 API Key 明文」并生成或轮换 Token。此权限默认关闭，既有 Token（包括能创建和更新凭证的 Token）不会自动获得此权限。两项权限可同时勾选。刷新页面会按当前 Token 的已知权限回填；仅修改勾选项不会改变当前权限。

**从 v0.30.0 或更早版本升级**：旧 Token 保持有效。因旧版本未记录权限标记，首次查看可能显示「当前 Token 权限待确认」。用当前 Token 正常调用一次 `GET /api/integration/virtual-keys`，再刷新管理页即可。服务端仅在鉴权成功后补记权限，不需要轮换 Token 或读取任何虚拟 Key 明文。

使用 HTTPS，将专用 Token 存入集成服务自己的密钥管理系统。虚拟 Key 作为查询条件时放在 JSON 请求体，不要放在 URL、重置原因或日志里。反向代理和调用方不要记录认证头、请求体或包含 Token、API Key 的响应。

下表的路径均以 `/api/integration` 为前缀。POST、PATCH 请求使用 `Content-Type: application/json`。

| 方法和路径 | JSON 请求体 | 返回 |
| --- | --- | --- |
| `GET /virtual-keys` | 无 | `virtual_keys`：`id`、`name`、`enabled`、`created_at`，包括已停用 Key；不返回明文或摘要 |
| `POST /virtual-keys/{key_id}/reveal` | 无；需读取明文权限 | `200`：`{"api_key":"<虚拟 API Key 明文>"}`，只返回指定 Key，不修改或轮换凭证 |
| `GET /virtual-key-options` | 无；可重复传查询参数 `provider_ids`。需凭证管理权限 | `providers` 为可选服务商；`policies` 为当前选择可用的路由策略。每项仅含 `id` 和 `name` |
| `POST /virtual-keys` | 必填 `name` 和非空 `provider_ids`；可加下文列出的授权字段。需凭证管理权限 | `201`：`virtual_key` 元数据及 `api_key`（仅此次返回新签发的完整 Key） |
| `GET /plans` | 无 | `currency`、`default_plan_id`、`plans`：每项含 `id`、`name`、`limit_5h_usd`、`limit_7d_usd`，金额为十进制字符串 |
| `PATCH /virtual-keys/{key_id}` | 凭证字段，或单独的 `{"plan_id":"套餐 ID"}`。需凭证管理权限 | `200`：`virtual_key`；修改套餐时另含 `plan_id`、`effective_plan_id`。不会轮换或返回 API Key |
| `POST /usage` | 单个选择字段；可加 `start`、`end` | `virtual_key`、实际时间范围、`stats`、`retention_days` |
| `POST /quota` | 单个选择字段 | `virtual_key`、`enabled`、`currency`、`plan_id`、`effective_plan_id`、`effective_plan`、`windows`、待核账及在途数量 |
| `POST /quota/reset` | 单个选择字段；`period`、`reason`、`confirm: true` | `key_id`、`period`、`count: 1` |
| `POST /quota/reset-all` | `plan_id`、`reason`、`confirm: true` | `count`：被重置的 Key 数 |

**`/usage`、`/quota` 和 `/quota/reset` 的选择字段三选一**：`{"key_name":"业务一"}`、`{"api_key":"<虚拟 API Key>"}` 或 `{"key_id":"<列表中的 ID>"}`。名称精确匹配、区分大小写；同名时返回 `409`，请改用 `key_id` 或 `api_key`。已停用的 Key 仍可查到历史和额度，但不能用于模型调用。

### 选择服务商和自动优选策略

1. 调用 `GET /api/integration/virtual-key-options` 获取已启用且已配置 Key 的服务商。未选服务商时 `policies` 为空，不默认授权全部服务商。此查询只读本地配置，不探测上游连通性。
2. 如果需要自动优选，按勾选的服务商重新查询，例如 `GET /api/integration/virtual-key-options?provider_ids=provider-a&provider_ids=provider-b`。仅当所选服务商合起来能覆盖策略的**全部**候选模型时，策略才出现在 `policies` 中。列表为空表示不能用这组服务商启用自动优选；未知、不可用或重复的服务商 ID 返回 `422`。
3. 将返回的实际 ID 用于 `POST /api/integration/virtual-keys`，例如 `{"name":"业务一","provider_ids":["provider-a","provider-b"],"auto_enabled":true,"policy_id":"policy-a"}`。不需要自动优选时省略 `auto_enabled` 和 `policy_id`。编辑已有凭证时同样可查询选项，通过 `PATCH` 提交所选字段；显式传 `auto_enabled: false` 可关闭自动优选。创建或启用凭证时会按当前配置重新校验，不能依靠过期的查询结果获得授权。

### 发放凭证并指定套餐

1. `GET /plans` 获取可选套餐。**创建时默认跟随默认套餐**。如需指定套餐，可以先创建停用的凭证：`POST /virtual-keys`，例如 `{"name":"张三","provider_ids":["provider-a"],"enabled":false}`。服务商和策略 ID 从上述选项接口获取；如要指定目录展示模型，映射 ID 仍由管理员提供。
2. 从 `201` 响应中取得 `virtual_key.id` 和 `api_key`。将明文只交给目标用户或密钥管理系统，不要记录创建响应。创建权限本身不允许重新读取既有 Key 的明文。创建不是幂等操作；超时后不要自动重发，先核对凭证列表。
3. `PATCH /virtual-keys/{key_id}`，传 `{"plan_id":"从套餐列表获取的 ID"}`；传 `{"plan_id":null}` 恢复跟随默认套餐。换套餐不清零已用额度、不重开周期。
4. 用同一 `PATCH` 传 `{"enabled":true}`，成功后再向用户交付 Key。也可更新 `name`、`provider_ids`、`model_ids`、`auto_enabled`、`policy_id`；省略的字段沿用原值，列表整体替换。启用自动优选要绑定有效策略，切换模式沿用管理界面的授权规则。可选 `model_bindings` 格式为 `{ "映射ID": ["服务商ID"] }`，整体替换、省略保留；绑定既控制展示也约束该映射的连接，不扩大自动策略。套餐与凭证配置分库存放，**不要在同一 PATCH 中混传**，否则返回 `422` 且不执行。路径只放列表中的内部 `id`，不要放 Key 明文。

### 按 ID 读取已有虚拟 Key 明文

使用列表返回的 `id`，不是 Key 明文或名称。无需请求体。例如：

```http
POST /api/integration/virtual-keys/key-8a3f2b1c4d5e6f70/reveal HTTP/1.1
Authorization: Bearer <已授权读取明文的专用 API Token>
```

成功响应仅含 `api_key`，并设置 `Cache-Control: no-store`。此授权可读取所有有密文存档的虚拟 Key，包括停用的 Key，不会重新启用它们。请仅对可信后端授权，并自行校验最终用户是否有权读取目标 ID。缺少明文权限返回 `403`，不存在返回 `404`，只有摘要的旧 Key 返回 `409`（`detail.code: key_unavailable`），原凭证不变。

### 统计与额度

- **使用统计**：`start`、`end` 是包含边界的 Unix 秒数，可带小数。`end` 默认当前时间，`start` 默认 `end` 前 24 小时。统计按内部 Key ID 聚合，改名不影响历史；包含总请求数、错误数、Token 数及估算费用 `cost_usd`，不返回请求明细。无已知用量或费用时相应字段可为 `null`。统计费用是估算值，不是额度扣费；已按保留策略清除的记录不计入。
- **套餐额度**：`plan_id: null` 表示未单独分配，实际使用 `effective_plan`（默认套餐）。`windows` 返回 `5h`、`7d` 的已用、上限、剩余 USD（十进制字符串），以及 `expires_at`（Unix 秒数，未启动为 `null`）。`enabled: false` 表示未执行限额，仍可查看配置的套餐和窗口。
- **重置**：单个 Key 的 `period` 可为 `"5h"`、`"7d"` 或 `"all"`（两个周期）。批量固定重置两个周期，`plan_id` 按生效套餐匹配，须显式传 `null` 才表示所有套餐。`reason` 必填并写入审计，操作者为 `integration-api`。保留历史、待核账和重置前的在途归属；新周期从首次结算正额度开始。写请求不要自动重试；网络结果不确定时先核对审计。

以下示例通过标准输入传请求体，`AUTOLLM_BASE_URL` 和 `AUTOLLM_INTEGRATION_TOKEN` 由调用环境提供：

```sh
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $AUTOLLM_INTEGRATION_TOKEN" \
  "$AUTOLLM_BASE_URL/api/integration/virtual-keys"

curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $AUTOLLM_INTEGRATION_TOKEN" \
  -H 'Content-Type: application/json' --data-binary @- \
  "$AUTOLLM_BASE_URL/api/integration/quota" <<'JSON'
{"key_name":"业务一"}
JSON
```

常见状态：`401` 无有效专用 Token，`403` Token 缺少所需权限，`404` Key／套餐不存在或未运行于受保护的管理模式，`409` 名称或修订冲突、旧 Key 无法恢复，`422` 参数、授权引用或确认无效，`503` 存储暂不可用或服务正在升级。接口不回显认证凭据或无效请求体。
