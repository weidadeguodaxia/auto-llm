# Codex Desktop 模型选择器诊断

## 当前结论与边界

2026-11-15：Auto LLM 现有目录可被 Codex 0.164.0 的 app-server 解析，映射 ID、显示名、可见性和推理强度均可通过 `model/list` 保留。此前使用用户提供的配置只读查询正式入口，返回自动优选及四个映射；没有调用分类器或业务模型。这不等于出问题的桌面窗口收到同一份列表。

用户提供的桌面侧排查结论：自定义目录识别覆盖 `model_catalog_json`，URL 场景还依赖自定义 provider 的识别状态；离线对照中状态差异可以使列表被全部过滤。该结论用于指导现场采样，本仓库没有桌面过滤实现，不能用项目侧模拟替代桌面实际执行证据。

尚未发现可明确归因的缺失字段。本轮保持服务端目录协议和客户端配置示例不变，不通过补字段、修改模型 ID 或强制使用本地 JSON 承诺修复。最终根因需要同一出问题窗口、同一次列表刷新中的有效配置、识别状态、实际 `model/list` 回包和过滤前后列表。

## 三层验证

| 层次 | 验证内容 | 不能据此证明 |
| --- | --- | --- |
| Auto LLM API | `data` / `models` 的身份、名称、可见性、等级、Key 隔离、空目录、多服务商及 `client_version` 参数 | 桌面已读取这份目录 |
| Codex app-server | 使用独立临时配置、合成 Key 和回环 HTTP，分别读 URL / 本地文件，再调用 `config/read`、`model/list` | 出问题窗口的配置识别、缓存或 UI 过滤正确 |
| 实际桌面窗口 | 同一刷新周期的有效配置、两类识别状态、完整回包、过滤前后列表 | 单凭相关性就确定某个条件是根因 |

第一、三层的项目测试全部离线；第三层测试的是脱敏与证据比较，不复刻未知的 UI 过滤规则。第二层需要本机安装 Codex，并显式指定可执行文件：

```bash
.venv/bin/python -m unittest backend.test_model_catalog backend.test_codex_catalog_diagnostics -v
AUTO_LLM_TEST_CODEX_BIN="$(command -v codex)" .venv/bin/python -m unittest backend.test_codex_catalog_protocol -v
```

未设置 `AUTO_LLM_TEST_CODEX_BIN` 时第二层标记为 skipped，不能算通过。测试不读取日常 Codex 配置或真实 Key，不创建聊天、不发送 `turn/start` / Responses 请求。实际验证版本为 0.164.0；其他桌面内置版本仍需单独运行。

本轮上述三个测试模块共 23 项检查通过，包括 URL / 本地 JSON 两项实际 Codex 协议检查。回归测试在完整项目 checkout 中运行；独立诊断包仅包含标准库脚本、示例和本说明，可直接在 Python 3.9+ 环境使用。

## 捕获出问题窗口

在该窗口打开模型选择器，沿该版本桌面应用实际使用的 RPC 桥接和过滤调用点采样。桥接名称、对象路径和过滤函数不属于 Auto LLM，需以对应版本代码为准；没有已验证的通用 DevTools 一键抓取命令。

采样应包含：

1. Desktop 版本与其实际连接的 app-server 版本、问题发生时间及本地/远端运行位置。时间和窗口信息由排查者私下留存，脱敏报告不复制窗口标题、路径或主机名。
2. 该窗口实际消费的 `config/read` 结果，以及 UI 用来判断自定义目录和自定义 provider 的两个布尔值。不能只读取磁盘 TOML 后推断 UI 状态；缺失值保留 `null`。
3. 该窗口实际收到的 `model/list` 回包，包括请求的 `includeHidden`、分页情况。参考只读协议请求为 `{"method":"model/list","id":6,"params":{"limit":100,"includeHidden":false}}`；它只是协议示例，不是让另起进程的返回冒充窗口回包。
4. 同一轮过滤前后的模型列表。采用 `model/list` 的 `id` 作为比较身份；若 UI 包装了字段，采样时显式转换为 `id`，不要替换成显示名。没捕获到列表时用 `null`，只有确认列表为空才用 `[]`。

若存在多页，先合并该次请求的全部 `data`，最后使用最终页的 `nextCursor: null`。若只取得部分页，保留非空游标；工具会禁止据此推断模型丢失。`config/read`、原始回包和日志可能含私密内容，原始采样只留在受限本地文件，不发到聊天或提交仓库。

## 离线脱敏工具

工具只读显式指定的 JSON 文件，不联网、不读取配置文件或密钥库、不启动 Codex。输入字段如下；RPC 回包可保留 `result` 外层，也可只保存结果对象。未知字段会被丢弃。

| 字段 | 内容 |
| --- | --- |
| `source` | `affected_window` 为实际问题窗口；`isolated_probe` 为独立进程；`offline_fixture` 为合成样本；未提供则为 unknown |
| `versions` | 可选 `desktop` / `app_server` 数字版本号；带任意文字的版本字符串不导出 |
| `catalog` | 可选 Auto LLM `/v1/models` 原始 JSON，用于比对服务端与 app-server |
| `config_read` | 实际 `config/read` 结果，内含 `config`；不是手写的期望配置 |
| `model_list` | 实际 `model/list` 结果，内含 `data` 与 `nextCursor` |
| `picker.custom_catalog_recognized` | 该版本 UI 实际计算值，布尔或 null |
| `picker.custom_provider_recognized` | 该版本 UI 实际计算值，布尔或 null |
| `picker.before` / `picker.after` | 实际过滤前后数组，或未取得时的 null |

先用[合成示例](../examples/codex-model-catalog/capture.example.json)验证工具：

```bash
python3 scripts/codex_catalog_diagnostics.py examples/codex-model-catalog/capture.example.json
```

处理自己的采样时，将文件路径作为第一个参数，用 `--output` 指定尚不存在的报告文件。输出为 0600，拒绝覆盖已有文件；不指定输出文件时，仅将脱敏结果打印到终端。示例路径：

```bash
python3 scripts/codex_catalog_diagnostics.py /受保护目录/window-capture.json --output /受保护目录/picker-report.json
```

报告只保留枚举、布尔值、数量和报告内一致的随机加盐 HMAC 引用。模型 ID、显示名、provider ID 不明文输出；Key、URL、路径、提示词、图片、请求头、描述、原始异常均不输出。HMAC 的随机密钥不保存，不同报告的引用不能直接对比。

阅读 `comparisons` 可以定位目录到 `model/list`、回包到过滤输入、过滤输入到输出这三个边界的增减。`all_removed: true` 仅说明输入非空而输出为空；不能据此证明具体过滤条件有错。缺少完整列表、有效身份、分页终点或识别状态时查看 `missing_evidence`；缺少实际窗口采样会始终标记 `affected_window_capture`。即便样本齐全，`root_cause` 仍为 `unconfirmed`，需结合实际代码与同窗口对照确认。

官方协议依据：[OpenAI Docs app-server](https://developers.openai.com/codex/app-server/)、[配置参考](https://developers.openai.com/codex/config-reference/)。
