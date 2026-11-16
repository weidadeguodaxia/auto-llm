# 在线更新与向前数据库迁移

自 0.3.0 起提供管理员更新页面、独立更新器及版本化数据库迁移。
**按用户确认的范围：不备份、不提供降级、不自动恢复旧代码或数据。**
已有历史快照和备份不由更新器删除；不应把它们当作本机制的恢复保证。

## 使用方式

管理界面的「系统更新」显示运行/安装版本、正式 Release、更新说明、任务阶段及最近记录。
管理员先检查版本，再确认「升级且不备份」。业务虚拟 Key 不能触发更新；写操作仍要求管理员
会话、同源和 CSRF 校验。默认不自动检查、不自动安装，不会因打开页面发起 Gitea 请求。

检查更新只访问固定 Gitea 仓库，不调用分类或业务模型。只接受 `vX.Y.Z` 稳定版本，不安装低于
当前版本的发布；同版本仅允许失败重试。已确认任务绑定版本、提交及包摘要，重新检查新版本
不会替换正在执行的目标。

```text
下载 → 验签/校验 → 独立依赖环境 → 临时数据预检
    → 暂停新请求并等待在途请求结束（最多 120 秒）
    → 停服 → 按序迁移全部数据库 → 原子切换 → 启动 → 验收
```

SSE 按完整 ASGI 请求生命周期计入在途请求。排空超时取消切换并恢复接单，不强制重放或掐断
原有业务。成功升级会重置进程内管理员会话，网页需重新登录。已持久化且有效的工具续轮归属保留。

停服后网页可能无法访问。**独立进程不等于独立 Web 管理入口**；此时通过主机上的命令行查询、
重试或安装修复版。停服后的失败保持维护状态，不继续接收业务，也不自动启动旧代码。

## 发布包与信任

Gitea 正式 Release 必须有三个附件：

1. `manifest.json`：格式/更新协议、版本、源码提交、运行平台、Python 小版本、数据库目标版本、
   包大小和 SHA-256、全部文件摘要及更新说明。
2. `manifest.sig`：对 manifest **原始字节**的 Ed25519 签名，base64 格式。
3. `auto-llm-X.Y.Z.tar.gz`：后端、评估资源、编译后前端、锁定依赖及 wheelhouse。

更新器只下载配置的 HTTPS 同源地址，拒绝重定向，保留系统 CA 和主机名验证。发布私钥由发布方
持有，生产更新器只配置公钥；私有仓库可配置**专用只读 Release Token 文件**，权限 `0600`。
不得复用管理员密码、虚拟 Key、服务商或分类器 Key。凭据不写入状态、前端和日志。

私有仓库权限是否允许附件下载需由管理员实际验证；配置存在不等于网络可达。首次签名密钥与下载
凭据配置需要单独授权，代码不会自动生成它们，也不会自动读取 Git 保存的凭据。

发布在干净提交上构建，输出目录不能是源码目录：

```bash
.venv/bin/python scripts/build_release.py \
  --output /secure/releases/auto-llm-X.Y.Z \
  --signing-key-file /secure/signing/auto-llm.ed25519 \
  --notes-file /secure/releases/notes.txt
```

私钥文件内容为 32 字节 Ed25519 私钥的 base64，权限 `0600`。构建工具从同一 Git 提交提取源代码、
构建前端、下载 `backend/requirements.lock` 指定的 wheel；签名覆盖最终产物。运行构建的 Python
小版本/系统/架构必须与目标主机一致，当前初始锁文件针对 Python 3.11。将三个文件上传到对应
Git 标签的非草稿、非预发布 Gitea Release，不能只推送 Git 标签而不上传附件。

构建阶段可能访问 npm/Python 包源，安装阶段不访问包源：每个版本使用自己的 `.venv`，只从已签名
包内的 wheelhouse 安装，避免污染正在运行的依赖。依赖升级时更新范围文件和完整锁文件并测试。
协议 1 更新器本身固定在独立 bootstrap 目录，不随主服务快照切换；将来更新协议变化需先维护更新器。

## 首次部署

本项目主服务与更新器是两个用户级 systemd 服务；不能为它们添加相互停止的 `PartOf` 关系。

```text
<root>/.env.managed                  现有运行环境，不由在线更新覆盖
<root>/var/                          现有持久化数据与主密钥，不打包
<root>/.deploy/update-config.json    本机源/公钥配置，不入 Git
<root>/.deploy/updater/               独立更新器代码和固定启动脚本
<root>/.deploy/updates/               任务、互斥锁、心跳、维护状态
<root>/.deploy/releases/<version>/    程序和该版本 .venv
<root>/.deploy/current               当前程序链接
```

先准备具有独立 `.venv` 的 0.3.0 或以后快照。首次安装更新器时，从同一已验证版本复制
`backend/updater.py`、`update_state.py`、`update_source.py`、`tls.py`、`security.py`、`version.py`
到 `.deploy/updater/backend/`，复制 `scripts/run_managed.sh` 到 `.deploy/updater/run_managed.sh`。
更新器使用安装根目录原有 `.venv`，该运行环境不由在线升级修改。

核对 `deploy/auto-llm.service` 和 `deploy/auto-llm-updater.service` 中的安装路径后，安装至用户
systemd 目录，执行 daemon-reload 并启动更新器。主服务现在通过固定启动脚本运行 current 下的
独立 Python。不要在尚未准备独立环境时替换运行单元。

本机配置示例（只是格式，值必须由管理员提供）：

```json
{
  "repository": "https://gitea.ddww.tech/guoyi/auto-llm",
  "public_key": "<base64 Ed25519 public key>",
  "token_file": "/absolute/private/gitea-release-read-token",
  "health_url": "http://10.188.0.98:8000"
}
```

公有仓库省略 `token_file`。协议 1 本地验收地址限于 `http://127.0.0.1:8000` 或当前内网后端
`http://10.188.0.98:8000`；其他部署需审查并扩展允许列表，不能让浏览器传入任意地址。
只有配置完成且更新器心跳正常时网页才能提交安装。没有配置时页面明确显示不可用，不静默降级
到不验签更新。两个服务必须使用同一 `AUTO_LLM_INSTALL_ROOT` 和相同的绝对数据库环境路径。

本项目的 Gitea 仓库已由用户设为公开，当前部署采用省略 `token_file` 的配置；
已验证匿名 Release 读取、签名验证和完整包摘要。无需为公开下载创建 Token，
但公开仓库不替代发布签名校验。若将来改回私有，须另行配置专用只读凭据，
不得将发布权限的 Token 复制给更新器。实际部署证据见 [部署历史](deployment-history.md)。

## 数据库迁移

程序版本和表结构版本独立。配置、密钥库、使用统计、工具续轮四个 SQLite 库分别记录迁移历史。
`backend/migrations.py` 的迁移链随每个版本完整发布，旧迁移不能删改。

例如程序 `0.1.0 → 0.5.0`，只有中间两个版本有数据库变更，更新器直接使用 0.5.0 的迁移代码，
按当前数据库已完成编号顺序补齐；无需安装或启动中间程序。迁移不仅包含 DDL，还必须包含必要的
历史数据填充/转换、索引及约束验证。

迁移入口：

```bash
# 只输出代码要求的目标版本，无数据库读取
.venv/bin/python -m backend.migrations --targets

# 在已配置绝对数据库环境路径的进程中，只读检查
.venv/bin/python -m backend.migrations --check

# 仅停服并确认无其他写入进程后执行；会修改现有数据库
.venv/bin/python -m backend.migrations --apply
```

不要直接 `source .env.managed`（其中密码哈希有 shell 特殊字符）；由 systemd EnvironmentFile
传入。在线更新器已使用同一环境文件。对既有库先识别经过验证的历史结构再登记基线，不盲目标记
最新版本。未知结构、迁移编号缺口、未来版本、已发布脚本校验变化均拒绝继续。

每一步的 DDL、数据变更、校验与完成记录放入同一事务。第二步已成功、第三步失败时只撤销第三步
未提交内容，重试从第三步继续；这是失败事务撤销，不是版本降级。各库不共享一个事务，全部达到
目标后才启动业务；跨库/JSON 的未来迁移必须另行设计幂等的执行顺序，不能假定天然原子。

已有迁移的业务语义不能修改；追加下一编号，并同步完整目标结构与必要数据校验。新增迁移至少测试：
旧基线直达最新版、每个历史版本补齐、当前版本不重复执行、失败步骤原子撤销及重试、未来版本与
损坏记录拒绝、迁移前后业务数据保留。不能只用全新空库验证。

**无备份意味着误写/删除且已提交的数据无法靠本机制恢复。** 事务、校验和测试只能降低风险。

## 停服后修复

使用独立更新器目录（而非可能启动失败的 current 代码）：

```bash
cd /opt/lion/auto-llm/.deploy/updater
/opt/lion/auto-llm/.venv/bin/python -m backend.updater --root /opt/lion/auto-llm
# 查询/验签新修复版
/opt/lion/auto-llm/.venv/bin/python -m backend.updater --root /opt/lion/auto-llm --check
# 提交已检查的修复版，实际执行仍由 updater.service 完成
/opt/lion/auto-llm/.venv/bin/python -m backend.updater --root /opt/lion/auto-llm \
  --install X.Y.Z --confirm-no-backup
# 或重试上次失败版本
/opt/lion/auto-llm/.venv/bin/python -m backend.updater --root /opt/lion/auto-llm \
  --retry --confirm-no-backup
```

进程崩溃后的运行中任务标记为 `updater_interrupted`，不会自动重放停服/迁移动作。确认问题处理后
再显式提交重试。持久化 stop boundary 存在时即使下载/预检失败也保持维护，不重新开放可能已部分
迁移的数据。不要手工删除维护标记来绕过失败。

## 验证边界

离线测试使用合成签名、临时数据库和模拟服务管理；候选预检使用全新临时状态并关闭模型元数据同步。
正式验收只检查模式、版本/提交、未授权边界和首页；不发起收费模型请求，也不证明真实上游可用。
真实 Gitea 签名附件下载和停服升级链须在凭据授权配置后单独验证，不能以按钮可用替代验收。
