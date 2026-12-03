---
name: codex-compat-check
description: >-
  Audit and maintain AutoLLM compatibility with new Codex CLI / Codex Desktop versions.
  Use when Codex upgrades, when the user asks to check Codex compatibility or new Codex features,
  or when a Codex UI/tool feature works with direct upstream endpoints but fails or disappears through AutoLLM.
---

# AutoLLM Codex 兼容性巡检与适配流程

用于排查和跟进 Codex CLI / Codex Desktop 升级带来的模型目录（`/v1/models`）与 Responses 协议变更，确保只放行对多厂商上游与 `自动优选` 安全的标准能力，不盲目全量透传 OpenAI 专有字段。

## 1. 运行只读差异探针

先用 [scripts/codex_compat_audit.py](../../../scripts/codex_compat_audit.py) 拉取官方 `models.json` 并在隔离的本机 `codex app-server` 中做协议对照（不接触任何真实密钥或真实上游）：

```bash
.venv/bin/python scripts/codex_compat_audit.py \
  --probe-codex codex \
  --compare-direct gpt-6.2-sol
```

- 仅检查远端目录结构变更（离线可配合 `--official-json <path>`，定时巡检可加 `--fail-on-unknown`）：

```bash
.venv/bin/python scripts/codex_compat_audit.py --fail-on-unknown
```

重点关注输出中的：
- `unknown_model_fields`：官方 `models.json` 新增、尚未评审的字段。
- `unknown_experimental_tools`：官方新增的 `experimental_supported_tools` 条目。
- `codex_probe.candidate_effects`：每个候选工具在 `POST /v1/responses` 中的真实线协议效果（`standard_function` / `non_function_tool` / `no_wire_effect`）。
- `codex_probe.direct_comparison`：直连内置模型与 AutoLLM 目录在 `keys`、`tools`、`input_types` 上的差异。
- `seed_diff`：官方新增或下线的模型 slug，用于评估是否更新 `backend/model-catalog.seed.json`。

## 2. 按字段安全边界分类决策

严禁将官方 `models.json` 全量镜像或透传到 `/v1/models`：

| 分类 | 判定标准 | 处理方式 |
| :--- | :--- | :--- |
| **安全白名单放行** | 线协议仅增加标准 OpenAI Responses `type: "function"` 工具（`classification == "standard_function"`）或所有上游通用的能力元数据，不影响第三方网关与 `自动优选` | 加入 `backend/model_catalog.py` 的 `CODEX_EXPERIMENTAL_TOOLS` 或 `ModelCatalog.enrich()`，并在 `scripts/codex_compat_audit.py` 同步更新清单 |
| **显式排除（记入已评审）** | 依赖 OpenAI 专有协议或会破坏第三方上游的字段（如 `tool_mode: "code_mode_only"`、`use_responses_lite`、`prefer_websockets`、远端 `model_messages`、`namespace` 非必要工具、商业订阅字段） | 记录到 `scripts/codex_compat_audit.py` 的 `REVIEWED_EXCLUDED_FIELDS` 或 `REVIEWED_EXCLUDED_TOOLS` 并写明原因 |
| **需要网关适配** | Codex 新增了新的 SSE 事件类型、新的 `output_item` 或工具续轮类型 | 检查 `backend/streaming.py`、`backend/proxy.py`、`backend/route_continuations.py` 与 `backend/main.py` 后做针对性支持 |

## 3. 补充回归测试并验证

任何目录或协议改动完成后，必须同时运行离线单测和真实 `codex-cli` 隔离协议测试：

```bash
.venv/bin/python -m unittest \
  backend.test_codex_compat_audit \
  backend.test_model_catalog \
  backend.test_model_catalog_admin \
  backend.test_public_models \
  backend.test_route_continuations \
  backend.test_streaming_api -v

AUTO_LLM_TEST_CODEX_BIN=codex .venv/bin/python -m unittest backend.test_codex_catalog_protocol -v
```

确认全部通过后，按仓库约定同步更新 `backend/version.py`、`web/package.json`、`web/package-lock.json` 与 `CHANGELOG.md`，展示 diff 与发布命令待用户确认后再推送。
