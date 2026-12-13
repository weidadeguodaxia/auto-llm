# 受保护模式：管理与业务代理

更新日期：2026-11-15（北京时间）。管理模式提供多服务商、全局模型映射、虚拟 API Key、配置持久化及流式/非流式 Responses 代理。Codex CLI 和真实 Jev 已通过定向调用及工具续轮验证；更多上游、图片和故障回退场景仍需验收。

## Codex CLI 配置说明

虚拟 API Key 表格的“使用密钥”提供可复制的 Codex TOML，按浏览器系统默认展示 macOS、Windows 或 Linux；配置在 `[features]` 中启用 `api_key_model_discovery`，以发现远程目录中的模型。已有 `[features]` 时应合并配置，避免重复声明。打开说明时通过管理员受保护接口读取对应虚拟 Key，使用 `experimental_bearer_token` 写入配置，关闭后从页面内存移除。配置文件包含明文 Key，应限制访问权限。旧摘要 Key 不能还原，可手动输入原先保存的 Key。启用自动优选时模型为 `自动优选`；否则可在下拉列表中选择该 Key 的可用目录映射，配置写入客户端模型名，也可以选择手动输入已授权的上游模型名。该选择只影响复制的配置，不修改 Key 授权。WSL 使用 Linux 路径。示例不代表所有真实上游或客户端场景均已验收。

示例在 `[model_providers.auto_llm]` 中设置请求头 `x-openai-actor-authorization = "local-image-extension"`，并在 `[features]` 中启用 `image_generation`、`memories` 和 `multi_agent`。

Codex 原生 Imagegen 新建图片走 `POST /v1/images/generations`（同步 JSON），图生图/编辑图片走 `POST /v1/images/edits`（同时支持 Codex 原生同步 JSON 与 OpenAI SDK 的 `multipart/form-data`），不是 `/v1/responses` 的 `image_generation` 工具。请显式指定图像模型；服务端按虚拟 Key 的服务商顺序和白名单选择连接，返回上游 `data` 图片，不抓取图片 URL。若开启额度管理，出站前须有该模型的图像费率；成功但用量缺失或不完整时交付图片、保留待核账记录，不猜测费用。改图请求体默认上限为 64 MiB（可通过 `AUTO_LLM_IMAGE_MAX_REQUEST_BYTES` 调整），图片响应的解码后 JSON 大小沿用 `AUTO_LLM_STREAM_MAX_EVENT_BYTES` 上限（默认 32 MiB）。两个独立图像接口均不支持流式或部分图片。

2026-11-15 已使用 Codex CLI 0.164.0 与正式虚拟 Key 验证自动优选连续两次本地工具调用及最终回复；三个业务请求均成功，并固定同一 Luna 模型和服务商。该定向联调不代表所有模型、生图或其他尚未支持的状态续接已通过验收。

## 已确定的身份与凭据方案

- 管理员通过独立密码登录，使用 HttpOnly、SameSite=Strict 的会话 Cookie。管理员身份不能代替代理 Bearer Key。
- 客户端通过 `Authorization: Bearer <本服务生成的虚拟 API Key>` 调用业务接口。新生成的完整 Key 在独立加密 SQLite 中保存，只有管理会话可主动查看与复制；业务鉴权仍使用 SHA-256 摘要，列表仅返回短前缀与 key_revealable 标识。旧摘要 Key 无法恢复完整值，继续有效，不自动轮换。虚拟 Key 不会发送到业务或分类上游。
- 服务商 API Key 由管理员只写录入，加密后保存于 SQLite；业务请求使用选中同类型服务商的 Key。虚拟 Key 关联允许服务商、模型，以及可选的自动优选策略；真实服务商最终验证其账户与模型权限。
- Jev/Luna 的业务连接配置与业务 API Key 分离；Key 加密存于 SQLite，不使用虚拟 Key 或服务商 Key。受保护模式拒绝从运行环境读取明文分类 Key；分类费用按该上游的实际计费规则产生。真实 Jev 已通过定向验证，真实故障触发备用分类器仍需验收。
- 单管理员配置阶段没有账户增删或角色管理。会话保存在内存中；服务重启后必须重新登录。管理员密码哈希由进程环境提供，配置数据库不保存管理员密码或哈希。

## 配置开关

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `AUTO_LLM_MODE` | `demo` | `demo` 保留无登录的内网演示；`managed` 开启后台身份与持久化 |
| `AUTO_LLM_ADMIN_PASSWORD_HASH` | 空 | PBKDF2 SHA256 密码哈希；managed 缺失或格式无效时后台返回 503 |
| `AUTO_LLM_COOKIE_SECURE` | `true` | 仅通过 HTTPS 发送管理 Cookie；临时本机 HTTP 验证才显式设为 `false` |
| `AUTO_LLM_CONFIG_DB` | 项目内 `var/config.sqlite3` | 非敏感模型/策略配置与修订库；新目录 0700、新文件 0600 |
| `AUTO_LLM_ACCESS_FILE` | 与配置库同目录的 `connections-access.json` | 服务商连接、虚拟 Key 授权摘要与密文引用，不保存 API Key 明文 |
| `AUTO_LLM_SECRETS_DB` | 配置库同目录的 `api-keys.sqlite3` | AES-256-GCM 加密后的服务商、分类器与新虚拟 API Key |
| `AUTO_LLM_SECRETS_KEY_FILE` | 配置库同目录的 `.keys/api-keys.master` | 独立 32 字节 AES 主密钥；0600，不放进密钥库或发布快照 |
| `AUTO_LLM_DEFAULT_IMAGE_MODEL` | 空 | 在 `.env.managed` 中设置并重启服务后生效。仅补齐 `/v1/responses` 中未声明 `model` 的 `image_generation` 工具；填写上游模型 ID，需确认所选服务商支持、额度开启时有可用图像费率。详见[生图计价](quota.md#生图如何结算) |

这些变量可由进程环境配置，路径固定后启动即用。Demo 保留 `.env` /进程环境兼容；managed 拒绝环境中的明文 API Key，网页保存的 Jev/Luna 覆盖及服务商凭据均写入加密 SQLite。`var/` 已忽略提交；数据库和主密钥须分别保持受限访问并同时纳入受控备份。

以下是新环境的手动启动方法。密码从终端隐式输入，哈希捕获到当前 shell 的环境，不写进命令历史或代码：

```bash
export AUTO_LLM_ADMIN_PASSWORD_HASH="$(.venv/bin/python -c 'from getpass import getpass; from backend.security import make_password_hash; print(make_password_hash(getpass("管理员密码：")))')"
export AUTO_LLM_MODE=managed
# 先构建前端，再由已配置 HTTPS 的入口提供访问；反代只信任自己的来源。
npm run build --prefix web
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

未配置管理员哈希时，管理接口返回 503，`/health` 标记为 `blocked`。

管理员会话绝对有效期 8 小时、空闲有效期 30 分钟，最多 64 个；密码计算并发上限 2。每来源连续失败最多 10 次/60 秒，来源记录有数量限制。Cookie 变更需安全设置；反向代理若终止 TLS，应正确传递并受控信任原始协议和来源，避免把任意客户端的转发头当作可信来源。默认仍为 Demo，不能仅设置一个密码哈希就假定服务已开启身份保护。

## 管理接口与并发更新

| 接口 | 行为 |
| --- | --- |
| `GET /api/auth/status` | 返回模式、配置状态和登录状态；仅当前已登录会话获取自己的 CSRF token |
| `POST /api/auth/login` | 接收 `{ "password": "..." }`，校验后设置 Cookie；不返回密码或哈希 |
| `POST /api/auth/logout` | 校验管理会话和 CSRF，立即注销 |
| `GET /api/config` | 返回完整非敏感配置，并以 `ETag: "修订号"` 绑定该快照 |
| `PUT /api/config` | 需要 Cookie、`X-CSRF-Token`、`If-Match`；缺条件 428、冲突 409、无效配置 422 |
| `GET /api/config/revisions` | 仅返回修订号、时间与活动标记，不返回历史全文 |
| `POST /api/config/restore` | 接收 `{ "revision": 旧修订号, "expected_revision": 当前修订号 }`，校验历史配置并生成新修订 |
| `GET /api/decision-settings` | 已登录管理员查看 Jev/Luna 安全状态、可编辑连接及独立连接修订，不返回 Key |
| `PUT /api/decision-settings/{source}` | managed 管理会话、CSRF 及 expected_revision；分别保存 Jev/Luna 连接，不自动外发测试 |
| `POST /api/route-preview` | 已登录管理员试运行；仍须显式区分真实 Jev/Luna 分类与本地模拟，真实分类可能计费 |
| `GET /api/access` | managed 管理员查看服务商和虚拟 Key 安全摘要及独立修订；不返回 Key 或摘要散列 |
| `POST /api/providers` | 新增服务商；需要 expected_revision，不自动获取目录或测试 |
| `PUT /api/providers/{id}` / `DELETE /api/providers/{id}` | 更新/删除服务商；检查修订与引用，更换地址须新 Key 或显式清空 |
| `POST /api/providers/{id}/models` | 管理员显式读取该服务商模型目录，使用服务商 Key；不调用业务模型 |
| `POST /api/virtual-keys` | 新增虚拟 Key，返回完整 api_key 并私有保存以供管理员再次查看 |
| `POST /api/virtual-keys/{id}/reveal` | 管理员主动查看完整 api_key；需要 Cookie、CSRF 与同源检查，无出站、不修改修订；旧摘要 Key 返回 409 key_unavailable，不存在返回 404 |
| `PUT /api/virtual-keys/{id}` / `DELETE /api/virtual-keys/{id}` | 更新授权、停用或撤销；不返回完整 Key |

所有管理写操作均需要会话绑定的 CSRF token；跨站管理请求被拒绝。管理 API 与 `/v1/` 代理 API 均返回 `Cache-Control: no-store`，包括按 Key 生成的模型目录。前端仅在当前内存持有 CSRF token、配置修订、只写凭据草稿及刚生成或主动查看的虚拟 Key；隐藏、关闭编辑、切换 Key 或离开页面时清除完整值，不将密码、Key 或会话写入 localStorage/sessionStorage。多个窗口产生保存冲突时，需要显式重新读取配置，避免用过期编辑覆盖其他修改。

数据库保存原子、完整的配置快照。职责版本在历史中保持相同正文；失败保存不改变当前配置。恢复也须通过当前配置结构校验，并生成新修订；数据库损坏或结构不受支持时明确失败，不静默重建默认配置。重新启动会恢复活动配置；当前实现不提供在线数据库迁移。

配置快照会按修订变化重新读取。管理员会话和登录限速仍在进程内，因此当前受支持启动方式是单 worker、单实例；当前不支持分布式会话或跨实例限速；修订历史当前不自动删除。

## 服务商、映射与虚拟 Key

管理员可独立新增 OpenAI 全局模型映射，无需先配置服务商；使用业务接口前再配置服务商连接并生成虚拟 Key。服务商白名单多选，不选表示不额外限制；它不会给虚拟 Key 自动授权。管理员打开「编辑 Key 权限」或选中尚无白名单的连接时，编辑器读取这条连接的上游目录，只给实际匹配到的映射提供新绑定选项；读取失败可重试，不按全局映射猜测。已有绑定不会因读取失败被删除。有白名单时按配置的精确型号匹配。这不会在连接保存、客户端目录查询或业务请求时触发目录读取。

从上游批量添加时，已知 Gemini 思考等级后缀会在勾选前去重为基础模型名。保存后，映射的 `upstream` 使用基础名，`upstream_efforts` 仅保留本次清单返回的等级。服务商白名单仍应勾选实际接收的带后缀上游型号，而不是基础名。详见[模型目录与思考等级](model-catalog.md)。

`/api/config` 中的模型映射使用 `provider_type`（当前仅 `openai`），不再绑定 `provider_id`。`id` 是内部稳定引用，`name` 是客户端模型名称与公开请求 ID，`upstream` 是实际上游模型名。同一类型内客户端名称唯一，一条映射可用于所有同类型服务商。旧配置读取时默认 OpenAI 并丢弃服务商绑定，不自动写库；历史重复名称须在发布前人工解决，不能自动合并不同上游目标。managed 始终使用全局映射目标；历史 `upstream_overrides` 可原样读取或清空，但不生效，不允许新增或改写覆盖值；Demo 仍保留策略覆盖。

虚拟 Key 支持两种授权：

- 关闭自动优选：选择一个或多个服务商，并手动勾选其可用的同类型全局映射。
- 开启自动优选：选择服务商和一个路由策略；自动候选从策略动态派生，不另存副本；仍可额外勾选直连模型及其服务商。每个候选必须至少有一个该 Key 所选的同类型服务商通过白名单与状态校验，否则保存或请求明确失败，不静默减少策略范围。

策略变更会影响绑定 Key；配置保存与恢复都需重新检查现有引用，不能通过删除、禁用、恢复旧修订或修改映射绕过授权。Key 停用/撤销后拒绝新请求，已经发出的请求保持其原连接快照。

`connections-access.json` 和 `classifier-connections.json` 只存连接信息、SHA-256 摘要及随机密文引用；完整 API Key 通过 AES-256-GCM 加密保存于 `api-keys.sqlite3`，密钥存于独立的 `.keys/api-keys.master`。SQLite 表绑定凭据用途、连接身份和目标，替换引用或更改目标会导致认证失败。目录和文件采用 0700/0600。损坏或缺少主密钥时明确失败且不自动重建主密钥。修改连接配置先提交密文再发布引用，未被引用的密文会在后续保存时清理。

服务商 Key 留空保留，显式清空使该服务商失去可用凭据；更换地址时必须重新提供 Key 或明确清空，禁止重定向旧 Key。保存不发起外部测试。服务商变更立即用于后续请求，进行中请求使用旧快照。

创建或启用直接调用虚拟 Key 前，至少一个所选服务商须已启用并配置 Key。自动优选 Key 的每个策略候选仍须有已选、启用且配置 Key 的服务商通过白名单。后续停用服务商或清空凭据会使该连接立即不可用于新请求；不完整的自动策略不会继续分类或静默切换到其他候选。

## 业务连接与请求范围

`GET /v1/models` 必须通过有效虚拟 Key，按本地授权生成目录，不自动访问上游；不能把此目录视为真实上游模型能力已验收。对外请求 ID 和 `display_name` 均为客户端模型名，同一模型不因服务商数量增加而重复，`owned_by` 统一为 `auto-llm`；不返回服务商 ID、名称或地址。目录同时提供 Codex 的 `models` 元数据，按真实上游模型同步官方思考等级；自动优选公布候选共同等级。Codex 自定义服务商需要设置 `model_catalog_url`，更新、校验与验证方法见 [模型目录与思考等级](model-catalog.md)。

启用自动优选的 Key 额外看到请求 ID 与显示名称均为 `自动优选` 的入口；候选具体模型与绑定策略一致。`auto` 或任意策略 ID 不再作为 managed 自动入口；客户端若提交这些字符串，只按原始上游模型名处理，不触发或切换本服务策略。

`POST /v1/responses` 校验 Key 与请求后：直接请求可按完整 ID 指定服务商映射，也可提交上游模型名直通已选服务商；服务商白名单非空时只允许精确匹配项，白名单为空时允许任意上游模型名。新勾选的「模型 · 服务商」同时决定目录展示和该映射的出站连接，不能通过历史别名切换至未绑定的服务商；旧 `model_ids` 仅控制展示。`model="自动优选"` 使用该 Key 绑定策略，统一执行 Jev→备用分类器→最终默认（旧关键词规则不再生效），并再次校验候选范围。`policy` 不能扩大或切换绑定策略，`allowed_models` 只允许缩小本次范围。任何越权在业务出站前拒绝；未授权自动请求不得消耗分类额度。上游目录是否公开不再承担本服务虚拟 Key 的身份验证职责。

直接传入上游模型名时，若匹配已绑定映射（含 Gemini 思考等级）则只考虑所绑定的连接，然后按虚拟 Key 中服务商的保存顺序，选择首个已启用、配置 Key 且白名单允许该名称的服务商；出站后不切换或重放。客户端传入的任意模型名不写入运行记录，避免将敏感内容误存为模型元数据；已配置映射仍可记录安全的映射标识。

业务出站只使用选中服务商的地址和 Key，不发送客户端虚拟 Key、不使用 Jev/Luna 凭据。JSON 保留工具、图片、reasoning（包括 `reasoning.effort`）及其他业务字段，仅替换上游 `model` 并移除本服务 `policy`、`allowed_models` 扩展。对通过 Gemini 合并基础名发起的直接请求，`reasoning.effort` 由代理转换为上游已有的型号后缀，不重复转发此字段。模拟分类、故障注入等试验台字段不能用于正式业务请求。

新 managed 路径不再使用 `AUTO_LLM_UPSTREAM_BASE_URL` / `AUTO_LLM_POLICY_UPSTREAMS` 作为业务目标来源；遗留配置不会自动转成服务商，也不会自动读取或迁移旧 Key。仍保留以下传输设置：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS` | `120` | 非流式目录/业务请求总超时；流式仅限制打开请求至收到响应头，并独立限制每次下游发送。连接、写入及连接池等待也使用该值；大于 0 且不超过 600 秒 |
| `AUTO_LLM_STREAM_IDLE_TIMEOUT_SECONDS` | `300` | 流式响应体读取空闲超时；每次等待下一块上游数据单独计时，收到数据（含心跳、SSE 分片）后重新计时；必须为有限正数，不限制整段流的总时长 |
| `AUTO_LLM_STREAM_MAX_EVENT_BYTES` | `33554432`（32 MiB） | 单个 SSE 事件缓存上限，不限制整段流累计长度 |
| `AUTO_LLM_BACKGROUND_RESPONSE_TTL_SECONDS` | `604800`（7 天） | 后台 Responses 任务归属保留时长，覆盖 24 小时持续推理及事后轮询/取消 |
| `AUTO_LLM_SERVICE_ORIGINS` | 空 | 本服务其他 origin，以逗号分隔；禁止分类与业务连接指向自身 |

地址只允许 HTTP(S) 主机或固定 `/v1` 前缀，不接受 URL 内的用户信息、查询参数、片段及异常路径。非回环地址必须 HTTPS；HTTP 仅允许 localhost/回环 IP，用于受控本地测试。请求当前 origin 自动禁止，其他别名必须显式配置；不通过 DNS 识别同源别名。

成功响应的顶层 `model` 还原为客户端请求 ID；响应 ID、输出和 usage 等业务字段保留，不修改工具内部模型字段。上游错误使用固定安全说明，保留合适的状态码及验证后的 `Retry-After` / `X-Request-ID`，不回显原上游错误正文、Cookie、凭据或任意响应头。不跟随重定向，不因业务失败重新分类、换服务商或重放。

仍拒绝非 `null` 的 `previous_response_id` / `conversation` 等服务端会话续接；**已支持 Responses 后台任务（`background: true`）与 GPT-6.3 Astra 持续推理**：

- **创建后台任务**：`POST /v1/responses` 接受 `background: true`（流式或非流式）及 `background_options`（`completion_window`: `soonest` / `2h` / `8h`、`continuation_id`），以及持续推理字段 `reasoning.experimental.persistent`（如 `deadline: "24h"`）、`tools: [{"type": "clock"}]` 与 Codex 持续推理线协议 `reasoning.effort: "disabled"`。非流式创建支持返回 `queued` / `in_progress` 及终态；流式创建在转发 `response.created` 等首个携带 `response.id` 的事件前即持久化归属，支持 `keepalive` 心跳且客户端断连后上游任务继续运行。
- **后台任务生命周期端点**：
  - `GET /v1/responses/{response_id}`：轮询状态或携带 `stream=true`（及可选 `starting_after` 游标、`include`、`include_obfuscation`）续接 SSE 流；
  - `POST /v1/responses/{response_id}/cancel`：取消进行中的后台任务；
  - `DELETE /v1/responses/{response_id}`：删除上游响应并标记本地归属已删除；
  - `GET /v1/responses/{response_id}/input_items`：查询输入项列表（支持 `after` / `before` / `include` / `limit` / `order`）。
- **归属隔离与持久化**：后台任务归属持久化在 `var/continuations.sqlite3`（schema v2 `background_responses` 表，默认保留 7 天，不存提示词或明文密钥），按 `(virtual_key_id, key_digest, response_id)` 严格隔离；跨 Key 访问返回 404，原服务商撤权或停用返回 403，连接变化返回 409。首次观察到终态时幂等完成额度自动结算、使用统计回填（含小时聚合修正）与自动优选工具续轮归属提交，重复轮询不重复扣费。

自动优选支持携带完整无状态上下文的工具续轮：首轮按策略分类，上游完成响应后按工具 `call_id` 保存路由归属；后续 `function_call_output` / `custom_tool_call_output` 沿用同一模型和服务商，不再次分类。当前 Key 授权、候选范围、策略和连接均重新校验，归属不明、上下文变化或过期返回 409，授权撤销返回 403，不切换服务商。归属按虚拟 Key 与客户端 `session_id`（如有）隔离，只保留摘要及路由 ID，不存提示词、图片、工具参数或结果；managed 使用独立 SQLite WAL 库 `var/continuations.sqlite3`，默认闲置 6 小时过期，续轮成功解析时续期；不按数量淘汰未过期记录。完成响应先提交归属，再把成功终止事件交给客户端；提交失败返回安全错误 `continuation_storage`。未收到上游完成响应的中断、取消或失败不会提交新归属。重启后可以恢复已提交且未过期的归属，但正在传输的 HTTP 流仍会断开；首度从内存版升级无法恢复旧进程中尚未持久化的归属。

普通自动优选续聊需由客户端在 `input` 中发送相关的无状态对话上下文。分类器只接收当前 user 指令和最近完整的 user/assistant 文本（含 Codex 助手的 `output_text`），不发送 system、developer、tool 消息或图片。默认软预算为 **16,384 token**：本地按 Jev 估算最终序列化的任务、分类指令和等级职责，并留出封装余量。这不是上游精确计费数，也不是业务请求的长度上限。可通过 `AUTO_LLM_CLASSIFIER_CONTEXT_TOKENS` 调整，见[容量参数](capacity.md)。

选路时优先保留当前指令和最近一条相关角色的文本，再往前补完整消息，并标记是否省略更早历史。如果连这个最小上下文都放不下，则跳过 Jev/Luna，优先选择本次策略和授权范围内客户端名称为 `sol` 的映射，否则选择策略的最终默认模型；两者都不在本次允许范围则返回 403，不任意改选。管理端运行记录的来源为「长上下文兜底」。无论哪条路径，业务 `input` 均原样转发；后续工具结果仍固定原模型和连接，新用户任务则重新判断。真正缺少历史的已识别续聊指令仍返回 409 `missing_context`。

此能力不提供服务端对话存储。图片字段可透传，但不代表真实生图已验收。HTTP 客户端断开会取消正在进行的同步分类/业务请求；对于已登记 `response_id` 的流式后台任务，客户端断开仅关闭代理流连接，不影响上游后台任务继续执行，客户端可随后通过 `GET /v1/responses/{response_id}` 轮询或 `stream=true&starting_after=...` 续接。

自动优选先按策略选择映射，再按虚拟 Key 保存的服务商顺序选择首个可用连接。直接请求客户端模型名时也由服务端按同样顺序选择。只考虑该 Key 已授权、类型匹配、启用、配置了 Key 且白名单允许的服务商；客户端 `allowed_models` 使用客户端模型名缩小模型范围；旧映射 ID 仍兼容输入。历史带服务商前缀的模型 ID 及 `allowed_models` 项仅保留输入兼容，仍绑定原连接、不会回退为任意上游模型名，也不再出现在目录或新生成配置中。一个服务商不可用时，若其他已选服务商仍覆盖全部策略候选，则自动优选仍可用；任一候选无可用连接时拒绝自动请求。业务出站后不因错误切换服务商、重试或重放。

工具续轮仍按内部服务商和映射归属固定连接，已有持久化归属无需迁移。即使客户端模型名不变，原连接被撤权、停用或改变后也会明确拒绝续轮，不切换到其他服务商。客户端模型名不会扩大 Key 权限；目录勾选与直接请求权限的既有区别继续保留。

业务并发、限时队列、分阶段超时与流式单事件限额继续适用，参数见 [容量与持久化](capacity.md)。请求体和非流式 JSON 响应仍整体保存在内存；尚未完成大载荷、高并发或生产容量验收。

## 旧配置切换步骤

以下步骤供迁移旧配置时参考；现有部署已配置服务商和虚拟 Key。

1. 按授权范围备份普通配置库与私有文件，保留目录 0700/文件 0600；发布快照不携带这些文件。
2. 管理员新建服务商，显式录入该目标的真实 Key；旧环境中的业务目标和客户端 Key 不自动迁移。
3. 按厂商类型配置全局映射的显示名称和真实模型；检查同类型重名、历史策略覆盖不再生效的影响、服务商白名单、策略候选和最终默认。映射改动会影响引用它的全部 Key 与同类型连接。
4. 生成虚拟 Key，选择服务商和具体模型，或启用自动优选并绑定策略；在创建时安全保存完整 Key，或在虚拟 Key 列表选择该项后点击“查看 API Key”；隐藏或离开页面会清除浏览器内存中的完整值。旧摘要 Key 会显示无法还原提示，仍可正常鉴权。
5. 单独授权后用非敏感请求验证真实服务商和 Codex，更新客户端凭据及模型名称；真实流量切换与部署另行执行。

本轮已更新部署快照，未修改真实凭据或生产配置正文。回退到旧代码会恢复旧的 Key 透传语义并忽略新授权文件，不能让虚拟 Key 进入旧版业务入口；回退前必须同时核对客户端凭据、配置结构和服务商目标，不只切换代码。

## Responses 流式范围（S5 第一增量）

事件格式参考 [OpenAI Responses streaming events](https://developers.openai.com/api/reference/resources/responses/streaming-events)；下面描述本服务当前实现边界，官方协议文档不等于实际兼容验收。

受保护模式接受 `stream=true`，完成虚拟 Key、范围检查和必要分类后，只发起一次上游业务请求。响应类型为 `text/event-stream`，逐个 SSE 事件转发，不等待整段响应结束。仅默认 Demo 仍拒绝流式请求。

事件保留 SSE `event`、`id`、`retry` 及数据中的 `sequence_number`、输出项 ID、工具参数增量、图片增量和未知业务字段。JSON 事件会重新编码，因此保证字段语义保留，不保证原字节或换行排版不变；仅 Responses 对象的 `model` 还原为客户端请求名称，不改工具内部模型字段。工具、图片和 reasoning 字段的离线保留不等于相应上游能力已真实验收，也不表示自动路由支持工具续轮。

上游 HTTP 错误或错误响应类型在向客户端开始 SSE 前返回安全 JSON 错误。SSE 开始后不能更改 HTTP 状态；上游中断、超时、无合法终止事件、无效 JSON/UTF-8 或事件过大时发送固定安全 `error` 事件并关闭。上游的错误事件与响应对象内 `error` 也使用安全说明，不回显原始错误正文；`error` 和 `response.failed` 帧还会移除自由错误扩展和注释，仅保留安全控制字段及所需响应结构。不会把断流标记为 `response.completed`，不会换模型、重试或重放；客户端需检查终止/错误事件，不能仅凭 HTTP 200 判断成功。

合法终止事件收到后即关闭上游。保留事件 ID 不代表支持 `Last-Event-ID` 恢复或断点重放；带非空 `Last-Event-ID` 的流式请求会被拒绝，当前不会自动重连。请求的并发名额从打开上游到关闭流始终占用，客户端断开或取消时释放。

流式超时参考 [Codex 官方配置](https://developers.openai.com/codex/config-reference/) 的 SSE 空闲超时原则及默认 300000 毫秒（2026-11-16 核对），不复制其客户端重试策略：代理层不自动重放业务请求。连接至响应头仍有默认 120 秒总预算；响应头通过后，等待第一块及后续每块响应体数据的空闲预算均为默认 300 秒。心跳和未完成的 SSE 分片也算上游活动；持续有数据的流超过 120 秒或 300 秒仍可继续，不设整段流总时长上限。单事件大小限制仍有效，仅有心跳的长连接仍占用并发名额，需结合队列与客户端取消管理资源。

下游背压独立处理：每次发送响应头或数据到客户端最多等待 `AUTO_LLM_UPSTREAM_TIMEOUT_SECONDS`（默认 120 秒），不累计整段流时间，也不消耗上游读取空闲预算。阻塞发送到期后关闭连接并记录 `downstream_timeout`；上游空闲超时使用 `timeout`，尽力发送安全错误事件，不保证已断开的客户端能收到。

单事件默认最多缓存 32 MiB，并通过 `AUTO_LLM_STREAM_MAX_EVENT_BYTES` 调整。图片增量和最终完整响应均可能成为大事件，超过配置上限时明确报错，不截断图片或工具参数继续伪装成功；调整上限会增加单连接内存需求。未验证大图片、高并发、长流的生产容量，也未改动反向代理部署配置。

## 离线验证

```bash
.venv/bin/python -m unittest discover -s backend -p 'test_*.py' -v
npm run build --prefix web
```

测试使用合成密码、合成服务商凭据/虚拟 Key、临时 SQLite 和私有临时文件，不修改真实密钥或数据库，也不调用真实 Jev、Luna 或业务上游。覆盖管理登录、CSRF/同源、修订冲突、私有存储、Key 生成、管理员查看、旧摘要兼容与撤销、服务商/模型授权隔离、策略联动和业务字段保留；流式继续验证首事件提前送达、工具/图片增量、错误与取消。实际运行结果由本轮交付记录报告，不把测试文件存在当作执行通过。真实业务授权和客户端兼容仍依赖后续验收。

## S6 运行记录与评估

管理员可查看受保护的运行记录，分别检查 Jev/Luna 配置或显式测试连接。保留策略、接口权限及分类评估边界见 [S6 指南](observability.md)。记录只在进程内存保留，真实分类质量和计费尚未验收。

## 网页录入决策模型连接

managed 管理员可在“决策模型设置”编辑 Jev/Luna 的 HTTPS 地址、模型、超时及 Luna JSON mode，并分别保存。API Key 是只写字段，GET 和保存响应均不返回；留空保留已配置的 Key，显式勾选清空会使该连接失去凭据，不会从原环境自动恢复。修改已有连接的实际目标（含路径）必须重新提供 Key 或显式清空。保存不会触发连接测试或计费，测试仍需另行显式操作。

分类连接元数据默认位于配置库同目录的 `classifier-connections.json`，可用 `AUTO_LLM_CLASSIFIER_CONNECTIONS_FILE` 指定。目录为 0700，文件及锁为 0600；JSON 不含 API Key 明文，Key 由引用指向独立加密 SQLite 密钥库。managed 首次录入通过网页保存，缺少连接时显示未配置；环境中的明文分类 Key 不作为受保护模式的回退来源。

连接文件采用原子替换和独立修订号。旧版本提交返回 409，页面保留草稿，须明确重新读取再提交；不会静默覆盖。文件损坏或权限不安全时明确拒绝，不退回旧环境继续发送。新保存只影响后续请求；已开始的请求继续使用原 Jev/Luna 连接快照，更新前后共享 Luna 并发限制。保存成功立即生效，无需重启。

配置地址不得包含凭据、查询参数、片段或控制字符，不能指向服务自身 origin；Luna 不能使用 auto 或策略别名。服务的 DNS 别名仍需维护在 AUTO_LLM_SERVICE_ORIGINS。业务连接与服务商 Key 不属于这份分类配置，保存在独立 access 私有文件；客户端使用虚拟 Key，两条凭据链保持独立。

## 自定义证书与 TLS 信任

Jev、Luna 及业务 HTTP/流式连接显式使用 Python/OpenSSL 的操作系统默认信任库，包含已安装的私有 CA；不再依赖 httpx 默认的独立 certifi 包。证书链和主机名校验始终启用，仍使用 trust_env=false 禁用环境 HTTP 代理，也不跟随重定向。操作系统默认信任路径可由部署环境的 SSL_CERT_FILE / SSL_CERT_DIR 指定，不接受浏览器上传 CA 或关闭校验。

若证书不被信任、过期或主机名不匹配，接口返回安全错误码 tls_certificate；一般连接失败仍为 network，TLS 信任库自身无法加载为 invalid_configuration。错误不回显密钥、请求内容或原始上游异常。

## API Key 加密、查看与回退

2026-11-14 用户明确要求所有 API Key（业务服务商、虚拟、Jev、Luna）存入数据库并加密。运行数据库路径为 `var/api-keys.sqlite3`，算法为 AES-256-GCM。独立主密钥 `var/.keys/api-keys.master` 不进发布快照，也不存入数据库；请将数据库和主密钥纳入同一受控备份方案，并能从备份恢复两者。缺少主密钥时服务拒绝启动/读取，不生成新密钥替代旧密钥。

虚拟 Key 的完整值仅在创建与管理员主动查看时通过受 CSRF/同源保护的接口返回（`Cache-Control: no-store`）；浏览器只在内存短暂保留。创建后的鉴权依据 SHA-256 摘要，普通列表和配置不返回完整值。历史虚拟 Key 只有摘要，无法逆向恢复，仍可继续鉴权，管理员可另建 Key。服务商和分类 API Key 仍为只写字段，管理读取接口不返回明文；密文对 Key 所属记录、用途和连接目标进行绑定。

升级后的连接 JSON 格式不兼容旧运行版本；不要将旧代码与新的密钥库同时运行。已部署的恢复归档采用独立主密钥，历史备份文件由可恢复归档引用替代。显式恢复会在新建目录写出原文件的明文副本，需先确认目标位置的访问权限。真实模型请求不会由迁移或发布触发。
