# 自动优选实例实测结果

验证时间：2026-11-15 03:01（北京时间）

使用同一正式虚拟 Key、Codex CLI 0.164.0，客户端模型始终是 `自动优选`。没有修改路由策略或指定具体模型。四个任务未命中关键词规则，首轮分类来源均为真实 Jev。

| 任务 | Jev 分类 | 实际上游模型 | Responses 请求数 | 耗时 | 结果 |
| --- | --- | --- | ---: | ---: | --- |
| semantic-luna | SIMPLE | gpt-6-luna | 1 | 3.88 秒 | 通过 |
| semantic-terra | MEDIUM | gpt-6.1-terra | 4 | 23.76 秒 | 通过 |
| semantic-sol | COMPLEX | gpt-6.1-sol | 7 | 67.41 秒 | 通过 |
| semantic-astra | REASONING | gpt-6-astra | 4 | 56.95 秒 | 通过 |

额外核对：Terra 生成的 CSV 独立核验得到总数量 13、金额 185.00，与源数据一致；Sol 生成的 9 项 unittest 已复跑通过；Astra 生成了 decision.md。工具续轮均保持首轮选择的模型和服务商。

这是四个合成任务的定向覆盖检查，不是总体分类准确率评估。业务与分类调用均为真实请求，可能产生费用；当前价格表不足以给出可靠费用。当时的 rules 组只做了静态关键词匹配检查，未调用收费模型。2026-11-15 已移除关键词选路，该组已更名为 everyday；这些历史静态检查不代表新版本的分类结果。

完整报告和产物位于工作区 `.demo/codex-auto-selection/semantic-first/`（忽略提交，不包含真实 Key）。
