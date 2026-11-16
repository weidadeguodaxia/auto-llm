import { useEffect, useRef, useState } from "react";
import { ArrowUpToLine, Loader2, RotateCcw } from "lucide-react";
import { api, ApiError } from "./types";
import "./system-update.css";

type UpdateJob = {
  id: string;
  target_version: string;
  phase: string;
  status: "queued" | "running" | "succeeded" | "failed";
  error_code: string | null;
  created_at: number;
  updated_at: number;
};
type UpdateSnapshot = {
  enabled: boolean;
  configured: boolean;
  running_version: string;
  installed_version: string;
  latest: null | { version: string; commit: string; notes: string };
  checked_at: number | null;
  job: UpdateJob | null;
  history: UpdateJob[];
  updater_online: boolean;
};
type Action = "refresh" | "check" | "install";
const CONFIRM = "升级且不备份";
const PHASES = [
  ["queued", "等待执行"], ["downloading", "下载版本"], ["verifying", "校验文件"],
  ["preparing", "准备升级"], ["preflight", "升级前检查"], ["draining", "等待请求结束"],
  ["stopping", "停止主服务"], ["migrating", "迁移数据"], ["switching", "切换版本"],
  ["starting", "启动主服务"], ["verifying_service", "验证服务"], ["completed", "完成"],
] as const;
const STATUS = { queued: "已排队", running: "执行中", succeeded: "已成功", failed: "已失败" };
const active = (job: UpdateJob | null) => job?.status === "queued" || job?.status === "running";
const phaseLabel = (phase: string) => PHASES.find(([id]) => id === phase)?.[1] ?? `未知阶段（${phase}）`;
// Update API timestamps are interpreted as Unix seconds, matching the backend's numeric timestamps.
const date = (seconds: number | null) => seconds === null ? "—"
  : new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });

// The shared helper selects POST and adds CSRF only for a defined body.
// JSON.stringify returns undefined here, so fetch sends NO body (not {} or null).
const bodylessPost = { toJSON: () => undefined };

// Compare SemVer without lexicographic mistakes (1.10 > 1.9), ignoring v/build metadata.
// Unknown formats fail closed; the server must still enforce upgrade eligibility.
function compareVersions(left: string, right: string): number | null {
  const parse = (value: string) => /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([\da-zA-Z-]+(?:\.[\da-zA-Z-]+)*))?(?:\+[\da-zA-Z-]+(?:\.[\da-zA-Z-]+)*)?$/.exec(value);
  const a = parse(left);
  const b = parse(right);
  if (!a || !b) return null;
  for (let i = 1; i <= 3; i++) {
    if (BigInt(a[i]) !== BigInt(b[i])) return BigInt(a[i]) > BigInt(b[i]) ? 1 : -1;
  }
  if (a[4] === b[4]) return 0;
  if (!a[4]) return 1;
  if (!b[4]) return -1;
  const ap = a[4].split(".");
  const bp = b[4].split(".");
  for (let i = 0; i < Math.max(ap.length, bp.length); i++) {
    if (ap[i] === undefined) return -1;
    if (bp[i] === undefined) return 1;
    if (ap[i] === bp[i]) continue;
    const an = /^\d+$/.test(ap[i]);
    const bn = /^\d+$/.test(bp[i]);
    if (an && bn) {
      if (BigInt(ap[i]) === BigInt(bp[i])) continue;
      return BigInt(ap[i]) > BigInt(bp[i]) ? 1 : -1;
    }
    if (an !== bn) return an ? -1 : 1;
    return ap[i] > bp[i] ? 1 : -1;
  }
  return 0;
}

function ConfirmInstall({ version, allowed, onCancel, onConfirm }: {
  version: string; allowed: boolean; onCancel: () => void; onConfirm: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const cancelButton = useRef<HTMLButtonElement>(null);
  const [confirmation, setConfirmation] = useState("");
  useEffect(() => {
    const element = dialog.current!;
    const opener = document.activeElement;
    element.showModal();
    cancelButton.current?.focus();
    return () => {
      element.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);
  return <dialog ref={dialog} className="system-update-dialog" aria-labelledby="update-confirm-title"
    aria-describedby="update-confirm-warning" onCancel={onCancel}>
    <form onSubmit={(event) => { event.preventDefault(); if (allowed && confirmation === CONFIRM) onConfirm(); }}>
      <h2 id="update-confirm-title">确认升级到 {version}</h2>
      <div id="update-confirm-warning" className="system-update-warning">
        <p><strong>此次升级不备份，也不提供降级或自动回滚。</strong></p>
        <p>数据迁移可能不可逆。升级会停止主服务，中断 API 和管理页面；此时浏览器无法读取更新状态。恢复后可能需要重新登录。</p>
      </div>
      <label htmlFor="update-confirm-input">输入“{CONFIRM}”以确认风险</label>
      <input id="update-confirm-input" value={confirmation} onChange={(event) => setConfirmation(event.target.value)}
        autoComplete="off" spellCheck={false} aria-describedby="update-confirm-warning" />
      {!allowed && <p role="status">当前状态不允许升级。请取消后刷新状态，再重新确认。</p>}
      <div className="system-update-actions">
        <button type="button" ref={cancelButton} onClick={onCancel}>取消</button>
        <button type="submit" className="primary-button" disabled={!allowed || confirmation !== CONFIRM}>{CONFIRM}</button>
      </div>
    </form>
  </dialog>;
}

export default function SystemUpdate() {
  const [snapshot, setSnapshot] = useState<UpdateSnapshot | null>(null);
  const [busy, setBusy] = useState<Action | null>("refresh");
  const [error, setError] = useState("");
  const [fresh, setFresh] = useState(false);
  const [readAt, setReadAt] = useState<number | null>(null);
  const [confirmation, setConfirmation] = useState<{ version: string; retry: boolean } | null>(null);
  const request = useRef<(action: Action, version?: string) => void>(() => {});

  useEffect(() => {
    let disposed = false;
    let inFlight = false;
    let timer: ReturnType<typeof setTimeout>;
    let current: UpdateSnapshot | null = null;
    let sessionExpired = false;
    async function run(action: Action, version?: string) {
      if (disposed || inFlight || sessionExpired) return;
      clearTimeout(timer);
      inFlight = true;
      setBusy(action);
      try {
        if (action === "install") {
          const job = await api<UpdateJob>("/api/updates/install", { version, confirm: CONFIRM });
          if (disposed) return;
          if (current) current = { ...current, job };
        } else {
          const next = action === "check"
            ? await api<UpdateSnapshot>("/api/updates/check", bodylessPost)
            : await api<UpdateSnapshot>("/api/updates");
          if (disposed) return;
          current = next;
          setReadAt(Date.now() / 1000);
        }
        setSnapshot(current);
        setFresh(true);
        setError("");
      } catch (err) {
        if (disposed) return;
        setFresh(false);
        if (err instanceof ApiError && err.status === 401) {
          sessionExpired = true; // The shared helper returns the app to login.
          return;
        }
        const status = err instanceof ApiError ? `（HTTP ${err.status}）` : "";
        setError(action === "install"
          ? `升级请求未获确认${status}。可能已被接收，请先刷新状态，勿重复提交。`
          : action === "check"
            ? `检查更新失败${status}。请确认更新源配置及网络后重试；下方保留上次结果。`
            : `暂时无法读取更新状态${status}。正在等待重新连接；下方若有数据，仅为上次快照。`);
      } finally {
        inFlight = false;
        if (!disposed) {
          setBusy(null);
          // Schedule AFTER completion: slow reads, manual checks and installs never overlap.
          if (!sessionExpired) timer = setTimeout(() => void run("refresh"),
            action === "install" ? 0 : active(current?.job ?? null) ? 3000 : 30000);
        }
      }
    }
    request.current = (action, version) => { void run(action, version); };
    // Deferring the first read also avoids duplicate requests under StrictMode effect replay.
    timer = setTimeout(() => void run("refresh"), 0);
    return () => {
      disposed = true;
      clearTimeout(timer);
      request.current = () => {};
    };
  }, []);

  const job = snapshot?.job ?? null;
  const isActive = active(job);
  const ready = !!snapshot && snapshot.enabled && snapshot.configured && snapshot.updater_online;
  const canInstall = ready && fresh && !isActive && !busy;
  function eligible(version: string, retry = false) {
    if (!snapshot) return false;
    const installed = compareVersions(version, snapshot.installed_version);
    const running = compareVersions(version, snapshot.running_version);
    return installed !== null && running !== null
      && installed >= 0 && running >= 0 && (retry || (installed > 0 && running > 0));
  }
  const latest = snapshot?.latest;
  const latestIsNew = !!latest && eligible(latest.version);
  const sameVersion = !!latest && !!snapshot && compareVersions(latest.version, snapshot.installed_version) === 0;
  const retryExists = (version: string) => job?.status === "failed" && job.target_version === version;
  const confirmAllowed = !!confirmation && canInstall && eligible(confirmation.version, confirmation.retry)
    && (confirmation.retry ? retryExists(confirmation.version) : latest?.version === confirmation.version);
  const unavailable = !snapshot ? "读取更新状态后才能检查或升级。"
    : !snapshot.configured ? "更新配置不完整：请由部署管理员配置更新源及更新执行器，然后刷新状态。"
    : !snapshot.enabled ? "系统更新未启用：请由部署管理员启用更新功能。仍可手动检查版本。"
    : !snapshot.updater_online ? "更新执行器离线：请由部署管理员检查执行器进程及其连接。恢复在线后才能升级。"
    : "";
  function retryButton(item: UpdateJob) {
    if (item.status !== "failed") return null;
    const supported = eligible(item.target_version, true);
    return <button disabled={!canInstall || !supported}
      title={!supported ? "不允许降级，或版本格式无法比较" : undefined}
      onClick={() => setConfirmation({ version: item.target_version, retry: true })}>
      重试 {item.target_version}
    </button>;
  }

  return <div className="system-update">
    <div className="page-title">
      <div><h1>系统更新</h1><p>检查发布版本，查看升级任务与服务恢复状态。</p></div>
      <div className="system-update-actions">
        <button onClick={() => request.current("refresh")} disabled={!!busy}>
          <RotateCcw size={14} aria-hidden="true" /> 刷新状态
        </button>
        <button onClick={() => request.current("check")} disabled={!snapshot?.configured || !!busy || isActive}>
          {busy === "check" && <Loader2 size={14} className="spin" aria-hidden="true" />}
          {busy === "check" ? "正在检查…" : "检查更新"}
        </button>
      </div>
    </div>
    <div className="system-update-warning">
      <strong>升级不备份，不支持降级或自动回滚。</strong>
      <p>请确认已接受数据迁移风险并安排维护窗口。主服务停止期间，管理页面和状态接口均不可用；恢复后可刷新重连，若会话失效请重新登录。长时间未恢复时，请由部署管理员检查服务，不能仅依赖此页面。</p>
    </div>
    {error && <div className="system-update-message" role="alert">{error}</div>}
    {unavailable && <p className="system-update-message">{unavailable}</p>}
    {!snapshot ? <section className="panel" role="status">
      <h2>更新状态</h2><p>{busy ? "正在读取…" : "尚未取得状态，请重试刷新。不会自动提交升级请求。"}</p>
    </section> : <>
      <section className="panel" aria-labelledby="update-version-title">
        <div className="system-update-heading">
          <h2 id="update-version-title">版本与可用性</h2>
          <span className="muted">{fresh ? "状态读取于" : "上次读取于"} {date(readAt)}</span>
        </div>
        <dl className="system-update-versions">
          <div><dt>运行版本</dt><dd>{snapshot.running_version || "—"}</dd></div>
          <div><dt>已安装版本</dt><dd>{snapshot.installed_version || "—"}</dd></div>
          <div><dt>最新发布</dt><dd>{latest?.version ?? "—"}</dd></div>
          <div><dt>更新执行器{!fresh ? "（上次状态）" : ""}</dt><dd>{snapshot.updater_online ? "在线" : "离线"}</dd></div>
        </dl>
        {snapshot.running_version !== snapshot.installed_version && <p className="system-update-message">
          运行版本与已安装版本不一致；不代表升级完成，请结合任务结果确认服务恢复。
        </p>}
        <div className="system-update-heading">
          <p>{!latest
            ? snapshot.checked_at === null ? "尚未检查发布版本。" : "上次检查未发现可用更新。"
            : sameVersion ? job?.status === "failed" && job.target_version === latest.version
              ? "此版本已安装，但上次升级失败；请查看任务并按需重试。"
              : "已安装最新发布版本，无需重复升级。"
              : latestIsNew ? `可升级到 ${latest.version}。`
                : "最新发布版本不高于当前版本，或版本格式无法比较；不提供降级。"}
          </p>
          {latestIsNew && <button className="primary-button" disabled={!canInstall}
            onClick={() => setConfirmation({ version: latest!.version, retry: false })}>
            <ArrowUpToLine size={14} aria-hidden="true" /> 升级到 {latest!.version}
          </button>}
        </div>
        <p className="muted">最近检查：{snapshot.checked_at === null ? "尚未检查" : date(snapshot.checked_at)} · 仅刷新状态不会检查发布源</p>
        {latest && <details className="system-update-notes">
          <summary>发布说明与提交</summary>
          <p>提交：<code>{latest.commit || "—"}</code></p>
          <p className="system-update-release-notes">{latest.notes || "此版本未提供发布说明。"}</p>
        </details>}
      </section>
      <section className="panel" aria-labelledby="update-job-title">
        <div className="system-update-heading"><h2 id="update-job-title">当前任务</h2>
          <span className="muted">{isActive ? "任务活动期间每 3 秒刷新状态" : "每 30 秒刷新状态，也可手动刷新"}</span>
        </div>
        {!job ? <p className="muted">暂无升级任务。</p> : <>
          <div className="system-update-heading">
            <p aria-live="polite">目标 {job.target_version} · <span className={`system-update-status ${job.status}`}>{STATUS[job.status]}</span> · {phaseLabel(job.phase)}</p>
            {retryButton(job)}
          </div>
          <p className="muted">任务 <code>{job.id}</code> · 创建 {date(job.created_at)} · 更新 {date(job.updated_at)}</p>
          {job.error_code && <p className="system-update-message">错误代码：<code>{job.error_code}</code>。请由部署管理员排查原因后再重试。</p>}
          <ol className="system-update-stages" aria-label="升级阶段（仅标记服务端报告的当前阶段）">
            {PHASES.map(([id, label]) => <li key={id} aria-current={job.phase === id ? "step" : undefined}>
              {label}{job.phase === id && <span> · {STATUS[job.status]}</span>}
            </li>)}
          </ol>
          {isActive && <p className="muted">等待实际阶段回报，不估算百分比。主服务停止时可能暂时断连，恢复后继续读取状态。</p>}
          {job.status === "failed" && <p className="muted">失败后可重新确认并重试同一版本；重试不代表数据已恢复，也不会执行降级。</p>}
        </>}
      </section>
      <section className="panel" aria-labelledby="update-history-title">
        <h2 id="update-history-title">升级历史</h2>
        {!snapshot.history.length ? <p className="muted">暂无升级历史。</p> : <ul className="system-update-history">
          {snapshot.history.map((item) => <li key={item.id}>
            <div>
              <p>{item.target_version} · <span className={`system-update-status ${item.status}`}>{STATUS[item.status]}</span> · {phaseLabel(item.phase)}</p>
              <p className="muted">任务 <code>{item.id}</code> · 创建 {date(item.created_at)} · 更新 {date(item.updated_at)}</p>
              {item.error_code && <p className="muted">错误代码：<code>{item.error_code}</code></p>}
            </div>
          </li>)}
        </ul>}
      </section>
    </>}
    {confirmation && <ConfirmInstall version={confirmation.version} allowed={confirmAllowed}
      onCancel={() => setConfirmation(null)} onConfirm={() => {
        if (!confirmAllowed) return;
        request.current("install", confirmation.version);
        setConfirmation(null);
      }} />}
  </div>;
}
