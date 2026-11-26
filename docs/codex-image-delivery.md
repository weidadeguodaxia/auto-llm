# Codex 桌面对话中直接显示生图结果

适用于使用 AutoLLM 虚拟 API Key、能生图但正文只有“已完成”的 Codex。目标是正文里的原图，不要求客户端开启 OAuth 专用的原生卡片。无需公网图床，也不要把 AutoLLM 服务器路径当成桌面端路径。

## 一次性启用

1. 推荐网关使用 **0.24.0 或以上**。它为可识别的 Codex 流补齐上游仅在 `response.completed.output` 中提供的已完成图片事件，已有事件不重复；本来就发送完整 `response.output_item.done` 的上游无需等待网关升级。若中间代理去掉 Codex 标识，可在现有 provider 配置的 `http_headers` 中额外加 `X-AutoLLM-Image-Delivery = "1"`，不改 Key 或授权。
2. 在 **Codex 执行主机**（使用 SSH 远程工作区时通常是远端，不是运行 FastAPI 的机器）运行以下命令。脚本包含在源码和正式发布包的 `backend/` 目录，独立使用 Python 3，不需要服务端依赖：

   ```bash
   python3 backend/codex_image_delivery.py --install
   ```

   用最新正式版脚本运行 `--install` 默认注册 `Stop` hook（与 `--install-stop` 等效）。默认 provider ID 为 `auto_llm`；如果你使用不同的 `[model_providers.ID]`，请加 `--provider ID`。安装仅更新当前用户 `$CODEX_HOME/hooks.json` 中该 provider 的 AutoLLM 图片交付条目，不读写 API Key、不改模型配置。
3. 在同一执行主机和 `CODEX_HOME` 的 Codex `/hooks` 中审核并信任 **「检查本回合的 AutoLLM 图片」**，再开一个新对话。如果状态是 `modified`，需要重新审核。不要关闭客户端信任检查。

## 已装过 hook，需要重装吗？

- `/hooks` 已有「检查本回合的 AutoLLM 图片」（`Stop`）且已信任：已经是所需模式，不用重装。
- 如果是「准备 AutoLLM 正文图片」（`UserPromptSubmit`）：用最新版脚本执行一次 `--install` 并信任 Stop 条目，不用先卸载。两种模式不会叠加；仅升级网关不会改变执行主机上的配置。

如果这台机器没有源码，可把这段话发给该机器上的 Codex：

> 请从 `https://gitea.ddww.tech/api/v1/repos/guoyi/auto-llm/releases/latest` 查询最新正式版，从其标签下载单个 `backend/codex_image_delivery.py`，在当前执行用户下用 Python 3 执行 `--install`。如果我的 AutoLLM provider ID 不是 `auto_llm`，请加上 `--provider 实际ID`。若已经是 Stop 模式则无需重装。不升级网关、不读取 Key、不修改其他 hook、不生图测试，也不要替我确认信任。

## 默认 Stop 模式

- 在回合结束时，hook 只读 Codex 提供的当前会话记录，校验会话 ID、provider 和回合 ID。只取已完成的 `image_generation_call.result`，不导出输入图、局部预览或其他聊天的图。原始字节保存到执行主机 `$CODEX_HOME/visualizations/年/月/日/会话ID/`，文件权限 `0600`，不覆盖冲突文件，不上传外部站点。支持 PNG、JPEG、静态 WebP；不伪造扩展名。
- 正文已经嵌入该文件、已有匹配的原生完成卡片、没有图或不是这个 provider 时，不额外续轮。缺图时至多请求一次 Codex **文字续轮**，让其把原图作为 Markdown 图片放入正文；hook 自身没有网络访问、不会调用生图接口。该文字续轮通过原配置处理，可能产生正常模型费用。Codex 或其他 hook 的策略可能阻止续轮；若不支持持久化会话或无法读取当前回合，跳过而不读取其他记录。
- 私有文件会保留，方便以后重开对话；不需要时可删除对应会话目录，删除后历史回复的图片也无法显示。没有完整图片的数据不能通过此功能恢复。
- 离线复验：`PYTHONPATH=. .venv/bin/python examples/codex-auto-selection/check_image_delivery.py`。它通过真实 Codex 和本地 managed 网关发送合成请求，核对最终回复指向的文件与模拟上游图片逐字节相同。桌面可能显示右侧钩子反馈；验收以**不展开工具详情、不点击链接就能看到图**为准。

## 可选静默模式

如不希望通过右侧钩子反馈补发，可显式运行 `--install-quiet` 并在 `/hooks` 审核「准备 AutoLLM 正文图片」。它在回合开始时提示助手主动导出；若助手直接结束，正文可能没有图。不要为此放宽沙箱或重新生图。用 `--install` 可恢复 Stop 模式。

离线复验：`PYTHONPATH=. .venv/bin/python examples/codex-auto-selection/check_image_delivery.py --quiet`。

停用时可在 `/hooks` 禁用该条目，或从 `hooks.json` 仅移除对应的 `autollm-image-delivery` 命令。不要删除其他 hook。
