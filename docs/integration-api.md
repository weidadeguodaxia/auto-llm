# 虚拟 Key 集成 API

仅在 managed 模式提供。管理员登录后打开 **API 设置 → 专用 API Token**，点击「生成 Token」。明文只随生成响应返回一次；服务端只保存校验摘要，刷新页面无法找回。轮换会替换唯一有效的 Token，撤销后没有有效 Token；两者即时生效，无需重启（不撤回已通过鉴权的请求）。

所有集成接口使用 `Authorization: Bearer <专用 API Token>`。它能读取所有虚拟 Key 的元数据和统计、重置全部 Key 的额度，请只发给可信的集成方。它不能调用模型、管理 Key 或访问管理接口；管理员 Cookie、虚拟 Key 和上游 Key 也不能替代它。

使用 HTTPS，将专用 Token 存入集成服务自己的密钥管理系统。虚拟 Key 作为查询条件时放在 JSON 请求体，不要放在 URL、重置原因或日志里。反向代理和调用方不要记录认证头、请求体或发放 Token 的响应。

下表的路径均以 `/api/integration` 为前缀。POST 请求使用 `Content-Type: application/json`。

| 方法和路径 | JSON 请求体 | 返回 |
| --- | --- | --- |
| `GET /virtual-keys` | 无 | `virtual_keys`：`id`、`name`、`enabled`、`created_at`，包括已停用 Key；不返回明文或摘要 |
| `POST /usage` | 单个选择字段；可加 `start`、`end` | `virtual_key`、实际时间范围、`stats`、`retention_days` |
| `POST /quota` | 单个选择字段 | `virtual_key`、`enabled`、`currency`、`plan_id`、`effective_plan_id`、`effective_plan`、`windows`、待核账及在途数量 |
| `POST /quota/reset` | 单个选择字段；`period`、`reason`、`confirm: true` | `key_id`、`period`、`count: 1` |
| `POST /quota/reset-all` | `plan_id`、`reason`、`confirm: true` | `count`：被重置的 Key 数 |

**选择字段三选一**：`{"key_name":"业务一"}`、`{"api_key":"<虚拟 API Key>"}` 或 `{"key_id":"<列表中的 ID>"}`。名称精确匹配、区分大小写；同名时返回 `409`，请改用 `key_id` 或 `api_key`。已停用的 Key 仍可查到历史和额度，但不能用于模型调用。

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

常见状态：`401` 无有效专用 Token，`404` Key／套餐不存在或未运行于受保护的管理模式，`409` 名称冲突，`422` 参数无效或未明确确认，`503` 存储暂不可用或服务正在升级。接口不回显认证凭据或无效请求体。
