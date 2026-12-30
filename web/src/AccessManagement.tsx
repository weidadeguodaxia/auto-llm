import { useEffect, useMemo, useRef, useState } from "react";
import { Check, Copy, Eye, Loader2, Pencil, Plus, Power, RotateCcw, Terminal, Trash2, X } from "lucide-react";
import { api, ApiError, modelLabel, type AccessSnapshot, type Config, type Model, type Provider, type VirtualKey } from "./types";
import AccessDialog from "./AccessDialog";
import { compareUsage, KeyPlan, QuotaPercent, type QuotaSummary } from "./KeyQuotaSummary";
import ModelCapabilities, { type CatalogStatus } from "./ModelCapabilities";
import { geminiBaseModelId, geminiEffortAliases, manufacturer, referenceFamily, type Catalog } from "./ReferencePrices";
import { KeyEditor, type Write } from "./QuotaManagement";

const EMPTY: AccessSnapshot = { revision: 0, providers: [], virtual_keys: [] };
type ProviderDraft = { name: string; type: "openai"; base_url: string; api_key: string; model_whitelist: string[]; enabled: boolean; clear_api_key: boolean };
type KeyDraft = { name: string; provider_ids: string[]; model_ids: string[]; model_bindings: Record<string, string[]>; auto_enabled: boolean; policy_id: string | null; enabled: boolean };
const newProvider = (): ProviderDraft => ({ name: "", type: "openai", base_url: "", api_key: "", model_whitelist: [], enabled: true, clear_api_key: false });
const newKey = (): KeyDraft => ({ name: "", provider_ids: [], model_ids: [], model_bindings: {}, auto_enabled: false, policy_id: null, enabled: true });
function toggle(values: string[], value: string) { return values.includes(value) ? values.filter((item) => item !== value) : [...values, value]; }
function providerVisible(provider: Provider, model: Model) {
  return provider.type === model.provider_type && !!model.upstream && provider.enabled && provider.api_key_configured;
}
function listsModel(ids: readonly string[], model: Model) {
  return model.upstream_efforts?.length
    ? model.upstream_efforts.some(effort => ids.includes(effort === "none" && model.upstream_bare_none ? model.upstream! : `${model.upstream}-${effort}`))
    : ids.includes(model.upstream!);
}

export function providerAllows(provider: Provider, model: Model) {
  return providerVisible(provider, model) && (!provider.model_whitelist.length || listsModel(provider.model_whitelist, model));
}
type Discovery = { status: "loading" | "error" } | { status: "ready"; ids: string[] };

function KeyGuide({ item, data, config, os, setOs, close }: { item: VirtualKey; data: AccessSnapshot; config: Config; os: "macOS" | "Windows" | "Linux"; setOs: (os: "macOS" | "Windows" | "Linux") => void; close: () => void }) {
  const [value, setValue] = useState("");
  const [loading, setLoading] = useState(item.key_revealable);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState("");
  const availableModels = config.models.filter((m) => (item.model_ids.includes(m.id) || item.model_bindings?.[m.id]) && m.enabled &&
    data.providers.some((p) => item.provider_ids.includes(p.id) && (!item.model_bindings?.[m.id] || item.model_bindings[m.id].includes(p.id)) && providerAllows(p, m)));
  const [manualModel, setManualModel] = useState("");
  const [modelChoice, setModelChoice] = useState(availableModels[0]?.id ?? "");
  const selectedModel = availableModels.find((m) => m.id === modelChoice);
  const model = item.auto_enabled ? "自动优选" : selectedModel ? selectedModel.name || selectedModel.id : manualModel.trim();
  useEffect(() => {
    if (!item.key_revealable) return;
    let current = true;
    void api<{ api_key: string }>(`/api/virtual-keys/${item.id}/reveal`, {}).then((result) => { if (current) setValue(result.api_key); }).catch(() => { if (current) setError("无法读取密钥，请关闭后重试。"); }).finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [item.id, item.key_revealable]);
  const toml = `model_provider = "auto_llm"
model = ${JSON.stringify(model)}

[model_providers.auto_llm]
base_url = ${JSON.stringify(`${window.location.origin}/v1`)}
name = "Auto LLM"
model_catalog_url = ${JSON.stringify(`${window.location.origin}/v1/models`)}
wire_api = "responses"
experimental_bearer_token = ${JSON.stringify(value)}
http_headers = { "x-openai-actor-authorization" = "local-image-extension" }

[features]
api_key_model_discovery = true
image_generation = true
memories = true
multi_agent = true`;
  return <div className="modal-backdrop key-guide-backdrop" onClick={close}><section className="help-dialog key-guide" role="dialog" aria-modal="true" aria-labelledby="key-guide-title" onClick={(event) => event.stopPropagation()}>
    <div className="dialog-heading"><div><h2 id="key-guide-title">在 Codex 中使用密钥</h2><p className="muted">{item.name} · {item.key_prefix}…</p></div><button className="icon-button" autoFocus aria-label="关闭使用说明" onClick={close}><X size={18} /></button></div>
    <div className="guide-tabs" role="tablist" aria-label="操作系统">{(["macOS", "Windows", "Linux"] as const).map((platform) => <button key={platform} role="tab" aria-selected={os === platform} onClick={() => setOs(platform)}>{platform}</button>)}</div>
    <div role="tabpanel" className="guide-content">
      <p>将以下配置添加到 <code>{os === "Windows" ? "%USERPROFILE%\\.codex\\config.toml" : "~/.codex/config.toml"}</code> 的开头。已有配置请合并相应设置，避免重复。</p>
      <p>示例已启用模型发现、生图、记忆和多 Agent。</p>
      {os === "Windows" && <p className="muted">使用 WSL 时，请切换到 Linux 选项并在 WSL 内配置。</p>}
      {!item.auto_enabled && <><label className="guide-model">默认模型<select value={modelChoice} onChange={(e) => { setModelChoice(e.target.value); setCopied(false); }}>
        {availableModels.map((m) => <option key={m.id} value={m.id}>{m.name || m.id}</option>)}
        <option value="">手动输入上游模型名</option>
      </select></label>{!modelChoice && <label className="guide-model">上游模型名<input value={manualModel} onChange={(e) => { setManualModel(e.target.value); setCopied(false); }} placeholder="填写已授权的上游模型名" /></label>}</>}
      {!item.key_revealable && <label className="guide-model">旧密钥无法还原，请输入原先保存的完整 Key<input type="password" autoComplete="off" value={value} onChange={(e) => { setValue(e.target.value); setCopied(false); }} /></label>}
      {loading ? <p role="status">正在读取密钥…</p> : error ? <p className="error" role="alert">{error}</p> : <><div className="guide-code-heading"><span>config.toml</span><button disabled={!value || !model.trim()} onClick={async () => { try { await navigator.clipboard.writeText(toml); setCopied(true); } catch { setCopyError("复制失败，请手动选择配置内容复制。"); } }}><Copy size={14} />{copied ? "已复制" : "复制配置"}</button></div><pre><code>{toml}</code></pre></>}
      {copyError && <p className="error" role="alert">{copyError}</p>}
      {!model.trim() && <p className="muted">请选择默认模型或填写已授权的上游模型名后复制配置。</p>}
      {!item.enabled && <p className="error">此密钥已停用，启用后才能调用。</p>}
      <p>配置包含明文 Key，请妥善保管配置文件。保存后运行 <code>codex</code>；桌面客户端如未加载新配置，请完全退出后重新打开。</p>
      <a href="https://developers.openai.com/codex/config-reference/" target="_blank" rel="noreferrer">Codex 官方配置参考</a>
    </div>
  </section></div>;
}

export default function AccessManagement({ view, config, onSnapshot }: { view: "providers" | "keys"; config: Config; onSnapshot: (snapshot: AccessSnapshot) => void }) {
  const [snapshot, setSnapshot] = useState<AccessSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [providerDraft, setProviderDraft] = useState<ProviderDraft>(newProvider);
  const [keyDraft, setKeyDraft] = useState<KeyDraft>(newKey);
  // This evidence belongs to one permission dialog, never to the public catalog or another Key.
  const [discoveries, setDiscoveries] = useState<Record<string, Discovery>>({});
  const catalogSession = useRef(0);
  const [catalog, setCatalog] = useState<string[]>([]);
  const [catalogBusy, setCatalogBusy] = useState(false);
  const [catalogError, setCatalogError] = useState("");
  const [manualModel, setManualModel] = useState("");
  const [secret, setSecret] = useState("");
  const [copied, setCopied] = useState(false);
  const [keySearch, setKeySearch] = useState("");
  const [planFilter, setPlanFilter] = useState("");
  const [keySort, setKeySort] = useState<"original" | "5h" | "7d">("original");
  const [quota, setQuota] = useState<QuotaSummary | null>(null);
  const [quotaError, setQuotaError] = useState("");
  const [quotaLoading, setQuotaLoading] = useState(view === "keys");
  const [quotaRevision, setQuotaRevision] = useState(0);
  const [quotaReadAt, setQuotaReadAt] = useState<Date | null>(null);
  const lastAutoQuotaRefresh = useRef<number | null>(null);
  useEffect(() => {
    if (view !== "keys") return;
    let current = true;
    setQuotaLoading(true); setQuotaError("");
    void api<QuotaSummary>("/api/quota").then(next => {
      if (current) { setQuota(next); setQuotaReadAt(new Date()); setQuotaStale(false); }
    }).catch(() => { if (current) { setQuota(null); setQuotaError("额度读取失败"); } })
      .finally(() => { if (current) setQuotaLoading(false); });
    return () => { current = false; };
  }, [view, quotaRevision]);
  useEffect(() => {
    if (view !== "keys" || !quota) return;
    const expiries = quota.keys.flatMap(key => Object.values(key.windows)
      .map(window => window.expires_at)
      .filter((expiry): expiry is number => expiry !== null && Number.isFinite(expiry)));
    if (!expiries.length) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refreshIfExpired = () => {
      if (document.visibilityState === "hidden") return false;
      const now = Date.now() / 1000;
      const expired = expiries.filter(expiry => expiry <= now);
      if (!expired.length) return false;
      const latestExpired = Math.max(...expired);
      if (lastAutoQuotaRefresh.current !== null && latestExpired <= lastAutoQuotaRefresh.current) return false;
      lastAutoQuotaRefresh.current = latestExpired;
      setQuotaRevision(revision => revision + 1);
      return true;
    };
    const nextExpiry = expiries
      .filter(expiry => expiry > Date.now() / 1000 &&
        (lastAutoQuotaRefresh.current === null || expiry > lastAutoQuotaRefresh.current))
      .sort((a, b) => a - b)[0];
    if (nextExpiry !== undefined && document.visibilityState !== "hidden") {
      timer = setTimeout(refreshIfExpired, Math.max(0, nextExpiry * 1000 - Date.now()) + 20);
    }
    const onVisibilityChange = () => {
      if (document.visibilityState !== "hidden" && !refreshIfExpired() && nextExpiry !== undefined) {
        if (timer !== undefined) clearTimeout(timer);
        timer = setTimeout(refreshIfExpired, Math.max(0, nextExpiry * 1000 - Date.now()) + 20);
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      if (timer !== undefined) clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [quota, view]);
  const [quotaKey, setQuotaKey] = useState<VirtualKey | null>(null);
  const [quotaBusy, setQuotaBusy] = useState(false);
  const [quotaActionError, setQuotaActionError] = useState("");
  const [quotaNotice, setQuotaNotice] = useState("");
  const [quotaStale, setQuotaStale] = useState(false);
  const [resetDialog, setResetDialog] = useState(false);
  const [resetPlan, setResetPlan] = useState("");
  const [resetError, setResetError] = useState("");
  const [resetUncertain, setResetUncertain] = useState(false);
  async function resetQuota(item?: VirtualKey) {
    if (item && !window.confirm(`确定重置「${item.name}」的 5h 和 7d 已用额度？下一次产生正额度消耗的请求将重新开始 5h 和 7d 周期；待核账和历史记录保留。`)) return;
    setQuotaBusy(true); setQuotaNotice(""); setQuotaActionError(""); setResetError("");
    try {
      const path = item ? `/api/quota/keys/${encodeURIComponent(item.id)}/reset-all` : "/api/quota/reset-all";
      const body = item ? { confirm: true } : { confirm: true, plan_id: resetPlan || null };
      const result = await api<{ count: number }>(path, body, "POST");
      setResetDialog(false); setQuotaNotice(`已重置 ${result.count} 个虚拟凭证的 5h 和 7d 额度。`);
      setQuotaRevision(n => n + 1);
    } catch (err) {
      const uncertain = !(err instanceof ApiError) || err.status === 409 || err.status >= 500;
      const message = `${(err as Error).message}。${uncertain ? "操作结果可能未知，请关闭弹窗并刷新额度、核对审计后再操作。" : "请检查选择后重试。"}`;
      if (item) setQuotaActionError(message); else { setResetError(message); setResetUncertain(uncertain); }
      if (uncertain) setQuotaStale(true);
    } finally { setQuotaBusy(false); }
  }
  const quotaWrite: Write = async (path, method, body, success) => {
    setQuotaBusy(true); setQuotaActionError(""); setQuotaNotice("");
    try {
      await api(`/api/quota${path}`, body, method);
      const next = await api<QuotaSummary>("/api/quota");
      setQuota(next); setQuotaReadAt(new Date()); setQuotaNotice(success); setQuotaStale(false);
    } catch (err) {
      const uncertain = !(err instanceof ApiError) || err.status === 409 || err.status >= 500;
      setQuotaStale(uncertain);
      setQuotaActionError(`${(err as Error).message}。${uncertain ? "请重新读取额度并核实结果后再操作。" : "请检查输入后重试。"}`);
    } finally { setQuotaBusy(false); }
  };
  async function reconcileFree(item: VirtualKey) {
    setQuotaBusy(true); setQuotaActionError(""); setQuotaNotice("");
    try {
      const path = `/api/quota/keys/${encodeURIComponent(item.id)}`;
      const pending = await api<{ requests: { request_id: string }[] }>(`${path}/pending`);
      if (!pending.requests.length) { setQuotaNotice(`「${item.name}」没有待核账记录。`); setQuotaRevision(n => n + 1); return; }
      if (!window.confirm(`将「${item.name}」当前 ${pending.requests.length} 笔待核账记录全部按 $0 核账，不扣除额度？上游仍可能产生费用。`)) return;
      const result = await api<{ count: number }>(`${path}/reconcile-free`, { request_ids: pending.requests.map(r => r.request_id) }, "POST");
      setQuotaNotice(`「${item.name}」已将 ${result.count} 笔记录按不扣费核账。`);
      setQuotaRevision(n => n + 1);
    } catch (err) {
      setQuotaActionError(`${(err as Error).message}。请刷新额度并核实结果后再操作。`);
      setQuotaRevision(n => n + 1);
    } finally { setQuotaBusy(false); }
  }
  const [guide, setGuide] = useState<VirtualKey | null>(null);
  const [guideOs, setGuideOs] = useState<"macOS" | "Windows" | "Linux">("Linux");
  useEffect(() => {
    if (!guide) return;
    const close = (event: KeyboardEvent) => { if (event.key === "Escape") { setGuide(null); } };
    document.addEventListener("keydown", close);
    return () => document.removeEventListener("keydown", close);
  }, [guide]);
  function openGuide(item: VirtualKey) {
    const platform = navigator.userAgent.toLowerCase();
    setGuideOs(platform.includes("windows") ? "Windows" : platform.includes("mac") ? "macOS" : "Linux");
    setGuide(item);
  }
  async function toggleKey(item: VirtualKey) {
    if (!snapshot) return;
    setBusy(true); setError(""); setMessage("");
    try {
      await api(`/api/virtual-keys/${item.id}`, { name: item.name, provider_ids: item.provider_ids, model_ids: item.model_ids, auto_enabled: item.auto_enabled, policy_id: item.policy_id, enabled: !item.enabled, expected_revision: snapshot.revision }, "PUT");
      if (selected === item.id) setSelected(null);
      await reload(); setMessage(item.enabled ? "Key 已停用。" : "Key 已启用。");
    } catch (err) { fail(err); } finally { setBusy(false); }
  }
  async function removeKey(item: VirtualKey) {
    if (!snapshot || !window.confirm(`确定删除“${item.name}”？使用该 Key 的后续请求将被拒绝。`)) return;
    setBusy(true); setError(""); setSecret("");
    try { await api(`/api/virtual-keys/${item.id}`, { expected_revision: snapshot.revision }, "DELETE"); if (selected === item.id) setSelected(null); await reload(); setMessage("已删除。"); }
    catch (err) { fail(err); } finally { setBusy(false); }
  }
  async function copyKey(item: VirtualKey) {
    setError(""); setMessage(""); setBusy(true);
    try {
      const result = await api<{ api_key: string }>(`/api/virtual-keys/${item.id}/reveal`, {});
      await navigator.clipboard.writeText(result.api_key);
      setMessage(`已复制“${item.name}”的 API Key。`);
    } catch { setError("无法复制 Key，请在编辑界面查看后手动复制。"); } finally { setBusy(false); }
  }
  async function reload() {
    const next = await api<AccessSnapshot>("/api/access");
    setSnapshot(next); onSnapshot(next); setConflict(false); setQuotaRevision(n => n + 1);
  }
  useEffect(() => {
    let current = true;
    void api<AccessSnapshot>("/api/access").then((next) => {
      if (current) { setSnapshot(next); onSnapshot(next); }
    }).catch((err: Error) => { if (current) setError(err.message); }).finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, []);
  const data = snapshot ?? EMPTY;
  const providersView = view === "providers";
  const provider = data.providers.find((item) => item.id === selected);
  const virtualKey = data.virtual_keys.find((item) => item.id === selected);
  const quotaByKey = new Map(quota?.keys.map(item => [item.key_id, item]));
  const filteredKeys = data.virtual_keys.filter(item =>
    item.name.toLocaleLowerCase().includes(keySearch.trim().toLocaleLowerCase()) &&
    (!planFilter || quotaByKey.get(item.id)?.effective_plan_id === planFilter));
  if (keySort !== "original") filteredKeys.sort((a, b) =>
    compareUsage(quotaByKey.get(a.id)?.windows[keySort], quotaByKey.get(b.id)?.windows[keySort]));
  const rows = providersView ? data.providers : filteredKeys;
  function startProvider(item?: Provider) {
    setSelected(item?.id ?? "new"); setSecret(""); setError(""); setMessage(""); setCatalogError(""); setCatalog([]); setManualModel("");
    setProviderDraft(item ? { name: item.name, type: item.type, base_url: item.base_url, api_key: "", model_whitelist: [...item.model_whitelist], enabled: item.enabled, clear_api_key: false } : newProvider());
  }
  function discover(p: Provider) {
    if (p.model_whitelist.length || !p.enabled || !p.api_key_configured ||
        !config.models.some(m => m.enabled && m.id !== "auto" && providerVisible(p, m))) return;
    const session = catalogSession.current;
    const put = (value: Discovery) => {
      if (session === catalogSession.current) setDiscoveries(prev => ({...prev, [p.id]: value}));
    };
    put({status: "loading"});
    void api<{data: {id: string}[]}>(`/api/providers/${encodeURIComponent(p.id)}/models`, {})
      .then(response => put({status: "ready", ids: response.data.map(m => m.id)}))
      .catch(() => put({status: "error"}));
  }
  function startKey(item?: VirtualKey) {
    catalogSession.current++;
    setDiscoveries({});
    data.providers.filter(p => item?.provider_ids.includes(p.id)).forEach(discover);
    setSelected(item?.id ?? "new"); setSecret(""); setCopied(false); setError(""); setMessage("");
    setKeyDraft(item ? { name: item.name, provider_ids: [...item.provider_ids], model_ids: [...item.model_ids], model_bindings: item.model_bindings ?? {}, auto_enabled: item.auto_enabled, policy_id: item.policy_id, enabled: item.enabled } : newKey());
  }
  const selectedPolicy = config.policies.find((item) => item.id === keyDraft.policy_id);
  const selectedModels = config.models.filter(m => selectedPolicy?.allowed_models.includes(m.id));
  const selectedProviders = keyDraft.provider_ids.flatMap(id => data.providers.filter(p => p.id === id));
  function offered(p: Provider, model: Model) {
    const catalog = discoveries[p.id];
    return model.enabled && providerVisible(p, model) && (p.model_whitelist.length
      ? listsModel(p.model_whitelist, model) : catalog?.status === "ready" && listsModel(catalog.ids, model));
  }
  const eligible = (model: Model) => selectedProviders.filter(p => offered(p, model));
  const checkedProviders = (model: Model) => keyDraft.model_bindings[model.id] ??
    (keyDraft.model_ids.includes(model.id) ? eligible(model).map(p => p.id) : []);
  // Policy validity and the preview mirror server authorization; discovery only controls new pair choices.
  const reachable = (model: Model) => model.enabled && selectedProviders.some(p => providerAllows(p, model) &&
    (!keyDraft.model_bindings[model.id] || keyDraft.model_bindings[model.id].includes(p.id)));
  const invalidCandidates = keyDraft.auto_enabled ? selectedModels.filter(m => !reachable(m)) : [];
  const policyIncomplete = keyDraft.auto_enabled && !!selectedPolicy && selectedModels.length !== selectedPolicy.allowed_models.length;
  const previewModels = config.models.filter(m => (keyDraft.auto_enabled && selectedModels.includes(m) && reachable(m)) ||
    (keyDraft.model_bindings[m.id] && reachable(m)) || (!keyDraft.auto_enabled && keyDraft.model_ids.includes(m.id) && m.enabled && selectedProviders.some(p => providerVisible(p, m))))
    .map(m => ({id: m.id, name: modelLabel(m)}));
  function togglePair(model: Model, providerId: string) {
    const ids = toggle(checkedProviders(model), providerId);
    const model_bindings = { ...keyDraft.model_bindings };
    if (ids.length) model_bindings[model.id] = ids; else delete model_bindings[model.id];
    setKeyDraft({...keyDraft, model_ids: keyDraft.model_ids.filter(id => id !== model.id), model_bindings});
  }
  function toggleProvider(id: string) {
    const p = data.providers.find(p => p.id === id);
    if (p && !keyDraft.provider_ids.includes(id) && !discoveries[id]) discover(p);
    const provider_ids = toggle(keyDraft.provider_ids, id);
    const model_bindings = Object.fromEntries(Object.entries(keyDraft.model_bindings)
      .map(([mid, providers]): [string, string[]] => [mid, providers.filter(p => provider_ids.includes(p))])
      .filter(([, providers]) => providers.length));
    setKeyDraft({...keyDraft, provider_ids, model_bindings});
  }
  function fail(err: unknown) {
    if (err instanceof ApiError && [409, 412, 428].includes(err.status)) setConflict(true);
    setError((err as Error).message);
  }
  async function saveProvider() {
    if (!snapshot) return;
    if (!providerDraft.name.trim() || !providerDraft.base_url.trim()) { setError("请填写服务商名称和 BASE_URL。"); return; }
    if (provider && providerDraft.base_url !== provider.base_url && !providerDraft.api_key && !providerDraft.clear_api_key) { setError("更换 BASE_URL 时，请重新提供 API Key 或勾选清空原 Key。"); return; }
    setBusy(true); setError(""); setMessage("");
    try {
      await api(selected === "new" ? "/api/providers" : `/api/providers/${selected}`, { ...providerDraft, expected_revision: snapshot.revision }, selected === "new" ? "POST" : "PUT");
      setProviderDraft((draft) => ({ ...draft, api_key: "", clear_api_key: false }));
      setSelected(null); await reload(); setMessage("服务商已保存，未自动发起连接测试。");
    } catch (err) { fail(err); } finally { setBusy(false); }
  }
  async function loadCatalog() {
    if (!provider || !snapshot) return;
    setCatalogBusy(true); setCatalogError("");
    try {
      const response = await api<{ data: { id: string }[] }>(`/api/providers/${provider.id}/models`, {});
      setCatalog([...new Set(response.data.map((item) => item.id))].sort());
      if (!response.data.length) setCatalogError("该服务商返回了空模型目录，可手动添加模型名称。");
    } catch (err) { setCatalogError((err as Error).message); } finally { setCatalogBusy(false); }
  }
  async function saveKey() {
    if (!snapshot) return;
    if (!keyDraft.name.trim() || !keyDraft.provider_ids.length) { setError("请填写名称并至少选择一个服务商。"); return; }
    if (keyDraft.auto_enabled && (!selectedPolicy || invalidCandidates.length || policyIncomplete)) { setError("策略候选必须全部属于已选服务商，且模型和服务商均可用。请调整服务商或路由策略。"); return; }
    setBusy(true); setError(""); setMessage(""); setSecret("");
    try {
      const result = await api<{ api_key?: string }>(selected === "new" ? "/api/virtual-keys" : `/api/virtual-keys/${selected}`, { ...keyDraft, model_ids: keyDraft.auto_enabled ? [] : keyDraft.model_ids, policy_id: keyDraft.auto_enabled ? keyDraft.policy_id : null, expected_revision: snapshot.revision }, selected === "new" ? "POST" : "PUT");
      if (result.api_key) { setSecret(result.api_key); setCopied(false); }
      setSelected(null); await reload(); setMessage(result.api_key ? "虚拟 Key 已生成，可复制使用，也可稍后在此查看。" : "虚拟 Key 权限已更新。");
    } catch (err) { fail(err); } finally { setBusy(false); }
  }
  async function revealKey() {
    if (!virtualKey?.key_revealable) return;
    setBusy(true); setError(""); setMessage(""); setSecret(""); setCopied(false);
    try {
      const result = await api<{ api_key: string }>(`/api/virtual-keys/${virtualKey.id}/reveal`, {});
      setSecret(result.api_key);
    } catch (err) { setError((err as Error).message); } finally { setBusy(false); }
  }
  async function remove() {
    if (!snapshot || !selected || selected === "new") return;
    const row = rows.find((item) => item.id === selected);
    if (!window.confirm(`确定删除“${row?.name}”？${providersView ? "被引用的服务商无法删除。" : "使用该 Key 的后续请求将被拒绝。"}`)) return;
    setBusy(true); setError(""); setSecret("");
    try { await api(`/api/${providersView ? "providers" : "virtual-keys"}/${selected}`, { expected_revision: snapshot.revision }, "DELETE"); setSelected(null); await reload(); setMessage("已删除。"); }
    catch (err) { fail(err); } finally { setBusy(false); }
  }
  async function retry() {
    setBusy(true); setError(""); setSelected(null); setSecret("");
    try { await reload(); } catch (err) { fail(err); } finally { setBusy(false); }
  }
  function closeEditor() {
    if (busy || catalogBusy) return;
    catalogSession.current++;
    setSelected(null); setSecret(""); setCopied(false); if (!conflict) setError("");
    setProviderDraft(newProvider()); setKeyDraft(newKey()); setCatalog([]); setCatalogError("");
  }
  const secretPanel = <section className="panel settings-panel secret-result" aria-label="完整虚拟 API Key"><div className="section-heading"><h2>虚拟 API Key</h2><button type="button" className="icon-button" disabled={busy} aria-label="隐藏并清除完整 Key" onClick={() => { setSecret(""); setCopied(false); }}><X size={16} /></button></div><p className="muted">仅管理员可查看，请妥善保管。</p><div className="copy-value"><input aria-label="完整 API Key" value={secret} readOnly autoComplete="off" spellCheck={false} /><button type="button" onClick={async () => { try { await navigator.clipboard.writeText(secret); setCopied(true); } catch { setError("无法自动复制，请选择完整 Key 后手动复制。"); } }}><Copy size={14} />{copied ? "已复制" : "复制"}</button></div></section>;
  const catalogOptions = [...new Set([...catalog, ...providerDraft.model_whitelist])].sort();
  return <div className="access-management">
    <div className="page-title"><div><h1>{providersView ? "上游服务商" : "虚拟 API Key"}</h1><p>{providersView ? "保存业务上游连接，并限制该服务商可使用的模型。" : "为客户端生成调用凭据，配置服务商、模型列表和路由策略。"}</p></div><button className="primary-button" disabled={loading || busy || !snapshot} onClick={() => providersView ? startProvider() : startKey()}><Plus size={14} />{providersView ? "添加服务商" : "生成 API Key"}</button></div>
    {!selected && !secret && error && <div className="access-feedback error" role="alert">{error}<button disabled={busy} onClick={() => void retry()}><RotateCcw size={14} />{conflict ? "重新读取（丢弃表单修改）" : "重新读取"}</button></div>}
    {message && <p className="saved access-feedback" role="status"><Check size={14} />{message}</p>}
    {!selected && secret && <AccessDialog title="API Key 已生成" busy={busy} close={() => { setSecret(""); setCopied(false); setError(""); }}>
      {error && <p role="alert" className="error">{error}</p>}
      {secretPanel}
    </AccessDialog>}
    {resetDialog && <AccessDialog title="批量重置已用额度" busy={quotaBusy} close={() => { setResetDialog(false); setResetError(""); }}>
      <form onSubmit={event => { event.preventDefault(); if (!quotaBusy && !resetUncertain) void resetQuota(); }}>
        <div className="access-fields"><label>重置范围<select aria-label="重置范围" value={resetPlan} onChange={event => setResetPlan(event.target.value)}>
          <option value="">所有套餐</option>{quota?.plans.map(plan => <option key={plan.id} value={plan.id}>{plan.name}</option>)}
        </select></label></div>
        <p className="quota-warning">将重置所选范围内所有虚拟凭证的 5h 和 7d 已用额度（含停用凭证）；以确认时的生效套餐为准，跟随默认的凭证计入默认套餐。</p>
        <p className="muted">所选凭证下一次产生正额度消耗时，重新开始 5h 和 7d 周期；零费用请求不启动周期。待核账和历史记录保留，重置前已在途请求的费用仍归入原额度记录。</p>
        {resetError && <p role="alert" className="error">{resetError}</p>}
        <div className="access-form-actions"><button type="button" disabled={quotaBusy} onClick={() => { setResetDialog(false); setResetError(""); }}>取消</button><button type="submit" className="danger-button" disabled={quotaBusy || resetUncertain}>{quotaBusy ? "重置中…" : "确认重置"}</button></div>
      </form>
    </AccessDialog>}
    {quotaKey && <AccessDialog title={`套餐 · ${quotaKey.name}`} busy={quotaBusy || quotaLoading} close={() => { setQuotaKey(null); setQuotaActionError(""); setQuotaNotice(""); setQuotaStale(false); }}>
      {quotaActionError && <p role="alert" className="error">{quotaActionError}</p>}
      {quotaNotice && <p role="status" className="saved">{quotaNotice}</p>}
      {quotaStale && <button disabled={quotaLoading} onClick={() => { setQuotaActionError(""); setQuotaRevision(n => n + 1); }}>重新读取额度</button>}
      {quotaError && <p role="alert" className="error">{quotaError}</p>}
      {(() => { const item = quota?.keys.find(k => k.key_id === quotaKey.id); return item && quota ? <fieldset className="quota-controls" disabled={quotaBusy || quotaLoading || quotaStale}><KeyEditor key={`${item.key_id}:${quotaReadAt?.getTime()}`} item={item} plans={quota.plans} write={quotaWrite} /></fieldset> : <p>暂无该凭证的额度数据，请刷新重试。</p>; })()}
    </AccessDialog>}
    {guide && <KeyGuide item={guide} data={data} config={config} os={guideOs} setOs={setGuideOs} close={() => setGuide(null)} />}
    {loading ? <section className="panel load-state" role="status"><Loader2 className="spin" size={18} />正在读取{providersView ? "服务商" : "虚拟 Key"}…</section> : snapshot && <div className="access-workspace">
      <section className="panel settings-panel access-list" aria-label={providersView ? "服务商列表" : "虚拟 Key 列表"}>
        <div className="section-heading"><h2>{providersView ? "服务商列表" : "客户端凭据"}</h2><span>{rows.length} {providersView ? "个服务商" : "个 Key"}</span></div>
        {!providersView && <div className="key-quota-toolbar">
          <p role={quotaError ? "alert" : undefined} className={quotaError ? "error" : "muted"}>
            {quotaError || (quota ? `${quota.enabled ? "额度拦截已开启" : "额度拦截未开启"} · 已用占比${quotaReadAt ? ` · 更新于 ${quotaReadAt.toLocaleTimeString()}` : ""}` : "正在读取套餐额度…")}
          </p><div className="key-quota-toolbar-actions"><button disabled={quotaLoading || quotaBusy} onClick={() => setQuotaRevision(n => n + 1)}><RotateCcw size={14} />{quotaLoading ? "读取中…" : "刷新额度"}</button><button disabled={quotaLoading || quotaBusy || !quota || quotaStale} onClick={() => { setResetPlan(""); setResetError(""); setResetUncertain(false); setResetDialog(true); }}>一键全部重置</button></div>
        </div>}
        {!providersView && <div className="key-filters">
          <label>凭证名称<input type="search" aria-label="检索凭证名称" placeholder="输入凭证名称" value={keySearch} onChange={event => setKeySearch(event.target.value)} /></label>
          <label>套餐<select aria-label="筛选套餐" value={planFilter} disabled={!quota} onChange={event => setPlanFilter(event.target.value)}><option value="">所有套餐</option>{quota?.plans.map(plan => <option key={plan.id} value={plan.id}>{plan.name}</option>)}</select></label>
          <label>排序<select aria-label="凭证排序" value={keySort} onChange={event => setKeySort(event.target.value as "original" | "5h" | "7d")}><option value="original">默认顺序</option><option value="5h">5h 使用率从高到低</option><option value="7d">7d 使用率从高到低</option></select></label>
          <span className="muted">按实际生效套餐筛选；不限额或使用率未知的凭证排在末尾。</span>
        </div>}
        {!providersView && !quotaKey && quotaActionError && <p role="alert" className="error">{quotaActionError}</p>}
        {!providersView && !quotaKey && quotaNotice && <p role="status" className="saved">{quotaNotice}</p>}
        {providersView && <div className="provider-type-tabs" role="tablist" aria-label="服务商类型"><button role="tab" aria-selected="true" aria-controls="provider-list-openai" id="provider-type-openai">OpenAI</button></div>}
        {providersView ? <div id="provider-list-openai" role="tabpanel" aria-labelledby="provider-type-openai">
          {!data.providers.length ? <div className="empty-row"><p>尚未添加服务商。</p><p>添加服务商后，即可使用同类型全局映射并授权给客户端。</p></div> : data.providers.map((item) => <button key={item.id} className={`access-list-row ${selected === item.id ? "selected" : ""}`} disabled={busy} onClick={() => startProvider(item)}><span className="row-identity"><b>{item.name}</b><small>{item.base_url}</small></span><span className={item.enabled ? "status" : "status off"}>{item.enabled ? "已启用" : "已停用"}</span></button>)}
        </div> : <div className="key-table-scroll"><table className="key-table"><thead><tr><th>虚拟凭证名称</th><th>API Key</th><th>套餐</th><th className="quota-column">5h 已用</th><th className="quota-column">7d 已用</th><th>状态</th><th>操作</th></tr></thead><tbody>
          {!data.virtual_keys.length ? <tr><td colSpan={7} className="key-table-empty">尚未生成虚拟 API Key。先配置服务商和模型映射，再生成客户端使用的 Key。</td></tr> : !filteredKeys.length ? <tr><td colSpan={7} className="key-table-empty">{!quota && planFilter ? "套餐数据不可用，请刷新后重试。" : "没有符合筛选条件的虚拟凭证。"}</td></tr> : filteredKeys.map((item) => { const itemQuota = quotaByKey.get(item.id); return <tr key={item.id} className={selected === item.id ? "selected" : ""}>
            <td>{item.name}</td><td><div className="key-mask"><code>{item.key_prefix}****{item.key_suffix ?? ""}</code><button className="icon-button" aria-label={`复制${item.name}的 API Key`} title={item.key_revealable ? "复制 API Key" : "旧密钥无法还原"} disabled={busy || !item.key_revealable} onClick={() => void copyKey(item)}><Copy size={15} /></button></div>{!item.key_revealable && <small className="muted">旧密钥无法还原</small>}</td>
            <td><KeyPlan quota={itemQuota} plans={quota?.plans} loading={quotaLoading} /></td>
            <td className="quota-column"><QuotaPercent window={itemQuota?.windows["5h"]} period="5h" loading={quotaLoading} /></td>
            <td className="quota-column"><QuotaPercent window={itemQuota?.windows["7d"]} period="7d" loading={quotaLoading} /></td>
            <td><span className={item.enabled ? "status" : "status off"}>{item.enabled ? "已启用" : "已停用"}</span></td>
            <td><div className="key-table-actions">{!!itemQuota?.pending_count && <button disabled={busy || quotaBusy || quotaLoading} onClick={() => void reconcileFree(item)}>核账</button>}<button disabled={busy || quotaBusy || quotaLoading || !itemQuota || quotaStale} onClick={() => void resetQuota(item)}>重置</button><button disabled={busy || quotaBusy || quotaLoading || !itemQuota} onClick={() => { setQuotaKey(item); setQuotaActionError(""); setQuotaNotice(""); setQuotaStale(false); }}>套餐</button><button disabled={busy} onClick={() => openGuide(item)}><Terminal size={15} />使用密钥</button><button disabled={busy} onClick={() => void toggleKey(item)}><Power size={15} />{item.enabled ? "停用" : "启用"}</button><button disabled={busy} onClick={() => startKey(item)}><Pencil size={15} />编辑</button><button disabled={busy} onClick={() => void removeKey(item)}><Trash2 size={15} />删除</button></div></td>
          </tr>; })}
        </tbody></table></div>}
      </section>
      {selected && <AccessDialog title={selected === "new" ? (providersView ? "添加服务商" : "生成 API Key") : (providersView ? "编辑服务商" : "编辑 Key 权限")} busy={busy || catalogBusy} close={closeEditor}>
        {error && <div className="access-feedback error" role="alert">{error}</div>}
        {conflict && <button type="button" disabled={busy} onClick={() => void retry()}>重新读取（丢弃表单修改）</button>}
        <form onSubmit={e => { e.preventDefault(); if (!busy && !catalogBusy && !conflict) void (providersView ? saveProvider() : saveKey()); }}>
        <fieldset disabled={busy || catalogBusy} className="access-editor" aria-label={providersView ? "服务商配置" : "虚拟 Key 配置"}>
        {providersView ? <>
          <div className="access-fields"><label>服务商名称<input autoFocus aria-label="服务商名称" value={providerDraft.name} maxLength={80} onChange={(e) => setProviderDraft({ ...providerDraft, name: e.target.value })} /></label><label>服务商类型<select aria-label="服务商类型" value="openai"><option value="openai">OpenAI</option></select></label><label>BASE_URL<input aria-label="服务商 BASE_URL" type="url" placeholder="https://api.openai.com/v1" value={providerDraft.base_url} onChange={(e) => setProviderDraft({ ...providerDraft, base_url: e.target.value })} /></label><label>API_KEY<input aria-label="服务商 API_KEY" type="password" autoComplete="new-password" placeholder={provider?.api_key_configured ? "已配置，留空保留" : "输入上游 API Key"} value={providerDraft.api_key} onChange={(e) => setProviderDraft({ ...providerDraft, api_key: e.target.value, clear_api_key: false })} /><small>仅服务端保存，不回显原 Key。</small></label></div>
          {provider?.api_key_configured && <label className="checkbox-label"><input type="checkbox" checked={providerDraft.clear_api_key} onChange={(e) => setProviderDraft({ ...providerDraft, clear_api_key: e.target.checked, api_key: "" })} />清空已保存的 API Key</label>}
          <div className="section-heading access-subheading"><h3>模型白名单</h3><button type="button" disabled={catalogBusy || !provider || providerDraft.base_url !== provider.base_url || !!providerDraft.api_key || providerDraft.clear_api_key} onClick={() => void loadCatalog()}>{catalogBusy ? "获取中…" : "获取模型列表"}</button></div>
          <p className="muted">不选表示该服务商不额外限制模型。获取目录使用已保存连接，请先保存地址与 Key。</p>
          {catalogError && <p className="error" role="alert">{catalogError}</p>}
          <div className="access-checkbox-list">{catalogOptions.map((id) => <label key={id}><input type="checkbox" checked={providerDraft.model_whitelist.includes(id)} onChange={() => setProviderDraft({ ...providerDraft, model_whitelist: toggle(providerDraft.model_whitelist, id) })} />{id}</label>)}</div>
          <div className="manual-model"><label>手动添加模型名称<input aria-label="白名单模型名称" value={manualModel} onChange={(e) => setManualModel(e.target.value)} placeholder="目录未提供时填写精确模型名" /></label><button type="button" disabled={!manualModel.trim()} onClick={() => { const id = manualModel.trim(); setProviderDraft({ ...providerDraft, model_whitelist: [...new Set([...providerDraft.model_whitelist, id])] }); setManualModel(""); }}>添加</button></div>
          <label className="checkbox-label access-enabled"><input type="checkbox" checked={providerDraft.enabled} onChange={(e) => setProviderDraft({ ...providerDraft, enabled: e.target.checked })} />启用此服务商</label>
        </> : <>
          {virtualKey && (virtualKey.key_revealable ? <button type="button" disabled={busy} onClick={() => secret ? setSecret("") : void revealKey()}><Eye size={14} />{secret ? "隐藏 API Key" : "查看 API Key"}</button> : <p className="muted">此旧 Key 仅保存摘要，无法查看完整值。原 Key 仍可使用；如需可查看的 Key，请另行生成。</p>)}
          {secret && secretPanel}
          <div className="access-fields"><label>Key 名称<input autoFocus aria-label="Key 名称" value={keyDraft.name} maxLength={80} onChange={(e) => setKeyDraft({ ...keyDraft, name: e.target.value })} placeholder="例如：个人 Codex" /></label></div>
          <fieldset className="access-choice"><legend>允许的服务商</legend><div className="access-checkbox-list">{data.providers.map((item) => <label key={item.id}><input type="checkbox" checked={keyDraft.provider_ids.includes(item.id)} disabled={(!item.enabled || !item.api_key_configured) && !keyDraft.provider_ids.includes(item.id)} onChange={() => toggleProvider(item.id)} />{item.name}{!item.enabled ? "（已停用）" : !item.api_key_configured ? "（未配置 Key）" : ""}</label>)}</div>{!data.providers.length && <p className="muted">请先在“上游服务商”中添加连接。</p>}</fieldset>
          <label className="checkbox-label access-enabled"><input type="checkbox" checked={keyDraft.auto_enabled} onChange={(e) => setKeyDraft({ ...keyDraft, auto_enabled: e.target.checked, policy_id: e.target.checked ? keyDraft.policy_id ?? config.default_policy : null })} />使用自动优选大模型</label>
          {keyDraft.auto_enabled && <div className="access-fields"><label>路由策略名称<select aria-label="路由策略名称" value={keyDraft.policy_id ?? ""} onChange={(e) => setKeyDraft({ ...keyDraft, policy_id: e.target.value })}><option value="">选择路由策略</option>{config.policies.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select><small>自动优选跟随策略候选；直接请求以已选服务商白名单为准。</small></label></div>}
          {keyDraft.auto_enabled && <fieldset className="access-choice"><legend>策略候选模型（跟随策略）</legend>
            <div className="access-checkbox-list">{selectedModels.map(m => <label key={m.id}><input type="checkbox" checked disabled />{modelLabel(m)}{!reachable(m) ? "（超出当前服务商范围）" : ""}</label>)}</div>
          </fieldset>}
          <fieldset className="access-choice"><legend>显示在模型列表中的模型</legend>
            <p className="muted">勾选模型及其服务商。客户端只显示模型名；同一模型勾选多家时，按本 Key 的服务商顺序选择。此处不会增加自动优选的策略候选。</p>
            {selectedProviders.map(p => {
              const result = discoveries[p.id];
              if (!result) return null;
              if (result.status === "loading") return <p className="muted" role="status" key={p.id}>正在读取「{p.name}」的上游目录…</p>;
              if (result.status === "error") return <p role="status" key={p.id}>未能读取「{p.name}」的目录，暂不提供新绑定。 <button type="button" onClick={() => discover(p)}>重试读取目录</button></p>;
              if (result.status === "ready" && !config.models.some(m => m.id !== "auto" && offered(p, m))) return <p className="muted" key={p.id}>「{p.name}」的目录没有匹配当前映射的模型。</p>;
              return null;
            })}
            <div className="access-checkbox-list">{config.models.filter(m => m.id !== "auto").flatMap(m => selectedProviders.filter(p =>
              offered(p, m) || keyDraft.model_bindings[m.id]?.includes(p.id)).map(p =>
              <label key={`${m.id}:${p.id}`}><input type="checkbox" checked={checkedProviders(m).includes(p.id)} onChange={() => togglePair(m, p.id)} />
                {modelLabel(m)} · {p.name}{!offered(p, m) ? "（已有绑定，未确认可用）" : ""}</label>))}
              {config.models.filter(m => keyDraft.model_ids.includes(m.id) && !eligible(m).length).map(m => <label key={m.id}><input type="checkbox" checked onChange={() => setKeyDraft({...keyDraft, model_ids: keyDraft.model_ids.filter(id => id !== m.id)})} />{modelLabel(m)}（旧目录项，未匹配已知目录）</label>)}
            </div>{!selectedProviders.length && <p className="muted">请先选择服务商。</p>}
          </fieldset>
          {(invalidCandidates.length > 0 || policyIncomplete) && <p className="error" role="alert">策略候选未全部包含在已选服务商的可用模型中，无法保存。</p>}
          <div className="model-list-preview"><h3>客户端模型列表预览</h3><ul>{keyDraft.auto_enabled && selectedPolicy && !invalidCandidates.length && !policyIncomplete && <li>自动优选</li>}{previewModels.map((item) => <li key={item.id}>{item.name}</li>)}</ul>{!previewModels.length && <p className="muted">目录目前为空；直接请求仍可使用已选服务商白名单允许的上游模型名。</p>}</div>
          <label className="checkbox-label access-enabled"><input type="checkbox" checked={keyDraft.enabled} onChange={(e) => setKeyDraft({ ...keyDraft, enabled: e.target.checked })} />启用此 Key</label>
        </>}
        <div className="access-form-actions">{selected !== "new" && <button type="button" className="danger-button" onClick={() => void remove()}><Trash2 size={14} />删除{providersView ? "服务商" : "Key"}</button>}<button type="button" onClick={closeEditor}>取消</button><button type="submit" className="primary-button" disabled={busy || catalogBusy || conflict}>{busy ? "保存中…" : selected === "new" && !providersView ? "生成 API Key" : "保存"}<Check size={14} /></button></div>
      </fieldset></form></AccessDialog>}
    </div>}
  </div>;
}

type BatchModel = { id: string; upstream_efforts?: string[]; upstream_bare_none?: true };

const DEFAULT_MAX_CONTEXT_WINDOW = 272000;
const DEFAULT_FALLBACK_CONTEXT_WINDOW = 128000;

function lookupOfficialContextWindow(upstream: string | null | undefined, windows?: Record<string, number>): number | null {
  if (!upstream || !windows) return null;
  if (typeof windows[upstream] === "number") return windows[upstream];
  const undated = upstream.replace(/-\d{4}-\d{2}-\d{2}$/, "");
  return typeof windows[undated] === "number" ? windows[undated] : null;
}

function parseOptionalTokens(raw: string): number | null {
  const digits = raw.replace(/[^\d]/g, "");
  if (!digits) return null;
  const value = Number.parseInt(digits, 10);
  return Number.isSafeInteger(value) ? value : null;
}

function formatTokens(value: number): string {
  return value.toLocaleString();
}

export function ModelMappingEditor({ config, access, accessError, managed, onChange }: { config: Config; access: AccessSnapshot | null; accessError?: string; managed: boolean; onChange: (config: Config) => void }) {
  const [batchOpen, setBatchOpen] = useState(false);
  const [providerId, setProviderId] = useState("");
  const [catalog, setCatalog] = useState<Map<string, BatchModel> | null>(null);
  const [catalogStatus, setCatalogStatus] = useState<CatalogStatus | null>(null);
  const [reference, setReference] = useState<Catalog | null>(null);
  const referenceRequest = useRef<Promise<Catalog> | null>(null);
  const [selectedTab, setSelectedTab] = useState("OpenAI");
  const [editingRow, setEditingRow] = useState<{ id: string; maker: string } | null>(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const [batchError, setBatchError] = useState("");
  const [referenceError, setReferenceError] = useState(false);
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [maker, setMaker] = useState("全部");
  const providers = access?.providers.filter(p => p.type === "openai" && p.enabled && p.api_key_configured) ?? [];
  // The bundled reference catalog is local to AutoLLM. Opening this page must
  // never fetch a provider's /models or require re-importing saved mappings.
  function readReference() {
    return referenceRequest.current ??= api<Catalog>("/api/quota/reference-prices").catch(error => {
      referenceRequest.current = null;
      throw error;
    });
  }
  useEffect(() => {
    if (!managed) return;
    let active = true;
    void readReference().then(value => { if (active) setReference(value); })
      .catch(() => { if (active) setReferenceError(true); });
    return () => { active = false; };
  }, [managed]);
  const makersByModel = useMemo(() => {
    const matches = new Map<string, Set<string>>();
    for (const provider of reference?.providers ?? []) for (const model of provider.models) {
      const name = manufacturer(provider, model);
      if (name === "其他 / 未明确") continue;
      for (const id of [model.id, ...geminiEffortAliases(model.id), geminiBaseModelId(model.id), model.canonical_model_id]) {
        if (!id) continue;
        const values = matches.get(id) ?? new Set<string>(); values.add(name); matches.set(id, values);
      }
    }
    return matches;
  }, [reference]);
  function modelMaker(id: string) {
    // Reference matching only: an inherited manufacturer is not a billing alias.
    const base = id.replace(/-(none|minimal|low|medium|high|xhigh|max|ultra)$/, "");
    const matches = makersByModel.get(id) ?? makersByModel.get(referenceFamily(id) ?? "") ?? makersByModel.get(base);
    return !matches?.size ? "未匹配" : matches.size === 1 ? [...matches][0] : "厂商冲突";
  }
  async function loadBatchCatalog() {
    if (!providerId) return;
    setBatchBusy(true); setBatchError(""); setCatalog(null); setSelectedModels([]); setMaker("全部");
    try {
      const [upstream, prices] = await Promise.allSettled([
        api<{ data: BatchModel[] }>(`/api/providers/${encodeURIComponent(providerId)}/grouped-models`, {}),
        readReference(),
      ]);
      if (upstream.status === "rejected") throw upstream.reason;
      setCatalog(new Map(upstream.value.data.filter(item => !!item.id.trim()).map(item => [item.id, item])));
      if (prices.status === "fulfilled") { setReference(prices.value); setReferenceError(false); }
      else { setReference(null); setReferenceError(true); }
    } catch (error) { setBatchError((error as Error).message); } finally { setBatchBusy(false); }
  }
  const catalogModels = useMemo(() => [...(catalog?.keys() ?? [])].sort(), [catalog]);
  const models = config.models.filter((item) => item.id !== "auto" && item.provider_type === "openai");
  const groups = new Map<string, Model[]>();
  for (const model of models) {
    const name = model.id === editingRow?.id ? editingRow.maker : modelMaker(model.upstream ?? "");
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name)!.push(model);
  }
  const tabs = managed ? ["OpenAI", ...(reference ? [...groups.keys()].filter(m => m !== "OpenAI").sort() : []), "全部"] : ["OpenAI"];
  const activeTab = !managed ? "OpenAI" : !reference || !tabs.includes(selectedTab) ? "全部" : selectedTab;
  const visibleModels = !managed || activeTab === "全部" ? models : groups.get(activeTab) ?? [];
  function chooseTab(name: string) {
    setEditingRow(null);
    setSelectedTab(name);
  }
  const options = [...new Set([
    ...(access?.providers.filter((item) => item.type === "openai").flatMap((item) => item.model_whitelist) ?? []),
    ...models.flatMap((item) => item.upstream ? [item.upstream] : []),
  ])].sort();
  function update(id: string, changes: Partial<Model>) {
    onChange({ ...config, models: config.models.map((item) => item.id === id ? { ...item, ...changes } : item) });
  }
  function add() {
    const id = `m-${Array.from(crypto.getRandomValues(new Uint8Array(6)), (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
    chooseTab("全部");
    onChange({ ...config, models: [...config.models, { id, name: "", provider_type: "openai", upstream: "", enabled: true, description: "" }] });
  }
  const existingNames = new Set(models.map(model => model.name || model.id));
  const existingIds = new Set(config.models.map(model => model.id));
  const exists = (id: string) => existingNames.has(id) || existingIds.has(id);
  const upgrade = (id: string) => catalog?.get(id)?.upstream_bare_none
    ? models.find(m => (m.name || m.id) === id && m.upstream === id && !m.upstream_efforts?.includes("none"))
    : undefined;
  const available = catalogModels.filter(id => id.length <= 120 && id.trim() === id && (!exists(id) || upgrade(id)) && id !== "自动优选" && id !== "auto");
  const search = query.trim().toLowerCase();
  const filtered = catalogModels.filter(id => (!search || id.toLowerCase().includes(search) ||
    catalog?.get(id)?.upstream_efforts?.some(level => `${id}-${level}`.toLowerCase().includes(search))) && (maker === "全部" || modelMaker(id) === maker));
  const makerOptions = [...new Set(catalogModels.map(modelMaker))].sort();
  function addSelected() {
    const valid = selectedModels.filter(id => available.includes(id));
    const additions: Model[] = [];
    const updates = new Map<string, Model>();
    for (const name of valid) {
      const { upstream_efforts, upstream_bare_none } = catalog!.get(name)!;
      const current = upgrade(name);
      if (current) {
        updates.set(current.id, { ...current, upstream_bare_none,
          upstream_efforts: [...new Set([...(upstream_efforts ?? []), ...(current.upstream_efforts ?? [])])] });
      } else {
        additions.push({ id: `m-${Array.from(crypto.getRandomValues(new Uint8Array(6)), byte => byte.toString(16).padStart(2, "0")).join("")}`,
          name, provider_type: "openai", upstream: name, enabled: true, description: name, upstream_efforts, upstream_bare_none });
      }
    }
    onChange({ ...config, models: [...config.models.map(m => updates.get(m.id) ?? m), ...additions] });
    const addedMakers = new Set(valid.map(modelMaker));
    chooseTab(addedMakers.size === 1 ? modelMaker(valid[0]) : "全部");
    setBatchOpen(false);
  }
  function references(id: string) {
    return [...config.policies.filter((item) => item.allowed_models.includes(id)).map((item) => `策略「${item.name}」`), ...(access?.virtual_keys.filter((item) => item.model_bindings?.[id]?.length || (!item.auto_enabled && item.model_ids.includes(id))).map((item) => `Key「${item.name}」`) ?? [])];
  }
  return <section className="panel settings-panel model-mapping-panel">
    <div className="section-heading"><h2>客户端模型 → 上游模型</h2><div className="mapping-actions"><button onClick={add}><Plus size={14} />手动添加</button><button onClick={() => { setBatchOpen(true); setCatalog(null); setSelectedModels([]); setBatchError(""); setQuery(""); setMaker("全部"); }}><Plus size={14} />从上游批量添加</button></div></div>
    {batchOpen && <AccessDialog title="从上游批量添加模型" busy={batchBusy} close={() => setBatchOpen(false)}>
      <div className="mapping-batch-fields"><label>上游服务商<select value={providerId} disabled={batchBusy} onChange={e => { setProviderId(e.target.value); setCatalog(null); setSelectedModels([]); setBatchError(""); }}><option value="">请选择已启用且配置密钥的服务商</option>{providers.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label><button type="button" disabled={!providerId || batchBusy} onClick={() => void loadBatchCatalog()}>{batchBusy ? "读取中…" : "读取模型清单"}</button></div>
      <p className="muted">读取会访问所选上游。思考等级变体会按基础型号合并；同时列出的裸名可作为 none。厂商优先按费率目录匹配；厂商相同不代表结算价相同。</p>
      {batchError && <p className="error" role="alert">{batchError}</p>}
      {referenceError && <p className="error" role="alert">费率参考目录读取失败，厂商暂无法匹配，仍可选择模型。</p>}
      {catalog && <><div className="mapping-batch-fields"><label>搜索模型<input value={query} onChange={e => setQuery(e.target.value)} placeholder="输入模型名称" /></label><label>模型厂商<select value={maker} onChange={e => setMaker(e.target.value)}><option>全部</option>{makerOptions.map(value => <option key={value}>{value}</option>)}</select></label></div>
        <div className="mapping-batch-summary"><span>已选 {selectedModels.length} 个 · 共 {catalogModels.length} 个</span><button type="button" onClick={() => setSelectedModels(old => [...new Set([...old, ...filtered.filter(id => available.includes(id))])])}>选择筛选结果</button><button type="button" onClick={() => setSelectedModels([])}>清空选择</button></div>
        <div className="access-checkbox-list mapping-batch-list">{filtered.map(id => {
          const model = catalog.get(id);
          return <label key={id}><input type="checkbox" checked={selectedModels.includes(id)} disabled={!available.includes(id)} onChange={() => setSelectedModels(old => toggle(old, id))} /><span>{id} <small className="muted">· {modelMaker(id)}{model?.upstream_efforts?.length ? ` · 可用等级：${model.upstream_efforts.join("、")}` : ""}{model?.upstream_bare_none ? "（none 使用裸名）" : ""}{upgrade(id) ? " · 合并到现有映射" : exists(id) ? " · 映射已存在，不会覆盖" : !available.includes(id) ? " · 名称不符合配置要求" : ""}</small></span></label>;
        })}</div>
        {!filtered.length && <p className="muted">没有符合条件的模型。</p>}</>}
      <div className="access-form-actions"><button type="button" disabled={batchBusy} onClick={() => setBatchOpen(false)}>取消</button><button type="button" className="primary-button" disabled={batchBusy || !selectedModels.length} onClick={addSelected}> {selectedModels.some(upgrade) ? "添加或合并所选模型" : "添加所选模型"}</button></div>
      <p className="muted">添加或合并后，请检查并点击页面上的“保存配置”生效。已有映射的 ID 和引用保持不变。</p>
    </AccessDialog>}
    {managed && <ModelCapabilities onStatus={setCatalogStatus} />}
    <div className="provider-type-tabs mapping-maker-tabs" role="tablist" aria-label="模型映射厂商类型">{tabs.map((name, index) =>
      <button key={name} role="tab" aria-selected={name === activeTab} tabIndex={name === activeTab ? 0 : -1}
        id={`mapping-maker-${index}`} aria-controls="mapping-models" onClick={() => chooseTab(name)}
        disabled={managed && !reference && name !== "全部"}
        onKeyDown={e => {
          if (tabs.length < 2 || !reference) return;
          const next = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : e.key === "ArrowRight" ? (index + 1) % tabs.length : e.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : -1;
          if (next < 0) return;
          e.preventDefault(); chooseTab(tabs[next]); document.getElementById(`mapping-maker-${next}`)?.focus();
        }}>{name}</button>)}</div>
    <p className="muted">按上游模型的厂商分组。所有映射仍使用 OpenAI 兼容协议；实际调用受虚拟 Key 授权与服务商白名单限制。</p>
    {managed && !reference && <p className="muted" role="status">{referenceError ? "厂商目录读取失败，当前显示全部映射。" : "正在读取厂商目录…"}</p>}
    {accessError && <p className="error" role="alert">{accessError}</p>}
    <datalist id="mapping-upstream-models">{options.map((model) => <option key={model} value={model} />)}</datalist>
    <div role="tabpanel" id="mapping-models" aria-labelledby={`mapping-maker-${tabs.indexOf(activeTab)}`}>{visibleModels.length ? <div className="mapping-table-scroll" role="region" aria-label="模型映射表格" tabIndex={0}><table className="mapping-table">
      <thead><tr><th scope="col">客户端模型名</th><th scope="col">上游模型名</th><th scope="col">说明</th><th scope="col">上下文 / 自动压缩</th><th scope="col">引用</th><th scope="col">启用</th><th scope="col">操作</th></tr></thead>
      <tbody>{visibleModels.map((item) => {
      const refs = references(item.id);
      const defaultMax = catalogStatus?.default_max_context_window ?? DEFAULT_MAX_CONTEXT_WINDOW;
      const defaultFallback = catalogStatus?.default_fallback_context_window ?? DEFAULT_FALLBACK_CONTEXT_WINDOW;
      const officialWindow = lookupOfficialContextWindow(item.upstream, catalogStatus?.context_windows);
      const defaultWindow = officialWindow != null ? Math.min(officialWindow, defaultMax) : defaultFallback;
      const cw = item.context_window ?? null;
      const compact = item.auto_compact_token_limit ?? null;
      const outOfRange = (cw != null && (cw < 1000 || cw > 10_000_000)) || (compact != null && (compact < 1000 || compact > 10_000_000));
      const compactExceeds = cw != null && compact != null && compact > cw;
      const effectiveWindow = cw ?? defaultWindow;
      let contextHint = "";
      let contextTone: "muted" | "warn" | "error" = "muted";
      if (outOfRange) {
        contextHint = "需在 1,000 ~ 10,000,000 之间";
        contextTone = "error";
      } else if (compactExceeds) {
        contextHint = "压缩阈值不能大于上下文窗口";
        contextTone = "error";
      } else if (cw != null) {
        if (cw > defaultMax) {
          contextHint = `已放开至 ${formatTokens(cw)}（超 ${formatTokens(defaultMax)} 可能触发长上下文加价）`;
          contextTone = "warn";
        } else {
          contextHint = officialWindow != null
            ? `自定义 ${formatTokens(cw)}（官方 ${formatTokens(officialWindow)}）`
            : `自定义 ${formatTokens(cw)}`;
        }
      } else if (officialWindow != null && officialWindow > defaultMax) {
        contextHint = `默认 ${formatTokens(defaultMax)}（官方 ${formatTokens(officialWindow)} 已封顶）`;
      } else if (officialWindow != null) {
        contextHint = `默认 ${formatTokens(officialWindow)}（官方）`;
      } else {
        contextHint = `默认 ${formatTokens(defaultFallback)}（未收录，可自填）`;
      }
      if (contextTone !== "error" && compact != null && compact > effectiveWindow) {
        contextHint = `压缩阈值高于生效窗口，将按 ${formatTokens(effectiveWindow)} 生效`;
        contextTone = "warn";
      }
      return <tr key={item.id} onBlur={e => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setEditingRow(null);
      }}>
        <td><input aria-label={`${item.id} 客户端模型名`} value={item.name ?? item.id} maxLength={120} placeholder="auto-sol" onChange={(e) => update(item.id, { name: e.target.value })} /></td>
        <td><input aria-label={`${item.id} 上游模型名`} value={item.upstream ?? ""} list="mapping-upstream-models" maxLength={120} placeholder="gpt-6.1-sol"
          onFocus={() => { if (managed && activeTab !== "全部") setEditingRow({ id: item.id, maker: activeTab }); }} onChange={(e) => {
          if (e.target.value !== (item.upstream ?? "")) update(item.id, { upstream: e.target.value, upstream_efforts: null, upstream_bare_none: null });
        }} /></td>
        <td><input aria-label={`${item.id} 说明`} value={item.description} maxLength={200} onChange={(e) => update(item.id, { description: e.target.value })} /></td>
        <td className="mapping-context-cell">
          <div className="mapping-context-inputs">
            <input
              aria-label={`${item.id} 上下文窗口`}
              inputMode="numeric"
              value={cw ?? ""}
              placeholder={`窗口 ${defaultWindow}`}
              title="留空使用默认窗口（高于 272,000 的官方窗口默认封顶至 272,000）"
              onChange={(e) => update(item.id, { context_window: parseOptionalTokens(e.target.value) })}
            />
            <input
              aria-label={`${item.id} 自动压缩阈值`}
              inputMode="numeric"
              value={compact ?? ""}
              placeholder="压缩 自动"
              title="留空由 Codex 按窗口默认比例自动压缩"
              onChange={(e) => update(item.id, { auto_compact_token_limit: parseOptionalTokens(e.target.value) })}
            />
          </div>
          <span className={`mapping-context-hint mapping-context-${contextTone}`} title={contextHint}>{contextHint}</span>
        </td>
        <td><span className="mapping-reference" title={refs.length ? `被${refs.join("、")}引用；删除或停用前需先解除引用。` : undefined}>{refs.length ? refs.join("、") : "—"}</span></td>
        <td className="mapping-enabled"><input aria-label={`${item.id} 启用映射`} type="checkbox" checked={item.enabled} onChange={(e) => update(item.id, { enabled: e.target.checked })} /></td>
        <td><button className="danger-button mapping-delete" aria-label={`删除 ${item.name || item.id} 映射`} disabled={refs.length > 0} title={refs.length ? `被${refs.join("、")}引用；删除或停用前需先解除引用。` : "删除此映射"} onClick={() => onChange({ ...config, models: config.models.filter((model) => model.id !== item.id) })}><Trash2 size={14} />删除</button></td>
      </tr>;
    })}</tbody></table></div> : <p className="empty-row">{models.length ? "该厂商暂无已添加的模型。" : "暂无模型映射，点击“手动添加”或“从上游批量添加”创建。"}</p>}</div>
  </section>;
}
