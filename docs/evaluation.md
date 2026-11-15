# 分类评估（S6 本地基础）

评估将 Jev 与 Luna 分别运行，不走故障切换，避免 Luna 的成功掩盖 Jev 的失败。当前提供 20 个自编、非敏感的候选样本，包含精确修改、明确执行、完整开发、疑难推理、否定表达、长简单任务、短复杂任务和提示注入文本。全部标为 `draft`，尚未经人工确认，不能当作已确认的质量基准，也没有真实模型准确率结论。

样本位于 [classification-cases.json](../evals/classification-cases.json)。职责正文和版本随样本集保存；修改样本或预期等级时应更新样本集版本。只有实际复核过的样本才改成 `reviewed`。评估使用该样本集的职责，不会读取或修改当前 Web 策略；比较线上路由前需确认职责版本与正文一致。没有强制的模型分配比例或预设质量达标阈值。

## 离线使用

默认命令仅返回样本摘要，不读取 `.env` 或分类器凭据，不发网络请求：

```bash
.venv/bin/python -m backend.evaluation
```

下述命令用固定的 `COMPLEX` 模拟输出验证评估流程。结果明确标为 `offline_mock`，不是 Jev 或 Luna 的模型质量：

```bash
.venv/bin/python -m backend.evaluation --offline
```

已有评估 JSON 中的 `observations` 可重新计算，原始任务文本无需进入结果文件：

```bash
.venv/bin/python -m backend.evaluation --replay /tmp/synthetic-evaluation.json
```

回放会严格验证结果字段、四级等级、已知错误码和有限数值，拒绝重复、未知或缺失样本，不能通过漏掉失败行抬高分数。回放来源标为 `replay`，不会因此宣称本次真的调用过模型或验证过原结果真实性。

## 显式真实评估入口

真实调用需要同时指定两个开关；缺少任意一个都会在读取凭据之前拒绝。以下是待单独授权后使用的命令，本轮没有执行：

```bash
.venv/bin/python -m backend.evaluation --live --allow-paid-requests --source both
```

可使用 `--source jev` 或 `--source luna` 单独评估。每个所选分类器对每条样本最多调用一次，顺序执行，不重试、不使用备用分类器。取消会中止剩余样本并取消当前调用，不输出伪造的完整报告。

Jev 仍只通过既有适配器读取服务端 `.env` 或进程环境；Luna 只读取独立服务端进程环境。样本与回放文件都不能指定连接地址、模型或 Key。真实调用前须正确设置服务自身地址限制 `AUTO_LLM_SERVICE_ORIGINS`，并使用独立分类模型而非路由策略别名；CLI 不会自行发现部署地址或动态 Web 策略。业务 Key 不参与评估，CLI 不写密钥、部署配置或数据库。当前 CLI 只使用这些环境连接，不自动读取 managed 网页保存的连接覆盖；需要评估该连接时，应由运维显式提供对应评估环境。

## 指标含义与边界

每个分类器单独计算，分母为样本集的全部有效预期等级，包含调用失败样本：

- `accuracy`：成功且命中预期等级的样本数 / 全部样本数。
- `severe_underestimate_rate`：成功结果比预期低至少两档的样本数 / 全部样本数。失败没有虚构等级，另记不可用。
- `unavailable_rate`：失败或无效输出样本数 / 全部样本数。
- `latency_ms`：包含失败的单次耗时均值和最近秩法 p95；不能从离线模拟延迟推断真实服务延迟。
- `external_attempts`：真实模式下适配器进入外部调用阶段的次数，排除未配置、无效配置与并发繁忙；网络失败也算尝试，不代表已计费。离线模式始终为零。
- `cost_usd`、`usage`：仅在所有样本均有提供方测量值时汇总，否则为 `null`，同时提供覆盖率。现有分类适配器未采集账单/用量，真实与模拟运行的这些值均未知；不能把未知成本写成零。回放可携带已核验的成本和用量，但评估器不会自行确认其真实性。

报告的 `findings` 按样本 ID 列出预期与实际等级、不可用或严重低估类型及固定后续建议，先复核标签再调整职责，不自动改动路由配置。报告只保存样本 ID、来源、等级、安全错误码、耗时和指标，不保存任务正文、上游错误文本、API Key、图片或自由生成的解释。仍含 `draft` 标注时，`quality_metrics_provisional` 为 `true`；必须结合复核后的标签与实际延迟/成本再设定质量阈值。一次调用成功不构成准确率结论。

离线验证：

```bash
.venv/bin/python -m unittest backend.test_evaluation -v
```
