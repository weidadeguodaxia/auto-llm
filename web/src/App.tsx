import { useEffect, useRef, useState } from "react";
import {
  Activity,
  ArrowRight,
  ArrowUpRight,
  ArrowUpToLine,
  Check,
  ChevronRight,
  CircleAlert,
  CircleHelp,
  GitBranch,
  Layers3,
  KeyRound,
  Gauge,
  Server,
  ListTree,
  Loader2,
  LogOut,
  Plus,
  RotateCcw,
  Settings2,
  Trash2,
  X,
} from "lucide-react";
import {
  api,
  ApiError,
  setCsrfToken,
  configEtagOf,
  type AuthStatus,
  type RevisionHistory,
  type Config,
  type Route,
  type DecisionSettings,
  type Policy,
  type Tier,
  type AccessSnapshot,
  type Provider,
  modelLabel,
} from "./types";
import Observability from "./Observability";
import UsageStatistics from "./UsageStatistics";
import ClassifierConnectionEditor from "./ClassifierConnectionEditor";
import AccessManagement, { ModelMappingEditor } from "./AccessManagement";
import QuotaManagement from "./QuotaManagement";
import SystemUpdate from "./SystemUpdate";
import IntegrationSettings from "./IntegrationSettings";
import { version as appVersion } from "../package.json";

type View = "overview" | "rules" | "models" | "fallback" | "observability" | "providers" | "keys" | "usage" | "updates" | "quota" | "integration";
const views = [
  { id: "overview", label: "路由试验台", icon: Activity },
  { id: "rules", label: "策略管理", icon: GitBranch },
  { id: "providers", label: "上游服务商", icon: Server },
  { id: "models", label: "模型映射", icon: Layers3 },
  { id: "keys", label: "虚拟 API Key", icon: KeyRound },
  { id: "quota", label: "套餐额度", icon: Gauge },
  { id: "usage", label: "使用统计", icon: Activity },
  { id: "fallback", label: "决策模型设置", icon: Settings2 },
  { id: "observability", label: "运行记录", icon: ListTree },
  { id: "integration", label: "API 设置", icon: KeyRound },
  { id: "updates", label: "系统更新", icon: ArrowUpToLine },
] as const;
const TIERS: Tier[] = ["SIMPLE", "MEDIUM", "COMPLEX", "REASONING"];
const examples = [
  { label: "完整任务", text: "这个服务偶尔无响应，帮我查出原因并修好" },
  { label: "架构分析", text: "评估多租户的安全架构和技术权衡" },
  { label: "一次执行", text: "只运行一次测试，告诉我结果" },
  { label: "精确修改", text: "修正 README 里的拼写" },
];
function newId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}
function initialView(): View {
  const hash = window.location.hash.slice(1);
  return views.some((view) => view.id === hash) ? (hash as View) : "overview";
}

export default function App() {
  const [view, setView] = useState<View>(initialView);
  const [config, setConfig] = useState<Config | null>(null);
  const [access, setAccess] = useState<AccessSnapshot | null>(null);
  const [accessError, setAccessError] = useState("");
  const [decision, setDecision] = useState<DecisionSettings | null>(null);
  const [loadError, setLoadError] = useState("");
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [authNotice, setAuthNotice] = useState("");
  const [revisions, setRevisions] = useState<RevisionHistory | null>(null);
  const [revisionError, setRevisionError] = useState("");
  const [policyId, setPolicyId] = useState("");
  const [help, setHelp] = useState(false);
  const [route, setRoute] = useState<Route | null>(null);
  useEffect(() => {
    if (auth?.mode !== "managed" || !auth.authenticated) { setAccess(null); return; }
    let current = true;
    void api<AccessSnapshot>("/api/access").then((next) => {
      if (current) { setAccess(next); setAccessError(""); }
    }).catch((err: Error) => { if (current) setAccessError(err.message); });
    return () => { current = false; };
  }, [auth?.mode, auth?.authenticated, view]);
  useEffect(() => {
    setRoute(null);
  }, [view]);
  async function loadRevisions() {
    try {
      const history = await api<RevisionHistory>("/api/config/revisions");
      setRevisions(history);
      setRevisionError("");
    } catch (err) {
      setRevisions(null);
      setRevisionError((err as Error).message);
    }
  }
  async function loadConfig() {
    setLoadError("");
    try {
      const [next, status] = await Promise.all([
        api<Config>("/api/config"),
        api<DecisionSettings>("/api/decision-settings"),
      ]);
      setConfig(next);
      setPolicyId(next.default_policy);
      setDecision(status);
      await loadRevisions();
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) setLoadError((err as Error).message);
    }
  }
  async function initialize() {
    setLoadError("");
    try {
      const status = await api<AuthStatus>("/api/auth/status");
      setCsrfToken(status.csrf_token);
      setAuth(status);
      if (status.mode === "demo" || status.authenticated) await loadConfig();
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) setLoadError((err as Error).message);
    }
  }
  async function loggedIn(status: AuthStatus) {
    setAuthNotice("");
    setCsrfToken(status.csrf_token);
    setAuth(status);
    await loadConfig();
  }
  async function logout() {
    try {
      await api<AuthStatus>("/api/auth/logout", {});
      setCsrfToken(null);
      setAuth((previous) => previous && { ...previous, authenticated: false, csrf_token: null });
      setConfig(null);
      setRevisions(null);
      setDecision(null);
      setRoute(null);
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) setLoadError((err as Error).message);
    }
  }
  useEffect(() => {
    const expired = () => {
      setCsrfToken(null);
      setAuth((previous) => previous && { ...previous, authenticated: false, csrf_token: null });
      setConfig(null);
      setRevisions(null);
      setDecision(null);
      setRoute(null);
      setLoadError("");
      setAuthNotice("管理会话已失效，请重新登录。");
    };
    window.addEventListener("auto-llm:session-expired", expired);
    void initialize();
    return () => window.removeEventListener("auto-llm:session-expired", expired);
  }, []);
  useEffect(() => {
    const listener = () => setView(initialView());
    window.addEventListener("hashchange", listener);
    return () => window.removeEventListener("hashchange", listener);
  }, []);
  function navigate(next: View) {
    window.location.hash = next;
    setView(next);
  }
  const policy =
    config?.policies.find((item) => item.id === policyId) ??
    config?.policies.find((item) => item.id === config.default_policy);
  const showNavigation = !!auth && (auth.mode === "demo" || auth.authenticated);
  return (
    <div className="app-shell">
      {showNavigation && <aside className="sidebar" aria-label="主导航">
        <a className="brand-mark" href="#overview" aria-label="Auto LLM 首页">
          <svg viewBox="0 0 28 28" aria-hidden="true">
            <path d="M3 23 14 4l11 19M8 16h12M14 16v7" />
          </svg>
        </a>
        <nav>
          {views.filter((item) => auth?.mode === "managed" || !["providers", "keys", "quota", "updates", "integration"].includes(item.id)).map(({ id, label, icon: Icon }) => (
            <a
              key={id}
              href={`#${id}`}
              title={label}
              aria-label={label}
              aria-current={view === id ? "page" : undefined}
              className={view === id ? "active" : ""}
            >
              <Icon size={18} />
              <span>{label}</span>
            </a>
          ))}
        </nav>
        <div className="sidebar-footer">
          <button
            className="help-button"
            onClick={() => setHelp(true)}
          >
            <CircleHelp size={18} />
            <span>使用说明</span>
          </button>
          {auth?.mode === "managed" && auth.authenticated && (
            <button className="sidebar-logout" onClick={() => void logout()}>
              <LogOut size={18} />
              <span>退出登录</span>
            </button>
          )}
        </div>
      </aside>}
      <main>
        {showNavigation && <select className="mobile-navigation" aria-label="页面导航" value={view} onChange={(event) => navigate(event.target.value as View)}>
          {views.filter((item) => auth?.mode === "managed" || !["providers", "keys", "quota", "updates", "integration"].includes(item.id)).map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
        </select>}
        <header className="topbar">
          <a href="#overview" className="wordmark">
            Auto LLM <span>/</span>
          </a>
          {showNavigation && <span className="scope">
            本地工作区 <ChevronRight size={13} />{" "}
            {views.find((item) => item.id === view)?.label}
          </span>}
          <div className="auth-actions">
            <button className="demo-label" onClick={() => setHelp(true)}>
              {auth?.mode === "managed" ? "管理模式 · Responses 代理" : `Demo · 无鉴权 / ${decision?.configured || decision?.luna?.configured ? "分类服务已配置" : "业务模拟"}`}
            </button>
            {auth?.mode === "managed" && auth.authenticated && (
              <button className="text-button mobile-logout" onClick={() => void logout()}>退出登录</button>
            )}
          </div>
        </header>
        <div className="canvas">
          {auth?.mode === "managed" && !auth.authenticated ? (
            <Login configured={auth.configured} notice={authNotice} onLogin={loggedIn} />
          ) : showNavigation && view === "integration" ? (
            auth?.mode === "managed" ? <IntegrationSettings /> : (
              <section className="panel load-state"><h1>需要管理模式</h1><p>专用 API Token 仅向已登录的管理员开放。</p></section>
            )
          ) : showNavigation && view === "updates" ? (
            auth?.mode === "managed" ? <SystemUpdate /> : (
              <section className="panel load-state"><h1>需要管理模式</h1><p>系统更新仅向已登录的管理员开放。</p></section>
            )
          ) : loadError ? (
            <section className="panel load-state">
              <h1>后端连接失败</h1>
              <p>{loadError}</p>
              <button onClick={initialize}>
                重试连接 <RotateCcw size={14} />
              </button>
            </section>
          ) : !config ? (
            <section className="panel load-state" role="status">
              <Loader2 className="spin" size={20} /> 正在读取配置…
            </section>
          ) : (
            <>
              {view === "overview" ? (
                <>
                  <div className="page-title">
                    <div>
                      <p className="breadcrumb">请求 → 决策 → 上游映射</p>
                      <h1>路由试验台</h1>
                      <p>
                        观察一次任务如何选中模型，以及分类失败后会发生什么。
                      </p>
                    </div>
                    <span className="connection">
                      <i /> 本地 API 已连接
                    </span>
                  </div>
                  <div className="policy-selector panel">
                    <label>
                      当前策略
                      <select
                        aria-label="当前策略"
                        value={policy?.id}
                        onChange={(event) => {
                          setPolicyId(event.target.value);
                          setRoute(null);
                        }}
                      >
                        {config.policies.map((item) => (
                          <option key={item.id} value={item.id}>
                            {item.name} · {item.id}
                            {item.id === config.default_policy
                              ? "（默认）"
                              : ""}
                          </option>
                        ))}
                      </select>
                    </label>
                    <p>{policy?.description}</p>
                  </div>
                  <Preview
                    key={policy!.id}
                    policy={policy!}
                    config={config}
                    route={route}
                    onRoute={setRoute}
                    decision={decision}
                    providers={access?.providers ?? []}
                  />
                  <div className="lower-grid">
                    <section className="panel">
                      <PanelTitle
                        title="任务等级映射"
                        subtitle="决策模型判断等级，当前策略选择业务模型"
                        onClick={() => navigate("rules")}
                      />
                      <div>
                        {TIERS.map((tier) => (
                          <div className="model-row" key={tier}>
                            <span className="row-identity">
                              <b>{tier}</b>
                              <small>{config.rubric.tiers[tier]}</small>
                            </span>
                            <code>{config.models.find((item) => item.id === policy!.tier_models[tier])?.name || policy!.tier_models[tier]}</code>
                          </div>
                        ))}
                      </div>
                    </section>
                    <section className="panel">
                      <PanelTitle
                        title="策略模型映射"
                        subtitle="同一厂商类型的服务商共享映射目标"
                        onClick={() => navigate("models")}
                      />
                      <div>
                        {config.models
                          .filter((item) =>
                            policy!.allowed_models.includes(item.id),
                          )
                          .slice(0, 4)
                          .map((item) => (
                            <div className="model-row" key={item.id}>
                              <span className="row-identity">
                                <b>{modelLabel(item, access?.providers)}</b>
                                <small>{item.description}</small>
                              </span>
                              <code>
                                {(auth?.mode === "demo" ? policy!.upstream_overrides[item.id] : undefined) ??
                                  item.upstream}
                              </code>
                              <span
                                className={
                                  item.enabled ? "status" : "status off"
                                }
                              >
                                {item.enabled ? "已启用" : "已停用"}
                              </span>
                            </div>
                          ))}
                      </div>
                    </section>
                  </div>
                </>
              ) : view === "providers" || view === "keys" ? (
                auth?.mode === "managed" ? <AccessManagement key={view} view={view} config={config} onSnapshot={setAccess} /> : <section className="panel load-state"><h1>需要管理模式</h1><p>服务商与虚拟 Key 仅在受保护的管理模式提供。</p></section>
              ) : view === "quota" ? (
                auth?.mode === "managed" ? <QuotaManagement /> : <section className="panel load-state"><h1>需要管理模式</h1><p>套餐额度仅向管理员开放。</p></section>
              ) : view === "usage" ? (
                <UsageStatistics managed={auth?.mode === "managed"} />
              ) : view === "observability" ? (
                <Observability managed={auth?.mode === "managed"} />
              ) : view === "rules" || view === "models" || view === "fallback" ? (
                <Settings
                  key={view}
                  view={view}
                  config={config}
                  onSave={setConfig}
                  onInvalidate={() => setRoute(null)}
                  decision={decision}
                  onDecisionChange={setDecision}
                  auth={auth!}
                  revisions={revisions}
                  revisionError={revisionError}
                  onReloadRevisions={loadRevisions}
                  access={access}
                  accessError={accessError}
                />
              ) : null}
              <footer>
                <span>
                  Auto LLM <span className="footer-divider">/</span> v{appVersion} {auth?.mode === "managed" ? "管理模式" : "local demo"}
                </span>
                <span>{auth?.mode === "managed" ? "配置受管理会话保护 · 不保存任务内容" : "Demo 无管理鉴权 · 不保存任务内容"}</span>
              </footer>
            </>
          )}
        </div>
      </main>
      {help && (
        <div className="modal-backdrop" onClick={() => setHelp(false)}>
          <section
            role="dialog"
            aria-modal="true"
            aria-labelledby="help-title"
            className="help-dialog"
            onClick={(event) => event.stopPropagation()}
            onKeyDown={(event) => {
              if (event.key === "Escape") setHelp(false);
            }}
          >
            <div className="dialog-heading">
              <h2 id="help-title">关于这个 Demo</h2>
              <button
                autoFocus
                aria-label="关闭说明"
                onClick={() => setHelp(false)}
              >
                <X size={18} />
              </button>
            </div>
            <p>
              Jev
              已支持读取服务端环境变量进行真实决策。默认会把当前任务文本发送至配置的
              TypeSafe
              地址；失败后由独立服务端配置的 Luna 普通大模型判断同一任务等级。可在试验台选择“仅模拟分类”避免外部调用；未配置真实分类器时使用最终默认。{auth?.mode === "managed" ? "管理模式配置业务上游后可转发流式和非流式请求；试验台仍只预览路由。" : "Demo 业务响应为模拟。"}
            </p>
            <dl>
              <dt>已经可以体验</dt>
              <dd>
                决策模型分类、模型别名编辑、故障切换、最终默认拒绝策略、显式上下文继承和模拟模型范围。
              </dd>
              <dt>仍待实现</dt>
              <dd>
                真实上游与客户端联调、有状态续接及自动路由工具续轮；流式、工具与图片事件已通过离线透传验证，实际兼容尚待确认。{auth?.mode === "demo" ? "Demo 模式尚无配置持久化和管理鉴权。" : ""}
              </dd>
            </dl>
            <p>
              {auth?.mode === "managed" ? "管理配置受登录会话保护。客户端使用虚拟 API Key，服务端检查其服务商和模型权限，再使用服务商 Key 转发。试验台中的模型范围仅用于预览；真实客户端兼容性仍需单独验证。" : "Demo 模式没有管理鉴权，仅限可信内网使用。业务响应仍为模拟，模型范围复选框只是演示输入，不能授予真实调用权限。"}
            </p>
            <button className="primary-button" onClick={() => setHelp(false)}>
              返回试验台 <ArrowRight size={15} />
            </button>
          </section>
        </div>
      )}
    </div>
  );
}
function Login({ configured, notice, onLogin }: { configured: boolean; notice: string; onLogin: (status: AuthStatus) => Promise<void> }) {
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const password = String(new FormData(form).get("password") ?? "");
    form.reset();
    if (!password) { setError("请输入管理员密码。"); return; }
    setRunning(true);
    setError("");
    try {
      const status = await api<AuthStatus>("/api/auth/login", { password });
      await onLogin(status);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setRunning(false);
    }
  }
  return (
    <section className="login-panel">
      <div className="login-intro">
        <div>
          <p className="login-product">
            <svg viewBox="0 0 28 28" aria-hidden="true">
              <path d="M3 23 14 4l11 19M8 16h12M14 16v7" />
            </svg>
            Auto LLM <span>管理控制台</span>
          </p>
          <h1>让每个请求，<br />找到合适的模型。</h1>
          <p className="login-description">在一个地方管理模型、上游与路由策略。</p>
        </div>
        <div className="login-flow" aria-label="请求经过路由决策后转发至模型">
          <span>请求</span><ArrowRight size={16} aria-hidden="true" />
          <span>路由决策</span><ArrowRight size={16} aria-hidden="true" />
          <span>模型</span>
        </div>
      </div>
      <div className="login-form-side">
        <div className="login-form-content">
          <h2>管理员登录</h2>
          <p className="login-form-description">输入管理员密码，进入管理控制台。</p>
          {notice && <p className="login-notice" role="status">{notice}</p>}
          {configured ? (
            <form onSubmit={submit} aria-busy={running}>
              <label>管理员密码<input name="password" type="password" autoComplete="current-password" autoFocus required placeholder="请输入管理员密码" aria-invalid={error ? true : undefined} aria-describedby={error ? "login-error" : undefined} /></label>
              {error && <p className="error" id="login-error" role="alert"><CircleAlert size={16} aria-hidden="true" />{error}</p>}
              <button className="primary-button" type="submit" disabled={running}>{running ? "登录中…" : "登录"}{running ? <Loader2 className="spin" size={16} aria-hidden="true" /> : <ArrowRight size={16} aria-hidden="true" />}</button>
            </form>
          ) : (
            <p className="login-notice">服务端尚未配置管理员密码哈希，请由管理员在服务端设置后重试。网页不会保存或设置管理员密钥。</p>
          )}
        </div>
        <p className="login-footnote">仅限管理员访问 <span>·</span> 客户端使用虚拟 API Key</p>
      </div>
    </section>
  );
}
function PanelTitle({
  title,
  subtitle,
  onClick,
}: {
  title: string;
  subtitle: string;
  onClick: () => void;
}) {
  return (
    <div className="panel-heading">
      <div>
        <h2>{title}</h2>
        <p>{subtitle}</p>
      </div>
      <button className="text-button" onClick={onClick}>
        配置 <ArrowUpRight size={14} />
      </button>
    </div>
  );
}
function Preview({
  config,
  route,
  onRoute,
  decision,
  policy,
  providers,
}: {
  policy: Policy;
  config: Config;
  route: Route | null;
  onRoute: (route: Route | null) => void;
  decision: DecisionSettings | null;
  providers: Provider[];
}) {
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const [input, setInput] = useState(examples[0].text);
  const [previous, setPrevious] = useState("");
  const [model, setModel] = useState("auto");
  const [fault, setFault] = useState("none");
  const [simulationOnly, setSimulationOnly] = useState(false);
  const models = config.models.filter(
    (item) => item.enabled && policy.allowed_models.includes(item.id),
  );
  const [allowed, setAllowed] = useState(models.map((item) => item.id));
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [stale, setStale] = useState(false);
  const editVersion = useRef(0);
  function change() {
    editVersion.current += 1;
    setStale(true);
    setError("");
  }
  async function preview() {
    const submittedVersion = editVersion.current;
    setRunning(true);
    setError("");
    try {
      const next = await api<Route>("/api/route-preview", {
        input,
        model,
        policy: policy.id,
        previous_task: previous,
        allowed_models: allowed,
        jev_failed: model === "auto" && fault !== "none",
        fallback_failed: model === "auto" && fault === "both",
        fallback_invalid: model === "auto" && fault === "invalid",
        decision_mode: simulationOnly || fault !== "none" ? "simulation" : "configured",
      });
      if (!mounted.current) return;
      onRoute(next);
      setStale(submittedVersion !== editVersion.current);
    } catch (err) {
      if (!mounted.current) return;
      setError((err as Error).message);
      onRoute(null);
    } finally {
      setRunning(false);
    }
  }
  return (
    <div className="route-grid">
      <section className="panel composer-panel">
        <div className="section-heading">
          <h2>输入任务</h2>
          <span>01 / Request</span>
        </div>
        <div className="samples" aria-label="任务示例">
          {examples.map((example) => (
            <button
              key={example.label}
              onClick={() => {
                setInput(example.text);
                change();
              }}
            >
              {example.label}
              <ArrowUpRight size={12} />
            </button>
          ))}
        </div>
        <label className="task-label" htmlFor="task">
          当前任务
        </label>
        <textarea
          id="task"
          value={input}
          onChange={(event) => {
            setInput(event.target.value);
            change();
          }}
          placeholder="描述你要交付的工作…"
          maxLength={20000}
        />
        <div className="request-controls">
          <label>
            测试模式
            <select
              aria-label="测试模式"
              value={simulationOnly ? "simulation" : "configured"}
              onChange={(event) => {
                setSimulationOnly(event.target.value === "simulation");
                setFault("none");
                change();
              }}
            >
              <option value="configured">真实分类（可能计费）</option>
              <option value="simulation">本地模拟（不外呼）</option>
            </select>
          </label>
          <label>
            请求模型
            <select
              aria-label="请求模型"
              value={model}
              onChange={(event) => {
                setModel(event.target.value);
                change();
              }}
            >
              {config.models
                .filter(
                  (item) =>
                    item.enabled &&
                    (item.id === "auto" ||
                      policy.allowed_models.includes(item.id)),
                )
                .map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.id === "auto" ? "自动优选" : modelLabel(item, providers)}
                  </option>
                ))}
            </select>
          </label>
        </div>
        <details className="advanced">
          <summary>
            故障、上下文与模型范围 <span>用于验证边界</span>
          </summary>
          <label>
            模拟故障
            <select
              aria-label="模拟故障"
              value={fault}
              disabled={!simulationOnly || model !== "auto"}
              onChange={(event) => {
                setFault(event.target.value);
                change();
              }}
            >
              <option value="none">分类器正常</option>
              <option value="jev">Jev 超时</option>
              <option value="both">两级分类均失败</option>
              <option value="invalid">备用分类输出无效</option>
            </select>
          </label>
          <label>
            上一任务（可选）
            <input
              value={previous}
              onChange={(event) => {
                setPrevious(event.target.value);
                change();
              }}
              placeholder="输入上一任务，再把当前任务设为“继续”"
              maxLength={20000}
            />
          </label>
          <fieldset>
            <legend>模拟允许使用的模型</legend>
            <div className="checkboxes">
              {models.map((item) => (
                <label key={item.id}>
                  <input
                    type="checkbox"
                    checked={allowed.includes(item.id)}
                    onChange={(event) => {
                      setAllowed(
                        event.target.checked
                          ? [...allowed, item.id]
                          : allowed.filter((id) => id !== item.id),
                      );
                      change();
                    }}
                  />
                  {modelLabel(item, providers)}
                </label>
              ))}
            </div>
          </fieldset>
        </details>
        <div className="composer-foot">
          <p>
            {simulationOnly || fault !== "none"
              ? fault !== "none"
                ? "故障演练已启用仅模拟分类，不调用外部 API。"
                : "分类为本地模拟，不调用外部 API。"
              : decision?.configured
                ? `当前任务将发送至 TypeSafe Jev；${decision.luna?.configured ? "失败后尝试独立 Luna 分类。" : "Luna 未就绪时按最终默认处理。"}外部分类可能计费，不调用业务上游。`
                : decision?.luna?.configured
                  ? "Jev 未就绪：当前任务将发送至服务端 Luna 判断等级；可能计费，不调用业务上游。"
                  : "真实 Jev / Luna 均未就绪：使用最终默认，不进行模拟分类。"}
            {model !== "auto" ? "直接指定模型时只检查映射，不调用分类器。" : "自动优选由决策模型判断任务等级，再按策略映射业务模型。"}
          </p>
          <button
            className="primary-button"
            disabled={running || !input.trim()}
            onClick={preview}
          >
            {running && <Loader2 size={15} className="spin" />}
            {running ? "判断中" : simulationOnly ? "运行模拟路由" : "运行真实路由"}
            <ArrowUpRight size={15} />
          </button>
        </div>
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
      </section>
      <section
        className="panel decision-panel"
        aria-live="polite"
        aria-busy={running}
      >
        <div className="section-heading">
          <h2>决策路径</h2>
          <span>02 / Decision</span>
        </div>
        {route ? (
          <>
            <div className="result-heading">
              <div>
                <span className="meta">
                  {route.policy_name} · 选中模型{stale ? " · 上次结果" : ""}
                </span>
                <div className="selected-model">
                  {config.models.find((item) => item.id === route.selected_model) ? modelLabel(config.models.find((item) => item.id === route.selected_model)!, providers) : route.selected_model}
                  <ArrowRight size={20} />
                  <code>{route.upstream_model}</code>
                </div>
                <small className="decision-tier">
                  {route.decision_tier
                    ? `分类等级 · ${route.decision_tier}`
                    : "不经分类"}
                  {route.classification_simulated ? " · 模拟分类" : ""}
                </small>
              </div>
              <span
                className={
                  route.failure_reason ? "source-tag warning" : "source-tag"
                }
              >
                {route.source_label}
              </span>
            </div>
            {stale && (
              <p className="stale-note">输入已变化，重新运行以更新结果。</p>
            )}
            <dl className="decision-attributes">
              <div><dt>职责版本</dt><dd>{route.rubric_version}</dd></div>
              <div><dt>置信度</dt><dd>{route.confidence === null ? "—" : `${(route.confidence * 100).toFixed(1)}%`}</dd></div>
              <div><dt>安全错误码</dt><dd>{route.failure_code ?? "—"}</dd></div>
            </dl>
            {route.classification_attempts.length > 0 && (
              <div className="classification-attempts" aria-label="分类调用记录">
                {route.classification_attempts.map((attempt, index) => (
                  <p key={`${attempt.source}-${index}`}>
                    <b>{attempt.source === "jev" ? "Jev" : "Luna"}</b>
                    <span>{attempt.simulated ? "模拟" : attempt.source === "jev" && !route.external_classifier_called ? "配置检查" : "真实调用"} · {attempt.status === "success" ? "决策成功" : "决策失败"}</span>
                    <span className="num">{attempt.latency_ms.toFixed(2)} ms</span>
                    {attempt.error_code && <code>{attempt.error_code}</code>}
                  </p>
                ))}
              </div>
            )}
            <ol className="trace">
              {route.trace.map((step, index) => (
                <li key={`${index}-${step.title}`} className={step.state}>
                  <span className="trace-mark">
                    {step.state === "warning" ? (
                      "!"
                    ) : step.state === "skipped" ? (
                      "–"
                    ) : (
                      <Check size={12} />
                    )}
                  </span>
                  <div>
                    <b>{step.title}</b>
                    <p>{step.detail}</p>
                  </div>
                </li>
              ))}
            </ol>
            <div className="decision-foot">
              <span>
                决策总耗时{" "}
                <b className="num">{route.latency_ms.toFixed(2)} ms</b>
              </span>
              <span>
                {route.external_classifier_called
                  ? "已调用分类 API · 未调用业务上游"
                  : "未调用外部 API"}
              </span>
            </div>
          </>
        ) : (
          <div className="empty-decision">
            <h3>等待第一条任务</h3>
            <p>运行路由后，这里会显示本次决策。当前策略：</p>
            <ol className="policy-preview">
              <li>
                <span>01</span>
                <div>
                  <b>Jev 分类</b>
                  <p>独立判断任务等级，再按策略映射模型。</p>
                </div>
              </li>
              <li>
                <span>02</span>
                <div>
                  <b>{simulationOnly ? config.fallback.classifier : decision?.luna?.model ?? "Luna"} 备用决策模型</b>
                  <p>{simulationOnly ? "本地模拟等级判断，不调用外部服务。" : decision?.luna?.configured ? "Jev 失败后调用独立服务端连接，判断等级后由当前策略映射业务模型。" : "服务端 Luna 配置未就绪，Jev 失败后使用最终默认。"}</p>
                </div>
              </li>
              <li>
                <span>03</span>
                <div>
                  <b>最终默认 → {policy.final_default}</b>
                  <p>两级分类失败后使用，仍受模型范围限制。</p>
                </div>
              </li>
            </ol>
          </div>
        )}
      </section>
    </div>
  );
}
function Settings({
  view,
  config,
  onSave,
  onInvalidate,
  decision,
  onDecisionChange,
  auth,
  revisions,
  revisionError,
  onReloadRevisions,
  access,
  accessError,
}: {
  view: "rules" | "models" | "fallback";
  config: Config;
  onSave: (config: Config) => void;
  onInvalidate: () => void;
  decision: DecisionSettings | null;
  onDecisionChange: (settings: DecisionSettings) => void;
  auth: AuthStatus;
  revisions: RevisionHistory | null;
  revisionError: string;
  onReloadRevisions: () => Promise<void>;
  access: AccessSnapshot | null;
  accessError: string;
}) {
  const [baseConfig, setBaseConfig] = useState<Config>(config);
  const [draft, setDraft] = useState<Config>(() => structuredClone(config));
  const [editingPolicy, setEditingPolicy] = useState(config.default_policy);
  const policy =
    draft.policies.find((item) => item.id === editingPolicy) ??
    draft.policies[0];
  const policyModels = draft.models.filter((item) =>
    policy.allowed_models.includes(item.id),
  );
  const [saving, setSaving] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const changed = JSON.stringify(draft) !== JSON.stringify(baseConfig);
  const staleBaseline = config !== baseConfig;
  const concrete = draft.models.filter(
    (model) => model.enabled && model.id !== "auto",
  );
  const names = {
    rules: "策略管理",
    models: "模型映射",
    fallback: "决策模型设置",
  };
  const subtitles = {
    rules: "分别配置开发、Hermes 或自定义策略的候选范围、分类映射与最终默认。",
    models: "按厂商类型配置客户端名称与上游模型，同类型服务商共享映射。",
    fallback:
      "优先调用 Jev 决策 API；失效后由独立的 Luna 决策模型判断任务等级。",
  };
  function edit(next: Config) {
    setDraft(next);
    setMessage("");
    setError("");
  }
  async function reloadAfterConflict() {
    setSaving(true);
    setError("");
    try {
      const next = await api<Config>("/api/config");
      onSave(next);
      setBaseConfig(next);
      setDraft(structuredClone(next));
      setEditingPolicy(next.default_policy);
      onInvalidate();
      setConflict(false);
      setMessage("已读取当前配置");
      await onReloadRevisions();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }
  async function save() {
    if (staleBaseline) {
      setConflict(true);
      setError("当前配置已更新，请先重新读取；本页未保存修改仍保留。");
      return;
    }
    if (
      JSON.stringify(draft.rubric.tiers) !== JSON.stringify(baseConfig.rubric.tiers) &&
      draft.rubric.version.trim() === baseConfig.rubric.version
    ) {
      setError("修改共享等级职责后，请同时更新职责版本。");
      return;
    }
    setSaving(true);
    setError("");
    setMessage("");
    try {
      const payload = auth.mode === "managed" ? { ...draft, policies: draft.policies.map((item) => ({ ...item, upstream_overrides: {} })) } : draft;
      const next = await api<Config>("/api/config", payload, "PUT", { ifMatch: configEtagOf(baseConfig) });
      onSave(next);
      setBaseConfig(next);
      setDraft(structuredClone(next));
      onInvalidate();
      setConflict(false);
      setMessage("配置已保存");
      await onReloadRevisions();
    } catch (err) {
      if (err instanceof ApiError && [409, 412, 428].includes(err.status)) setConflict(true);
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }
  async function restore(revision: number) {
    if (!revisions || changed) return;
    if (staleBaseline) {
      setConflict(true);
      setError("当前配置已更新，请先重新读取后再恢复。");
      return;
    }
    setSaving(true);
    setError("");
    setMessage("");
    try {
      const next = await api<Config>("/api/config/restore", { revision }, "POST", { ifMatch: configEtagOf(baseConfig) });
      onSave(next);
      setBaseConfig(next);
      setDraft(structuredClone(next));
      setEditingPolicy(next.default_policy);
      onInvalidate();
      setConflict(false);
      setMessage(`已恢复修订 ${revision}`);
      await onReloadRevisions();
    } catch (err) {
      if (err instanceof ApiError && [409, 412, 428].includes(err.status)) setConflict(true);
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }
  function updatePolicy(updates: Partial<Policy>) {
    edit({
      ...draft,
      policies: draft.policies.map((item) =>
        item.id === policy.id ? { ...item, ...updates } : item,
      ),
    });
  }
  function clonePolicy() {
    const id = `policy-${newId().slice(0, 8)}`;
    const next = {
      ...structuredClone(policy),
      id,
      name: `${policy.name} 副本`,
    };
    edit({ ...draft, policies: [...draft.policies, next] });
    setEditingPolicy(id);
  }
  return (
    <fieldset disabled={saving} className="settings-form" aria-label={`${names[view]}配置`}>
      <div className="page-title">
        <div>
          <p className="breadcrumb">本地配置 / {names[view]}</p>
          <h1>{names[view]}</h1>
          <p>{subtitles[view]}</p>
        </div>
        <span className="meta">
          {view === "fallback" && auth.mode === "managed" ? "连接分别保存" : changed ? "有未保存的修改" : "配置已同步"}
        </span>
      </div>
      {staleBaseline && !(view === "fallback" && auth.mode === "managed") && (
        <div className="notice" role="status">
          当前配置已更新，本页仍基于旧修订；本页修改会保留，保存时如有冲突需重新读取。
          <button disabled={saving} onClick={() => void reloadAfterConflict()}>重新读取配置（丢弃本页未保存修改）</button>
        </div>
      )}
      {view === "rules" && (
        <>
          <section className="panel settings-panel">
            <div className="section-heading"><h2>配置修订</h2><span>{revisions ? `当前版本 ${revisions.revision}` : "版本不可用"}</span></div>
            <p className="muted">{auth.mode === "demo" ? "Demo 模式没有持久化修订记录。" : "恢复将创建新的当前配置；有未保存修改时请先保存或撤销。"}</p>
            {revisionError ? <p className="error" role="alert">{revisionError}</p> : !revisions ? <p className="muted">正在读取修订记录…</p> : (
              <details className="advanced revision-disclosure"><summary>查看并恢复修订</summary><div className="revision-list">
                {revisions.revisions.map((entry) => (
                  <div key={entry.revision}>
                    <span>版本 {entry.revision}{entry.active ? " · 当前" : ""}</span>
                    <time title={entry.created_at}>{entry.created_at.replace("T", " ").replace(/\.\d{3}Z$/, " UTC")}</time>
                    <button disabled={entry.active || changed || saving} onClick={() => void restore(entry.revision)}>恢复</button>
                  </div>
                ))}
                {!revisions.revisions.length && <p className="muted">暂无修订记录。</p>}
              </div></details>
            )}
          </section>
          <section className="panel settings-panel">
            <div className="section-heading">
              <h2>共享等级职责</h2>
              <span>Jev / Luna · {draft.rubric.version}</span>
            </div>
            <p className="muted">
              所有策略共用同一版本的四级职责。分类器只判断等级，各策略另行映射业务模型；改变职责时需更新版本。
            </p>
            <details className="advanced">
              <summary>编辑职责与版本</summary>
              <label>
                职责版本
                <input
                  aria-label="职责版本"
                  value={draft.rubric.version}
                  maxLength={80}
                  onChange={(event) => edit({ ...draft, rubric: { ...draft.rubric, version: event.target.value } })}
                />
              </label>
              <div className="policy-fields rubric-fields">
                {TIERS.map((tier) => (
                  <label key={tier}>
                    {tier} 职责
                    <textarea
                      aria-label={`${tier} 职责`}
                      value={draft.rubric.tiers[tier]}
                      maxLength={2000}
                      rows={3}
                      onChange={(event) => edit({ ...draft, rubric: { ...draft.rubric, tiers: { ...draft.rubric.tiers, [tier]: event.target.value } } })}
                    />
                  </label>
                ))}
              </div>
            </details>
          </section>
          <section className="panel settings-panel">
            <div className="section-heading">
              <h2>
                路由策略 <span className="num">{draft.policies.length}</span>
              </h2>
              <button
                onClick={clonePolicy}
                disabled={draft.policies.length >= 30}
              >
                <Plus size={14} /> 新建策略
              </button>
            </div>
            <div className="policy-tabs" role="group" aria-label="策略列表">
              {draft.policies.map((item) => (
                <button
                  key={item.id}
                  aria-pressed={item.id === policy.id}
                  onClick={() => setEditingPolicy(item.id)}
                >
                  {item.name}
                  {item.id === draft.default_policy ? " · 默认" : ""}
                </button>
              ))}
            </div>
            <p className="muted">
              新建时复制当前策略，各策略独立保存。
              {auth.mode === "managed" ? "虚拟 Key 绑定此处的路由策略；默认策略用于管理试验台。" : "演示请求通过 policy 指定策略；未指定时使用默认策略。演示范围不代表真实调用权限。"}
            </p>
            <div className="policy-fields">
              <label>
                策略名称
                <input
                  aria-label="策略名称"
                  maxLength={80}
                  value={policy.name}
                  onChange={(event) =>
                    updatePolicy({ name: event.target.value })
                  }
                />
              </label>
              <label>
                策略 ID
                <input
                  aria-label="策略 ID"
                  value={policy.id}
                  maxLength={60}
                  onChange={(event) => {
                    const id = event.target.value;
                    if (
                      draft.policies.some(
                        (item) => item !== policy && item.id === id,
                      )
                    ) {
                      setError("策略 ID 已存在");
                      return;
                    }
                    edit({
                      ...draft,
                      default_policy:
                        draft.default_policy === policy.id
                          ? id
                          : draft.default_policy,
                      policies: draft.policies.map((item) =>
                        item.id === policy.id ? { ...item, id } : item,
                      ),
                    });
                    setEditingPolicy(id);
                  }}
                />
                <small>小写字母开头，可含数字、下划线和连字符。</small>
              </label>
              <label className="policy-description">
                说明
                <input
                  aria-label="策略说明"
                  maxLength={300}
                  value={policy.description}
                  onChange={(event) =>
                    updatePolicy({ description: event.target.value })
                  }
                />
              </label>
            </div>
            <fieldset>
              <legend>候选模型</legend>
              <div className="checkboxes">
                {concrete.map((item) => (
                  <label key={item.id}>
                    <input
                      type="checkbox"
                      checked={policy.allowed_models.includes(item.id)}
                      onChange={(event) => {
                        const allowed = event.target.checked
                          ? [...policy.allowed_models, item.id]
                          : policy.allowed_models.filter(
                              (id) => id !== item.id,
                            );
                        const overrides = Object.fromEntries(
                          Object.entries(policy.upstream_overrides).filter(
                            ([id]) => allowed.includes(id),
                          ),
                        );
                        updatePolicy({
                          allowed_models: allowed,
                          upstream_overrides: overrides,
                        });
                      }}
                    />
                    {modelLabel(item, access?.providers)}
                  </label>
                ))}
              </div>
            </fieldset>
            <p className="muted">
              移除候选前后，请同步调整引用它的分类和最终默认。无效配置无法保存。
            </p>
            {access?.virtual_keys.some((item) => item.auto_enabled && item.policy_id === policy.id) && (
              <p className="notice" role="status">
                绑定此策略的虚拟 Key：{access.virtual_keys.filter((item) => item.auto_enabled && item.policy_id === policy.id).map((item) => item.name).join("、")}。
                保存后，这些 Key 的候选模型同步更新；超出其服务商授权的修改会被拒绝。
              </p>
            )}
            <h3>此策略的等级 → 模型映射</h3>
            <p className="muted">等级独立判断；目标不在本次允许范围内时拒绝，不改选其他等级。</p>
            <div className="policy-fields">
              {TIERS.map((tier) => (
                <label key={tier}>
                  {
                    {
                      SIMPLE: "简单任务",
                      MEDIUM: "明确执行",
                      COMPLEX: "完整开发 / 常规排障",
                      REASONING: "架构 / 安全 / 疑难推理",
                    }[tier]
                  }{" "}
                  · {tier}
                  <select
                    aria-label={tier}
                    value={policy.tier_models[tier]}
                    onChange={(event) =>
                      updatePolicy({
                        tier_models: {
                          ...policy.tier_models,
                          [tier]: event.target.value,
                        },
                      })
                    }
                  >
                    {!policy.allowed_models.includes(
                      policy.tier_models[tier],
                    ) && (
                      <option value={policy.tier_models[tier]}>
                        {policy.tier_models[tier]}（不在候选内）
                      </option>
                    )}
                    {policyModels.map((item) => (
                      <option key={item.id} value={item.id}>{modelLabel(item, access?.providers)}</option>
                    ))}
                  </select>
                </label>
              ))}
              <label>
                最终默认模型
                <select
                  aria-label="策略最终默认模型"
                  value={policy.final_default}
                  onChange={(event) =>
                    updatePolicy({ final_default: event.target.value })
                  }
                >
                  {!policy.allowed_models.includes(policy.final_default) && (
                    <option value={policy.final_default}>
                      {policy.final_default}（不在候选内）
                    </option>
                  )}
                  {policyModels.map((item) => (
                    <option key={item.id} value={item.id}>{modelLabel(item, access?.providers)}</option>
                  ))}
                </select>
                <small>两级分类失败或缺少上下文时使用。</small>
              </label>
            </div>
            {auth.mode === "demo" && <>
            <h3>Demo 策略覆盖</h3>
            <p className="muted">
              仅用于 Demo。受保护模式始终使用厂商类型全局映射。
            </p>
            <div className="policy-fields">
              {policyModels.map((item) => (
                <label key={item.id}>
                  {item.name || item.id} → 上游别名
                  <input
                    aria-label={`${item.id} 策略上游别名`}
                    value={policy.upstream_overrides[item.id] ?? ""}
                    placeholder={item.upstream ?? ""}
                    maxLength={120}
                    onChange={(event) => {
                      const overrides = { ...policy.upstream_overrides };
                      if (event.target.value)
                        overrides[item.id] = event.target.value;
                      else delete overrides[item.id];
                      updatePolicy({ upstream_overrides: overrides });
                    }}
                  />
                </label>
              ))}
            </div>
            </>}
            <div className="policy-actions">
              <button
                disabled={draft.default_policy === policy.id}
                onClick={() => edit({ ...draft, default_policy: policy.id })}
              >
                {draft.default_policy === policy.id
                  ? "当前默认策略"
                  : "设为默认策略"}
              </button>
              <button
                disabled={
                  draft.policies.length === 1 ||
                  draft.default_policy === policy.id
                }
                onClick={() => {
                  edit({
                    ...draft,
                    policies: draft.policies.filter(
                      (item) => item.id !== policy.id,
                    ),
                  });
                  setEditingPolicy(draft.default_policy);
                }}
              >
                <Trash2 size={14} /> 删除策略
              </button>
            </div>
          </section>

        </>
      )}
      {view === "models" && (
        <ModelMappingEditor config={draft} access={access} accessError={accessError} managed={auth.mode === "managed"} onChange={edit} />
      )}
      {view === "fallback" && (
        <div className={`settings-grid ${auth.mode === "managed" ? "connection-settings" : ""}`}>
          {decision ? <>
            <ClassifierConnectionEditor source="jev" settings={decision} managed={auth.mode === "managed"} onUpdate={onDecisionChange} />
            <ClassifierConnectionEditor source="luna" settings={decision} managed={auth.mode === "managed"} onUpdate={onDecisionChange} />
          </> : <section className="panel settings-panel"><p className="muted">正在读取分类器连接配置…</p></section>}
          {auth.mode === "demo" && <section className="panel settings-panel">
            <div className="section-heading"><h2>仅模拟分类参数</h2><span>不影响真实连接</span></div>
            <p className="muted">以下参数仅供本地演示；真实连接请在上方分别保存。</p>
            <label>
              演示备用大模型 Base URL
              <input type="url" value={draft.fallback.llm_base_url} placeholder="https://language-model.example/v1" onChange={(event) => edit({ ...draft, fallback: { ...draft.fallback, llm_base_url: event.target.value } })} />
              <small>只保存演示配置，不发送真实 Luna 请求。</small>
            </label>
            <label>
              演示备用大模型名称
              <input aria-label="备用大模型名称" list="classifier-models" value={draft.fallback.classifier} onChange={(event) => edit({ ...draft, fallback: { ...draft.fallback, classifier: event.target.value } })} />
              <datalist id="classifier-models"><option value="luna" /></datalist>
              <small>仅改变本地模拟显示的分类器名称，不改变服务端真实模型。</small>
            </label>
            <p className="muted">最终默认业务模型在“策略管理”中分别设置，开发与 Hermes 初始都使用 Sol。业务 Key 只由客户端通过 Authorization Bearer 提供；管理模式支持流式及非流式代理，业务地址由服务端环境配置，网页不保存业务 Key。</p>
          </section>}
          <section className="panel settings-panel connection-policy">
            <h2>分类失败与恢复</h2>
            <ol className="policy-list">
              <li><b>Jev 失败 → Luna</b><p>{decision?.luna?.configured ? "真实模式会尝试独立的 Luna 分类连接；两者使用同版本等级职责，调用耗时与失败分别记录。" : "Luna 服务端配置未就绪，当前真实模式中 Jev 失败后按最终默认处理。"}</p></li>
              <li><b>两级分类都失败</b><p>使用策略最终默认；默认目标不在允许范围内时拒绝，不绕过模型限制。</p></li>
              <li><b>下一请求重新优先 Jev</b><p>真实模式会重新尝试服务端 Jev。选择故障演练会切换为仅模拟分类，不调用任何外部 API。</p></li>
            </ol>
          </section>
        </div>
      )}
      {!(view === "fallback" && auth.mode === "managed") && <div className="save-bar">
        <div aria-live="polite">
          {error ? (
            <span className="error">{error}</span>
          ) : message ? (
            <span className="saved">
              <Check size={14} />
              {message}
            </span>
          ) : (
            <span>{changed ? "修改尚未保存" : auth.mode === "managed" ? "配置由服务端保存" : "Demo 模式：配置状态以服务端为准"}</span>
          )}
        </div>
        {conflict && <button disabled={saving} onClick={() => void reloadAfterConflict()}>重新读取配置（丢弃未保存修改）</button>}
        <button
          disabled={!changed || saving}
          onClick={() => {
            setDraft(structuredClone(baseConfig));
            setError("");
            setMessage("");
          }}
        >
          撤销修改
        </button>
        <button
          className="primary-button"
          disabled={!changed || saving}
          onClick={save}
        >
          {saving ? "保存中…" : "保存配置"}
          <Check size={14} />
        </button>
      </div>}
    </fieldset>
  );
}
