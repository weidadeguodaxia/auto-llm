import { useEffect, useRef, useState } from "react";
import { ArrowDownToLine, ChevronDown, Loader2, RotateCcw, Search, Settings2, Trash2 } from "lucide-react";
import { api, type StorageHealth } from "./types";

type RecordRow = {
  id: string; created_at: string; key_id: string; key_name: string; requested_model: string | null;
  upstream_model: string | null; provider_name: string | null; source_ip: string | null; user_agent: string | null;
  endpoint: string; request_type: string; status: number; outcome: string;
  input_tokens: number | null; output_tokens: number | null; reasoning_tokens: number | null; cached_tokens: number | null;
  ttft_ms: number | null; duration_ms: number | null; tokens_per_second: number | null;
  error_summary: string | null; cost_usd: number | null; cost_note: string; price_version: string | null;
};
type Snapshot = {
  records: RecordRow[]; stats: { total: number; errors: number; errors_4xx: number; errors_5xx: number; status_401: number;
    status_429: number; status_499: number; input_tokens: number | null; output_tokens: number | null;
    cached_tokens: number | null; cost_usd: number | null; unpriced: number; unknown_usage: number };
  options: { requested_model: string[]; endpoint: string[]; request_type: string[]; keys: { key_id: string; key_name: string }[] };
  updated_at: string; storage_health?: StorageHealth; retention_days?: number;
};
type Prices = { synced_at: string; source: string; models: Record<string, { input: number; cached_input: number | null; output: number }> };
const periods = [["today", "今日"], ["1", "1 小时"], ["6", "6 小时"], ["24", "24 小时"], ["168", "7 天"], ["720", "30 天"], ["custom", "自定义"]];
const statuses = [["all", "全部"], ["success", "成功"], ["errors", "全部错误"], ["4xx", "4xx"], ["5xx", "5xx"], ["500", "500"], ["401", "401"], ["429", "429"], ["499", "499"]];
const columns = [
  ["status", "状态"], ["model", "请求 / 上游模型"], ["key", "虚拟 API Key"], ["ip", "来源 IP"], ["agent", "User-Agent"],
  ["endpoint", "端点"], ["type", "类型"], ["tokens", "Token"], ["cache", "缓存读取"], ["latency", "用时"],
  ["speed", "Token/s"], ["price", "估算费用"], ["error", "错误摘要"], ["time", "时间"],
];
const number = (n: number | null | undefined) => n == null ? "—" : n.toLocaleString("zh-CN");
const money = (n: number | null | undefined) => n == null ? "—" : `$${n.toFixed(6)}`;
const duration = (n: number | null) => n == null ? "—" : n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(2)} s`;
const date = (s: string) => new Date(s).toLocaleString("zh-CN", { hour12: false });
const localDate = (d: Date) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
function initialColumns() {
  try { const stored = JSON.parse(localStorage.getItem("auto-llm:usage-columns") || "null");
    if (Array.isArray(stored)) {
      const known = columns.filter(([id]) => stored.includes(id)).map(([id]) => id);
      if (known.length) return known;
    }
  } catch { /* Use the complete table if browser storage is unavailable. */ }
  return columns.map(([id]) => id);
}
function Tip({ value, className = "" }: { value: string | null; className?: string }) {
  return <span tabIndex={value ? 0 : undefined} className={`usage-truncate ${className}`} title={value || undefined}>{value || "—"}</span>;
}

export default function UsageStatistics({ managed }: { managed: boolean }) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [prices, setPrices] = useState<Prices | null>(null);
  const [period, setPeriod] = useState("today");
  const [start, setStart] = useState(localDate(new Date(Date.now() - 86400000)));
  const [end, setEnd] = useState(localDate(new Date()));
  const [status, setStatus] = useState("all");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [model, setModel] = useState("");
  const [key, setKey] = useState("");
  const [endpoint, setEndpoint] = useState("");
  const [kind, setKind] = useState("");
  const [visible, setVisible] = useState(initialColumns);
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(50);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [confirmClear, setConfirmClear] = useState<number | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [priceOpen, setPriceOpen] = useState(false);
  const sequence = useRef(0);
  const priceSequence = useRef(0);
  useEffect(() => { const timer = setTimeout(() => setQuery(search), 300); return () => clearTimeout(timer); }, [search]);
  useEffect(() => {
    if (!managed) return;
    const id = ++sequence.current;
    const now = new Date();
    let from = period === "today" ? new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000 : now.getTime() / 1000 - Number(period) * 3600;
    let to = now.getTime() / 1000;
    if (period === "custom") { from = new Date(start).getTime() / 1000; to = new Date(end).getTime() / 1000; }
    if (!Number.isFinite(from) || !Number.isFinite(to) || from > to) { setError("请选择有效的开始和结束时间。"); setLoading(false); return; }
    const params = new URLSearchParams({ start: String(from), end: String(to), status, search: query, model,
      key_id: key, endpoint, request_type: kind, page: String(page), page_size: String(size) });
    setLoading(true); setError("");
    void api<Snapshot>(`/api/usage?${params}`).then((next) => {
      if (id !== sequence.current) return;
      const last = Math.max(1, Math.ceil(next.stats.total / size));
      if (page > last) { setPage(last); return; }
      setSnapshot(next);
    }).catch((err: Error) => { if (id === sequence.current) setError(err.message); })
      .finally(() => { if (id === sequence.current) setLoading(false); });
    return () => { sequence.current++; };
  }, [managed, period, start, end, status, query, model, key, endpoint, kind, page, size, refresh]);
  useEffect(() => {
    if (!managed) return;
    const id = ++priceSequence.current;
    void api<{ prices: Prices | null }>("/api/usage/prices").then((result) => { if (id === priceSequence.current) setPrices(result.prices); })
      .catch((err: Error) => { if (id === priceSequence.current) setError(err.message); });
    return () => { priceSequence.current++; };
  }, [managed]);
  function filter(setter: (value: string) => void, value: string) { setter(value); setPage(1); }
  function toggleColumn(id: string) {
    const next = visible.includes(id) ? visible.filter((item) => item !== id) : [...visible, id];
    if (!next.length) return;
    setVisible(next);
    try { localStorage.setItem("auto-llm:usage-columns", JSON.stringify(next)); } catch { /* Optional preference. */ }
  }
  async function syncPrices() {
    setSyncing(true); setError(""); setNotice(""); priceSequence.current++;
    try {
      const result = await api<{ prices: Prices }>("/api/usage/prices/sync", {});
      setPrices(result.prices); setNotice(`已同步 ${Object.keys(result.prices.models).length} 个模型的官方 Standard 价格。新价格用于后续请求，历史估算保留原价格。`);
    } catch (err) { setError((err as Error).message); } finally { setSyncing(false); }
  }
  async function clear() {
    if (confirmClear == null) return;
    setClearing(true); setError("");
    try {
      const result = await api<{ removed: number }>("/api/usage", { confirm: "清空请求记录", before: confirmClear }, "DELETE");
      setConfirmClear(null); setNotice(`已清空 ${number(result.removed)} 条历史请求记录。`); setPage(1); setRefresh((n) => n + 1);
    } catch (err) { setError((err as Error).message); } finally { setClearing(false); }
  }
  if (!managed) return <section className="panel load-state"><h1>使用统计</h1><p>使用统计仅在受保护的管理模式提供。</p></section>;
  const stats = snapshot?.stats;
  const count = stats?.total ?? 0;
  const pages = Math.max(1, Math.ceil(count / size));
  const activeColumns = columns.filter(([id]) => visible.includes(id));
  const options = snapshot?.options;
  const keys = Array.from(new Map((options?.keys ?? []).map((item) => [item.key_id, item])).values());
  function cell(id: string, r: RecordRow) {
    switch (id) {
      case "status": return <span className={`usage-status ${r.status >= 200 && r.status < 300 && r.outcome === "completed" ? "ok" : "bad"}`} title={`HTTP ${r.status} · ${r.outcome}`}>{r.status}<small>{r.outcome === "completed" ? "成功" : r.outcome === "cancelled" ? "取消" : r.outcome === "incomplete" ? "未完成" : "失败"}</small></span>;
      case "model": return <div className="usage-model"><Tip value={r.requested_model} /><small>→ <Tip value={r.upstream_model} /></small>{r.provider_name && <small>{r.provider_name}</small>}</div>;
      case "key": return <Tip value={r.key_name} />;
      case "ip": return <Tip value={r.source_ip} />;
      case "agent": return <Tip value={r.user_agent} />;
      case "endpoint": return <Tip value={r.endpoint} />;
      case "type": return r.request_type;
      case "tokens": return <div className="usage-token-stack"><span title="输入 Token，包含已缓存部分">收 {number(r.input_tokens)}</span><span title="输出 Token，已包含思考 Token">发 {number(r.output_tokens)}</span><small title="思考 Token 是输出的一部分，不重复计费">思考 {number(r.reasoning_tokens)}</small></div>;
      case "cache": return number(r.cached_tokens);
      case "latency": return <div className="usage-token-stack"><span title={r.request_type === "sync" ? "同步响应无法精确测得首字时间" : "从收到请求至首个文本、思考或工具参数增量"}>首字 {duration(r.ttft_ms)}</span><small>全部 {duration(r.duration_ms)}</small></div>;
      case "speed": return <span title="输出 Token ÷ 全部耗时（含选路和等待）">{r.tokens_per_second == null ? "—" : r.tokens_per_second.toFixed(1)}</span>;
      case "price": return <span tabIndex={0} title={`${r.cost_note}${r.price_version ? `\n价格版本：${r.price_version}` : ""}`}>{money(r.cost_usd)}</span>;
      case "error": return <Tip value={r.error_summary} className={r.error_summary ? "error" : ""} />;
      case "time": return <time dateTime={r.created_at}>{date(r.created_at)}</time>;
    }
  }
  return <div className="usage-page">
    <div className="page-title"><div><h1>使用统计</h1><p>虚拟 API Key 的请求、用量与费用</p></div>
      <div className="usage-actions"><button onClick={() => setRefresh((n) => n + 1)} disabled={loading}>{loading ? <Loader2 size={14} className="spin" /> : <RotateCcw size={14} />}刷新</button>
        <button onClick={() => setConfirmClear(Date.now() / 1000)} className="usage-danger"><Trash2 size={14} />清空记录</button></div></div>
    <div className="usage-periods" aria-label="时间范围">{periods.map(([id, label]) => <button key={id} aria-pressed={period === id} className={period === id ? "selected" : ""} onClick={() => filter(setPeriod, id)}>{label}</button>)}</div>
    {period === "custom" && <div className="usage-custom"><label>开始时间<input type="datetime-local" value={start} onChange={(e) => filter(setStart, e.target.value)} /></label><label>结束时间<input type="datetime-local" value={end} onChange={(e) => filter(setEnd, e.target.value)} /></label></div>}
    <section className="usage-kpis" aria-label="所选范围汇总">
      <div><span>请求总数</span><strong className="num">{number(stats?.total)}</strong></div>
      <div><span>错误请求</span><strong className={`num ${stats?.errors ? "error" : ""}`}>{number(stats?.errors)}</strong></div>
      <div><span>接收 / 发出 Token</span><strong className="num">{number(stats?.input_tokens)}<small> / </small>{number(stats?.output_tokens)}</strong></div>
      <div><span>缓存读取 Token</span><strong className="num">{number(stats?.cached_tokens)}</strong></div>
      <div><span>估算费用 · USD</span><strong className="num">{money(stats?.cost_usd)}</strong><small>{number(stats?.unpriced)} 条未估价</small></div>
    </section>
    <div className="usage-statuses" aria-label="状态筛选">{statuses.map(([id, label]) => <button key={id} aria-pressed={status === id} className={status === id ? "selected" : ""} onClick={() => filter(setStatus, id)}>{label}</button>)}
      <span className="usage-error-counts">4xx {number(stats?.errors_4xx)} · 5xx {number(stats?.errors_5xx)} · 401 {number(stats?.status_401)} · 429 {number(stats?.status_429)} · 499 {number(stats?.status_499)}</span></div>
    <section className="panel usage-ledger" aria-label="请求记录">
      <div className="usage-toolbar"><label className="usage-search"><Search size={15} /><input aria-label="搜索请求记录" placeholder="搜索模型、Key 名称、IP 或错误…" value={search} maxLength={200} onChange={(e) => filter(setSearch, e.target.value)} /></label>
        <select aria-label="请求模型筛选" value={model} onChange={(e) => filter(setModel, e.target.value)}><option value="">全部模型</option>{(options?.requested_model ?? []).map((m) => <option key={m}>{m}</option>)}{model && !options?.requested_model.includes(model) && <option>{model}</option>}</select>
        <select aria-label="虚拟 Key 筛选" value={key} onChange={(e) => filter(setKey, e.target.value)}><option value="">全部密钥</option>{keys.map((k) => <option key={k.key_id} value={k.key_id}>{k.key_name}</option>)}{key && !keys.some((k) => k.key_id === key) && <option value={key}>当前密钥（此时段无记录）</option>}</select>
        <details className="usage-popover"><summary>更多筛选<ChevronDown size={13} /></summary><div><label>端点<select value={endpoint} onChange={(e) => filter(setEndpoint, e.target.value)}><option value="">全部端点</option>{(options?.endpoint ?? []).map((p) => <option key={p}>{p}</option>)}</select></label><label>类型<select value={kind} onChange={(e) => filter(setKind, e.target.value)}><option value="">全部类型</option><option>stream</option><option>sync</option></select></label><button onClick={() => { setModel(""); setKey(""); setEndpoint(""); setKind(""); setSearch(""); setStatus("all"); setPage(1); }}>重置筛选</button></div></details>
        <details className="usage-popover"><summary><Settings2 size={14} />列设置 {visible.length}/{columns.length}</summary><div>{columns.map(([id, label]) => <label className="usage-column-check" key={id}><input type="checkbox" checked={visible.includes(id)} disabled={visible.length === 1 && visible.includes(id)} onChange={() => toggleColumn(id)} />{label}</label>)}</div></details>
      </div>
      {snapshot?.storage_health && (snapshot.storage_health.failed > 0 || snapshot.storage_health.last_error) && <p className="usage-message error" role="alert">本次运行期间统计存储出现 {number(snapshot.storage_health.failed)} 次写入失败，部分请求可能未计入。请检查运行记录中的存储状态。</p>}
      {!!snapshot?.storage_health?.pending && <p className="usage-message" role="status">{number(snapshot.storage_health.pending)} 条统计正在写入，稍后刷新查看。</p>}
      {error && <p className="usage-message error" role="alert">{error}</p>}{notice && <p className="usage-message" role="status">{notice}</p>}
      <div className="usage-table-wrap" tabIndex={0} role="region" aria-label="请求明细，可横向滚动" aria-busy={loading}>
        <table className="usage-table"><thead><tr>{activeColumns.map(([id, label]) => <th key={id} className={["tokens", "cache", "latency", "speed", "price", "time"].includes(id) ? "num" : ""}>{label}</th>)}</tr></thead>
          <tbody>{snapshot?.records.map((r) => <tr key={r.id}>{activeColumns.map(([id]) => <td key={id} className={`usage-cell-${id} ${["tokens", "cache", "latency", "speed", "price", "time"].includes(id) ? "num" : ""}`}>{cell(id, r)}</td>)}</tr>)}
            {!snapshot?.records.length && <tr><td colSpan={activeColumns.length} className="usage-empty">{loading ? "正在读取请求记录…" : error ? "请求记录读取失败，请重试。" : "此范围暂无请求记录。功能启用后的虚拟 Key 请求将在完成后显示。"}</td></tr>}</tbody></table>
      </div>
      <div className="usage-pagination"><span>显示 {count ? number((page - 1) * size + 1) : "0"}–{number(Math.min(page * size, count))} / 共 {number(count)} 条</span><div><select aria-label="每页条数" value={size} onChange={(e) => { setSize(Number(e.target.value)); setPage(1); }}>{[25, 50, 100, 200, 500].map((n) => <option key={n} value={n}>{n} 条/页</option>)}</select><button disabled={page <= 1 || loading} onClick={() => setPage(page - 1)}>上一页</button><span>{page} / {pages}</span><button disabled={page >= pages || loading} onClick={() => setPage(page + 1)}>下一页</button></div></div>
    </section>
    <section className="usage-pricing" aria-label="模型价格"><div><h2>模型价格</h2><p>来源 <a href="https://developers.openai.com/api/docs/pricing" target="_blank" rel="noreferrer">OpenAI 官方定价</a> · Standard 文本价格 · USD / 百万 Token</p><p>{prices ? `上次同步 ${date(prices.synced_at)} · ${Object.keys(prices.models).length} 个模型` : "尚未同步。未知价格或用量显示为 —，不计为零费用。"}</p></div><div className="usage-actions"><button onClick={() => void syncPrices()} disabled={syncing}>{syncing ? <Loader2 className="spin" size={14} /> : <ArrowDownToLine size={14} />}{syncing ? "正在同步…" : "同步最新价格"}</button>{prices && <button aria-expanded={priceOpen} onClick={() => setPriceOpen(!priceOpen)}>价格明细<ChevronDown size={14} /></button>}</div></section>
    {prices && priceOpen && <div className="usage-table-wrap usage-price-table"><table className="usage-table"><thead><tr><th>模型</th><th className="num">输入</th><th className="num">缓存读取</th><th className="num">输出（含思考）</th></tr></thead><tbody>{Object.entries(prices.models).map(([name, p]) => <tr key={name}><td>{name}</td><td className="num">${p.input}</td><td className="num">{p.cached_input == null ? "—" : `$${p.cached_input}`}</td><td className="num">${p.output}</td></tr>)}</tbody></table></div>}
    <p className="usage-footnote">{snapshot && `更新于 ${date(snapshot.updated_at)}。`}{!!stats?.unknown_usage && `${number(stats.unknown_usage)} 条请求未返回完整用量，Token 汇总仅含已知值。`}{snapshot?.retention_days ? `记录保留 ${snapshot.retention_days} 天，过期明细及其汇总会自动清理。` : "记录持久保存，自动清理未启用。"}不包含提示词、图片或完整密钥。费用为估算，未包含分类器、特殊计费或工具费用；思考 Token 已包含在输出中。Token/s 按输出 Token ÷ 全部耗时计算。</p>
    {confirmClear != null && <div className="modal-backdrop"><section className="panel usage-confirm" role="dialog" aria-modal="true" aria-labelledby="clear-usage-title"><h2 id="clear-usage-title">清空请求记录？</h2><p>将永久删除 {date(new Date(confirmClear * 1000).toISOString())} 及以前的全部请求记录和统计。此操作无法撤销，价格与密钥配置不受影响。</p><div className="usage-actions"><button autoFocus disabled={clearing} onClick={() => setConfirmClear(null)}>取消</button><button className="usage-danger" disabled={clearing} onClick={() => void clear()}>{clearing ? "正在清空…" : "确认清空"}</button></div></section></div>}
  </div>;
}
