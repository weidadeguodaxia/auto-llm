import { useEffect, useState } from "react";
import { Copy } from "lucide-react";
import { api } from "./types";

type TokenStatus = { configured: boolean; updated_at: string | null };
const endpoint = "/api/settings/integration-token";

export default function IntegrationSettings() {
  const [status, setStatus] = useState<TokenStatus | null>(null);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);

  async function load() {
    setBusy(true);
    setError("");
    try {
      setStatus(await api<TokenStatus>(endpoint));
    } catch (e) {
      setError(e instanceof Error ? e.message : "无法读取 Token 状态");
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void load(); }, []);

  async function change(method: "POST" | "DELETE") {
    if (method === "DELETE" && !window.confirm("撤销后，使用该 Token 的新请求将被拒绝。确定撤销？")) return;
    if (method === "POST" && status?.configured && !window.confirm("生成后旧 Token 将立即失效。确定轮换？")) return;
    setBusy(true);
    setError("");
    setCopied(false);
    try {
      const { token, ...next } = await api<TokenStatus & { token?: string }>(endpoint, {}, method);
      setStatus(next);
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
      <p className="muted">可列出所有虚拟 API Key 的名称和状态、查询使用统计及套餐额度，并重置额度。不返回虚拟 Key 明文，也不能调用模型。</p>
      <p className="muted">请求前缀：<code>/api/integration</code>；认证头：<code>Authorization: Bearer &lt;Token&gt;</code>。</p>
      {status?.updated_at && <p className="muted">最近生成：{new Date(status.updated_at).toLocaleString("zh-CN", { hour12: false })}</p>}
      {token && <div className="integration-token-display">
        <label htmlFor="new-integration-token">新 Token · 仅此一次显示，请复制并妥善保存</label>
        <input id="new-integration-token" value={token} readOnly autoComplete="off" spellCheck={false} onFocus={(event) => event.currentTarget.select()} />
        <div>
          <button type="button" disabled={busy} onClick={() => void copy()}><Copy size={14} />{copied ? "已复制" : "复制 Token"}</button>
          <button type="button" disabled={busy} onClick={() => { setToken(""); setCopied(false); }}>关闭显示</button>
        </div>
      </div>}
      {error && <p className="error" role="alert">{error}</p>}
      <div className="access-form-actions">
        {status?.configured && <button type="button" className="danger-button" disabled={busy} onClick={() => void change("DELETE")}>撤销 Token</button>}
        {status
          ? <button type="button" className="primary-button" disabled={busy} onClick={() => void change("POST")}>{status.configured ? "轮换 Token" : "生成 Token"}</button>
          : !busy && <button type="button" onClick={() => void load()}>重新读取</button>}
      </div>
    </section>
  </>;
}
