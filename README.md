# Auto LLM

轻量级大模型自动路由服务，目标是供 Codex CLI、Codex 桌面端及 OpenAI 兼容客户端使用，替代 LiteLLM + Jev 组合。

**当前阶段：Demo 与受保护模式并存；多服务商、动态模型映射和虚拟 API Key 已于 2026-11-14 发布，真实业务上游和 Codex 客户端兼容尚未验收。** 后端为 Python 3 + FastAPI，前端为 React + Vite + TypeScript。厂商类型全局映射变更已于 2026-11-14 02:08（北京时间）发布。详细目标见 [docs/requirements.md](docs/requirements.md)，当前 Demo 边界见 [docs/demo.md](docs/demo.md)。

交付顺序、任务清单和验收标准见 [开发计划](docs/development-plan.md)。2026-11-14 新需求将 managed 业务身份改为本服务生成的虚拟 Key：管理员配置多个 OpenAI 类型服务商、只写录入各自 Key，模型映射按厂商类型全局生效；虚拟 Key 选择可用服务商与目录展示模型，或绑定策略启用“自动优选”。直接请求以服务商白名单为准，模型勾选不限制客户端直接提交上游模型名。原 Jev→备用分类器→最终默认决策链、独立管理登录、配置修订及流式/非流式代理继续保留。验证使用模拟上游和合成凭据，不能据此宣称真实授权或完整 Codex 兼容。

## 当前部署

已部署快照的管理入口 <https://auto-llm.ddww.tech/> 使用独立管理员登录的 managed 模式，由用户级 `auto-llm.service` 运行；原 `10.188.0.98:8000` 保留为内网反向代理后端。临时管理员密码仅保存在本机 `var/bootstrap-admin.txt`（权限 600）。本次发布保留现有管理员和 Jev/Luna 连接；业务服务商与虚拟 Key 尚待管理员配置。发布目录、验证结果和限制见 [部署说明](docs/deployment.md)。工作区改动仍需显式发布才会上线；本轮未修改真实凭据。

## 一键启动

需要 Python 3.11+（含 venv）与 Node.js 18+、npm。首次启动安装依赖，随后构建并运行：

```bash
./scripts/demo.sh
```

脚本默认选择第一条内网 IPv4 地址并打印访问链接，当前线上服务已占用 8000，开发时应使用独立端口，例如 `DEMO_HOST=127.0.0.1 DEMO_PORT=8010 ./scripts/demo.sh`。用 Ctrl+C 停止。默认 Demo 模式没有鉴权，同一网络中能访问该地址的设备均可修改演示配置、触发 Jev 调用；请仅在可信内网使用，勿暴露到公网。服务不注册系统服务，不修改或迁移其他服务。

## 管理功能与 Demo

- managed 管理员可配置多个 OpenAI 服务商，主动获取模型目录并设置多选白名单；空白名单表示服务商层不额外限制。API Key 只写，保存不自动测试。
- 模型映射按 OpenAI 类型 Tab 管理，可新增、编辑和删除；每条映射配置客户端名称及真实上游模型，对所有同类型服务商生效，无需选择服务商；同类型客户端名称唯一。
- 生成虚拟 Key 时多选服务商和目录展示模型（可为空），或勾选自动优选并绑定策略。未展示的模型仍可按上游名称请求，服务商白名单非空时精确匹配，为空时不额外限制；新生成的完整 Key 支持管理员主动查看与复制，支持停用和撤销；旧摘要 Key 无法还原。多服务商目录提供带服务商名称的显示字段，真实客户端呈现尚待验收。
- Demo 试验台仍可选择内部 `auto/astra/sol/terra/luna`，查看目标模型、上游别名、决策步骤和实际决策总耗时；managed 客户端自动入口改为 `自动优选`。
- 策略管理预置开发（Astra / Sol / Terra / Luna）和 Hermes（Sol / Terra / Luna）两套策略，可复制新建、编辑、删除、设为默认；分类映射与上游别名按 LiteLLM 配置导入。
- 按策略配置候选范围、分类映射和最终默认；managed 模型通过厂商类型全局映射确定真实目标，不再另设策略级上游覆盖。所有策略共用版本化等级职责，两套初始最终默认均为 Sol。
- 模拟 Jev 超时、备用分类失败/无效输出、分类恢复与最终默认。
- 自动优选统一走 Jev→备用分类器→最终默认分类链；查看来源、耗时、安全错误码与回退模型。真实分类可能计费，不调用业务模型。
- 显式提供上一任务后输入“继续”；限制本次演示模型范围，验证最终默认无权限时拒绝。

Demo 从服务端 `.env` 或同名进程环境变量读取 Jev 的 API Key 和地址（进程环境变量优先）；managed 模式要求 API Key 只来自加密密钥库，不接受环境中的明文 API Key。支持 TypeSafe 主机地址、`/v1` 地址或完整 `/v1/systemone` 端点。默认模型 `jev-latest`，可通过 `typeai_model` 指定；默认超时 6 秒，可通过 `typeai_timeout_seconds` 调整（大于 0 且不超过 120 秒）。修改环境后重启生效；managed 模式还可在“决策模型设置”中保存独立连接覆盖，后续请求立即使用。

配置 Jev 后，`auto` 请求会发送当前任务文本到 TypeSafe，使用 Choice 进行真实决策。试验台“上下文与模型范围”可勾选“仅模拟分类”以避免外部调用。密钥不返回前端；managed 管理员可以录入连接并保存。Key 留空保留原值，修改已有地址必须重新提供 Key 或显式清空，不能把原 Key 重定向到新地址。旧的 `fallback.jev_base_url` 仅为演示配置字段，不参与真实 Jev 请求。

真实 Jev 失败或未配置时，会尝试独立服务端配置的 Luna 普通大模型；Luna 输出任务等级，再由当前策略映射业务模型。Demo 的 Luna 默认连接从独立 `AUTO_LLM_LUNA_*` 进程环境读取；managed 的连接与 Key 使用网页配置和加密密钥库，密钥不返回网页，也不使用虚拟 Key 或业务服务商 Key；分类总预算和服务自身地址保护可配置。两级都失败时按策略使用最终默认。故障演练会自动切换为仅模拟分类。具体环境变量、取消行为和地址边界见 [Demo 范围](docs/demo.md)。

Demo 业务上游与 Responses 返回保持模拟；Demo 内存配置重启后恢复初始值。受保护模式有独立管理登录、配置持久化和流式/非流式业务 HTTP 代理；managed 验证本地虚拟 Key 权限后，使用对应服务商 Key 出站；不能将离线验证视为生产代理验收。

## 受保护配置模式

默认仍是无鉴权 Demo。设置 `AUTO_LLM_MODE=managed` 并提供管理员密码哈希，使用独立管理会话和 SQLite 非敏感配置修订。业务客户端使用虚拟 API Key，服务商地址和 Key 由管理员配置。虚拟 Key 关闭自动优选时手选目录展示模型，开启后自动候选与绑定策略一致；`GET /v1/models` 按本地展示配置生成，不自动查询上游。直接请求不依赖是否列出该模型，以所选服务商和白名单为准。

服务商和 Jev/Luna 配置文件只保存地址及 SQLite 密文引用；全部 API Key 的 AES-256-GCM 密文保存在 `var/api-keys.sqlite3`，主密钥单独保存在 `var/.keys/api-keys.master`（两者均为 0600）。管理 API 创建/查看虚拟 Key 时才把完整值短暂返回受保护浏览器。旧虚拟 Key 只有摘要，继续有效但无法查看。独立加密归档包含旧明文备份，恢复步骤见 [部署与凭据归档](docs/deployment.md)。

具体模型请求 ID 为 `provider_id--mapping.id`，自动入口为 `自动优选`；managed 不再接受旧 `auto`/任意策略别名，也不以旧 `AUTO_LLM_UPSTREAM_BASE_URL` / `AUTO_LLM_POLICY_UPSTREAMS` 配置作为业务目标来源。历史映射默认按 OpenAI 类型读取，不保留旧服务商绑定；类型内重名需先人工解决，不自动迁移凭据。流式请求按 SSE 事件转发；后台任务、有状态续接和自动路由工具续轮仍拒绝。API、操作步骤及回退边界见 [受保护模式](docs/managed.md)。

## 运行记录与分类评估

S6 已增加管理员运行记录、Jev/Luna 独立配置检查与显式连接测试，以及分类评估 CLI。记录只保存安全路由元数据，默认在内存保留 24 小时、最多 1000 条，重启清空。初始 20 条样本为待人工复核草案；真实准确率、用量和费用尚未测量。见 [运行记录指南](docs/observability.md) 和 [评估指南](docs/evaluation.md)。

## 使用统计

managed 新增持久化请求账本：按虚拟 Key 名称查看模型、端点、来源、Token/缓存、耗时、吞吐量及安全错误摘要。支持筛选、分页、列设置和显式同步 OpenAI 官方价格；费用仅为估算，未知数据不计为零。详见 [使用统计指南](docs/usage-statistics.md)。

## 开发与验证

```bash
# 本地独立端口，访问后端提供的前端构建；避免占用线上 8000
npm run build --prefix web
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8010

# 验证
.venv/bin/pip install -r backend/requirements-dev.txt
.venv/bin/python -m unittest discover -s backend -p 'test_*.py' -v
npm run build --prefix web
```

如需 Vite 热更新，先核对 `web/vite.config.ts` 默认指向 8000 的代理，确保开发请求指向独立测试后端。上述命令不读取 `.env.managed` 或迁移线上配置。

`/api/route-preview` 仍支持管理员选择策略、模型及本次缩小范围；managed `/v1/responses` 的自动策略由虚拟 Key 绑定，客户端扩展不能扩大服务商或白名单范围。`/v1/models` 返回勾选展示的映射，或策略候选和已启用的“自动优选”；目录展示不代表调用权限或真实服务商能力已验收。

新增管理接口：`GET /api/access`、`POST /api/providers`、`PUT/DELETE /api/providers/{id}`、`POST /api/providers/{id}/models`、`POST /api/virtual-keys` 和 `PUT/DELETE /api/virtual-keys/{id}`。这些接口仅供 managed 管理员使用，写操作检查 CSRF 和修订。原 `/api/config`、`/api/decision-settings`、试验台及 `/v1/` 接口继续保留；默认 Demo 中 `/v1/responses` 仍仅返回非流式模拟业务文本，可能触发真实分类。

分类等级不随可用模型改变：等级映射命中无权限目标时返回 403，不暗中降级。直接请求和最终默认显示“不经分类”；路由记录包含职责版本、安全错误码和逐次分类耗时。`backend/luna.py` 通过独立服务端环境配置参与分类；真实 Jev 正常分类已通过四档 Codex 样例验证；Jev 故障后切换 Luna 的真实链路及整体客户端兼容性仍未全面验收。

可重复运行的 [Codex 自动优选实例](examples/codex-auto-selection/README.md) 使用同一虚拟 Key 和自动入口测试四类任务，不强制具体模型。2026-11-15 已由真实 Jev 分别选中 Luna、Terra、Sol、Astra，16 次业务请求均成功；详见 [定向实测结果](examples/codex-auto-selection/RESULTS.md)。

managed 工具续轮归属已使用独立 SQLite WAL 库持久化；使用统计支持批量写入与小时聚合，业务和分类连接复用并带可配置限时队列。当前单机方案不引入 Redis，保留期限默认关闭。见 [容量与持久化](docs/capacity.md)。
