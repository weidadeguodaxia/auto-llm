# Codex 自动优选实测实例

所有请求固定使用 `model = "自动优选"`，不向客户端指定 Luna/Terra/Sol/Astra，不覆盖策略或 allowed_models。一个任务的工具续轮应继续使用同一模型；新的独立任务才重新选路。本实例用同一个 Key 分别启动独立任务，避免把“每次工具续轮换模型”误当成优选。

两组任务：

| 组别 | 任务 | 预期目标（人工设计，非强制参数） |
| --- | --- | --- |
| semantic | 修正短英文笔误 | Luna |
| semantic | CSV 汇总、生成报告和核对总额 | Terra |
| semantic | 完成导入组件，处理异常并补充测试 | Sol |
| semantic | 多租户、多区域隔离与一致性方案评审 | Astra |
| everyday | 4 个日常任务，统一交由决策模型分类 | Luna/Terra/Sol/Astra |

两组任务均由决策模型判断等级，预期模型仅为待验证标签。没有关键词选路；若分类结果与预期不同，报告会保留真实结果，不修改策略或重试凑结果。

默认命令只展示任务，不会请求模型：

```sh
.venv/bin/python examples/codex-auto-selection/run.py --group semantic
```

当前服务器使用现有自动优选 Key 进行真实测试（可能产生分类及业务模型费用）：

```sh
.venv/bin/python examples/codex-auto-selection/run.py \
  --group semantic --allow-paid-requests \
  --local-key-name 郭毅 \
  --admin-password-file var/bootstrap-admin.txt \
  --output .demo/codex-auto-selection/semantic
```

将 `--group semantic` 改成 `--group everyday` 可验证日常任务组；`--case semantic-astra` 可只运行一个样例。脚本不会创建/修改 Key 或路由策略。管理员密码仅在内存用于登录读取安全路由记录，结束后退出，不输出密码。使用同一 Key 的并行请求可能混入同一时间窗口；实测时应暂停该 Key 的其他调用。

其他客户端可设置 `AUTO_LLM_API_KEY` 为自己的虚拟 Key，省略 `--local-key-name`。`--admin-password-file` 可省略；省略时仍会调用模型并保存任务输出，但无法自动判定服务端实际选中了哪个模型，需查看管理页运行记录/使用统计。客户端需要安装 Codex CLI，以及本项目运行环境中的 httpx。

每个任务使用隔离工作目录和临时 Codex 配置（包含该虚拟 Key，目录/文件权限受限，退出后删除）。只给模型提供合成样例，工作目录位于仓库之外，不继承本项目的部署规则。配置文件不会复制进报告目录；不会修改正式服务或源项目文件。

结果保存在指定输出目录：

- `report.json`：预期与实际模型、Jev/备用/工具续轮来源、请求状态和耗时。
- `<case>/stdout.txt` 和 `stderr.txt`：脱敏后的 Codex 输出。
- `<case>/workspace/`：任务生成的样例文件、代码和测试。

`exit=0` 说明 Codex 会话正常结束，不等于生成的业务代码已经通过独立验收。四个样例是覆盖检查，也不代表分类器的总体准确率。

如果直接交互体验，可将 `config.example.toml` 的虚拟 Key 占位符替换为自己的值，按平台放入 Codex 配置文件，然后逐个提交 `cases.json` 中的任务。各任务所需样例文件由脚本提供。
