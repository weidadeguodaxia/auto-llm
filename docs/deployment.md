# 部署指南

适用于 Linux、用户级 systemd、单机单 Uvicorn worker 的 **managed 模式**。本文说明首次安装、日常升级、备份和回退，不代表执行文档就已完成真实模型或容量验收。历次上线证据移至 [部署历史](deployment-history.md)。

## 1. 部署结构与安全边界

源码仓库：`https://gitea.ddww.tech/guoyi/auto-llm.git`。以下示例使用 `/opt/lion/auto-llm`，换机器时须同时修改环境文件、服务单元和数据路径；不要直接照搬本机 IP。

```text
/opt/lion/auto-llm/
├── .venv/                    # Python 运行环境，不随代码链接切换
├── .env.managed              # 管理模式、管理员哈希、绝对数据路径，0600
├── var/                      # 持久化数据，0700，不属于发布快照
│   ├── config.sqlite3        # 策略、映射及修订
│   ├── connections-access.json
│   ├── classifier-connections.json
│   ├── api-keys.sqlite3      # API Key 密文
│   ├── .keys/api-keys.master # 独立主密钥，0600
│   ├── usage.sqlite3         # 使用明细、价格与小时聚合
│   └── continuations.sqlite3 # 工具续轮归属
└── .deploy/
    ├── releases/<版本>/      # backend、evals、web/dist、校验清单
    ├── current -> releases/<运行版本>
    └── previous -> releases/<上一版本>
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

已有工作区不要重复 clone，也不要用 `git reset --hard` 覆盖未提交修改。生产主机若不运行测试，可只安装 `backend/requirements.txt`；离线测试应在构建环境完成。Python 依赖目前是版本范围而非完整锁文件，应记录每次发布实际安装的依赖版本。更换共享 `.venv` 的依赖会影响旧快照，需单独评估回退兼容性。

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

缺少前端产物、评估样本或 seed 会导致准备失败；不要切换半成品。候选预检应使用独立临时数据目录或**备份的另一份副本**，将第 3 节所有数据路径指向该目录，临时管理员凭据也使用合成值。监听 `127.0.0.1` 的独立空闲端口，设置 `AUTO_LLM_MODEL_SYNC_ENABLED=false` 避免自动同步元数据；本机 HTTP 检查才设 `AUTO_LLM_COOKIE_SECURE=false`。确认 managed 健康、未授权边界和前端资源后停止候选。不得让候选与正式进程同时写同一套数据，也不能把原始备份作为可写测试数据。

## 5. systemd 与 HTTPS

本项目提供 [服务单元](../deploy/auto-llm.service)，其中路径、监听 `10.188.0.98` 和可信代理 `10.188.0.97` 是现有机器的配置。新环境先准备经过核对的副本；同机反代通常绑定回环地址，跨机反代须通过防火墙限制后端来源。**不要未经核实把可信代理改成 `*`。**

首次安装先将 `.deploy/current` 指向第 4 节候选，再安装服务单元。以下会启动新服务，仅用于已配置好的新环境；现有服务升级按第 8 节执行。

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

## 7. 备份与恢复边界

备份至少包括：

| 数据 | 注意事项 |
| --- | --- |
| `config.sqlite3`、`usage.sqlite3`、`continuations.sqlite3` | 使用 SQLite backup API，不能漏掉仍在 WAL 中的数据 |
| `api-keys.sqlite3` 与 `.keys/api-keys.master` | 必须匹配；主密钥按独立秘密管理，不能只备份密文库 |
| 服务商/分类器 JSON、其余私有状态 | 保留引用与授权关系；model-catalog 缓存不是凭据替代品 |
| `.env.managed`、服务单元及必要的代理配置 | 包含管理认证或基础设施信息，只存受限备份，不入 Git |
| 当前/上一快照、manifest、依赖版本 | 支持准确回退；代码备份和数据备份用途不同 |

备份目录 `0700`、文件 `0600`，受限并加密存储到另一故障域。当前密钥库和历史凭据归档使用不同主密钥，历史归档恢复见 [部署历史](deployment-history.md#历史凭据归档)。不要把主密钥或数据库内容粘贴到日志、工单和仓库。

**推荐维护窗口内暂停写入并停止服务后备份整套状态**，以确保跨库、JSON 与密文引用一致；这会断开 HTTP 流。仅依次对运行中的各库做 backup 只能保证单库一致，不能保证多个文件属于同一时点。数据库备份示例（只示范单库，不能替代上表完整清单）：

```python
from pathlib import Path
import sqlite3

source = Path('/opt/lion/auto-llm/var/config.sqlite3')
target = Path('/secure/backup/config.sqlite3')  # 预先创建受限父目录
# 拒绝覆盖已有备份，避免误写活动库。
with target.open('xb'):
    pass
target.chmod(0o600)
with sqlite3.connect(source.as_uri() + '?mode=ro', uri=True) as src:
    src.execute('PRAGMA query_only=ON')
    with sqlite3.connect(target) as dst:
        src.backup(dst)
        assert dst.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
```

备份失败不能宣告可恢复，需保留错误现场并处理后再切换。恢复演练应在独立目录中进行，验证密文与主密钥、授权引用、配置修订、统计明细与聚合、有效续轮记录；不得仅以备份文件存在判定通过。

## 8. 日常升级与回滚

1. 确认变更范围和兼容性，维护 `backend/version.py`、`web/package.json` 及锁文件中的统一版本，并更新 `CHANGELOG.md`；验证后只提交本任务文件。记录目标提交、当前快照与进程状态，保留其他工作。
2. 按第 2、4 节验证并准备新快照；有依赖升级时单独准备/记录依赖回退方案。
3. 按第 7 节备份。暂停配置修改和写入以获得跨文件一致性；候选只用独立副本预检。
4. 候选验证通过后安排重启窗口。先保留 `current` 原目标为 `previous`，再用同目录临时符号链接加原子重命名替换 `current`；不要直接修改当前快照。
5. `systemctl --user restart auto-llm.service`，执行第 6 节检查；核对数据未被清空，必要时对比配置修订、授权和统计数目。不自动发起真实模型请求。
6. 记录版本、Git 提交、备份位置、进程启动时间与实际验收结果，更新 [部署历史](deployment-history.md)。仓库推送与上线是两件事，不把提交成功写成发布成功。
7. 提交部署记录，为快照实际源码提交创建对应 `vX.Y.Z` 标签，推送本次提交与该标签到 Gitea，并通过 `git ls-remote` 核对分支 SHA 与标签指向。禁止强推覆盖远端工作，也不能把本地提交或标签创建当作推送成功；不提交私有数据，不在 URL、日志或仓库内保存凭据。当次明确的不发布/不推送限制优先。

代码回滚时先检查旧版本是否理解当前加密、续轮与统计格式；兼容才将 `current` 原子切回保留快照并重启，再做同样验收。**不要为回滚代码直接覆盖生产数据**，否则会丢失升级后记录。旧明文凭据版本不能直接读取加密引用；回退到不维护统计聚合的版本后，再升级前需停写并重建、核对小时聚合，详见 [容量与回退](capacity.md#验证与回退)。

重启会终止在途 HTTP 流并清空管理员会话、内存运行记录；已提交且未过期的持久化工具归属在后续重启仍可恢复。当前不支持后台任务、`previous_response_id` 或 `conversation`。普通自动优选续聊需要客户端在无状态请求中携带相关历史；服务端不保存聊天记录。

## 9. 常见故障

- **服务启动失败**：查看 `journalctl --user -u auto-llm.service -n 80 --no-pager`；检查环境文件权限、管理员哈希、路径、端口与密文库/主密钥匹配。分享日志前先脱敏。
- **健康为 Demo 或 blocked**：检查服务实际加载的 `AUTO_LLM_MODE` 与管理员哈希配置，不将 Demo 作为降级措施。
- **登录后仍未授权**：确认使用 HTTPS，代理保留 Host/协议，可信代理 IP 正确；不要在正式环境关闭 Secure Cookie。
- **重启后像丢失配置**：检查绝对数据路径和实际快照，停止误配置实例；不要重新录入覆盖原数据。
- **SSE 迟迟不输出或中断**：检查代理缓冲/超时、应用超时、并发拒绝与上游终止；不能通过无限重放业务请求修复。
- **503 或 `continuation_storage`**：检查队列、磁盘空间、数据库写失败/锁重试；不要删除续轮库、密钥库或关闭完整性保护。
