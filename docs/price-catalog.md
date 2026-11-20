# 手动维护 OpenAI 价格目录

价格有两个发布日期：维护者将官方报价采集、签名后推到 Gitea `main` 即**发布目录**；管理员在左侧菜单「套餐额度」或「使用统计」点击「更新价格」才**更新该实例**。没有定时任务；启动、打开管理页、业务请求、额度检查都不联网查价格。

## 只更新数据

1. 在项目根目录的 `main` 上运行（`SIGNING_KEY_FILE` 指向维护端现有的受保护 Ed25519 发布密钥，不传密钥内容）：

   ```sh
   .venv/bin/python scripts/update_price_catalog.py \
     --output backend/openai-tiers.json --signing-key-file "$SIGNING_KEY_FILE"
   ```

2. 检查变更摘要和 `git diff -- backend/openai-tiers.json`，与 OpenAI 官方报价核对单位、服务等级、短长上下文边界、图像模态、缓存优惠条件。没有报价的字段保留 `null`，不当成零。页面结构变化、型号意外消失或价格跳变时，先人工核实，不要清空、手改签名或发布不完整目录。确认是官方变更后，才能加 `--confirm-large-changes` 重新生成；此选项不跳过验签、结构或时间校验。价格内容不变时会显示 `unchanged`，无需提交。
3. 纯数据更新只提交 `backend/openai-tiers.json`，推到 Gitea 的 `main` 即可；无需新分支、应用版本、标签、Release 或重启。业务实例只读固定地址 `https://gitea.ddww.tech/guoyi/auto-llm/raw/branch/main/backend/openai-tiers.json`，不需要 Gitea Token。
4. 需要立刻应用时，用管理页手动更新。核对版本和本机同步时间；重复同步同一版本只刷新本机同步时间。同步不启用套餐额度，不追溯已结算请求。

## 范围与校验

- 官方来源为 `https://developers.openai.com/api/docs/pricing` 的 Standard 与 Fast 报价。文本包含标准短档、官方明确给出的长档及分时写缓存价格；生图包含文本/图像的输入、缓存读取、输出。同时包含官方 Fast 区段明确列出的短、长档文本价；不含 Batch、Flex、Ultrafast，不推算每张图片的价格。
- `document.version` 标识价格内容；`collected_at` 为维护端采集时间，不是 OpenAI 公布的调价生效时间。`synced_at` 由各实例成功同步时生成，不受远端指定。
- 程序内置本项目发布公钥；价格签名采用独立消息前缀，与应用更新签名不互通。不接受由响应提供的公钥。网络、签名、结构、倒退或同时间冲突失败都保留上一快照。官方日后移除的报价若需更正，发布具有新采集时间的经核实目录，不回推旧文件。

旧版程序继续读取独立的 prices/openai-standard.json。新版维护命令须指定 backend/openai-tiers.json；程序包带有同一签名文件用于旧 Standard 快照的 Fast 补充。

## 多厂商参考目录

「模型费率」可查看随应用发布的 models.dev 参考目录，按已明确的模型厂商和报价平台筛选；来源未明确的归入其他，不猜测。套餐额度可用其中能明确匹配的 Anthropic Claude、Google Gemini 直供标准 Token 费率；签名官方价和手动约定价优先。不拿其它平台的参考价替代结算价，不将未知费用当作零。使用统计仍沿用原有估价规则。复杂分档、模态、时间及区域规则须向报价平台核实。

维护者可运行 `python3 scripts/update_models_reference.py` 采集最新数据，审查变更后随代码和应用发布；采集时间不是价格生效时间。「更新价格」拉取签名的 OpenAI 目录，套餐页随后按本机参考目录重新匹配；参考目录本身随应用更新，不单独联网刷新。发布包使用应用既有签名机制。
