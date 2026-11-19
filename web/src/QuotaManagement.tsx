import { useEffect, useState } from "react";
import { api, ApiError } from "./types";
import "./quota.css";
import AccessDialog from "./AccessDialog";
import ReferencePrices, { geminiBaseModelId } from "./ReferencePrices";

type Period = "5h" | "7d";
export type Plan = { id: string; name: string; limit_5h_usd: string | null; limit_7d_usd: string | null };
export type WindowUsage = { used_usd: string; limit_usd: string | null; expires_at: number | null };
export type KeyQuota = { key_id: string; key_name: string; plan_id: string | null; effective_plan_id: string; windows: Record<Period, WindowUsage>; pending_count: number };
const rateLabels = { input: "输入", cached_input: "缓存读取", cache_write: "缓存写入", output: "输出" } as const;
type RateField = keyof typeof rateLabels;
const rateFields = Object.keys(rateLabels) as RateField[];
type Rate = { model: string; priority?: Record<RateField, string | null>; input: string; cached_input: string | null; cache_write: string | null; output: string };
const officialLabels = { input: "输入", cached_input: "缓存读取", cache_write_30m: "缓存写入（30 分钟）", cache_write_12h: "缓存写入（12 小时）", output: "输出" } as const;
type OfficialField = keyof typeof officialLabels;
const officialFields = Object.keys(officialLabels) as OfficialField[];
type OfficialRate = Partial<Record<OfficialField | "cache_write", string | number | null>>;
type ModalityRate = Partial<Record<"input" | "cached_input" | "output", number | null>>;
export type OfficialPrices = {
  synced_at: string | null; collected_at?: string | null; version?: string | null;
  models: Record<string, OfficialRate>; long_context_models?: Record<string, OfficialRate>;
  fast_models?: Record<string, OfficialRate>; fast_long_context_models?: Record<string, OfficialRate>;
  fast_collected_at?: string;
  image_models?: Record<string, { text?: ModalityRate; image?: ModalityRate }>; image_price_note?: string | null;
};
function officialPrice(row: OfficialRate, field: OfficialField) {
  // Legacy cache_write has only the short duration. Never fill a missing v2 tier from it.
  const legacy = !("cache_write_30m" in row || "cache_write_12h" in row);
  const price = legacy && field === "cache_write_30m" ? row.cache_write : row[field];
  return price == null ? "—" : `$${price}`;
}
type Snapshot = { official_prices: OfficialPrices; enabled: boolean; has_usable_rate: boolean; missing_models: string[]; suggested_base_rates?: Rate[]; unsupported_billing_models?: string[]; required_missing_models: string[]; plans: Plan[]; keys: KeyQuota[]; rates: Rate[] };
const priceNames = (models: string[]) => [...new Set(models.map(name => geminiBaseModelId(name) ?? name))].join("、");
export type Write = (path: string, method: "POST" | "PUT" | "DELETE", body: object, success: string) => Promise<void>;
const periods: Record<Period, string> = { "5h": "5 小时", "7d": "7 天" };
const resource = (kind: string, id: string) => `/${kind}/${encodeURIComponent(id)}`;
const message = (err: unknown) => err instanceof Error ? err.message : "请求失败";
const usd = (value: string | null) => value === null ? "不限额" : `$${value}`;
const localTime = (seconds: number) => new Date(seconds * 1000).toLocaleString();

export default function QuotaManagement() {
  return <div className="quota-page">
    <div className="page-title"><div><h1>套餐额度</h1><p>管理套餐和模型费率；在虚拟 API Key 页面调整凭证套餐。</p></div></div>
    <section className="panel settings-panel quota-panel"><QuotaWorkspace /></section>
  </div>;
}

function QuotaWorkspace() {
  const [data, setData] = useState<Snapshot | null>(null);
  const [revision, setRevision] = useState(0);
  const [loadedRevision, setLoadedRevision] = useState(0);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [stale, setStale] = useState(false);
  const [notice, setNotice] = useState("");
  const [tab, setTab] = useState("套餐管理");
  const [editingPlan, setEditingPlan] = useState<string | null>(null);
  const [model, setModel] = useState("");
  function refresh() { setBusy(true); setError(""); setRevision(n => n + 1); }
  useEffect(() => {
    let current = true;
    api<Snapshot>("/api/quota").then(next => { if (current) { setData(next); setStale(false); setLoadedRevision(revision); } })
      .catch(err => { if (current) { setStale(true); setError(`读取额度失败：${message(err)}`); } })
      .finally(() => { if (current) setBusy(false); });
    return () => { current = false; };
  }, [revision]);
  const write: Write = async (path, method, body, success) => {
    setBusy(true); setError(""); setNotice("");
    try { await api<void>(`/api/quota${path}`, body, method); }
    catch (err) {
      // A lost response does not prove the mutation failed. Read back before retrying.
      const needsRefresh = !(err instanceof ApiError) || err.status === 409 || err.status >= 500;
      setStale(needsRefresh); setError(`${message(err)}。${needsRefresh ? "请刷新额度并核实结果后再操作。" : "请检查输入后重试。"}`);
      setBusy(false); return;
    }
    setEditingPlan(null); setNotice(success); refresh();
  };
  async function syncOfficialPrices() {
    setError(""); setNotice(""); setBusy(true);
    try { await api("/api/usage/prices/sync", {}); }
    catch (err) { setError(`更新官方价格失败：${message(err)}。仍显示上次读取的价格。`); setBusy(false); return; }
    setNotice("已从 Gitea 更新价格快照。"); refresh();
  }
  const plan = data?.plans.find(p => p.id === editingPlan);
  const rate = data?.rates.find(r => r.model === model);
  const draftRate = !rate ? data?.suggested_base_rates?.find(r => r.model === model) : undefined;
  const unsupported = data?.unsupported_billing_models ?? [];
  return <div className="quota-content">
    <div className="section-heading"><h2>全局额度拦截{data && <span>{data.enabled ? "已开启" : "未开启"}</span>}</h2><button disabled={busy} onClick={refresh}>刷新额度</button></div>
    {error && <p role="alert" className="error">{error}</p>}
    {notice && <p role="status" className="saved">{notice}</p>}
    {busy && <p role="status" className="muted">正在处理额度请求…</p>}
    {data && <fieldset disabled={busy || stale} className="quota-controls" aria-label="额度管理">
      <p className="muted">{data.enabled ? "额度拦截已生效，不能关闭。" : "当前不拦截请求。先配置实际使用模型的费率，再决定是否全局开启。"} 生图按文本和图像 token 分项计费；自动结算需要有对应分项的报价和用量。</p>
      {!data.enabled && !data.has_usable_rate && <p className="quota-warning">当前没有可用于结算的模型费率。请到「模型费率」更新官方价格；文本模型也可录入约定价。</p>}
      {!!data.missing_models.length && <p className="quota-warning">配置模型未匹配结算价：{priceNames(data.missing_models)}。开启后使用未定价模型的请求可能被拦截。</p>}
      {!!data.suggested_base_rates?.length && <p>已按基础模型匹配 Google 参考价，可到「模型费率」选择并保存为文本约定价。</p>}
      {!!unsupported.length && <p className="quota-warning">暂不支持自动结算的模型：{unsupported.join("、")}。</p>}
      {!!data.required_missing_models.length && <p className="quota-warning">自动优选策略中不可自动结算的候选：{priceNames(data.required_missing_models)}。{data.enabled ? "请检查候选配置。" : "全部候选均可自动结算后才能启用。"}</p>}
      {!data.enabled && <button disabled={!data.has_usable_rate || !!data.required_missing_models.length} className="danger-button" onClick={() => {
        if (window.confirm(`全局开启额度拦截？这将影响所有虚拟 Key，开启后不能关闭。${data.missing_models.length ? "仍有配置模型未匹配价格。" : ""}`)) void write("/enable", "POST", { confirm: true }, "已开启全局额度拦截。");
      }}>开启全局额度拦截</button>}
      <div className="quota-nav" role="group" aria-label="额度管理项目">{["套餐管理", "模型费率"].map(t => <button aria-pressed={tab === t} key={t} onClick={() => setTab(t)}>{t}</button>)}</div>
      {tab === "套餐管理" ? <>
        <div className="section-heading"><h3>套餐列表</h3><button type="button" onClick={() => setEditingPlan("new")}>添加套餐</button></div>
        <div className="quota-windows"><table><thead><tr><th>套餐名称</th><th>5 小时上限（USD）</th><th>7 天上限（USD）</th><th>操作</th></tr></thead><tbody>
          {data.plans.map(p => <tr key={p.id}><td>{p.name}{p.id === "default" ? "（默认）" : ""}</td><td>{usd(p.limit_5h_usd)}</td><td>{usd(p.limit_7d_usd)}</td><td><button type="button" onClick={() => setEditingPlan(p.id)}>编辑</button></td></tr>)}
        </tbody></table></div>
      </> : <>
        <OfficialPriceList prices={data.official_prices} onSync={() => void syncOfficialPrices()} />
        <ReferencePrices />
        <h3>手动约定价（可选）</h3><p className="muted">仅用于未匹配官方价格的文本模型，不能代替生图分项报价。</p>
        <label>管理费率<select aria-label="管理费率" value={rate?.model ?? draftRate?.model ?? ""} onChange={e => setModel(e.target.value)}><option value="">新增模型费率</option>{data.rates.map(r => <option key={r.model}>{r.model}</option>)}{!!data.suggested_base_rates?.length && <optgroup label="已匹配 Google 参考价（待确认）">{data.suggested_base_rates.filter(r => !data.rates.some(saved => saved.model === r.model)).map(r => <option key={r.model} value={r.model}>{r.model} · 待确认</option>)}</optgroup>}</select></label>
        {draftRate && <p className="muted">已填入 models.dev 收录的 Google 文本参考价，请核对与上游的约定后保存。各思考等级共用基础价，已配置的等级专属价不变。</p>}
        <RateEditor key={`${rate?.model ?? draftRate?.model}:${loadedRevision}`} rate={rate} draft={draftRate} rates={data.rates} write={write} />
      </>}
    </fieldset>}
    {editingPlan !== null && <AccessDialog title={plan ? "编辑套餐" : "添加套餐"} busy={busy} close={() => setEditingPlan(null)}>
          {error && <p role="alert" className="error">{error}</p>}
          {stale && <button type="button" disabled={busy} onClick={refresh}>刷新额度</button>}
          <fieldset className="quota-controls" disabled={busy || stale}><PlanEditor key={`${editingPlan}:${loadedRevision}`} plan={plan} write={write} /></fieldset>
        </AccessDialog>}
  </div>;
}

function OfficialPriceList({ prices, onSync }: { prices: OfficialPrices; onSync: () => void }) {
  return <section aria-label="OpenAI 官方价格">
    <div className="section-heading"><h3>OpenAI 官方价格</h3><button onClick={onSync}>更新价格快照</button></div>
    <PriceSnapshotInfo prices={prices} />
    <details><summary>查看官方价格列表</summary><PriceTables prices={prices} /></details>
  </section>;
}

function snapshotTime(value: string | null | undefined, fallback: string) {
  return value ? <time dateTime={value}>{new Date(value).toLocaleString("zh-CN", { hour12: false })}</time> : fallback;
}

export function PriceSnapshotInfo({ prices }: { prices: OfficialPrices | null }) {
  return <>
    <p>更新来源：Gitea 已发布快照（OpenAI 官方定价）</p>
    <p>官方采集时间：{snapshotTime(prices?.collected_at, "未提供")} · 本机同步时间：{snapshotTime(prices?.synced_at, "尚未同步")}</p>
    {prices && <p>{prices.version && <>快照版本：{prices.version} · </>}文本模型 {Object.keys(prices.models).length} 个{prices.image_models && <> · 图像模型 {Object.keys(prices.image_models).length} 个</>}</p>}
  </>;
}

export function PriceTables({ prices }: { prices: OfficialPrices }) {
  const [long, setLong] = useState(false);
  const [fast, setFast] = useState(false);
  const models = Object.entries(fast ? (long ? prices.fast_long_context_models : prices.fast_models) ?? {}
    : long ? prices.long_context_models ?? {} : prices.models);
  const images = Object.entries(prices.image_models ?? {});
  return <>
    <h3>{fast ? "Fast" : "Standard"} 文本价格</h3><label>服务等级<select value={fast ? "fast" : "standard"} onChange={e => setFast(e.target.value === "fast")}><option value="standard">Standard</option><option value="fast">Fast / Priority</option></select></label>
    {fast && prices.fast_collected_at && <p>Fast 价格采集时间：{snapshotTime(prices.fast_collected_at, "未提供")}</p>}<label>输入长度<select aria-label="输入长度" value={long ? "long" : "short"} onChange={e => setLong(e.target.value === "long")}><option value="short">不超过 272,000 token</option><option value="long">超过 272,000 token</option></select></label>
    {!models.length ? <p>暂无此区间的官方价格。</p> : <div className="quota-windows"><table>
      <caption>文本价格（美元 / 百万 token）</caption><thead><tr><th>模型</th>{officialFields.map(f => <th key={f}>{officialLabels[f]}</th>)}</tr></thead>
      <tbody>{models.map(([name, row]) => <tr key={name}><th scope="row">{name}</th>{officialFields.map(f => <td key={f}>{officialPrice(row, f)}</td>)}</tr>)}</tbody>
    </table></div>}
    {!fast && images.length > 0 && <div className="quota-windows"><table>
      <caption>图像报价（按模态分项，美元 / 百万 token）</caption>
      <thead><tr><th>模型</th><th>模态</th><th>输入</th><th>缓存读取</th><th>输出</th></tr></thead>
      <tbody>{images.flatMap(([name, row]) => (["text", "image"] as const).map(modality =>
        <tr key={`${name}:${modality}`}><th scope="row">{name}</th><td>{modality === "text" ? "文本" : "图像"}</td>
          {(["input", "cached_input", "output"] as const).map(f => <td key={f}>{row[modality]?.[f] == null ? "—" : `$${row[modality]?.[f]}`}</td>)}
        </tr>))}</tbody>
    </table></div>}
    {!fast && prices.image_price_note && <p className="muted image-price-note">{prices.image_price_note}</p>}
  </>;
}

function Amount({ label, value, optional = false, positive = false, name }: { label: string; value?: string | null; optional?: boolean; positive?: boolean; name: string }) {
  return <label>{label}<input inputMode="decimal" pattern={`${positive ? "(?=.*[1-9])" : ""}([0-9]+(\\.[0-9]+)?|\\.[0-9]+)`} title={positive ? "请输入大于零的美元金额" : "请输入非负美元金额"} required={!optional} defaultValue={value ?? ""} name={name} /></label>;
}
function PlanEditor({ plan, write }: { plan?: Plan; write: Write }) {
  const [name, setName] = useState(plan?.name ?? "");
  return <form onSubmit={e => {
    e.preventDefault(); const fields = new FormData(e.currentTarget);
    if (plan?.id === "default" && !window.confirm("修改默认套餐将影响使用该套餐的 Key，确认保存？")) return;
    void write(plan ? resource("plans", plan.id) : "/plans", plan ? "PUT" : "POST", { name: name.trim(), limit_5h_usd: fields.get("5h"), limit_7d_usd: fields.get("7d") }, "套餐已保存。");
  }}>
    <div className="quota-fields"><label>套餐名称<input required maxLength={80} value={name} onChange={e => setName(e.target.value)} /></label><Amount positive name="5h" label="5 小时上限（USD）" value={plan?.limit_5h_usd} /><Amount positive name="7d" label="7 天上限（USD）" value={plan?.limit_7d_usd} /></div>
    <div className="quota-actions"><button disabled={!name.trim()}>保存套餐</button>{plan && plan.id !== "default" && <button type="button" className="danger-button" onClick={() => {
      if (window.confirm(`确认删除套餐「${plan.name}」？请先核对关联的 Key。`)) void write(resource("plans", plan.id), "DELETE", {}, "套餐已删除。");
    }}>删除套餐</button>}</div>
  </form>;
}

function RateEditor({ rate, draft, rates, write }: { rate?: Rate; draft?: Rate; rates: Rate[]; write: Write }) {
  const [model, setModel] = useState((rate ?? draft)?.model ?? "");
  const [useFast, setUseFast] = useState(Boolean(rate?.priority));
  const duplicate = !rate && rates.some(r => r.model === model.trim());
  return <form onSubmit={e => {
    e.preventDefault(); const fields = new FormData(e.currentTarget);
    if (duplicate || !model.trim()) return;
    const body = Object.fromEntries(rateFields.map(f => [f, fields.get(f) || null]));
    const priority = useFast ? Object.fromEntries(rateFields.map(f => [f, fields.get("fast-" + f) || null])) : null;
    void write(resource("rates", model.trim()), "PUT", useFast || rate?.priority ? { ...body, priority } : body, "模型费率已保存。");
  }}><p className="muted">单位：美元 / 百万 token。缓存读取和缓存写入可留空。</p>
    <label>模型名称<input required maxLength={200} readOnly={!!(rate || draft)} value={model} onChange={e => setModel(e.target.value)} /></label>
    <div className="quota-fields">{rateFields.map(f => <Amount key={f} name={f} label={rateLabels[f]} value={(rate ?? draft)?.[f]} optional={f === "cache_write" || f === "cached_input"} />)}</div>
    <label><input type="checkbox" checked={useFast} onChange={e => setUseFast(e.target.checked)} />设置 Fast / Priority 约定价</label>
    {useFast && <div className="quota-fields">{rateFields.map(f => <Amount key={f} name={"fast-" + f} label={"Fast " + rateLabels[f]} value={rate?.priority?.[f]} optional={f === "cache_write" || f === "cached_input"} />)}</div>}
    {duplicate && <p className="quota-warning">模型已有费率，请从列表选择后编辑。</p>}
    <div className="quota-actions"><button disabled={!model.trim() || duplicate}>保存费率</button>{rate && <button type="button" className="danger-button" onClick={() => {
      if (window.confirm(`删除「${rate.model}」的约定价？若无可用官方价格，该模型的请求可能被拦截。`)) void write(resource("rates", rate.model), "DELETE", {}, "模型费率已删除。");
    }}>删除费率</button>}</div>
  </form>;
}

export function KeyEditor({ item, plans, write }: { item: KeyQuota; plans: Plan[]; write: Write }) {
  const [planId, setPlanId] = useState(item.plan_id ?? "");
  const [period, setPeriod] = useState<Period>("5h");
  const [reason, setReason] = useState("");
  const [pending, setPending] = useState(false);
  const [audit, setAudit] = useState(false);
  const path = resource("keys", item.key_id);
  const planName = plans.find(p => p.id === item.effective_plan_id)?.name ?? item.effective_plan_id;
  return <>
    <p>生效套餐：<strong>{planName}</strong>{item.plan_id === null ? "（跟随默认）" : "（指定套餐）"}</p>
    <div className="quota-fields"><label>分配套餐<select aria-label="分配套餐" value={planId} onChange={e => setPlanId(e.target.value)}><option value="">跟随默认套餐</option>{plans.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
    <button disabled={planId === (item.plan_id ?? "")} onClick={() => void write(`${path}/plan`, "PUT", { plan_id: planId || null }, "Key 套餐已更新。")}>保存分配</button></div>
    <div className="quota-windows"><table><caption>当前周期额度</caption><thead><tr><th>周期</th><th>已用 / 上限（USD）</th><th>到期时间（本地）</th></tr></thead><tbody>{(["5h", "7d"] as const).map(p => {
      const w = item.windows[p]; return <tr key={p}><th scope="row">{periods[p]}</th><td>{usd(w.used_usd)} / {usd(w.limit_usd)}</td><td>{w.expires_at === null ? "—" : localTime(w.expires_at)}</td></tr>;
    })}</tbody></table></div>
    <details><summary>重置单个周期</summary><form onSubmit={e => {
      e.preventDefault(); if (reason.trim() && window.confirm(`确认重置「${item.key_name}」(${item.key_id}) 的 ${periods[period]} 额度？另一周期不变。原因：${reason.trim()}`)) void write(`${path}/reset`, "POST", { period, reason: reason.trim() }, "所选周期已重置。");
    }}><div className="quota-fields"><label>重置周期<select aria-label="重置周期" value={period} onChange={e => setPeriod(e.target.value as Period)}>{Object.entries(periods).map(([p, label]) => <option value={p} key={p}>{label}</option>)}</select></label><label>重置原因<input required maxLength={300} value={reason} onChange={e => setReason(e.target.value)} /></label></div>
      <button className="danger-button" disabled={!reason.trim()}>重置所选周期</button></form></details>
    <div className="section-heading"><h3>缺账核对 <span>（{item.pending_count} 笔待核对）</span></h3><button aria-expanded={pending} onClick={() => setPending(v => !v)}>{pending ? "收起明细" : "查看待核对请求"}</button></div>
    {pending && <RemoteDetail<{ requests: { request_id: string }[] }> path={`${path}/pending`} label="缺账明细">{data => <PendingEditor item={item} requests={data.requests} path={path} write={write} />}</RemoteDetail>}
    <div className="section-heading"><h3>操作记录</h3><button aria-expanded={audit} onClick={() => setAudit(v => !v)}>{audit ? "收起记录" : "查看操作记录"}</button></div>
    {audit && <RemoteDetail<{ events: AuditEvent[] }> path={`${path}/audit`} label="操作记录">{data => <AuditList events={data.events} />}</RemoteDetail>}
  </>;
}

function RemoteDetail<T>({ path, label, children }: { path: string; label: string; children: (data: T) => React.ReactNode }) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let current = true;
    api<T>(`/api/quota${path}`).then(next => { if (current) setData(next); })
      .catch(err => { if (current) setError(message(err)); });
    return () => { current = false; };
  }, [path, attempt]);
  if (error) return <p role="alert" className="error">读取{label}失败：{error} <button onClick={() => { setError(""); setAttempt(n => n + 1); }}>重试读取{label}</button></p>;
  return data === null ? <p role="status">正在读取{label}…</p> : <>{children(data)}</>;
}

type AuditEvent = { action: string; created_at: number; actor?: string; before_remaining_usd?: string; after_remaining_usd?: string; reason?: string; period?: Period; request_id?: string; amount_usd?: string; before?: unknown; after?: unknown };
const actions: Record<string, string> = { assign: "分配套餐", reset: "重置周期", pending: "缺账待核对", reconcile: "手动核对", recover: "恢复待核对请求" };
function auditValue(value: unknown) {
  if (value === null) return "跟随默认";
  if (typeof value === "string") return value;
  if (value && typeof value === "object" && "used_usd" in value && typeof value.used_usd === "string") return `已用 ${usd(value.used_usd)}`;
  return "—";
}
function AuditList({ events }: { events: AuditEvent[] }) {
  if (!events.length) return <p className="muted">暂无操作记录。</p>;
  return <ul className="quota-audit">{events.map((ev, i) => <li key={i}>
    <strong>{actions[ev.action] ?? ev.action}</strong> · {localTime(ev.created_at)}{ev.actor && ` · ${ev.actor}`}
    {ev.period && ` · ${periods[ev.period]}`}{ev.request_id && ` · 请求 ${ev.request_id}`}{ev.amount_usd != null && ` · ${usd(ev.amount_usd)}`}
    {ev.before_remaining_usd !== undefined && ev.after_remaining_usd !== undefined && ` · 可用额度：${usd(ev.before_remaining_usd)} → ${usd(ev.after_remaining_usd)}`}
    {ev.before !== undefined && ` · 之前：${auditValue(ev.before)}`}{ev.after !== undefined && ` · 之后：${auditValue(ev.after)}`}{ev.reason && <p>原因：{ev.reason}</p>}
  </li>)}</ul>;
}

function PendingEditor({ item, path, requests, write }: { item: KeyQuota; path: string; requests: { request_id: string }[]; write: Write }) {
  const [id, setId] = useState("");
  const [reason, setReason] = useState("");
  if (!requests.length) return <p className="muted">没有待核对请求。</p>;
  return <><p className="quota-warning">请先对照上游账单，核实请求和实际美元金额。不要按估算金额入账。</p>
    <label>待核对请求<select aria-label="待核对请求" value={id} onChange={e => { setId(e.target.value); setReason(""); }}><option value="">选择请求 ID</option>{requests.map(r => <option key={r.request_id}>{r.request_id}</option>)}</select></label>
    {id && <form key={id} onSubmit={e => {
      e.preventDefault(); const amount = String(new FormData(e.currentTarget).get("amount"));
      if (reason.trim() && window.confirm(`为「${item.key_name}」(${item.key_id}) 的请求 ${id} 确认入账 ${usd(amount)}？原因：${reason.trim()}`)) void write(`${path}/reconcile`, "POST", { request_id: id, amount_usd: amount, reason: reason.trim() }, "缺账已核对入账。");
    }}><div className="quota-fields"><Amount name="amount" label="核实金额（USD）" /><label>核对原因<input required maxLength={300} value={reason} onChange={e => setReason(e.target.value)} /></label></div><button className="danger-button" disabled={!reason.trim()}>确认核对入账</button></form>}
  </>;
}
