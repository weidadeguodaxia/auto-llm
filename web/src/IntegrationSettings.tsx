import { useEffect, useState } from "react";
import { Copy } from "lucide-react";
import { api } from "./types";

type TokenStatus = {
  configured: boolean;
  updated_at: string | null;
  provision_keys?: boolean | null;
  reveal_keys?: boolean | null;
};
const endpoint = "/api/settings/integration-token";

export default function IntegrationSettings() {
  const [status, setStatus] = useState<TokenStatus | null>(null);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const [provisionKeys, setProvisionKeys] = useState(false);
  const [revealKeys, setRevealKeys] = useState(false);
  const grantsPending = status?.configured && (status.provision_keys == null || status.reveal_keys == null);

  function applyStatus(next: TokenStatus) {
    setStatus(next);
    setProvisionKeys(next.provision_keys === true);
    setRevealKeys(next.reveal_keys === true);
  }

  async function load() {
    setBusy(true);
    setError("");
    try {
      applyStatus(await api<TokenStatus>(endpoint));
    } catch (e) {
      setError(e instanceof Error ? e.message : "无法读取 Token 状态");
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void load(); }, []);

  async function change(method: "POST" | "DELETE") {
    if (method === "DELETE" && !window.confirm("撤销后，使用该 Token 的新请求将被拒绝。确定撤销？")) return;
    if (method === "POST" && (status?.configured || revealKeys)) {
      const warning = revealKeys ? "新 Token 可读取所有可恢复的虚拟 API Key 明文，包括已停用的 Key。" : "";
      const action = status?.configured ? "生成后旧 Token 将立即失效。确定轮换？" : "确定生成？";
      if (!window.confirm(warning + action)) return;
    }
    setBusy(true);
    setError("");
    setCopied(false);
    try {
      const { token, ...next } = await api<TokenStatus & { token?: string }>(
        endpoint, method === "POST" ? { provision_keys: provisionKeys, reveal_keys: revealKeys } : {}, method,
      );
      applyStatus(next);
      setToken(token ?? "");
    } catch (e) {
      setStatus(null);
      setToken("");
      setError(`${e instanceof Error ? e.message : "操作失败"}。请重新读取 Token 状态。`);
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(token);
      setError("");
      setCopied(true);
    } catch {
      setError("无法访问剪贴板，请手动复制 Token。");
    }
  }

  return <>
    <div className="page-title">
      <div>
        <p className="breadcrumb">本地配置 / API 设置</p>
        <h1>API 设置</h1>
        <p>为外部系统配置独立于模型调用的访问凭据。</p>
      </div>
    </div>
    <section className="panel settings-panel" aria-labelledby="integration-token-heading">
      <div className="section-heading">
        <h2 id="integration-token-heading">专用 API Token</h2>
        <span role="status">{status ? (status.configured ? "已配置" : "未配置") : (busy ? "读取中…" : "状态未知")}</span>
      </div>
      <p className="muted">默认可查询凭证列表、使用统计和套餐，以及重置额度。更改勾选项后，只有生成或轮换 Token 才会生效。</p>
      <p className="muted">请求前缀：<code>/api/integration</code>；认证头：<code>Authorization: Bearer &lt;Token&gt;</code>。</p>
      {status?.updated_at && <p className="muted">最近生成：{new Date(status.updated_at).toLocaleString("zh-CN", { hour12: false })}</p>}
      {status?.configured && (grantsPending
        ? <p>当前 Token 权限待确认。请用当前 Token 调用一次 <code>GET /api/integration/virtual-keys</code> 后刷新，无需轮换。下方勾选项仅用于新 Token。</p>
        : <p>当前 Token 权限：凭证管理{status.provision_keys ? "已开启" : "未开启"}，明文读取{status.reveal_keys ? "已开启" : "未开启"}。</p>)}
      {token && <div className="integration-token-display">
        <label htmlFor="new-integration-token">新 Token · 仅此一次显示，请复制并妥善保存</label>
        <input id="new-integration-token" value={token} readOnly autoComplete="off" spellCheck={false} onFocus={(event) => event.currentTarget.select()} />
        <div>
          <button type="button" disabled={busy} onClick={() => void copy()}><Copy size={14} />{copied ? "已复制" : "复制 Token"}</button>
          <button type="button" disabled={busy} onClick={() => { setToken(""); setCopied(false); }}>关闭显示</button>
        </div>
      </div>}
      {error && <p className="error" role="alert">{error}</p>}
      <label className="checkbox-label"><input type="checkbox" checked={provisionKeys} disabled={busy}
        onChange={(event) => setProvisionKeys(event.target.checked)} /> 允许新 Token 创建和更新虚拟凭证（包括更换套餐）</label>
      <p className="muted">创建时返回新 Key 的明文。此权限不允许读取已有 Key 的明文。</p>
      <label className="checkbox-label"><input type="checkbox" checked={revealKeys} disabled={busy}
        onChange={(event) => setRevealKeys(event.target.checked)} /> 允许新 Token 读取已有虚拟 API Key 明文</label>
      <p className="muted">集成方可按 ID 读取所有可恢复的虚拟 Key，包括已停用的 Key。仅授予可信系统。</p>
      <div className="access-form-actions">
        {status?.configured && <button type="button" className="danger-button" disabled={busy} onClick={() => void change("DELETE")}>撤销 Token</button>}
        {status
          ? <button type="button" className="primary-button" disabled={busy} onClick={() => void change("POST")}>{status.configured ? "轮换 Token" : "生成 Token"}</button>
          : !busy && <button type="button" onClick={() => void load()}>重新读取</button>}
      </div>
    </section>
  </>;
}
