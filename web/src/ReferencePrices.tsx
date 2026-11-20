import { useEffect, useMemo, useState } from "react";
import { api } from "./types";

export type ReferenceModel = { id: string; name: string; canonical_model_id: string | null; last_updated: string | null; cost: Record<string, unknown> };
export type ReferenceProvider = { id: string; name: string; models: ReferenceModel[] };
export type Catalog = { source: string; collected_at: string; providers: ReferenceProvider[] };
const manufacturers: Record<string, string> = { openai: "OpenAI", google: "Google", anthropic: "Anthropic", deepseek: "DeepSeek", xai: "xAI", "x-ai": "xAI", alibaba: "Alibaba", qwen: "Alibaba", moonshotai: "Moonshot AI", mistralai: "Mistral AI", meta: "Meta", "meta-llama": "Meta", cohere: "Cohere" };
const geminiEfforts = new Map(Object.entries({
  "gemini-4-hydrogen": ["low", "medium", "high", "xhigh"],
  "gemini-4-hydrogen-tiered": ["high", "xhigh"],
  "gemini-4-neon": ["low", "medium", "high", "xhigh"],
  "gemini-4-carbon": ["low", "medium", "high"],
  "gemini-4-argon": ["low", "medium", "high"],
}));
export function geminiBaseModelId(id: string): string | null {
  const split = id.lastIndexOf("-");
  if (split < 0) return null;
  const base = id.slice(0, split), effort = id.slice(split + 1);
  return geminiEfforts.get(base)?.includes(effort) ? base : null;
}
export function geminiEffortAliases(id: string): string[] {
  return (geminiEfforts.get(id) ?? []).map(effort => `${id}-${effort}`);
}
// For manufacturer / reference-price discovery only, never a wire or billing alias.
export function referenceFamily(base: string) {
  return base === "gemini-4-hydrogen-tiered" ? "gemini-4-hydrogen" : null;
}
export function manufacturer(provider: ReferenceProvider, model: ReferenceModel) {
  const prefix = model.canonical_model_id?.split("/")[0]?.toLowerCase();
  // Only explicit canonical identities or a known first-party platform count.
  return prefix ? manufacturers[prefix] || "其他 / 未明确" : manufacturers[provider.id.toLowerCase()] || "其他 / 未明确";
}
function price(value: unknown) { return typeof value === "number" && Number.isFinite(value) ? `$${value}` : "—"; }

export default function ReferencePrices() {
  const [opened, setOpened] = useState(false);
  const [data, setData] = useState<Catalog | null>(null);
  const [error, setError] = useState("");
  const [maker, setMaker] = useState("全部");
  const [provider, setProvider] = useState("全部");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  useEffect(() => {
    if (!opened || data) return;
    let active = true;
    setError("");
    api<Catalog>("/api/quota/reference-prices").then(v => { if (active) setData(v); }).catch(() => { if (active) setError("参考价格加载失败，请关闭后重新打开。 "); });
    return () => { active = false; };
  }, [opened, data]);
  const rows = useMemo(() => (data?.providers ?? []).flatMap(p => p.models.map(m => ({ provider: p, model: m, maker: manufacturer(p, m) }))), [data]);
  const makers = useMemo(() => Array.from(new Set(rows.map(r => r.maker))).sort(), [rows]);
  const needle = query.trim().toLowerCase();
  const baseNeedle = geminiBaseModelId(needle);
  const family = referenceFamily(baseNeedle ?? needle);
  const filtered = useMemo(() => rows.filter(r => {
    const modelMatches = !needle || `${r.model.id} ${r.model.name} ${r.provider.name}`.toLowerCase().includes(needle) ||
      r.model.id.toLowerCase() === baseNeedle || r.model.id.toLowerCase() === family;
    return (maker === "全部" || r.maker === maker) && (provider === "全部" || r.provider.id === provider) && modelMatches;
  }), [rows, maker, provider, needle, baseNeedle, family]);
  const size = 50, pages = Math.max(1, Math.ceil(filtered.length / size)), current = Math.min(page, pages - 1);
  return <section aria-label="多厂商参考价格">
    <details open={opened} onToggle={e => setOpened(e.currentTarget.open)}><summary>查看多厂商参考价格（models.dev）</summary>
      <p className="muted">第三方参考数据，随应用版本更新。套餐额度只会自动采用厂商直供目录中可明确匹配的 Claude、Gemini 标准 Token 费率；其它报价仅供查阅。实际账单以所用上游为准。</p>
      {error && <p role="alert">{error}</p>}
      {!data && !error && <p>正在加载参考价格…</p>}
      {data && <><p>来源：<a href={data.source} target="_blank" rel="noreferrer">models.dev</a> · 采集时间：{new Date(data.collected_at).toLocaleString("zh-CN", { hour12: false })} · 单位：美元 / 百万 token</p>
        <div className="quota-fields">
          <label>模型厂商<select value={maker} onChange={e => { setMaker(e.target.value); setPage(0); }}><option>全部</option>{makers.map(x => <option key={x}>{x}</option>)}</select></label>
          <label>报价平台<select value={provider} onChange={e => { setProvider(e.target.value); setPage(0); }}><option value="全部">全部</option>{data.providers.map(p => <option key={p.id} value={p.id}>{p.name} ({p.id})</option>)}</select></label>
          <label>搜索模型或平台<input value={query} onChange={e => { setQuery(e.target.value); setPage(0); }} placeholder="输入模型名称或 ID" /></label>
        </div>
        <p>匹配 {filtered.length} 条 · — 表示未提供，并非免费。其他价格条件请查看来源。</p>
        {family && filtered.some(r => r.model.id === family) && <p className="muted">{family} 的报价仅供同系列参考，不代表 tiered 型号的实际费率。</p>}
        <div className="quota-windows"><table><thead><tr><th>模型厂商</th><th>报价平台</th><th>模型 ID</th><th>输入</th><th>缓存读取</th><th>缓存写入</th><th>输出</th></tr></thead><tbody>
          {filtered.slice(current * size, (current + 1) * size).map(({ provider: p, model: m, maker: n }) => <tr key={`${p.id}:${m.id}`}><td>{n}</td><td>{p.name}</td><th scope="row">{m.id}</th><td>{price(m.cost.input)}</td><td>{price(m.cost.cache_read)}</td><td>{price(m.cost.cache_write)}</td><td>{price(m.cost.output)}</td></tr>)}
        </tbody></table></div>
        <div className="quota-actions"><button type="button" disabled={current === 0} onClick={() => setPage(current - 1)}>上一页</button><span>第 {current + 1} / {pages} 页</span><button type="button" disabled={current >= pages - 1} onClick={() => setPage(current + 1)}>下一页</button></div>
      </>}
    </details>
  </section>;
}
