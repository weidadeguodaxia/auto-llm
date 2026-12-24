# Auto LLM

版本变更见 [更新记录](CHANGELOG.md)。

Auto LLM 是轻量级的大模型自动路由服务，提供 OpenAI 兼容的模型目录与 Responses 接口，以及 Web 管理界面。后端使用 Python、FastAPI，前端使用 React、Vite 和 TypeScript。

服务支持多个 OpenAI 类型上游、全局模型映射、虚拟 API Key 和按策略自动选模。自动优选使用 Jev 判断任务等级，失败后尝试备用分类器，两者均不可用时使用策略配置的最终默认模型。管理员、客户端虚拟 Key、上游 Key 和分类器 Key 各自独立。

## 当前部署与启动

现有服务的管理入口为 <https://auto-llm.ddww.tech/>，由用户级 systemd 服务 `auto-llm.service` 管理，运行 `.deploy/current` 发布快照。查看状态和日志：

```bash
systemctl --user status auto-llm.service
journalctl --user -u auto-llm.service -n 100 --no-pager
```

服务可通过 `systemctl --user start auto-llm.service` 启动，停止或重启时分别将 `start` 改为 `stop` 或 `restart`。工作区修改不会自动进入发布快照；首次安装、HTTPS 和快照部署见 [部署指南](docs/deployment.md)，不备份、不降级的在线更新与顺序数据库迁移见 [更新指南](docs/updates.md)。历次上线证据见 [部署历史](docs/deployment-history.md)，服务单元见 [deploy/auto-llm.service](deploy/auto-llm.service)。

### 新环境手动启动

需要 Python 3.11+、与前端锁文件兼容的 Node.js（建议使用仍受维护的 LTS）和 npm。在项目根目录安装依赖并构建前端：

```bash
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
npm ci --prefix web
npm run build --prefix web
```

生成管理员密码哈希并启动管理模式；密码由终端隐藏输入，哈希仅保存在当前 shell 环境中：

```bash
export AUTO_LLM_ADMIN_PASSWORD_HASH="$(.venv/bin/python -c 'from getpass import getpass; from backend.security import make_password_hash; print(make_password_hash(getpass("管理员密码：")))')"
export AUTO_LLM_MODE=managed
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

管理 Cookie 默认要求 HTTPS，部署时应使用 HTTPS 反向代理并仅信任实际代理地址；仅本机 HTTP 测试时可在启动前设置 `AUTO_LLM_COOKIE_SECURE=false`。已有服务占用 8000 时，本地开发请改用独立端口。**必须显式设置 `AUTO_LLM_MODE=managed`：代码未设置模式时仍会进入无鉴权、业务响应模拟的旧模式，不能用于正式服务。** 管理员哈希缺失或无效时管理接口不可用。

管理模式的数据库默认存放在项目 `var/`。服务商、虚拟 Key 和分类器 Key 使用 AES-256-GCM 加密存储于 `var/api-keys.sqlite3`，主密钥独立保存在 `var/.keys/api-keys.master`；备份时需保护并同时保留两者。配置变量、凭据边界和代理部署注意事项见 [管理与业务代理](docs/managed.md)。

## 使用服务

虚拟 Key 支持独立的 5 小时和 7 天美元额度。升级后先同步官方费率，再由管理员启用；操作见[套餐与额度](docs/quota.md)。

1. 管理员登录 Web，配置上游服务商及其 API Key；服务商白名单为空时不额外限制模型。保存连接不会自动发起测试。
2. 在厂商类型下配置客户端模型名称与上游模型名称的映射；同类型服务商共享映射。
3. 配置路由策略、任务等级职责和 Jev/备用分类器连接。连接测试及真实分类可能产生上游费用，须显式触发。
4. 创建虚拟 API Key，选择允许的服务商与目录展示模型；需要自动选模时启用“自动优选”并绑定策略。新 Key 可由管理员主动查看；旧摘要 Key 继续有效但无法还原明文。
5. 客户端使用该虚拟 Key 访问 `/v1/models` 和 `/v1/responses`。具体模型使用目录中的客户端模型名；自动入口为 `自动优选`。客户端只面对 AutoLLM，上游连接由服务端选择。

在「编辑 Key 权限」中勾选「模型 · 服务商」会同时保存目录项和该模型的出站连接。相同模型只展示一次；未显式绑定的模型仍按已选服务商顺序和白名单路由。自动优选 Key 也能额外展示直连模型，不会改变策略候选。自动优选受绑定策略候选和已授权服务商共同限制，不会因客户端参数扩大权限。服务支持流式与非流式 Responses，并透传工具、图片和 reasoning 等字段。无状态工具续轮沿用原模型和服务商并持久化授权归属；普通自动优选续聊由客户端携带上下文供分类器理解，不锁定上一轮模型；后台任务、`previous_response_id` 和 `conversation` 尚不支持。详细规则见 [管理与业务代理](docs/managed.md) 和 [模型目录](docs/model-catalog.md)。

运行记录提供安全的分类来源、结果、耗时和失败原因；使用统计按虚拟 Key 记录请求、用量和估算费用。参见 [运行记录](docs/observability.md)、[使用统计](docs/usage-statistics.md) 和 [容量与持久化](docs/capacity.md)。

管理员可在「API 设置」生成专用 Token。外部系统通过[虚拟 Key 集成 API](docs/integration-api.md)查询列表、使用统计和套餐额度，或重置额度；另行授予凭证管理权限后，还可查询可选服务商及兼容的路由策略、创建虚拟 Key、更新凭证和更换套餐。按 ID 读取已有虚拟 Key 明文须单独授权，默认关闭。

2026-11-15 使用 Codex CLI 0.164.0 完成真实 Jev 四档定向选模及业务调用，也验证了自动优选的工具续轮；具体条件见 [可复跑实例](examples/codex-auto-selection/README.md) 和 [实测结果](examples/codex-auto-selection/RESULTS.md)。这些定向结果不代表所有上游、图片生成、故障回退或客户端场景均已验收。

Codex 用 API Key 生图后只显示“已完成”？见[在聊天正文显示原图](docs/codex-image-delivery.md)，需在 Codex 执行主机启用一次。

Codex Desktop 模型选择器为空时，按 [分层诊断说明](docs/codex-desktop-diagnostics.md) 采样并生成脱敏报告。后端 `model/list` 能解析目录不等于桌面过滤正确；当前使用说明和相关已验证条件见 [管理与业务代理](docs/managed.md) 及 [部署历史](docs/deployment-history.md)。

## 开发与验证

```bash
.venv/bin/pip install -r backend/requirements-dev.txt
.venv/bin/python -m unittest discover -s backend -p 'test_*.py' -v
npm run build --prefix web
```

使用隔离配置和独立端口开发，避免连接或修改现有服务数据。Vite 热更新前应检查 `web/vite.config.ts` 的代理目标。产品边界和未完成事项分别见 [需求文档](docs/requirements.md) 和 [开发计划](docs/development-plan.md)。
