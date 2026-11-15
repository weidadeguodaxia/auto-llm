# 使用统计

managed 管理员登录后进入「使用统计」。账本保存在 `var/usage.sqlite3`（0600），也可通过 `AUTO_LLM_USAGE_DB` 指定独立绝对路径。重启保留记录；不回填发布前的请求，默认不自动按时间删除；可显式配置 `AUTO_LLM_USAGE_RETENTION_DAYS`，详见 [容量与持久化](capacity.md)。与旧「运行记录」的内存窗口独立。

仅记录能够鉴权并归属有效、已启用虚拟 Key 的 `POST /v1/*` 请求；不记录管理员预览、分类连接测试或 `/v1/models` 查询。不为无效/未知凭据保存 Key 或制造虚拟身份。有效 Key 的参数校验失败、权限拒绝、上游失败、流式取消也记录。虚拟 Key 列展示调用当时的名称；按稳定 Key ID 筛选，删除/改名后历史名称保留。

记录请求模型、实际出站模型、服务商名称、来源 IP、User-Agent、端点、stream/sync 类型、HTTP 状态、结果、Token、缓存读取、耗时、吞吐量、安全错误摘要、费用和 UTC 时间；网页按浏览器本地时区显示，今日按本地零点计算。IP 使用 ASGI client，不直接相信任意 X-Forwarded-For；正式 Uvicorn 仍仅信任已核实的代理源。

当前业务端点仍只有 `/v1/responses`。统计没有新增 `/v1/chat/completions` 转发；若使用有效 Key 调用未实现端点，会记录其 404 和端点，但没有模型或用量。请求体未通过校验时也可能没有模型信息。

## 数值口径

- 接收：上游 `input_tokens`，兼容 `prompt_tokens`；包含缓存命中部分。
- 发出：`output_tokens`，兼容 `completion_tokens`。
- 思考：`output_tokens_details.reasoning_tokens`，为输出的一部分，展示但不重复计费。
- 缓存：`input_tokens_details.cached_tokens`，兼容 Chat 的 details 命名。没有返回就显示未知，不能当作 0。
- 首字：请求开始至第一个非空文本、思考、音频或工具参数增量；`response.created`、注释和心跳不算首字。同步响应无法观测真实首字时刻，显示「—」。
- 全部耗时：收到业务请求至响应结束、失败或取消，包括鉴权、选路和等待。
- Token/s：输出 Token ÷ 全部耗时（秒），同步/流式采用相同口径，不声称是上游纯生成速率。
- 流式 HTTP 已是 200 后发生协议错误，状态列保留 200 并标注失败和安全摘要；客户端断开记 499（内部统计状态，不代表已发出的 HTTP 响应）。
- 不估算缺失用量、缺失缓存、未知模型价格、特殊 service tier、长上下文（>272000 输入 Token）、缓存写入、音频/图片/文件输入、音频/图片用量或收费内置工具的费用。部分字段缺失时逐字段标为未知；汇总只累计已知值，页面标注不完整用量/未估价条数。

## 官方价格

点击「同步最新价格」由服务端匿名 GET `https://developers.openai.com/api/docs/pricing`，使用操作系统 CA，验证证书和主机名，不跟随重定向、不使用环境代理或 API Key。无模型调用或计费请求。解析页面的 Standard 文本价格表，存入使用统计数据库，与密钥库和配置库独立；页面结构不匹配、请求超时或存储失败时保留上次数据并报错。

模型价格按实际出站模型精确匹配；仅允许明确的 `-YYYY-MM-DD` 日期快照回落到同名基础模型，不按模糊前缀猜价格。`(输入-缓存读取)×输入单价 + 缓存读取×缓存单价 + 输出×输出单价`，单价为 USD / 百万 Token。实际服务商可能另有折扣或加价，此处不是上游账单，也未计算 Jev/Luna 分类费。

每条请求使用开始时的价格快照，保存费用和价格版本；同步新价格不重算旧记录。首次安装尚未同步时费用为空，点击同步后对后续请求生效。点击「价格明细」可查看同步结果和时间。

## 管理 API

所有接口仅允许 managed 管理员会话，响应 `Cache-Control: no-store`。虚拟 Key 不能查询统计。写入需 CSRF，同源边界沿用原管理接口。

- `GET /api/usage`：`start/end` 为 Unix 秒；支持 `status=all|success|errors|4xx|5xx|具体状态码`、`search`、`model`（请求名）、`key_id`、`endpoint`、`request_type=stream|sync`、`page`、`page_size=1..500`。返回分页明细、相同筛选条件的汇总和该时间范围筛选选项。
- `GET /api/usage/prices`：读取上次官方价格或 null。
- `POST /api/usage/prices/sync`：显式同步，成功原子替换；进行中再次同步返回 409。
- `DELETE /api/usage`：JSON `{ "confirm": "清空请求记录", "before": Unix秒 }`。删除截止时刻前全部记录；网页有二次确认。不会删除价格、凭据或其他配置，确认之后新到达的请求仍保留。

搜索采用参数化 SQL 字面子串匹配；分页查询与汇总来自同一 SQLite 读事务。数据不保存请求/响应正文、完整 Key、授权摘要或图片。User-Agent 和模型名做长度/控制字符限制及常见凭据格式遮蔽；它们仍是客户端提供的元数据，应按私有运维数据管理。错误保存服务现有安全说明和错误码；可能包含对话/凭据的任意上游原文不落库。长摘要以省略号显示，鼠标悬停查看完整的安全摘要。

流式保持增量转发和原取消行为，不为统计缓存正文；用量读取旁路观察已有解码事件。SQLite 使用 WAL、FULL 同步与单写线程批量事务，明细和小时汇总在同一事务提交。完整小时从聚合读取，边界小时与自由文本搜索读取明细，保持筛选口径一致。删除/到期清理同步修正聚合，不能把清理后的统计理解为永久累计。SQLite 写失败不改变业务响应，记录固定的 `usage_record_write_failed` / `usage_storage_unavailable` 服务警告；存储恢复后不会补齐这部分请求；页面与 `/api/usage` 的 `storage_health` 明确展示本进程的等待、失败和重试状态。当前单 worker 部署；不保证进程崩溃/强制杀死时未完成请求留存。

## 验证

```bash
.venv/bin/python -m unittest backend.test_usage backend.test_virtual_proxy backend.test_streaming_api -q
npm run build --prefix web
```

新增测试使用临时 SQLite、合成 Key 和模拟上游，覆盖：持久化/权限、Key 筛选隔离、参数失败、安全错误、流式首字与用量、中断 499、价格解析/匿名来源、缓存估价、思考不重复计价、历史价格不回算、同步失败保留、按截止时间清理及统计存储故障不影响业务。禁止将此验证当成真实模型兼容性验收。
