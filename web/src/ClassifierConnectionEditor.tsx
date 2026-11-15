import { useEffect, useRef, useState } from "react";
import { Check, Loader2, RotateCcw } from "lucide-react";
import { ClassifierTest } from "./Observability";
import { api, ApiError, type ClassifierConnection, type DecisionSettings } from "./types";

type Source = "jev" | "luna";
type Connection = Omit<ClassifierConnection, "timeout_seconds"> & { timeout_seconds: number | null; json_mode?: boolean | null; error_code?: string | null };
type Draft = { base_url: string; model: string; timeout_seconds: string; json_mode: boolean };

function connectionOf(settings: DecisionSettings, source: Source): Connection {
  return source === "jev" ? settings : settings.luna;
}
function draftOf(connection: Connection, source: Source): Draft {
  return {
    base_url: connection.base_url,
    model: connection.model,
    timeout_seconds: String(connection.timeout_seconds ?? (source === "jev" ? 6 : 20)),
    json_mode: connection.json_mode !== false,
  };
}
function fingerprint(connection: Connection): string {
  return JSON.stringify([connection.base_url, connection.model, connection.timeout_seconds,
    connection.json_mode, connection.api_key_configured, connection.source]);
}
function endpoint(source: Source, value: string): string {
  try {
    const url = new URL(value.trim());
    const path = url.pathname.replace(/\/+$/, "");
    if (source === "jev") url.pathname = path === "" ? "/v1/systemone" : path === "/v1" ? "/v1/systemone" : path;
    else url.pathname = path === "" ? "/v1/chat/completions" : path === "/v1" ? "/v1/chat/completions" : path;
    return url.toString();
  } catch { return value.trim(); }
}

export default function ClassifierConnectionEditor({ source, settings, managed, onUpdate }: {
  source: Source;
  settings: DecisionSettings;
  managed: boolean;
  onUpdate: (settings: DecisionSettings) => void;
}) {
  const name = source === "jev" ? "Jev" : "Luna";
  const [base, setBase] = useState<Connection>(() => connectionOf(settings, source));
  const [revision, setRevision] = useState(settings.connection_revision ?? 0);
  const [draft, setDraft] = useState<Draft>(() => draftOf(connectionOf(settings, source), source));
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reloading, setReloading] = useState(false);
  const [stale, setStale] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    const incoming = connectionOf(settings, source);
    if (fingerprint(incoming) === fingerprint(base)) {
      setRevision(settings.connection_revision ?? 0);
    } else {
      setStale(true);
    }
  }, [settings, source, base]);
  const editable = managed && settings.editable;
  const changed = JSON.stringify(draft) !== JSON.stringify(draftOf(base, source)) || !!apiKey || clearKey;
  const targetChanged = endpoint(source, draft.base_url) !== endpoint(source, base.base_url);
  const needsKey = targetChanged && base.api_key_configured && !apiKey && !clearKey;
  function edit(next: Partial<Draft>) {
    setDraft((previous) => ({ ...previous, ...next }));
    setMessage(""); setError("");
  }
  async function reload() {
    setReloading(true); setError(""); setApiKey("");
    try {
      const next = await api<DecisionSettings>("/api/decision-settings");
      if (!alive.current) return;
      setBase(connectionOf(next, source)); setRevision(next.connection_revision); setStale(false);
      onUpdate(next);
      setMessage("已读取最新保存基准，保留本页草稿；请核对后再保存。Key 需重新输入。");
    } catch (err) {
      if (alive.current) setError((err as Error).message);
    } finally { if (alive.current) setReloading(false); }
  }
  async function save() {
    if (!editable || busy || stale) return;
    setError(""); setMessage("");
    const timeout = Number(draft.timeout_seconds);
    if (!draft.base_url.trim() || !draft.model.trim() || !Number.isFinite(timeout) || timeout <= 0 || timeout > 120) {
      setError("请填写连接地址、模型，以及大于 0 且不超过 120 秒的超时。"); return;
    }
    try {
      const url = new URL(draft.base_url.trim());
      if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash) throw new Error();
    } catch { setError("连接地址必须是 HTTPS，且不能包含用户名、密码、查询参数或片段。"); return; }
    if (needsKey) { setError("连接地址已改变，请重新输入该地址的 Key，或明确清空原 Key。"); return; }
    setBusy(true);
    try {
      const next = await api<DecisionSettings>(`/api/decision-settings/${source}`, {
        base_url: draft.base_url.trim(), model: draft.model.trim(), timeout_seconds: timeout,
        ...(source === "luna" ? { json_mode: draft.json_mode } : {}),
        ...(apiKey ? { api_key: apiKey } : {}), clear_api_key: clearKey, expected_revision: revision,
      }, "PUT");
      if (!alive.current) return;
      const connection = connectionOf(next, source);
      setBase(connection); setDraft(draftOf(connection, source)); setRevision(next.connection_revision);
      setClearKey(false); setStale(false); onUpdate(next);
      setMessage("连接已保存，后续请求立即生效；未发起连接测试。");
    } catch (err) {
      if (!alive.current) return;
      if (err instanceof ApiError && err.status === 409) setStale(true);
      setError(`${(err as Error).message} 如需更新 Key，请重新输入。`);
    } finally {
      if (alive.current) { setApiKey(""); setBusy(false); }
    }
  }
  return <section className="panel settings-panel connection-editor" aria-label={`${name} 连接设置`}>
    <div className="section-heading"><h2>{source === "jev" ? "第一顺位 · Jev 决策模型" : "第二顺位 · Luna 普通大模型"}</h2><span>{source === "jev" ? "Choice API" : "Chat Completions"}</span></div>
    <p className="muted connection-state">{base.configured ? "已保存配置就绪" : "连接配置未就绪"} · {base.source === "managed_file" ? "管理配置" : "服务端默认"} · 修订 {revision}</p>
    {!editable && <p className="notice">Demo 中仅显示连接状态；受保护模式登录后可编辑和保存。</p>}
    <fieldset disabled={!editable || busy || reloading}>
      <label>{name} Base URL<input aria-label={`${name} Base URL`} type="url" value={draft.base_url} placeholder={source === "jev" ? "https://typeai.example/v1" : "https://model.example/v1"} onChange={(event) => edit({ base_url: event.target.value })} autoComplete="off" /><small>{source === "jev" ? "支持主机、/v1 地址或完整 Choice API 端点。" : "使用 OpenAI 兼容 Chat Completions 的主机或 /v1 地址。"}</small></label>
      <label>{source === "luna" ? "独立 Luna API Key" : "Jev API Key"}<input aria-label={`${name} API Key`} type="password" autoComplete="new-password" data-lpignore="true" data-1p-ignore value={apiKey} disabled={clearKey} placeholder={base.api_key_configured ? "已配置 · 留空保留原 Key" : "输入该连接的 API Key"} onChange={(event) => { setApiKey(event.target.value); setMessage(""); setError(""); }} /><small>Key 仅用于此分类器，保存后不回显，不与客户端业务 Key 混用。</small></label>
      <label className="checkbox-label connection-clear"><input type="checkbox" checked={clearKey} onChange={(event) => { setClearKey(event.target.checked); if (event.target.checked) setApiKey(""); setMessage(""); setError(""); }} />清空已保存的 {name} Key</label>
      {targetChanged && <p className={needsKey ? "notice connection-key-required" : "muted connection-key-required"}>连接地址已改变：必须输入新地址对应的 Key，或明确清空原 Key。</p>}
      <div className="connection-parameters"><label>{name} 模型<input aria-label={`${name} 模型`} value={draft.model} onChange={(event) => edit({ model: event.target.value })} /></label><label>超时（秒）<input aria-label={`${name} 超时（秒）`} type="number" min="0.1" max="120" step="0.1" value={draft.timeout_seconds} onChange={(event) => edit({ timeout_seconds: event.target.value })} /></label></div>
      {source === "luna" && <label className="checkbox-label"><input type="checkbox" checked={draft.json_mode} onChange={(event) => edit({ json_mode: event.target.checked })} />使用 JSON 输出模式</label>}
      <div className="connection-save-actions"><button type="button" className="primary-button" disabled={!changed || stale || needsKey} onClick={() => void save()}>{busy ? <Loader2 size={14} className="spin" /> : <Check size={14} />}保存 {name} 连接</button><span className="muted">独立保存，不触发外部调用</span></div>
    </fieldset>
    {stale && <div className="notice connection-conflict"><span>连接配置已发生变化。请重新读取保存基准，再核对本页草稿。</span><button type="button" disabled={busy || reloading} onClick={() => void reload()}><RotateCcw size={14} />重新读取（保留草稿）</button></div>}
    <div className="connection-feedback" aria-live="polite">{error ? <p className="error" role="alert">{error}</p> : message ? <p className="saved"><Check size={14} />{message}</p> : null}</div>
    {base.error_code && <p className="muted">配置状态：<code>{base.error_code}</code></p>}
    {source === "luna" && <p className="muted">分类总预算 {settings.classification_timeout_seconds} 秒；Luna 判断任务等级，由当前策略映射业务模型。</p>}
    {changed && <p className="muted">请先保存连接，再检查配置或测试；未保存的输入不会发送。</p>}
    <ClassifierTest key={`${source}-${revision}`} source={source} managed={managed} disabled={changed || busy || stale || reloading} />
  </section>;
}
