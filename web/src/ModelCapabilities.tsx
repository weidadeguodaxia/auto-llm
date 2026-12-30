import { useEffect, useState } from "react";
import { Loader2, RefreshCw } from "lucide-react";
import { api, ApiError } from "./types";

const WAITING_MESSAGE = "模型能力正在更新，将自动读取结果。";

export type CatalogStatus = {
  synced_at: number;
  model_count: number;
  syncing: boolean;
  auto_sync_enabled: boolean;
  refresh_interval_seconds: number;
  default_max_context_window?: number;
  default_fallback_context_window?: number;
  context_windows?: Record<string, number>;
};

export default function ModelCapabilities({ onStatus }: { onStatus?: (status: CatalogStatus) => void } = {}) {
  const [status, setStatus] = useState<CatalogStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function read() {
      try {
        const result = await api<CatalogStatus>("/api/model-catalog");
        if (active) {
          setStatus(result);
          onStatus?.(result);
          if (result.syncing) timer = setTimeout(() => void read(), 2000);
          else setMessage((current) => current === WAITING_MESSAGE ? "更新已结束，请查看最近更新时间。" : current);
        }
      } catch (reason) {
        if (active) setError(reason instanceof Error ? reason.message : "无法读取模型能力状态");
      } finally {
        if (active) setLoading(false);
      }
    }
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, [reload]);

  async function sync() {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await api<CatalogStatus>("/api/model-catalog/sync", {});
      setStatus(result);
      onStatus?.(result);
      setMessage("模型能力已更新。如 Codex 仍显示旧选项，请重新加载模型列表。");
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) {
        setStatus((current) => current ? { ...current, syncing: true } : current);
        setMessage(WAITING_MESSAGE);
      } else {
        setError(reason instanceof Error ? reason.message : "更新模型能力失败，请重试");
      }
    } finally {
      setBusy(false);
      setReload((value) => value + 1);
    }
  }

  const syncing = busy || (status?.syncing && !error);
  const cap = status?.default_max_context_window ?? 272000;
  return <section className="model-capabilities" aria-label="模型能力更新">
    <div className="model-capabilities-row">
      <div>
        <h3>模型能力</h3>
        <p className="muted">{status
          ? `最近更新 ${new Date(status.synced_at * 1000).toLocaleString()} · ${status.model_count} 个型号 · ${status.auto_sync_enabled ? `每 ${status.refresh_interval_seconds / 3600} 小时自动更新` : "自动更新已关闭"}`
          : loading ? "正在读取更新时间…" : "暂时无法读取更新时间"}</p>
        <p className="muted">从官方目录更新思考等级和上下文窗口；未单独配置时，高于 {cap.toLocaleString()} 的官方窗口默认收敛至 {cap.toLocaleString()} 以防触发长上下文加价，可在下方按模型自定义。不调用模型，不修改映射。</p>
      </div>
      <button onClick={() => void sync()} disabled={loading || !!syncing}>
        {syncing ? <Loader2 className="spin" size={14} /> : <RefreshCw size={14} />}
        {syncing ? "正在更新…" : "更新模型能力"}
      </button>
    </div>
    {error && <p className="error" role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
  </section>;
}
