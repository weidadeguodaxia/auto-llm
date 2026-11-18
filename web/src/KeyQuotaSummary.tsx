import type { KeyQuota, Plan, WindowUsage } from "./QuotaManagement";

export type QuotaSummary = { enabled: boolean; plans: Plan[]; keys: KeyQuota[] };

// Currency arrives as exact decimal strings. Never round large amounts before division.
function units(value: string) {
  if (!/^\d+(?:\.\d{1,18})?$/.test(value) || value.length > 100) return null;
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole + fraction.padEnd(18, "0"));
}
function percentage(window: WindowUsage) {
  const used = units(window.used_usd), limit = window.limit_usd === null ? null : units(window.limit_usd);
  if (used === null || limit === null || limit <= 0n) return null;
  const tenths = (used * 1000n + limit / 2n) / limit;
  return { label: used > 0n && tenths === 0n ? "<0.1%" : used < limit && tenths === 1000n ? ">99.9%" : `${tenths / 10n}${tenths % 10n ? `.${tenths % 10n}` : ""}%`,
    width: Number(tenths > 1000n ? 1000n : tenths) / 10, exceeded: used >= limit };
}

export function QuotaPercent({ window, period, loading }: { window?: WindowUsage; period: string; loading: boolean }) {
  if (!window) return <span className="muted">{loading ? "读取中…" : "—"}</span>;
  if (window.limit_usd === null) return <span className="muted" title={`已用 $${window.used_usd}`}>不限额</span>;
  const value = percentage(window);
  if (!value) return <span className="muted">—</span>;
  const detail = `$${window.used_usd} / $${window.limit_usd}`;
  return <div className={`key-quota-percent${value.exceeded ? " exhausted" : ""}`} title={detail}>
    <span aria-label={`${period}已用 ${value.label}`}>{value.label}</span>
    <span className="key-quota-meter" aria-hidden="true"><span style={{ width: `${value.width}%` }} /></span>
    <small>{detail}</small>
  </div>;
}

export function KeyPlan({ quota, plans, loading }: { quota?: KeyQuota; plans?: Plan[]; loading: boolean }) {
  const plan = plans?.find(p => p.id === quota?.effective_plan_id);
  return <div className="key-plan"><span>{plan?.name ?? (loading ? "读取中…" : "—")}</span>
    {plan && quota?.plan_id === null && <small>跟随默认</small>}
    {!!quota?.pending_count && <small className="error">{quota.pending_count} 笔待核账</small>}
  </div>;
}
