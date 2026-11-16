# 部署指南

适用于 Linux、用户级 systemd、单机单 Uvicorn worker 的 **managed 模式**。本文说明首次安装及快照部署；0.3.0 起在线更新采用不备份、不降级的向前迁移机制，详见 [更新指南](updates.md)。完成部署不代表已完成真实模型或容量验收。历次上线证据移至 [部署历史](deployment-history.md)。

## 1. 部署结构与安全边界

源码仓库：`https://gitea.ddww.tech/guoyi/auto-llm.git`。以下示例使用 `/opt/lion/auto-llm`，换机器时须同时修改环境文件、服务单元和数据路径；不要直接照搬本机 IP。

```text
/opt/lion/auto-llm/
├── .venv/                    # 独立更新器运行环境，不随主服务更新
├── .env.managed              # 管理模式、管理员哈希、绝对数据路径，0600
├── var/                      # 持久化数据，0700，不属于发布快照
│   ├── config.sqlite3        # 策略、映射及修订
│   ├── connections-access.json
│   ├── classifier-connections.json
│   ├── api-keys.sqlite3      # API Key 密文
│   ├── .keys/api-keys.master # 独立主密钥，0600
│   ├── usage.sqlite3         # 使用明细、价格与小时聚合
│   └── continuations.sqlite3 # 工具续轮归属；各库单独记录迁移历史
└── .deploy/
    ├── releases/<版本>/      # backend、evals、web/dist、校验清单及该版本 .venv
    ├── updater/             # 独立更新器和固定启动脚本
    ├── updates/             # 任务状态、锁及维护标记
    └── current -> releases/<运行版本>
```

- `.env*`、`var/`、`.deploy/`、`.demo/`、`.venv/`、依赖目录与构建产物均不提交 Git。**仓库不是生产数据备份。**
- 必须设置 `AUTO_LLM_MODE=managed`。省略时进入旧 Demo 模式，不能暴露为正式入口。
- 数据路径必须位于快照外，并使用绝对路径；否则切换快照可能生成空库，看起来像配置丢失。
- 新安装通过网页录入服务商和分类器 Key；不要在环境中设置 `typeai_api_key` 或 `AUTO_LLM_LUNA_API_KEY`。managed 检测到环境中的明文分类 Key 会拒绝启动。不要复制旧 `.env` 到新快照。
- 管理员密码哈希不等于业务 Key。客户端只使用虚拟 Key，不得给客户端分发服务商 Key、分类器 Key 或主密钥。
- 新空目录由服务按需创建密钥库；已有密文库缺失主密钥时应恢复匹配备份，不能删除密文库或生成替代密钥绕过错误。

## 2. 安装依赖与离线验证

准备 Python 3.11+、与 `web/package-lock.json` 所锁定 Vite 兼容的 Node.js（建议使用仍受维护的 LTS）、npm、Git、systemd 及系统 CA 证书。使用专用普通用户运行服务。

```bash
git clone https://gitea.ddww.tech/guoyi/auto-llm.git /opt/lion/auto-llm
cd /opt/lion/auto-llm
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements-dev.txt
.venv/bin/python -m unittest discover -s backend -p 'test_*.py'
npm ci --prefix web
npm run build --prefix web
```

已有工作区不要重复 clone，也不要用 `git reset --hard` 覆盖未提交修改。生产主机若不运行测试，可只安装 `backend/requirements.txt`；离线测试应在构建环境完成。开发依赖范围见 requirements.txt；发布使用 backend/requirements.lock 完整锁定运行依赖和签名 wheelhouse。每个发布快照拥有独立 `.venv`，不要原地更改运行中的依赖。

默认测试使用合成凭据和模拟上游。Codex 目录解析的两项可选测试需要 `AUTO_LLM_TEST_CODEX_BIN`，未配置时会跳过；不等于失败或真实桌面联调完成。真实模型测试、评估及压力验证须另行明确允许可能计费的请求。

## 3. 首次创建私有环境文件

**只在没有现有环境文件的新安装执行。** 下例使用隐藏输入生成管理员哈希，排他创建 `.env.managed`，不会覆盖原文件或打印密码/哈希。实际公网域名若不同，先修改 `AUTO_LLM_SERVICE_ORIGINS`。

```bash
cd /opt/lion/auto-llm
umask 077
install -d -m 700 var
.venv/bin/python - <<'PY'
from getpass import getpass
from pathlib import Path
from backend.security import make_password_hash

root = Path.cwd().resolve()
password = getpass('管理员密码：')
if password != getpass('再次输入：'):
    raise SystemExit('两次密码不一致，未写入配置')
settings = {
    'AUTO_LLM_MODE': 'managed',
    'AUTO_LLM_ADMIN_PASSWORD_HASH': make_password_hash(password),
    'AUTO_LLM_COOKIE_SECURE': 'true',
    'AUTO_LLM_SERVICE_ORIGINS': 'https://auto-llm.ddww.tech',
    'AUTO_LLM_CONFIG_DB': str(root / 'var/config.sqlite3'),
    'AUTO_LLM_ACCESS_FILE': str(root / 'var/connections-access.json'),
    'AUTO_LLM_CLASSIFIER_CONNECTIONS_FILE': str(root / 'var/classifier-connections.json'),
    'AUTO_LLM_SECRETS_DB': str(root / 'var/api-keys.sqlite3'),
    'AUTO_LLM_SECRETS_KEY_FILE': str(root / 'var/.keys/api-keys.master'),
    'AUTO_LLM_USAGE_DB': str(root / 'var/usage.sqlite3'),
    'AUTO_LLM_CONTINUATIONS_DB': str(root / 'var/continuations.sqlite3'),
}
with (root / '.env.managed').open('x') as output:
    output.write(''.join(f'{key}={value}\n' for key, value in settings.items()))
(root / '.env.managed').chmod(0o600)
PY
```

这是 systemd `EnvironmentFile`，不要把其中带 `$` 的密码哈希粘贴到未经正确引用的 shell 命令，也不要直接 `source` 它。其他变量见 [管理配置](managed.md#配置开关) 和 [容量参数](capacity.md#环境参数)。默认仅使用一个 worker，不能自行加入 `--workers N`，管理员会话与部分控制状态仍在进程内。

## 4. 准备独立发布快照

在已完成测试、前端构建且工作区干净的源码版本上执行。下面只准备快照，**不切换线上服务**。构建产物必须来自相同提交；不要把整个工作区、数据或 `.env` 打包进去。

```bash
cd /opt/lion/auto-llm
set -euo pipefail
test -z "$(git status --porcelain)"
RELEASE="$(date -u +%Y%m%dT%H%M%SZ)-$(git rev-parse --short HEAD)"
export RELEASE
.venv/bin/python - <<'PY'
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess

root = Path.cwd()
target = root / '.deploy/releases' / os.environ['RELEASE']
target.mkdir(parents=True, exist_ok=False)
(target / 'backend').mkdir()
for source in (root / 'backend').iterdir():
    if source.is_file() and (
        source.suffix == '.py' and not source.name.startswith('test_')
        or source.name in {'model-catalog.seed.json', 'requirements.txt'}
    ):
        shutil.copy2(source, target / 'backend' / source.name)
shutil.copytree(root / 'evals', target / 'evals')
shutil.copytree(root / 'web/dist', target / 'web/dist')
manifest = {
    'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
    'files': {
        str(path.relative_to(target)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(target.rglob('*')) if path.is_file()
    },
}
(target / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
print(target)
PY
```

缺少前端产物、评估样本或 seed 会导致准备失败；不要切换半成品。上述手工快照还需准备独立 `.venv`（安装锁文件依赖），0.3.0 起应优先使用 [签名包构建工具](updates.md#发布包与信任)。候选预检应使用独立临时数据目录，将第 3 节所有数据路径指向该目录，临时管理员凭据也使用合成值。监听 `127.0.0.1` 的独立空闲端口，设置 `AUTO_LLM_MODEL_SYNC_ENABLED=false` 避免自动同步元数据；本机 HTTP 检查才设 `AUTO_LLM_COOKIE_SECURE=false`。确认 managed 健康、未授权边界和前端资源后停止候选。不得让候选与正式进程同时写同一套数据。预检不复制生产数据库或凭据。

## 5. systemd 与 HTTPS

本项目提供 [服务单元](../deploy/auto-llm.service)，其中路径、监听 `10.188.0.98` 和可信代理 `10.188.0.97` 是现有机器的配置。新环境先准备经过核对的副本；同机反代通常绑定回环地址，跨机反代须通过防火墙限制后端来源。**不要未经核实把可信代理改成 `*`。**

首次安装先按 [更新器 bootstrap 说明](updates.md#首次部署) 准备固定启动脚本和具有独立 `.venv` 的候选，将 `.deploy/current` 指向第 4 节候选，再安装服务单元。以下会启动新服务，仅用于已配置好的新环境；现有服务升级按第 8 节执行。

```bash
cd /opt/lion/auto-llm
# RELEASE 为第 4 节创建的目录名；新安装不得已有 current。
test ! -e .deploy/current && test ! -L .deploy/current
ln -s "$PWD/.deploy/releases/$RELEASE" .deploy/current
install -d -m 700 "$HOME/.config/systemd/user"
install -m 644 deploy/auto-llm.service "$HOME/.config/systemd/user/auto-llm.service"
systemctl --user daemon-reload
systemctl --user enable --now auto-llm.service
```

若修改了服务单元副本，`install` 的源路径也应改为该副本。需要退出登录后继续运行时，由主机管理员为运行用户启用 lingering（`loginctl enable-linger <运行用户>`）；不要把用户级服务误装成 root 服务。

HTTPS 反代须满足：

- 对外 HTTPS，证书与主机名可验证，HTTP 重定向到 HTTPS。
- 保留原始 Host，正确设置 `X-Forwarded-Proto` 与客户端地址；Uvicorn 只信任实际代理源。
- `/v1/responses` 不缓冲 SSE、不缓存响应、不自动重试 POST；代理读取空闲超时应覆盖 `AUTO_LLM_STREAM_IDLE_TIMEOUT_SECONDS`（默认 300 秒）并留有传输余量，不应对持续输出的 SSE 设置更短的总时长限制。上传大小按图片/上下文需求设置。修改应用超时不会自动调整远端代理或客户端的超时。
- 不在访问日志中记录 Authorization、Cookie、请求体或查询参数中的密钥。
- 系统 CA 信任库中安装所需私有 CA，不使用 `verify=False` 或关闭主机名检查绕过证书问题。

当前入口已由外部代理提供，安装服务单元不会自动配置域名、TLS 或远端代理。

## 6. 验收与首次业务配置

```bash
systemctl --user is-active auto-llm.service
systemctl --user show auto-llm.service \
  -p MainPID -p ActiveEnterTimestamp -p SubState -p NRestarts
readlink -f /opt/lion/auto-llm/.deploy/current
curl --fail --silent --show-error https://auto-llm.ddww.tech/health
curl --silent --output /dev/null --write-out '%{http_code}\n' https://auto-llm.ddww.tech/v1/models
curl --silent --output /dev/null --write-out '%{http_code}\n' https://auto-llm.ddww.tech/api/config
```

预期分别为服务 active/running、目标快照正确、健康响应 `{"status":"ok","mode":"managed"}`，两个未授权请求均为 `401`。`/health` 只证明本地模式和管理员配置状态，**不证明上游可用**。还应检查进程实际工作目录与快照一致，首页及其 JS/CSS 均成功加载。

通过 HTTPS 浏览器登录，检查 Cookie 的 Secure/HttpOnly/SameSite=Strict 属性、登录/退出、管理权限与同源拒绝。然后由管理员配置服务商、全局模型映射、分类器、路由策略及虚拟 Key。创建连接不自动测试，真实连接测试须显式允许费用。模型目录可见和健康 200 都不能替代真实文本、流式、工具续轮及图片场景的单独验收。

## 7. 数据与失败边界

2026-11-16 用户明确：在线更新不备份、不考虑降级。更新器不创建备份、不更新 previous 链接，失败后不恢复旧代码或生产数据。已有历史文件不在本次清理范围。

代码和数据必须分离，发布包不得覆盖 var、环境文件、密文库或主密钥。数据库变化统一通过版本化迁移链处理，按已完成迁移编号补齐，每一步事务提交；全部数据库达到目标后才启动业务。未知结构、未来版本或迁移校验变化应拒绝执行，不能猜测表结构。详见 [数据库迁移](updates.md#数据库迁移)。

没有备份时，误迁移且已提交的数据无法由本机制恢复。停服后的失败可导致持续不可用，需要重试或发布修复版。事务只能保证当前失败步骤不留下半完成状态，不能替代数据恢复能力。

## 8. 日常升级

1. 维护前后端统一版本及 CHANGELOG，验证后仅提交本任务文件，推送提交和对应 vX.Y.Z 标签并核对远端。
2. 从目标干净提交构建签名发布包，上传对应 Gitea 正式 Release；只有标签而无附件不算可在线安装版本。
3. 管理员检查版本，确认不备份升级。独立更新器下载验签、准备依赖并以临时数据预检。
4. 排空请求，停服后按序迁移各库；成功后原子切换 current 并启动，不创建 previous。
5. 验证运行版本/提交、managed 健康、未授权 API 边界及静态资源。没有真实模型请求；记录实际结果，不把推送等同于上线。
6. 失败时按 [停服后修复](updates.md#停服后修复) 操作，不自动切回旧代码、覆盖数据或删除维护标记。

首次把不含更新器的旧部署升级到 0.3.0 需要一次受控手工 bootstrap：准备独立快照和依赖、候选验证、停服执行迁移、切换并安装/启动两个服务。不要让旧代码在新迁移后自动重启。签名信任和私有仓库只读凭据未配置时，在线安装保持禁用。

重启会终止未排空的 HTTP 流并清空管理员会话和内存运行记录；已提交且有效的工具归属在后续重启仍可恢复。后台任务、previous_response_id 和 conversation 仍不支持。

## 9. 常见故障

- **服务启动失败**：查看 `journalctl --user -u auto-llm.service -n 80 --no-pager`；检查环境文件权限、管理员哈希、路径、端口与密文库/主密钥匹配。分享日志前先脱敏。
- **健康为 Demo 或 blocked**：检查服务实际加载的 `AUTO_LLM_MODE` 与管理员哈希配置，不将 Demo 作为降级措施。
- **登录后仍未授权**：确认使用 HTTPS，代理保留 Host/协议，可信代理 IP 正确；不要在正式环境关闭 Secure Cookie。
- **重启后像丢失配置**：检查绝对数据路径和实际快照，停止误配置实例；不要重新录入覆盖原数据。
- **SSE 迟迟不输出或中断**：检查代理缓冲/超时、应用超时、并发拒绝与上游终止；不能通过无限重放业务请求修复。
- **503 或 `continuation_storage`**：检查队列、磁盘空间、数据库写失败/锁重试；不要删除续轮库、密钥库或关闭完整性保护。
