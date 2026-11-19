import { useEffect, useState } from "react";
import type { KeyQuota, Plan, WindowUsage } from "./QuotaManagement";

export type QuotaSummary = { enabled: boolean; plans: Plan[]; keys: KeyQuota[] };

// Currency arrives as exact decimal strings. Never round large amounts before division.
function units(value: string) {
  if (!/^\d+(?:\.\d{1,18})?$/.test(value) || value.length > 100) return null;
  const [whole, fraction = ""] = value.split(".");
  return BigInt(whole + fraction.padEnd(18, "0"));
}
// Compare exact ratios, rather than the rounded percentages shown in the table.
export function compareUsage(a?: WindowUsage, b?: WindowUsage) {
  const ratio = (window?: WindowUsage) => {
    if (!window || window.limit_usd === null) return null;
    const used = units(window.used_usd), limit = units(window.limit_usd);
    return used === null || limit === null || limit <= 0n ? null : { used, limit };
  };
  const left = ratio(a), right = ratio(b);
  if (!left || !right) return left ? -1 : right ? 1 : 0;
  const difference = left.used * right.limit - right.used * left.limit;
  return difference > 0n ? -1 : difference < 0n ? 1 : 0;
}
// Round decimal strings using integer arithmetic; the ledger remains unchanged.
function money(value: string) {
  const amount = units(value);
  if (amount === null) return "—";
  const cents = (amount + 5000000000000000n) / 10000000000000000n;
  return `$${cents / 100n}.${(cents % 100n).toString().padStart(2, "0")}`;
}
function resetTime(seconds: number | null) {
  if (seconds === null) return "重置：暂无（下次请求开始）";
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? "重置时间未知" : `重置：${date.toLocaleString()}`;
}
function percentage(window: WindowUsage) {
  const used = units(window.used_usd), limit = window.limit_usd === null ? null : units(window.limit_usd);
  if (used === null || limit === null || limit <= 0n) return null;
  const tenths = (used * 1000n + limit / 2n) / limit;
  return { label: used > 0n && tenths === 0n ? "<0.1%" : used < limit && tenths === 1000n ? ">99.9%" : `${tenths / 10n}${tenths % 10n ? `.${tenths % 10n}` : ""}%`,
    width: Number(tenths > 1000n ? 1000n : tenths) / 10, exceeded: used >= limit };
}

function ResetCountdown({ expiresAt }: { expiresAt: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const update = () => {
      if (timer !== undefined) clearTimeout(timer);
      const current = Date.now();
      setNow(current);
      const remaining = expiresAt * 1000 - current;
      if (remaining > 0 && document.visibilityState !== "hidden") {
        timer = setTimeout(update, (remaining % 60000 || 60000) + 10);
      }
    };
    update();
    document.addEventListener("visibilitychange", update);
    return () => { if (timer !== undefined) clearTimeout(timer); document.removeEventListener("visibilitychange", update); };
  }, [expiresAt]);
  if (!Number.isFinite(expiresAt) || Number.isNaN(new Date(expiresAt * 1000).getTime())) return null;
  const remaining = expiresAt * 1000 - now;
  if (remaining <= 0) return <span className="key-quota-countdown">已到期，待刷新</span>;
  const minutes = Math.ceil(remaining / 60000);
  return <span className="key-quota-countdown">距重置 {Math.floor(minutes / 60)}小时{minutes % 60}分</span>;
}

export function QuotaPercent({ window, period, loading }: { window?: WindowUsage; period: string; loading: boolean }) {
  if (!window) return <span className="muted">{loading ? "读取中…" : "—"}</span>;
  const value = window.limit_usd === null ? null : percentage(window);
  const detail = `${money(window.used_usd)} / ${window.limit_usd === null ? "不限额" : money(window.limit_usd)}`;
  const exact = `已用 $${window.used_usd} / ${window.limit_usd === null ? "不限额" : `$${window.limit_usd}`}`;
  return <div className={`key-quota-percent${value?.exceeded ? " exhausted" : ""}`} title={exact}>
    <div className="key-quota-heading">
      {window.expires_at !== null && <ResetCountdown expiresAt={window.expires_at} />}
      <span className="key-quota-value" aria-label={`${period}已用 ${value?.label ?? (window.limit_usd === null ? "不限额" : "—")}`}>{value?.label ?? (window.limit_usd === null ? "不限额" : "—")}</span>
    </div>
    {value && <span className="key-quota-meter" aria-hidden="true"><span style={{ width: `${value.width}%` }} /></span>}
    <small>{detail}</small>
    <small>{resetTime(window.expires_at)}</small>
  </div>;
}

export function KeyPlan({ quota, plans, loading }: { quota?: KeyQuota; plans?: Plan[]; loading: boolean }) {
  const plan = plans?.find(p => p.id === quota?.effective_plan_id);
  return <div className="key-plan"><span>{plan?.name ?? (loading ? "读取中…" : "—")}</span>
    {plan && quota?.plan_id === null && <small>跟随默认</small>}
    {!!quota?.pending_count && <small className="error">{quota.pending_count} 笔待核账</small>}
  </div>;
}
