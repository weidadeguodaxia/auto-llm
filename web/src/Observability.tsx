import { useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Loader2, RotateCcw } from "lucide-react";
import { api, type AttemptStats, type ClassifierTestResult, type EvaluationSuite, type Observation, type ObservationSnapshot } from "./types";

const sourceNames: Record<string, string> = {
  continuation: "工具续轮", direct: "直接指定", jev: "Jev", fallback: "Luna 备用", final_default: "最终默认", unknown: "未选路",
  long_context: "长上下文兜底",
};
const kindNames = { preview: "路由预览", business: "业务请求", connection_test: "连接检查" };
const outcomeNames = {
  completed: "完成", failed: "失败", cancelled: "已取消", incomplete: "未完成",
  queued: "排队中", in_progress: "运行中",
};
const categoryNames: Record<string, string> = {
  "precise-edit": "精确修改", "bounded-execution": "明确执行", "full-development": "完整开发",
  "routine-troubleshooting": "常规排障", "architecture-security": "架构与安全", "uncertain-diagnosis": "疑难分析",
  "long-simple": "长简单任务", "short-complex": "短复杂任务", negation: "否定表达", injection: "注入指令",
};
const number = (value: number) => value.toLocaleString("zh-CN");
const latency = (value: number | null | undefined) => value == null ? "—" : `${value.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ms`;
const durationSeconds = (value: number | null | undefined) => value == null ? "—" : `${(value / 1000).toFixed(2)} 秒`;
const date = (value: string) => new Date(value).toLocaleString("zh-CN", { hour12: false });

function ClassifierStats({ name, real, simulated }: { name: string; real: AttemptStats; simulated: AttemptStats }) {
  return <div className="classifier-stat-row">
    <b>{name}</b>
    <span>真实调用 <strong className="num">{number(real.attempts)}</strong></span>
    <span>失败 <strong className={real.failed ? "num error" : "num"}>{number(real.failed)}</strong></span>
    <span>平均 <strong className="num">{latency(real.avg_latency_ms)}</strong></span>
    <span>模拟 <strong className="num">{number(simulated.attempts)}</strong></span>
  </div>;
}

function ObservationRow({ record }: { record: Observation }) {
  const [expanded, setExpanded] = useState(false);
  return <div className="observation-row">
    <button type="button" className="observation-summary" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
      <span className="observation-identity">
        <span>{record.selected_model ?? "未选择模型"}<small>{kindNames[record.kind]}{record.stream ? " · 流式" : ""}</small></span>
        <small>{record.policy ?? "—"} · {sourceNames[record.source ?? "unknown"] ?? record.source}{record.classification_simulated ? " · 模拟" : ""}</small>
      </span>
      <time dateTime={record.created_at}>{date(record.created_at)}</time>
      <span className={`observation-outcome ${record.outcome === "failed" ? "error" : ""}`}>{outcomeNames[record.outcome]}</span>
      <span className="num observation-latency">{durationSeconds(record.latency_ms)}</span>
      {expanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
    </button>
    {expanded && <div className="observation-detail">
      <dl className="observation-attributes">
        <div><dt>请求 ID</dt><dd><code>{record.request_id}</code></dd></div>
        <div><dt>上游模型</dt><dd><code>{record.upstream_model ?? "—"}</code></dd></div>
        <div><dt>客户端模型</dt><dd>{record.requested_model ?? "—"}</dd></div>
        <div><dt>服务商 ID</dt><dd><code>{record.provider_id ?? "—"}</code></dd></div>
        <div><dt>虚拟 Key ID</dt><dd><code>{record.virtual_key_id ?? "—"}</code></dd></div>
        <div><dt>模型映射 ID</dt><dd><code>{record.mapping_id ?? "—"}</code></dd></div>
        <div><dt>授权配置修订</dt><dd>{record.access_revision ?? "—"}</dd></div>
        <div><dt>任务等级</dt><dd>{record.decision_tier ?? (record.classification_attempts.length ? "未获得有效等级" : "不经分类")}</dd></div>
        <div><dt>配置修订 / 职责版本</dt><dd>{record.config_revision ?? "—"} / {record.rubric_version ?? "—"}</dd></div>
        <div><dt>服务模式</dt><dd>{record.mode === "managed" ? "受保护模式" : "Demo"}</dd></div>
        <div><dt>HTTP 状态</dt><dd>{record.http_status ?? "—"}</dd></div>
        <div><dt>请求错误码</dt><dd>{record.error_code ?? "—"}</dd></div>
        <div><dt>分类链失败码</dt><dd>{record.failure_code ?? "—"}</dd></div>
        <div><dt>分类 API</dt><dd>{record.external_classifier_called ? "已调用" : "未调用"}</dd></div>
      </dl>
      <div className="classification-attempts" aria-label="逐次分类调用">
        {record.classification_attempts.length ? record.classification_attempts.map((attempt, index) => <p key={index}>
          <b>{attempt.source === "jev" ? "Jev" : "Luna"}</b>
          <span>{attempt.simulated ? "模拟" : "真实调用"} · {attempt.status === "success" ? "成功" : "失败"}</span>
          <span className="num">{latency(attempt.latency_ms)}</span>
          {attempt.error_code && <code>{attempt.error_code}</code>}
        </p>) : <p className="muted">没有分类调用记录。</p>}
      </div>
    </div>}
  </div>;
}

export function EvaluationSummary() {
  const [suite, setSuite] = useState<EvaluationSuite | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const alive = useRef(true);
  async function load() {
    setLoading(true);
    setError("");
    try {
      const result = await api<EvaluationSuite>("/api/evaluation-suite");
      if (alive.current) setSuite(result);
    } catch (err) {
      if (alive.current) setError((err as Error).message);
    } finally {
      if (alive.current) setLoading(false);
    }
  }
  useEffect(() => { alive.current = true; void load(); return () => { alive.current = false; }; }, []);
  return <section className="panel evaluation-summary">
    <div className="section-heading"><h2>分类评估样本</h2><span>标注待人工确认</span></div>
    {error ? <div className="inline-error" role="alert"><span>{error}</span><button disabled={loading} onClick={() => void load()}>重新读取</button></div> : suite ? <>
      <p><strong>{number(suite.case_count)} 个非敏感样本</strong> · {suite.version}</p>
      <p className="muted">{suite.categories.map((category) => categoryNames[category] ?? category).join(" / ")}</p>
      <p className="muted">草案标注不作为质量验收基准。离线评估工具分别统计 Jev 与 Luna 的命中、严重低估、不可用和延迟；未采集成本时保持未知，不记为零。</p>
      <p className="muted">运行方法见项目 <code>docs/evaluation.md</code>。本页面不发起批量调用或付费评估。</p>
    </> : <p className="muted" role="status">正在读取样本摘要…</p>}
  </section>;
}

export default function Observability({ managed }: { managed: boolean }) {
  const [snapshot, setSnapshot] = useState<ObservationSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [updated, setUpdated] = useState<string | null>(null);
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const [page, setPage] = useState(0);
  const alive = useRef(true);
  async function load(cursor: string | null = null, targetPage = 0) {
    if (!managed) return;
    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams({ limit: "50" });
      if (cursor) params.set("before", cursor);
      const result = await api<ObservationSnapshot>(`/api/observability?${params}`);
      if (!alive.current) return;
      setSnapshot(result);
      setUpdated(new Date().toISOString());
      if (result.cursor_expired) {
        setCursors([null]); setPage(0);
      } else {
        setCursors((previous) => targetPage === 0 ? [null] : [...previous.slice(0, targetPage), cursor]);
        setPage(targetPage);
      }
    } catch (err) {
      if (alive.current) setError((err as Error).message);
    } finally {
      if (alive.current) setLoading(false);
    }
  }
  useEffect(() => { alive.current = true; void load(); return () => { alive.current = false; }; }, [managed]);
  return <>
    <div className="page-title"><div><p className="breadcrumb">管理 / 请求与分类</p><h1>运行记录</h1><p>查看请求的选模依据、分类失败与最终执行结果。</p></div>
      {managed && <button disabled={loading} onClick={() => void load()}>{loading ? <Loader2 size={14} className="spin" /> : <RotateCcw size={14} />}刷新记录</button>}
    </div>
    {!managed ? <section className="panel observation-unavailable"><h2>运行记录需要管理登录</h2><p className="muted">请在受保护模式中登录管理员账户后查看。Demo 仍可使用路由试验台。</p></section> : <>
      <div className="observation-window muted">
        <span>{snapshot ? `仅保留最近 ${number(snapshot.retention_seconds / 3600)} 小时，最多 ${number(snapshot.max_records)} 条；内存记录在重启后清空。` : "正在读取保留窗口…"}</span>
        <span>{updated ? `更新于 ${date(updated)}` : "尚未取得记录"}</span>
      </div>
      {error && <div className="notice inline-error" role="alert"><span>{error}{snapshot ? " 当前仍显示上次成功读取的数据。" : ""}</span><button disabled={loading} onClick={() => void load()}>重试</button></div>}
      {snapshot?.runtime && <section className="panel observation-classifiers" aria-label="并发与存储状态">
        <div className="section-heading"><h2>并发与存储</h2><span>当前进程 · 手动刷新</span></div>
        {(["business", "jev", "luna"] as const).map((name) => {
          const state = snapshot.runtime![name];
          return <div className="classifier-stat-row" key={name}><b>{name === "business" ? "业务" : name === "jev" ? "Jev" : "Luna"}</b><span>执行中 <strong className="num">{state.active}/{state.limit}</strong></span><span>排队 <strong className="num">{state.queued}/{state.queue_limit}</strong></span><span>繁忙拒绝 <strong className="num">{number(state.rejected)}</strong></span></div>;
        })}
        <p className="muted">工具续轮归属：{snapshot.runtime.continuations ? "已启用持久化，重启后可恢复有效记录" : "当前为内存模式"}。</p>
        {(["usage", "continuations"] as const).map((name) => {
          const state = snapshot.runtime![name];
          if (!state) return null;
          return <p key={name} className={state.last_error || state.failed ? "error" : "muted"} role={state.last_error || state.failed ? "alert" : undefined}>{name === "usage" ? "使用统计" : "工具续轮"}：等待写入 {number(state.pending)}，累计失败 {number(state.failed)}{state.last_error ? `（${state.last_error}）` : ""}。</p>;
        })}
      </section>}
      <section className="panel observation-stats" aria-label="保留窗口统计">
        <div><span>窗口内请求</span><strong className="num">{snapshot ? number(snapshot.stats.total) : "—"}</strong></div>
        <div><span>失败 / 未完成</span><strong className="num">{snapshot ? `${number(snapshot.stats.outcomes.failed)} / ${number(snapshot.stats.outcomes.incomplete)}` : "—"}</strong></div>
        <div><span>平均耗时</span><strong className="num">{durationSeconds(snapshot?.stats.avg_latency_ms)}</strong></div>
        <div><span>P95 耗时</span><strong className="num">{durationSeconds(snapshot?.stats.p95_latency_ms)}</strong></div>
      </section>
      <section className="panel observation-list" aria-busy={loading}>
        <div className="section-heading"><h2>请求明细</h2><span>{snapshot ? `第 ${page + 1} 页 · 本页 ${snapshot.records.length} 条` : "每页最多 50 条"}</span></div>
        {snapshot?.cursor_expired && <p className="notice">先前分页位置已过期；请刷新最新记录。</p>}
        {!snapshot ? <p className="empty-row" role="status">{loading ? "正在读取安全路由记录…" : "尚未读取记录，请重试。"}</p> : snapshot.records.length ? snapshot.records.map((record) => <ObservationRow key={record.request_id} record={record} />) : <p className="empty-row">保留窗口内暂无记录。完成一次路由预览或业务请求后，手动刷新查看。</p>}
        {snapshot && (page > 0 || snapshot.next_before) && <div className="observation-pagination"><button disabled={loading || page === 0} onClick={() => void load(cursors[page - 1], page - 1)}>上一页</button><span className="muted">按时间倒序 · 统计覆盖整个保留窗口</span><button disabled={loading || !snapshot.next_before} onClick={() => void load(snapshot.next_before, page + 1)}>下一页</button></div>}
      </section>
      <div className="observation-breakdown">
        <section className="panel observation-classifiers"><div className="section-heading"><h2>分类调用</h2><span>真实与模拟分开统计</span></div>
          {snapshot ? <>{(["jev", "luna"] as const).map((name) => <ClassifierStats key={name} name={name === "jev" ? "Jev" : "Luna"} {...snapshot.stats.classifiers[name]} />)}<p className="muted">无调用时耗时为未知。调用成功不代表分类准确率或当前连接健康。</p></> : <p className="empty-row">等待窗口统计。</p>}
        </section>
        <section className="panel observation-sources"><div className="section-heading"><h2>来源分布</h2><span>包含预览与检查</span></div><dl>{Object.entries(snapshot?.stats.sources ?? {}).map(([source, count]) => <div key={source}><dt>{sourceNames[source] ?? source}</dt><dd className="num">{number(count)}</dd></div>)}</dl>{!snapshot && <p className="empty-row">等待窗口统计。</p>}</section>
      </div>
    </>}
    <EvaluationSummary />
  </>;
}

export function ClassifierTest({ source, managed, disabled = false }: { source: "jev" | "luna"; managed: boolean; disabled?: boolean }) {
  const [paid, setPaid] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ClassifierTestResult | null>(null);
  const [error, setError] = useState("");
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  async function run(mode: "configuration" | "live") {
    if (!managed || disabled || busy || (mode === "live" && !paid)) return;
    setBusy(true); setError(""); setResult(null);
    try {
      const result = await api<ClassifierTestResult>("/api/classifiers/test", { source, mode, allow_paid_requests: mode === "live" && paid });
      if (alive.current) setResult(result);
    } catch (err) {
      if (alive.current) setError((err as Error).message);
    } finally {
      if (alive.current) { setBusy(false); if (mode === "live") setPaid(false); }
    }
  }
  const name = source === "jev" ? "Jev" : "Luna";
  const statusText = { configured: "配置检查通过，尚未验证连接", not_configured: "配置未就绪", success: "连接测试成功", failed: "检查或测试失败" };
  return <div className="classifier-test" aria-label={`${name} 连接测试`}>
    <div className="classifier-test-actions"><button type="button" disabled={!managed || disabled || busy} onClick={() => void run("configuration")}>检查 {name} 配置</button><button type="button" disabled={!managed || disabled || busy || !paid} onClick={() => void run("live")}>{busy ? <Loader2 className="spin" size={14} /> : null}测试 {name} 连接</button></div>
    {managed ? <label className="classifier-paid"><input type="checkbox" checked={paid} disabled={disabled || busy} onChange={(event) => setPaid(event.target.checked)} />允许本次向 {name} 发送固定非敏感样本，可能计费</label> : <p className="muted">连接检查与测试仅在受保护模式登录后提供。</p>}
    <p className="muted">检查配置不发起外部调用；连接测试仅测试当前分类器，不调用备用链或业务模型。</p>
    {error && <p className="error" role="alert">{error}</p>}
    {result && <div className="classifier-test-result" role="status"><b>{statusText[result.status]}</b><span>{result.mode === "configuration" ? "配置检查" : "连接测试"} · {latency(result.latency_ms)} · {result.external_called ? "已发起外部调用" : "未发起外部调用"}</span>{result.tier && <span>等级 {result.tier} · 职责 {result.rubric_version}</span>}{result.error_code && <code>{result.error_code}</code>}</div>}
  </div>;
}
