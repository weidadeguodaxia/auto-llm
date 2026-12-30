// node --test web/tests/quota.test.mjs (Playwright + its Chromium must be installed;
// NODE_PATH may point at an existing offline Playwright installation.) No server is started.
import { after, before, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';
const { chromium } = createRequire(import.meta.url)('playwright');
const root = fileURLToPath(new URL('../', import.meta.url));
let browser;
const assets = new Map();
before(async () => {
  const bundle = await build({ root, publicDir: false, logLevel: 'error', build: { write: false } });
  for (const item of bundle.output) assets.set('/' + item.fileName, item.code ?? item.source);
  browser = await chromium.launch();
});
after(() => browser?.close());
const keyId = 'key-a';
const plan = { id: 'default', name: '默认', limit_5h_usd: '10', limit_7d_usd: '50' };
const key = { key_id: keyId, key_name: '甲', plan_id: null, effective_plan_id: 'default', pending_count: 1, windows: {
  '5h': { used_usd: '0.000000000000000123', limit_usd: '10', expires_at: 1795000000 },
  '7d': { used_usd: '3', limit_usd: null, expires_at: null },
} };
const initial = { plans: [plan], keys: [key, { ...key, key_id: 'key-b', key_name: '乙' }], rates: [], enabled: false, has_usable_rate: false,
  missing_models: ['candidate', 'unused'], required_missing_models: ['candidate'], official_prices: { synced_at: null, models: {} } };
async function setup(t, { width = 1100, credentials = false, clock, mode = 'managed', modelConfig = false, initialModels = [], candidateIds = [], providerWhitelist = [] } = {}) {
  const page = await browser.newPage({ viewport: { width, height: 900 }, serviceWorkers: 'block' });
  page.setDefaultTimeout(4500);
  const errors = [], writes = [], reads = [], data = structuredClone(initial);
  const handlers = new Map();
  const access = { revision: 1, providers: credentials ? [{ id: 'provider-a', name: '测试服务商', type: 'openai', base_url: 'https://synthetic.invalid/v1', enabled: true, api_key_configured: true, model_whitelist: providerWhitelist }] : [], virtual_keys: credentials ? [
    { id: 'key-a', name: '开发凭证', provider_ids: ['provider-a'], model_ids: [], enabled: true, auto_enabled: false, policy_id: null, key_revealable: true, key_prefix: 'sk-local-', key_suffix: 'abcd' },
    { id: 'key-b', name: '测试凭证', provider_ids: ['provider-a'], model_ids: [], enabled: false, auto_enabled: false, policy_id: null, key_revealable: false, key_prefix: 'sk-old-' },
  ] : [] };
  const origin = 'http://offline.invalid';
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname;
    if (url.origin === origin && path === '/fonts/PublicSans.ttf') return route.fulfill({ body: await readFile(new URL('../public/fonts/PublicSans.ttf', import.meta.url)), contentType: 'font/ttf' });
    if (url.origin === origin && assets.has(path === '/' ? '/index.html' : path)) return route.fulfill({
      body: assets.get(path === '/' ? '/index.html' : path), contentType: path.endsWith('.js') ? 'application/javascript' : path.endsWith('.css') ? 'text/css' : 'text/html',
    });
    if (url.origin !== origin || !path.startsWith('/api/')) { errors.push('unexpected network: ' + req.url()); return route.abort(); }
    if (req.method() !== 'GET') {
      writes.push({ path, method: req.method(), body: req.postDataJSON(), csrf: req.headers()['x-csrf-token'] });
    } else reads.push(path);
    if (handlers.has(req.method() + ' ' + path)) return handlers.get(req.method() + ' ' + path)(route);
    const fixtures = { '/api/auth/status': { mode, configured: true, authenticated: true, csrf_token: 'offline-csrf' },
      '/api/config': modelConfig ? { default_policy: 'test', policies: [{ id: 'test', name: '测试', allowed_models: candidateIds, tier_models: {}, upstream_overrides: {}, final_default: '', description: '' }], models: initialModels, rubric: { version: '1', tiers: {} }, fallback: {} } : { default_policy: '', policies: [], models: [] }, '/api/config/revisions': {}, '/api/decision-settings': {},
      '/api/access': access, '/api/quota': data };
    if (req.method() === 'GET' && Object.hasOwn(fixtures, path)) return route.fulfill({ json: fixtures[path] });
    errors.push('unexpected API: ' + req.method() + ' ' + path); return route.fulfill({ status: 500, json: {} });
  });
  if (clock) await page.clock.install({ time: new Date(clock) });
  await page.goto(origin + (mode === 'demo' ? '/#help' : '/#keys'));
  const btn = name => page.getByRole('button', { name, exact: true });
  const field = name => page.getByLabel(name, { exact: true });
  const text = s => page.getByText(s, { exact: true });
  const open = async () => {
    await btn('生成 API Key').waitFor();
    const mobile = page.getByRole('combobox', { name: '页面导航' });
    if (await mobile.isVisible()) await mobile.selectOption('quota');
    else await page.getByRole('link', { name: '套餐额度', exact: true }).click();
  };
  async function write(name, method, path, body, update, confirm) {
    const before = writes.length;
    handlers.set(`${method} ${path}`, async route => { update?.(); await route.fulfill({ json: { ok: true } }); });
    if (confirm) page.once('dialog', d => { assert.match(d.message(), confirm); return d.accept(); });
    const refreshed = page.waitForResponse(r => r.url() === origin + '/api/quota' && r.request().method() === 'GET');
    await btn(name).click(); await refreshed;
    await page.waitForFunction(() => !document.querySelector('.quota-controls')?.disabled);
    assert.deepEqual(writes.slice(before), [{ path, method, body, csrf: 'offline-csrf' }]);
    handlers.delete(`${method} ${path}`);
  }
  return { page, data, access, writes, reads, handlers, btn, field, text, open, write };
}

test('使用说明独立页面、菜单顺序、深链接及移动端导航', async t => {
  const { page, writes } = await setup(t);
  await page.getByRole('button', { name: '生成 API Key' }).waitFor();
  const nav = page.getByRole('navigation');
  const labels = await nav.getByRole('link').allTextContents();
  assert.deepEqual(labels.slice(-2), ['路由试验台', '使用说明']);
  await nav.getByRole('link', { name: '使用说明' }).click();
  await page.getByRole('heading', { name: '使用说明', exact: true }).waitFor();
  assert.equal(await page.getByRole('dialog').count(), 0);
  assert.equal(await nav.getByRole('link', { name: '使用说明' }).getAttribute('aria-current'), 'page');
  const menu = page.getByRole('region', { name: '菜单功能' });
  for (const label of labels.slice(0, -1)) assert.equal(await menu.getByRole('link', { name: label, exact: true }).count(), 1, label);
  await page.reload();
  await page.getByRole('heading', { name: '使用说明', exact: true }).waitFor();
  await menu.getByRole('link', { name: '虚拟 API Key' }).click();
  await page.getByRole('heading', { name: '虚拟 API Key', exact: true }).waitFor();
  await page.setViewportSize({ width: 390, height: 800 });
  const select = page.getByRole('combobox', { name: '页面导航' });
  await select.selectOption('help');
  await page.getByRole('heading', { name: '使用说明', exact: true }).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert.deepEqual(writes, []);
});

test('API 设置默认不授权，轮换和刷新后回填当前权限，撤销后清空', async t => {
  const { page, handlers, btn, writes } = await setup(t);
  const path = '/api/settings/integration-token';
  const empty = { configured: false, updated_at: null };
  let current = empty;
  handlers.set('GET ' + path, route => route.fulfill({ json: current }));
  handlers.set('POST ' + path, route => {
    current = { configured: true, updated_at: null, ...route.request().postDataJSON() };
    return route.fulfill({ json: { ...current, token: 'offline-token' } });
  });
  handlers.set('DELETE ' + path, route => route.fulfill({ json: empty }));
  await page.getByRole('link', { name: 'API 设置', exact: true }).click();
  const scope = page.getByRole('checkbox', { name: /允许新 Token 创建和更新虚拟凭证/ });
  const reveal = page.getByRole('checkbox', { name: /允许新 Token 读取已有虚拟 API Key 明文/ });
  assert.equal(await scope.isChecked(), false);
  assert.equal(await reveal.isChecked(), false);
  await btn('生成 Token').click(); await btn('轮换 Token').waitFor();
  await scope.check();
  assert.equal(writes.length, 1);
  page.once('dialog', dialog => { assert.match(dialog.message(), /旧 Token 将立即失效/); return dialog.accept(); });
  const rotated = page.waitForResponse(r => r.url().endsWith(path) && r.request().method() === 'POST');
  await btn('轮换 Token').click(); await rotated;
  await page.getByText('当前 Token 权限：凭证管理已开启，明文读取未开启。').waitFor();
  await page.reload();
  await btn('轮换 Token').waitFor();
  assert.equal(await scope.isChecked(), true);
  await scope.uncheck();
  await reveal.check();
  await page.getByText('当前 Token 权限：凭证管理已开启，明文读取未开启。').waitFor();
  page.once('dialog', dialog => { assert.match(dialog.message(), /读取所有可恢复的虚拟 API Key 明文/); return dialog.dismiss(); });
  await btn('轮换 Token').click();
  assert.equal(writes.length, 2);
  page.once('dialog', dialog => dialog.accept());
  await btn('轮换 Token').click();
  await page.getByText('当前 Token 权限：凭证管理未开启，明文读取已开启。').waitFor();
  assert.equal(await reveal.isChecked(), true);
  await page.reload();
  await btn('轮换 Token').waitFor();
  assert.equal(await scope.isChecked(), false);
  assert.equal(await reveal.isChecked(), true);
  assert.equal(await page.locator('#new-integration-token').count(), 0);
  assert.deepEqual(writes, [[false, false], [true, false], [false, true]].map(([provision_keys, reveal_keys]) =>
    ({ path, method: 'POST', body: { provision_keys, reveal_keys }, csrf: 'offline-csrf' })));
  page.once('dialog', dialog => dialog.accept());
  await btn('撤销 Token').click();
  await btn('生成 Token').waitFor();
  assert.equal(await reveal.isChecked(), false);
});

test('API 设置对未确认的旧 Token 不误报权限关闭', async t => {
  const { page, handlers, writes } = await setup(t);
  handlers.set('GET /api/settings/integration-token', route => route.fulfill({
    json: { configured: true, updated_at: null, provision_keys: null, reveal_keys: null },
  }));
  await page.getByRole('link', { name: 'API 设置', exact: true }).click();
  await page.getByText(/当前 Token 权限待确认/).waitFor();
  assert.equal(await page.getByText(/明文读取未开启/).count(), 0);
  assert.deepEqual(writes, []);
});

test('Demo 说明不展示仅管理模式的菜单，并说明 Demo 边界', async t => {
  const { page, writes } = await setup(t, { mode: 'demo' });
  await page.getByRole('heading', { name: '使用说明', exact: true }).waitFor();
  await page.getByText(/当前为 Demo 模式/).waitFor();
  const menu = page.getByRole('region', { name: '菜单功能' });
  assert.equal(await menu.getByRole('link', { name: '系统更新' }).count(), 0);
  assert.equal(await menu.getByRole('link', { name: '路由试验台' }).count(), 1);
  assert.deepEqual(writes, []);
});

test('套餐额度独立导航，读取失败可重试且不影响凭证表单', async t => {
  const { handlers, page, btn, open, writes } = await setup(t);
  await btn('生成 API Key').waitFor();
  assert.equal(await page.locator('.quota-controls').count(), 0);
  handlers.set('GET /api/quota', route => route.fulfill({ status: 503, json: { detail: '模拟额度库忙' } }));
  await open(); await page.getByRole('heading', { name: '套餐额度', exact: true }).waitFor();
  await page.getByRole('alert').filter({ hasText: '模拟额度库忙' }).waitFor();
  handlers.delete('GET /api/quota');
  await btn('刷新额度').click(); await btn('开启全局额度拦截').waitFor(); assert.equal(await btn('开启全局额度拦截').isDisabled(), true);
  await page.getByRole('link', { name: '虚拟 API Key', exact: true }).click();
  await btn('生成 API Key').click(); await page.getByRole('dialog').getByLabel('Key 名称').waitFor();
  assert.deepEqual(writes, []);
});

test('套餐 CRUD、分配及跟随默认；周期时间与金额不丢精度', async t => {
  const { page, data, btn, field, text, open, write } = await setup(t, { credentials: true });
  await open(); assert.equal(await btn('Key 额度').count(), 0); await btn('添加套餐').click(); assert.equal(await btn('删除套餐').count(), 0);
  await field('套餐名称').fill('开发组');
  const exact = '9007199254740993.123456789012345678';
  await field('5 小时上限（USD）').fill(exact); await field('7 天上限（USD）').fill('9900000000000000');
  const body = { name: '开发组', limit_5h_usd: exact, limit_7d_usd: '9900000000000000' };
  const p = { ...body, id: 'dev' };
  await write('保存套餐', 'POST', '/api/quota/plans', body, () => data.plans.push(p));
  await page.getByRole('row').filter({ hasText: '开发组' }).getByRole('button', { name: '编辑' }).click(); assert.equal(await field('5 小时上限（USD）').inputValue(), exact);
  await field('套餐名称').fill('开发'); await write('保存套餐', 'PUT', '/api/quota/plans/dev', { ...body, name: '开发' }, () => { p.name = '开发'; });
  await page.getByRole('link', { name: '虚拟 API Key', exact: true }).click(); await page.getByRole('row').filter({ hasText: '开发凭证' }).getByRole('button', { name: '套餐' }).click();
  await page.getByRole('dialog').getByText('$0.000000000000000123 / $10', { exact: true }).waitFor(); await text('$3 / 不限额').waitFor();
  await text(await page.evaluate(() => new Date(1795000000 * 1000).toLocaleString())).waitFor();
  for (const id of ['dev', '']) {
    await field('分配套餐').selectOption(id);
    await write('保存分配', 'PUT', '/api/quota/keys/key-a/plan', { plan_id: id || null }, () => Object.assign(data.keys[0], { plan_id: id || null, effective_plan_id: id || 'default' }));
    assert.equal(await btn('保存分配').isDisabled(), true);
  }
  await btn('关闭弹窗').click(); await open(); await page.getByRole('row').filter({ hasText: '开发' }).getByRole('button', { name: '编辑' }).click(); await write('删除套餐', 'DELETE', '/api/quota/plans/dev', {}, () => data.plans.pop(), /开发/);
});

test('单周期重置及缺账：原因、确认、按请求入账、审计与 Key 隔离', async t => {
  const { page, data, handlers, btn, field, text, open, write, writes } = await setup(t, { credentials: true });
  await btn('生成 API Key').waitFor(); await page.getByRole('row').filter({ hasText: '开发凭证' }).getByRole('button', { name: '套餐' }).click(); await text('重置单个周期').click();
  await field('重置原因').fill('   '); assert.equal(await btn('重置所选周期').isDisabled(), true);
  await field('重置周期').selectOption('7d'); await field('重置原因').fill(' 管理员核实 ');
  page.once('dialog', d => d.dismiss()); await btn('重置所选周期').click(); assert.equal(writes.length, 0);
  await write('重置所选周期', 'POST', '/api/quota/keys/key-a/reset', { period: '7d', reason: '管理员核实' }, undefined, /key-a.*7 天/);
  let release; const gate = new Promise(r => { release = r; });
  handlers.set('GET /api/quota/keys/key-a/pending', async route => { await gate; await route.fulfill({ json: { requests: [{ request_id: 'r-1' }] } }); });
  await btn('查看待核对请求').click(); await text('正在读取缺账明细…').waitFor(); await btn('关闭弹窗').click(); await page.getByRole('row').filter({ hasText: '测试凭证' }).getByRole('button', { name: '套餐' }).click(); release();
  handlers.set('GET /api/quota/keys/key-b/pending', route => route.fulfill({ json: { requests: [] } }));
  await btn('查看待核对请求').click(); await text('没有待核对请求。').waitFor(); assert.equal(await field('待核对请求').count(), 0);
  await btn('关闭弹窗').click(); await page.getByRole('row').filter({ hasText: '开发凭证' }).getByRole('button', { name: '套餐' }).click(); await btn('查看待核对请求').click(); await field('待核对请求').selectOption('r-1');
  const exact = '0.123456789012345678'; await field('核实金额（USD）').fill(exact); assert.equal(await btn('确认核对入账').isDisabled(), true);
  await field('核对原因').fill('与账单一致'); await write('确认核对入账', 'POST', '/api/quota/keys/key-a/reconcile', { request_id: 'r-1', amount_usd: exact, reason: '与账单一致' }, () => { data.keys[0].pending_count = 0; }, /r-1.*0\.123456789012345678/);
  await text('（0 笔待核对）').waitFor();
  handlers.set('GET /api/quota/keys/key-a/audit', route => route.fulfill({ json: { events: [{ action: 'reconcile', reason: '与账单一致', actor: 'admin', amount_usd: exact, request_id: 'r-1', created_at: 1795000000 }] } }));
  await btn('查看操作记录').click(); await text('原因：与账单一致').waitFor();
});

test('官方价仅手动同步，失败保留原价；约定价、候选缺价与不可逆启用', async t => {
  const { page, data, btn, field, text, handlers, open, write, writes } = await setup(t, { width: 375 });
  const model = 'vendor/model #1', path = '/api/quota/rates/' + encodeURIComponent(model);
  data.required_missing_models = [model]; data.missing_models = [model, 'unused'];
  data.official_prices = { synced_at: '2026-11-17T00:00:00Z', models: { previous: { input: '0.12', cached_input: null, output: '1.25', cache_write: '0.24' } } };
  await open(); await btn('模型费率').click(); await text('查看官方价格列表').click(); await text('$0.12').waitFor(); assert.equal(writes.length, 0);
  await page.getByText(/官方采集时间：未提供 · 本机同步时间：/).waitFor();
  const priceCells = name => page.getByRole('row', { name: new RegExp('^' + name + ' ') }).getByRole('cell').allTextContents();
  assert.deepEqual(await priceCells('previous'), ['$0.12', '—', '$0.24', '—', '$1.25']);
  let release; const gate = new Promise(r => { release = r; });
  handlers.set('POST /api/usage/prices/sync', async route => { await gate; return route.fulfill({ status: 502, json: { detail: '模拟同步失败' } }); });
  await btn('更新价格').click(); assert.ok(await btn('更新价格').isDisabled()); release();
  await page.getByRole('alert').filter({ hasText: '模拟同步失败' }).waitFor(); await text('$0.12').waitFor();
  await write('更新价格', 'POST', '/api/usage/prices/sync', {}, () => { Object.assign(data.official_prices.models, {
    fresh: { input: '12.3', output: '68', cache_write: '999', cache_write_30m: '1.50', cache_write_12h: '3.00' },
    partial: { input: '1', output: '2', cache_write: '999', cache_write_30m: null, cache_write_12h: '0' },
  }); });
  await field('输入长度').selectOption('long'); await text('暂无此区间的官方价格。').waitFor();
  await field('输入长度').selectOption('short'); await text('$12.3').waitFor(); await text('文本模型 3 个').waitFor();
  assert.deepEqual(await priceCells('fresh'), ['$12.3', '—', '$1.50', '$3.00', '$68']);
  assert.deepEqual(await priceCells('partial'), ['$1', '—', '—', '$0', '$2']);
  assert.ok(await btn('开启全局额度拦截').isDisabled());
  await field('模型名称').fill(model); await field('输入').fill('0.123450'); await field('输出').fill('35.00');
  const rate = { input: '0.123450', cached_input: null, cache_write: null, output: '35.00' };
  await write('保存费率', 'PUT', path, rate, () => { data.rates.push({ model, ...rate }); data.has_usable_rate = true; data.required_missing_models = []; data.missing_models = ['unused']; });
  await field('管理费率').selectOption(model); await field('缓存读取').fill('0'); await field('缓存写入').fill('0.01');
  await write('保存费率', 'PUT', path, { ...rate, cached_input: '0', cache_write: '0.01' });
  await write('删除费率', 'DELETE', path, {}, () => { data.rates.pop(); data.official_prices.models[model] = { input: '2', output: '8' }; }, /vendor\/model/);
  const count = writes.length; page.once('dialog', d => d.dismiss()); await btn('开启全局额度拦截').click(); assert.equal(writes.length, count);
  await write('开启全局额度拦截', 'POST', '/api/quota/enable', { confirm: true }, () => { data.enabled = true; }, /不能关闭/);
  await text('已开启').waitFor(); assert.equal(await btn('开启全局额度拦截').count(), 0);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
});

test('自动匹配的基础模型无需保存，未定价候选仍阻止启用', async t => {
  const { page, open, btn, field, data, writes } = await setup(t);
  const base = 'claude-opus-5-5';
  data.reference_priced_models = [base];
  data.missing_models = ['gemini-4-hydrogen-tiered-high', 'gemini-4-hydrogen-tiered-xhigh'];
  data.required_missing_models = [...data.missing_models];
  await open();
  await page.getByText(/^已自动匹配套餐结算参考价：claude-opus-5-5。/).waitFor();
  await page.getByText(/^配置模型未匹配结算价：gemini-4-hydrogen-tiered。/).waitFor();
  assert.ok(await btn('开启全局额度拦截').isDisabled());
  await btn('模型费率').click();
  assert.equal(await field('管理费率').locator('option').filter({ hasText: base }).count(), 0);
  assert.deepEqual(writes, []);
});

test('写入响应失败时不假定未生效，不重放；只读刷新后显示服务端状态', async t => {
  const { handlers, data, btn, field, page, text, writes } = await setup(t, { credentials: true });
  await btn('生成 API Key').waitFor(); await page.getByRole('row').filter({ hasText: '开发凭证' }).getByRole('button', { name: '套餐' }).click(); await field('分配套餐').selectOption('default');
  handlers.set('PUT /api/quota/keys/key-a/plan', route => {
    data.keys[0].plan_id = 'default'; return route.fulfill({ status: 503, json: { detail: '模拟写入响应失败' } });
  });
  await btn('保存分配').click(); await page.getByRole('alert').filter({ hasText: '重新读取额度' }).waitFor();
  assert.equal(await btn('保存分配').isDisabled(), true); await btn('重新读取额度').click();
  await text('生效套餐：默认（指定套餐）').waitFor(); assert.equal(writes.length, 1);
});

const imageSnapshot = {
  version: 'ab'.repeat(32), collected_at: '2026-01-01T00:00:00Z', synced_at: '2026-01-03T12:00:00Z', models: {},
  image_models: { illustrator: { text: { input: 3, cached_input: 0, output: null }, image: { input: 6, cached_input: null, output: 12 } } },
  image_price_note: '<b>分模态计价</b>，未报价项不等于零。',
};
async function checkImageSnapshot(page) {
  await page.getByText('更新来源：Gitea 已发布快照（OpenAI 官方定价）').waitFor();
  const times = page.locator('p').filter({ hasText: '官方采集时间：' });
  assert.deepEqual(await times.locator('time').evaluateAll(nodes => nodes.map(n => n.dateTime)), [imageSnapshot.collected_at, imageSnapshot.synced_at]);
  const table = page.getByRole('table', { name: /图像报价.*美元 \/ 百万 token/ });
  assert.deepEqual(await table.getByRole('row', { name: /^illustrator 文本/ }).getByRole('cell').allTextContents(), ['文本', '$3', '$0', '—']);
  assert.deepEqual(await table.getByRole('row', { name: /^illustrator 图像/ }).getByRole('cell').allTextContents(), ['图像', '$6', '—', '$12']);
  await page.getByText(imageSnapshot.image_price_note, { exact: true }).waitFor();
}

test('仅有生图报价时，可用费率允许显式启用，不完整的策略候选仍按缺价拦截', async t => {
  const { page, data, btn, text, open, write, writes } = await setup(t, { width: 375 });
  Object.assign(data, { official_prices: structuredClone(imageSnapshot), has_usable_rate: true,
    missing_models: ['partial'], unsupported_billing_models: [], required_missing_models: ['partial'] });
  data.official_prices.image_models.partial = { text: { input: 3 } };
  await open(); await btn('模型费率').click(); await text('查看官方价格列表').click();
  await checkImageSnapshot(page);
  const missing = page.getByText(/^配置模型未匹配结算价：/);
  assert.match(await missing.innerText(), /partial/); assert.doesNotMatch(await missing.innerText(), /illustrator/);
  await page.getByText(/^自动优选策略中不可自动结算的候选：partial/).waitFor();
  assert.ok(await btn('开启全局额度拦截').isDisabled());
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  data.official_prices.image_models.partial = structuredClone(data.official_prices.image_models.illustrator);
  data.missing_models = []; data.required_missing_models = []; await btn('刷新额度').click();
  assert.deepEqual(writes, []);
  await write('开启全局额度拦截', 'POST', '/api/quota/enable', { confirm: true }, () => { data.enabled = true; }, /不能关闭/);
  await text('已开启').waitFor();
});

test('使用统计从本机读取快照，显式同步后采用响应中的新版本', async t => {
  const { page, handlers, text, btn, writes } = await setup(t);
  handlers.set('GET /api/usage', route => route.fulfill({ json: { records: [], stats: { total: 0 }, updated_at: imageSnapshot.synced_at } }));
  handlers.set('GET /api/usage/prices', route => route.fulfill({ json: { prices: imageSnapshot } }));
  await page.evaluate(() => { location.hash = 'usage'; });
  await btn('价格明细').click(); await checkImageSnapshot(page);
  await text(`快照版本：${imageSnapshot.version} · 文本模型 0 个 · 图像模型 1 个`).waitFor(); assert.deepEqual(writes, []);
  handlers.set('POST /api/usage/prices/sync', route => route.fulfill({ json: { prices: { ...imageSnapshot, version: 'fixture-02', image_models: {}, image_price_note: '本版未收录图像报价。' } } }));
  await btn('更新价格').click(); await text('快照版本：fixture-02 · 文本模型 0 个 · 图像模型 0 个').waitFor();
  await text('本版未收录图像报价。').waitFor(); assert.equal(await page.getByRole('table', { name: /图像报价/ }).count(), 0);
  assert.deepEqual(writes, [{ path: '/api/usage/prices/sync', method: 'POST', body: {}, csrf: 'offline-csrf' }]);
});

async function screenshot(page, name) {
  if (!process.env.UI_SCREENSHOT_DIR) return;
  await mkdir(process.env.UI_SCREENSHOT_DIR, { recursive: true });
  await page.screenshot({ path: `${process.env.UI_SCREENSHOT_DIR}/${name}.png`, fullPage: true });
}

test('凭证额度金额两位小数，重置时间按周期显示且不改变精确占比', async t => {
  const { page, data, btn } = await setup(t, { credentials: true });
  data.keys[0].windows['5h'] = { used_usd: '0.005', limit_usd: '25', expires_at: 1893456000 };
  data.keys[0].windows['7d'] = { used_usd: '9007199254740993.999', limit_usd: '9007199254740999.994', expires_at: 1893628800 };
  data.keys[1].windows = { '5h': { used_usd: '0.0001', limit_usd: null, expires_at: null },
    '7d': { used_usd: '3', limit_usd: null, expires_at: null } };
  await btn('刷新额度').click();
  const first = page.getByRole('row').filter({ hasText: '开发凭证' });
  await first.getByText('$0.01 / $25.00', { exact: true }).waitFor();
  await first.getByText('$9007199254740994.00 / $9007199254740999.99', { exact: true }).waitFor();
  for (const seconds of [1893456000, 1893628800]) {
    const label = await page.evaluate(value => `重置：${new Date(value * 1000).toLocaleString()}`, seconds);
    await first.getByText(label, { exact: true }).waitFor();
  }
  const second = page.getByRole('row').filter({ hasText: '测试凭证' });
  await second.getByText('$0.00 / 不限额', { exact: true }).waitFor();
  assert.equal(await second.getByText('重置：暂无（下次请求开始）', { exact: true }).count(), 2);
  await first.getByText('<0.1%', { exact: true }).waitFor();
  assert.match(await first.locator('.key-quota-percent').first().getAttribute('title'), /0\.005/);
});

test('额度倒计时按各周期更新、恢复页面时重新计算并在到期后提示刷新', async t => {
  const { page, data, btn } = await setup(t, { credentials: true, clock: '2026-01-01T00:00:00Z' });
  const start = Date.parse('2026-01-01T00:00:00Z') / 1000;
  data.keys[0].windows = { '5h': { used_usd: '1', limit_usd: '10', expires_at: start + 3661 },
    '7d': { used_usd: '2', limit_usd: '50', expires_at: start + 169 * 3600 } };
  data.keys[1].windows = { '5h': { used_usd: '0', limit_usd: '10', expires_at: null },
    '7d': { used_usd: '0', limit_usd: '50', expires_at: start - 1 } };
  await btn('刷新额度').click();
  const first = page.getByRole('row').filter({ hasText: '开发凭证' });
  const second = page.getByRole('row').filter({ hasText: '测试凭证' });
  await first.getByText('距重置 1小时2分', { exact: true }).waitFor();
  await first.getByText('距重置 169小时0分', { exact: true }).waitFor();
  await second.getByText('已到期，待刷新', { exact: true }).waitFor();
  assert.equal(await second.locator('.key-quota-countdown').count(), 1);
  await page.clock.fastForward(2000);
  await first.getByText('距重置 1小时1分', { exact: true }).waitFor();
  await page.clock.fastForward(3660000);
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await first.getByText('已到期，待刷新', { exact: true }).waitFor();
  assert.equal(await first.getByText('10%', { exact: true }).count(), 1);
  assert.equal(await first.locator('.key-quota-heading').first().locator('.key-quota-countdown').evaluate(el => el.nextElementSibling?.className), 'key-quota-value');
});

test('额度到期自动刷新，后台错过后恢复页面补刷新且不重复请求', async t => {
  const { page, data, reads, btn, handlers } = await setup(t, { credentials: true, clock: '2026-01-01T00:00:00Z' });
  const now = Date.parse('2026-01-01T00:00:00Z') / 1000;
  const first = page.getByRole('row').filter({ hasText: '开发凭证' });
  data.keys[0].windows['5h'] = { used_usd: '1', limit_usd: '10', expires_at: now + 60 };
  handlers.set('GET /api/quota', route => route.fulfill({ json: data }));
  await btn('刷新额度').click();
  const baseline = reads.filter(path => path === '/api/quota').length;
  const automaticRefresh = page.waitForResponse(response =>
    response.url() === 'http://offline.invalid/api/quota' && response.request().method() === 'GET' &&
    reads.filter(path => path === '/api/quota').length > baseline);
  await page.clock.fastForward(61000);
  await automaticRefresh;
  assert.equal(reads.filter(path => path === '/api/quota').length, baseline + 1);
  assert.equal(await first.getByText('已到期，待刷新', { exact: true }).count(), 1);
  data.keys[0].windows['5h'] = { used_usd: '0', limit_usd: '10', expires_at: null };
  await page.clock.runFor(65000);
  assert.equal(reads.filter(path => path === '/api/quota').length, baseline + 1);

  data.keys[0].windows['5h'] = { used_usd: '2', limit_usd: '10', expires_at: now + 180 };
  const refreshWithNextCycle = page.waitForResponse(response =>
    response.url() === 'http://offline.invalid/api/quota' && response.request().method() === 'GET' &&
    reads.filter(path => path === '/api/quota').length > baseline + 1);
  await btn('刷新额度').click();
  await refreshWithNextCycle;
  const nextBaseline = reads.filter(path => path === '/api/quota').length;
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
  });
  await page.clock.fastForward(181000);
  assert.equal(reads.filter(path => path === '/api/quota').length, nextBaseline);
  const resumedRefresh = page.waitForResponse(response =>
    response.url() === 'http://offline.invalid/api/quota' && response.request().method() === 'GET' &&
    reads.filter(path => path === '/api/quota').length > nextBaseline);
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await resumedRefresh;
  assert.equal(reads.filter(path => path === '/api/quota').length, nextBaseline + 1);
});

test('行内重置及按生效套餐批量重置，取消和失败不误报成功', async t => {
  const { page, data, btn, handlers, writes } = await setup(t, { credentials: true });
  data.plans.push({ id: 'team', name: '团队套餐', limit_5h_usd: '10', limit_7d_usd: '50' });
  await btn('刷新额度').click();
  const row = page.getByRole('row').filter({ hasText: '开发凭证' });
  page.once('dialog', dialog => { assert.match(dialog.message(), /5h 和 7d/); return dialog.dismiss(); });
  await row.getByRole('button', { name: '重置', exact: true }).click();
  assert.deepEqual(writes, []);
  handlers.set('POST /api/quota/keys/key-a/reset-all', route => route.fulfill({ json: { count: 1 } }));
  page.once('dialog', dialog => dialog.accept());
  const refreshed = page.waitForResponse(response => response.url().endsWith('/api/quota') && response.request().method() === 'GET');
  await row.getByRole('button', { name: '重置', exact: true }).click(); await refreshed;
  assert.deepEqual(writes[0], { path: '/api/quota/keys/key-a/reset-all', method: 'POST',
    body: { confirm: true }, csrf: 'offline-csrf' });
  await page.getByRole('status').filter({ hasText: '已重置 1 个虚拟凭证' }).waitFor();

  await btn('一键全部重置').click();
  let dialog = page.getByRole('dialog', { name: '批量重置已用额度' });
  await dialog.getByText(/跟随默认的凭证计入默认套餐/).waitFor();
  await screenshot(page, 'bulk-quota-reset');
  await dialog.getByRole('button', { name: '取消' }).click();
  assert.equal(writes.length, 1);
  await btn('一键全部重置').click();
  dialog = page.getByRole('dialog', { name: '批量重置已用额度' });
  await dialog.getByLabel('重置范围').selectOption('team');
  handlers.set('POST /api/quota/reset-all', route => route.fulfill({ json: { count: 2 } }));
  const bulkRefresh = page.waitForResponse(response => response.url().endsWith('/api/quota') && response.request().method() === 'GET');
  await dialog.getByRole('button', { name: '确认重置' }).click(); await bulkRefresh;
  assert.deepEqual(writes[1], { path: '/api/quota/reset-all', method: 'POST',
    body: { confirm: true, plan_id: 'team' }, csrf: 'offline-csrf' });
  await page.getByRole('status').filter({ hasText: '已重置 2 个虚拟凭证' }).waitFor();

  await btn('一键全部重置').click();
  dialog = page.getByRole('dialog', { name: '批量重置已用额度' });
  assert.equal(await dialog.getByLabel('重置范围').inputValue(), '');
  handlers.set('POST /api/quota/reset-all', route => route.fulfill({ status: 503, json: { detail: '服务暂不可用' } }));
  await dialog.getByRole('button', { name: '确认重置' }).click();
  await dialog.getByRole('alert').filter({ hasText: '操作结果可能未知' }).waitFor();
  assert.equal(await dialog.getByRole('button', { name: '确认重置' }).isDisabled(), true);
  assert.deepEqual(writes[2].body, { confirm: true, plan_id: null });
});

for (const width of [1440, 768, 390]) test(`客户端凭证额度列与浮窗布局 ${width}px`, async t => {
  const { page, data, btn } = await setup(t, { width, credentials: true });
  data.keys[0].windows['5h'] = { used_usd: '6.25', limit_usd: '25', expires_at: Math.floor(Date.now() / 1000) + 15000 };
  data.keys[1].plan_id = 'dev'; data.keys[1].effective_plan_id = 'dev';
  data.plans.push({ id: 'dev', name: '开发套餐', limit_5h_usd: '10', limit_7d_usd: '50' });
  data.keys[1].windows = { '5h': { used_usd: '12.5', limit_usd: '10', expires_at: null },
    '7d': { used_usd: '4503599627370496.5', limit_usd: '9007199254740993', expires_at: null } };
  await btn('刷新额度').click();
  const list = page.getByRole('region', { name: '虚拟 Key 列表' });
  const first = page.getByRole('row').filter({ hasText: '开发凭证' });
  const second = page.getByRole('row').filter({ hasText: '测试凭证' });
  await first.getByText('25%', { exact: true }).waitFor();
  await first.getByText('跟随默认', { exact: true }).waitFor();
  await first.getByText('不限额', { exact: true }).waitFor();
  await second.getByText('开发套餐', { exact: true }).waitFor();
  await second.getByText('125%', { exact: true }).waitFor();
  await second.getByText('50%', { exact: true }).waitFor();
  await screenshot(page, `credentials-${width}`);
  const before = await list.boundingBox();
  await first.getByRole('button', { name: '编辑', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '编辑 Key 权限' });
  await dialog.getByLabel('Key 名称', { exact: true }).waitFor();
  assert.equal(await page.getByLabel('Key 名称', { exact: true }).inputValue(), '开发凭证');
  const after = await list.boundingBox();
  assert.equal(after.width, before.width);
  assert.equal(after.x, before.x);
  assert.ok(await page.evaluate(() => document.querySelector('dialog').matches(':modal')));
  assert.ok(await page.evaluate(() => document.querySelector('dialog').contains(document.activeElement)));
  for (let i = 0; i < 18; i++) {
    await page.keyboard.press('Tab');
    assert.ok(await page.evaluate(() => document.activeElement === document.body || document.querySelector('dialog').contains(document.activeElement)));
  }
  assert.ok(await page.evaluate(() => { const r = document.querySelector('dialog').getBoundingClientRect(); return r.x >= 0 && r.right <= innerWidth && r.y >= 0 && r.bottom <= innerHeight; }));
  await screenshot(page, `credential-editor-${width}`);
  await page.keyboard.press('Escape');
  assert.equal(await dialog.count(), 0);
  assert.ok(await first.getByRole('button', { name: '编辑', exact: true }).evaluate(n => n === document.activeElement));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
});

test('额度加载失败不冒充零值；新建、失败保留草稿、重试与密钥展示都在浮窗', async t => {
  const { page, handlers, btn, writes, access } = await setup(t, { credentials: true });
  handlers.set('GET /api/quota', route => route.fulfill({ status: 503, json: { detail: 'offline' } }));
  await btn('刷新额度').click(); await page.getByRole('alert').filter({ hasText: '额度读取失败' }).waitFor();
  const first = page.getByRole('row').filter({ hasText: '开发凭证' });
  assert.deepEqual((await first.getByRole('cell').allTextContents()).slice(2, 5), ['—', '—', '—']);
  await btn('生成 API Key').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Key 名称', { exact: true }).fill('团队临时凭证');
  await dialog.getByLabel('测试服务商', { exact: true }).check();
  let release; const gate = new Promise(r => { release = r; });
  handlers.set('POST /api/virtual-keys', async route => { await gate; return route.fulfill({ status: 503, json: { detail: '模拟保存失败' } }); });
  await dialog.getByRole('button', { name: '生成 API Key', exact: true }).click();
  await page.keyboard.press('Escape'); assert.equal(await dialog.count(), 1);
  release(); await dialog.getByRole('alert').filter({ hasText: '模拟保存失败' }).waitFor();
  assert.equal(await dialog.getByLabel('Key 名称').inputValue(), '团队临时凭证');
  assert.equal(writes.length, 1);
  handlers.set('POST /api/virtual-keys', route => { access.virtual_keys.push({ ...access.virtual_keys[0], id: 'new', name: '团队临时凭证' }); return route.fulfill({ json: { api_key: 'synthetic-new-credential' } }); });
  await dialog.getByLabel('Key 名称').press('Enter');
  const secret = page.getByRole('dialog', { name: 'API Key 已生成' });
  await secret.getByLabel('完整 API Key', { exact: true }).waitFor();
  assert.equal(writes.length, 2);
  assert.deepEqual(writes[1], { path: '/api/virtual-keys', method: 'POST', csrf: 'offline-csrf', body: {
    name: '团队临时凭证', provider_ids: ['provider-a'], model_ids: [], model_bindings: {}, auto_enabled: false, policy_id: null, enabled: true, expected_revision: 1,
  } });
  await page.keyboard.press('Escape');
  assert.equal(await page.getByLabel('完整 API Key', { exact: true }).count(), 0);
  await page.getByRole('row').filter({ hasText: '团队临时凭证' }).waitFor();
});

test('编辑凭证及服务商使用弹窗，取消不保存、显式保存保持原接口', async t => {
  const { page, handlers, writes } = await setup(t, { credentials: true });
  const row = page.getByRole('row').filter({ hasText: '开发凭证' });
  await row.getByRole('button', { name: '编辑', exact: true }).click();
  let dialog = page.getByRole('dialog');
  await dialog.getByLabel('Key 名称').fill('待取消'); await dialog.getByRole('button', { name: '取消', exact: true }).click();
  assert.equal(writes.length, 0);
  await row.getByRole('button', { name: '编辑', exact: true }).click();
  await dialog.getByLabel('Key 名称').fill('已修改');
  handlers.set('PUT /api/virtual-keys/key-a', route => route.fulfill({ json: {} }));
  await dialog.getByRole('button', { name: '保存', exact: true }).click();
  await page.getByRole('status').filter({ hasText: '虚拟 Key 权限已更新' }).waitFor();
  assert.equal(await dialog.count(), 0);
  assert.equal(writes[0].method, 'PUT'); assert.equal(writes[0].body.name, '已修改'); assert.equal(writes[0].csrf, 'offline-csrf');
  await page.getByRole('link', { name: '上游服务商', exact: true }).click();
  await page.getByRole('button', { name: /测试服务商.*已启用/ }).click();
  dialog = page.getByRole('dialog', { name: '编辑服务商' });
  assert.equal(await dialog.getByLabel('服务商名称', { exact: true }).inputValue(), '测试服务商');
  await page.keyboard.press('Escape'); assert.equal(await dialog.count(), 0);
  await page.getByRole('button', { name: '添加服务商', exact: true }).click();
  await page.getByRole('dialog', { name: '添加服务商' }).getByLabel('服务商名称', { exact: true }).waitFor();
  assert.equal(writes.length, 1);
});

test('多厂商参考价格按厂商与平台筛选且不修改费率', async t => {
  const { page, handlers, open, writes, reads } = await setup(t);
  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({ json: {
    source: 'https://models.dev/api.json', collected_at: '2026-11-19T00:00:00Z', providers: [
      { id: 'google', name: 'Google', models: [
        { id: 'gemini-test', name: 'Gemini', canonical_model_id: null, cost: { input: 0.25, output: 0, cache_read: 0.025 } },
        { id: 'gemini-4-hydrogen', name: 'Gemini 4 Hydrogen', canonical_model_id: 'google/gemini-4-hydrogen', cost: { input: 1.5, output: 7.5, cache_read: 0.075 } },
      ] },
      { id: 'openrouter', name: 'OpenRouter', models: [{ id: 'anthropic/claude-test', name: 'Claude', canonical_model_id: 'anthropic/claude-test', cost: { input: 3, output: 15 } }] },
    ] } }));
  await open(); await page.getByRole('button', { name: '模型费率', exact: true }).click();
  assert.equal(reads.includes('/api/quota/reference-prices'), false);
  await page.getByText('查看多厂商参考价格（models.dev）').click();
  const section = page.getByRole('region', { name: '多厂商参考价格' });
  await section.getByText('gemini-test', { exact: true }).waitFor();
  await section.getByLabel('搜索模型').fill('gemini-4-hydrogen-medium');
  await section.getByText('gemini-4-hydrogen', { exact: true }).waitFor();
  assert.equal(await section.getByText('$7.5', { exact: true }).count(), 1);
  await section.getByLabel('搜索模型').fill('gemini-4-hydrogen-tiered-xhigh');
  await section.getByText('gemini-4-hydrogen', { exact: true }).waitFor();
  await section.getByText(/不代表 tiered 型号的实际费率/).waitFor();
  await section.getByLabel('搜索模型').fill('');
  assert.equal(await section.getByText('$0', { exact: true }).count(), 1);
  assert.equal(await section.getByText('—', { exact: true }).count(), 4);
  await section.getByLabel('模型厂商').selectOption('Anthropic');
  assert.equal(await section.getByText('gemini-test').count(), 0);
  assert.equal(await section.getByText('gemini-4-hydrogen').count(), 0);
  assert.equal(await section.getByText('anthropic/claude-test').count(), 1);
  await section.getByLabel('报价平台').selectOption('google');
  assert.equal(await section.getByText('匹配 0 条', { exact: false }).count(), 1);
  assert.deepEqual(writes, []);
});

test('虚拟凭证按名称和生效套餐筛选，并按精确使用率降序排序', async t => {
  const { page, data, access, writes, field } = await setup(t, { credentials: true });
  data.plans.push({ ...plan, id: 'team', name: '团队套餐' });
  data.keys[1].windows = structuredClone(data.keys[1].windows);
  data.keys[0].windows['5h'].used_usd = '1.000000000000000001';
  data.keys[1].windows['5h'].used_usd = '1.000000000000000002';
  data.keys[1].effective_plan_id = 'team';
  data.keys[1].plan_id = 'team';
  data.keys[0].windows['7d'] = { used_usd: '5', limit_usd: '10', expires_at: null };
  access.virtual_keys.push({ ...access.virtual_keys[0], id: 'key-c', name: '其他凭证' });
  data.keys.push({ ...structuredClone(data.keys[0]), key_id: 'key-c', windows: { '5h': { used_usd: '500', limit_usd: null, expires_at: null }, '7d': { used_usd: '0', limit_usd: '10', expires_at: null } } });
  await page.reload();
  await field('筛选套餐').locator('option[value=team]').waitFor({ state: 'attached' });
  const names = async () => page.locator('.key-table tbody tr td:first-child').allTextContents();
  await field('凭证排序').selectOption('5h');
  assert.deepEqual(await names(), ['测试凭证', '开发凭证', '其他凭证']);
  await field('凭证排序').selectOption('7d');
  assert.deepEqual(await names(), ['开发凭证', '其他凭证', '测试凭证']);
  await field('筛选套餐').selectOption('default');
  assert.deepEqual(await names(), ['开发凭证', '其他凭证']);
  await field('检索凭证名称').fill('开发');
  assert.deepEqual(await names(), ['开发凭证']);
  await field('检索凭证名称').fill('不存在');
  await page.getByText('没有符合筛选条件的虚拟凭证。').waitFor();
  await page.setViewportSize({ width: 390, height: 800 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert.deepEqual(writes, []);
});

test('模型名单从上游批量添加，按费率参考匹配厂商且不自动保存', async t => {
  const { page, handlers, btn, writes } = await setup(t, { credentials: true, modelConfig: true });
  handlers.set('GET /api/model-catalog', route => route.fulfill({ status: 503, json: { detail: 'offline' } }));
  handlers.set('POST /api/providers/provider-a/models', route => route.fulfill({ json: { data: [{ id: 'alpha' }, { id: 'beta' }, { id: 'unknown' }, { id: 'conflict' }, { id: 'gemini-4-hydrogen-medium' }, { id: 'alpha' }] } }));
  const model = (id, canonical_model_id) => ({ id, name: id, canonical_model_id, cost: {}, last_updated: null });
  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({ json: { providers: [
    { id: 'platform', name: '平台', models: [model('alpha', 'openai/alpha'), model('beta', 'anthropic/beta'), model('conflict', 'openai/conflict'), model('conflict', 'google/conflict'), model('gemini-4-hydrogen', 'google/gemini-4-hydrogen')] },
  ] } }));
  await page.getByRole('link', { name: '模型名单及映射', exact: true }).click();
  await btn('从上游批量添加').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('上游服务商').selectOption('provider-a');
  await dialog.getByRole('button', { name: '读取模型清单' }).click();
  await dialog.getByText('alpha', { exact: false }).waitFor();
  assert.match(await dialog.getByText('alpha', { exact: false }).innerText(), /OpenAI/);
  assert.match(await dialog.getByText('conflict', { exact: false }).innerText(), /厂商冲突/);
  assert.match(await dialog.getByText('unknown', { exact: false }).innerText(), /未匹配/);
  assert.match(await dialog.getByText('gemini-4-hydrogen', { exact: false }).innerText(), /Google/);
  await dialog.getByLabel('模型厂商').selectOption('OpenAI');
  await dialog.getByRole('button', { name: '选择筛选结果' }).click();
  await dialog.getByLabel('模型厂商').selectOption('全部');
  await dialog.getByRole('checkbox', { name: /beta/ }).check();
  await dialog.getByRole('button', { name: '添加所选模型' }).click();
  const rows = page.locator('.mapping-table tbody tr');
  await rows.first().waitFor();
  assert.equal(await rows.count(), 2);
  for (const [i, name] of ['alpha', 'beta'].entries()) {
    const inputs = rows.nth(i).locator('input:not([type=checkbox])');
    assert.deepEqual(await inputs.evaluateAll(els => els.map(el => el.value)), [name, name, name]);
  }
  assert.deepEqual(writes.map(w => w.path), ['/api/providers/provider-a/models']);
  assert.equal(await page.getByRole('button', { name: '保存配置' }).isEnabled(), true);
});

test('模型名单按已添加的上游型号显示厂商标签，保存重载后无需重新读取上游', async t => {
  const model = (id, upstream) => ({ id, name: `别名-${id}`, provider_type: 'openai', upstream, enabled: true, description: id });
  const initialModels = [model('gpt', 'gpt-fixture'), model('custom', 'unlisted')];
  const { page, handlers, btn, writes, reads } = await setup(t, { credentials: true, modelConfig: true, initialModels });
  const ref = (id, ids) => ({ id, name: id, models: ids.map(name => ({ id: name, canonical_model_id: `${id}/${name}` })) });
  handlers.set('GET /api/model-catalog', route => route.fulfill({ status: 503, json: { detail: 'offline' } }));
  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({ json: { providers: [
    ref('openai', ['gpt-fixture']), ref('google', ['gemini-4-hydrogen']), ref('anthropic', ['never-added']),
  ] } }));
  handlers.set('POST /api/providers/provider-a/models', route => route.fulfill({ json: { data: [{ id: 'gemini-4-hydrogen-tiered-high' }] } }));
  handlers.set('PUT /api/config', route => {
    const saved = route.request().postDataJSON();
    handlers.set('GET /api/config', read => read.fulfill({ json: saved }));
    return route.fulfill({ json: saved });
  });
  await page.getByRole('link', { name: '模型名单及映射', exact: true }).click();
  const tabs = page.getByRole('tablist', { name: '模型映射厂商类型' });
  const tab = name => tabs.getByRole('tab', { name, exact: true });
  const panel = page.getByRole('tabpanel', { name: 'Google', exact: true });
  await tab('未匹配').waitFor();
  assert.equal(await tab('OpenAI').getAttribute('aria-selected'), 'true');
  assert.equal(await page.getByLabel('gpt 客户端模型名').inputValue(), '别名-gpt');
  assert.equal(await tab('Google').count(), 0);
  assert.equal(await tab('Anthropic').count(), 0);
  assert.deepEqual(writes, []);
  await btn('从上游批量添加').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('上游服务商').selectOption('provider-a');
  await dialog.getByRole('button', { name: '读取模型清单' }).click();
  await dialog.getByRole('checkbox', { name: /^gemini-4-hydrogen-tiered · Google/ }).check();
  await dialog.getByRole('button', { name: '添加所选模型' }).click();
  await panel.waitFor();
  assert.deepEqual((await tabs.getByRole('tab').allTextContents()).slice(0, 2), ['OpenAI', 'Google']);
  assert.equal(await panel.locator('tbody tr').count(), 1);
  await panel.getByLabel(/客户端模型名$/).fill('我的模型');
  await tab('OpenAI').click();
  assert.equal(await page.locator('.mapping-table tbody tr').count(), 1);
  assert.equal(await page.getByLabel('gpt 客户端模型名').inputValue(), '别名-gpt');
  await tab('OpenAI').press('ArrowRight');
  assert.equal(await panel.getByLabel(/客户端模型名$/).inputValue(), '我的模型');
  assert.equal(reads.filter(path => path === '/api/quota/reference-prices').length, 1);
  await btn('保存配置').click();
  await page.getByText('配置已保存', { exact: true }).waitFor();
  assert.equal(writes.at(-1).body.models.length, 3);
  assert.equal(writes.at(-1).body.models.at(-1).provider_type, 'openai');
  await page.reload();
  await tab('Google').click();
  assert.equal(await panel.getByLabel(/客户端模型名$/).inputValue(), '我的模型');
  for (const width of [1100, 390]) {
    await page.setViewportSize({ width, height: 900 });
    assert.ok(await tabs.evaluate(el => el.getBoundingClientRect().right <= innerWidth && el.scrollWidth <= el.clientWidth));
    await screenshot(page, `mapping-maker-tabs-${width}`);
  }
  await tab('全部').click();
  assert.equal(await page.locator('.mapping-table tbody tr').count(), 3);
  assert.deepEqual(writes.map(w => w.path), ['/api/providers/provider-a/models', '/api/config']);

  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({ status: 503, json: {} }));
  await page.reload();
  await page.getByText('厂商目录读取失败，当前显示全部映射。').waitFor();
  assert.equal(await tab('全部').getAttribute('aria-selected'), 'true');
  assert.equal(await page.locator('.mapping-table tbody tr').count(), 3);
});

test('批量模型合并已知思考等级，仅保存实际上游等级且不覆盖已有映射', async t => {
  const existing = { id: 'existing', name: 'gemini-4-carbon', provider_type: 'openai', upstream: 'gemini-4-carbon', upstream_efforts: ['high'], enabled: true, description: '保留原配置' };
  const { page, handlers, btn, writes } = await setup(t, { credentials: true, modelConfig: true, initialModels: [existing] });
  const ids = ['gemini-4-neon', 'gemini-4-neon-low', 'gemini-4-neon-medium', 'gemini-4-neon-high', 'gemini-4-neon-xhigh', 'gemini-4-neon-low', 'gemini-4-carbon-low', 'gemini-4-carbon-medium', 'gemini-4-argon', 'gemini-4-argon-high', 'gemini-4-argon-low', 'gemini-4-hydrogen-tiered-high', 'gemini-4-hydrogen-tiered-xhigh', 'gemini-4-hydrogen', 'gemini-4-carbon-xhigh', 'gemini-4-neon-low-preview', 'gemini-unknown-high', 'constructor-high', 'alpha'];
  handlers.set('GET /api/model-catalog', route => route.fulfill({ status: 503, json: { detail: 'offline' } }));
  handlers.set('POST /api/providers/provider-a/models', route => route.fulfill({ json: { data: ids.map(id => ({ id })) } }));
  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({ json: { providers: [{ id: 'google', name: 'Google', models: ['gemini-4-argon', 'gemini-4-hydrogen'].map(id => ({ id, canonical_model_id: 'google/' + id })) }] } }));
  handlers.set('PUT /api/config', route => route.fulfill({ json: route.request().postDataJSON() }));
  await page.getByRole('link', { name: '模型名单及映射', exact: true }).click();
  await btn('从上游批量添加').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('上游服务商').selectOption('provider-a');
  await dialog.getByRole('button', { name: '读取模型清单' }).click();
  const neon = dialog.getByRole('checkbox', { name: /^gemini-4-neon ·/ });
  await neon.waitFor();
  assert.match(await neon.locator('..').innerText(), /high、low、medium、xhigh/);
  assert.equal(await neon.count(), 1);
  assert.equal(await dialog.getByRole('checkbox', { name: /^gemini-4-neon-low ·/ }).count(), 0);
  for (const base of ['gemini-4-argon', 'gemini-4-hydrogen-tiered']) {
    const option = dialog.getByRole('checkbox', { name: new RegExp(`^${base} · Google`) });
    assert.equal(await option.count(), 1);
    assert.equal(await option.isEnabled(), true);
  }
  const carbon = dialog.getByRole('checkbox', { name: /^gemini-4-carbon ·/ });
  assert.equal(await carbon.isDisabled(), true);
  assert.match(await carbon.locator('..').innerText(), /编辑或删除后重建/);
  await dialog.getByRole('button', { name: '选择筛选结果' }).click();
  await dialog.getByRole('button', { name: '添加所选模型' }).click();
  assert.deepEqual(writes.map(w => w.path), ['/api/providers/provider-a/models']);
  await btn('保存配置').click();
  await page.getByText('配置已保存', { exact: true }).waitFor();
  const models = writes.find(w => w.method === 'PUT' && w.path === '/api/config').body.models;
  assert.deepEqual(models.find(m => m.id === 'existing'), existing);
  const get = name => models.filter(m => m.name === name);
  assert.equal(get('gemini-4-neon').length, 1);
  assert.equal(get('gemini-4-neon')[0].upstream, 'gemini-4-neon');
  assert.deepEqual(get('gemini-4-neon')[0].upstream_efforts, ['high', 'low', 'medium', 'xhigh']);
  assert.deepEqual(get('gemini-4-argon')[0].upstream_efforts, ['high', 'low']);
  assert.deepEqual(get('gemini-4-hydrogen-tiered')[0].upstream_efforts, ['high', 'xhigh']);
  for (const id of ['gemini-4-hydrogen', 'gemini-4-carbon-xhigh', 'gemini-4-neon-low-preview', 'gemini-unknown-high', 'constructor-high', 'alpha']) {
    assert.equal(get(id).length, 1);
    assert.equal(get(id)[0].upstream, id);
    assert.equal(Object.hasOwn(get(id)[0], 'upstream_efforts'), false);
  }

  const [neonModel] = get('gemini-4-neon');
  await page.getByLabel(`${neonModel.id} 说明`, { exact: true }).fill('修改说明');
  await page.getByLabel('existing 上游模型名', { exact: true }).fill('gemini-4-carbon-high');
  await btn('保存配置').click();
  await page.getByText('配置已保存', { exact: true }).waitFor();
  const edited = writes.filter(w => w.method === 'PUT' && w.path === '/api/config').at(-1).body.models;
  assert.deepEqual(edited.find(m => m.id === neonModel.id), { ...neonModel, description: '修改说明' });
  assert.deepEqual(edited.find(m => m.id === 'existing'), { ...existing, upstream: 'gemini-4-carbon-high', upstream_efforts: null });
});

test('自动优选候选用实际等级展开后精确匹配白名单，null 仍匹配原名', async t => {
  const mapping = (base, efforts) => ({ id: base, name: base, upstream: base, upstream_efforts: efforts, provider_type: 'openai', enabled: true, description: '' });
  const initialModels = [
    mapping('gemini-4-neon', ['low', 'high']),
    mapping('gemini-4-carbon', ['low']),
    mapping('gemini-4-argon', ['high']),
    mapping('gemini-4-hydrogen', ['high']),
    mapping('exact', null),
  ];
  const { page, btn, writes } = await setup(t, {
    credentials: true, modelConfig: true, initialModels, candidateIds: initialModels.map(m => m.id),
    providerWhitelist: ['gemini-4-neon-high', 'gemini-4-carbon', 'gemini-4-argon-medium', 'gemini-4-hydrogen-high-preview', 'exact'],
  });
  await btn('生成 API Key').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('checkbox', { name: '测试服务商', exact: true }).check();
  await dialog.getByRole('checkbox', { name: '使用自动优选大模型' }).check();
  for (const id of ['gemini-4-neon', 'exact']) {
    assert.equal(await dialog.getByRole('checkbox', { name: id, exact: true }).count(), 1);
  }
  for (const id of ['gemini-4-carbon', 'gemini-4-argon', 'gemini-4-hydrogen']) {
    assert.equal(await dialog.getByRole('checkbox', { name: `${id}（超出当前服务商范围）`, exact: true }).count(), 1);
  }
  assert.deepEqual(writes, []);
});


test('多服务商凭证独立保存模型对应关系与自动策略', async t => {
  const models = ['gpt', 'gemini'].map(id => ({ id, name: id, upstream: id, provider_type: 'openai', enabled: true }));
  const { page, access, handlers, writes } = await setup(t, { credentials: true, modelConfig: true, initialModels: models, candidateIds: ['gpt'], providerWhitelist: ['gpt'] });
  access.providers.push({...access.providers[0], id: 'b', name: 'Google 连接', model_whitelist: ['gemini']});
  await page.reload();
  const edit = () => page.getByRole('row').filter({hasText: '开发凭证'}).getByRole('button', {name: '编辑', exact: true}).click();
  await edit(); const d = page.getByRole('dialog');
  await d.getByLabel('Google 连接', {exact: true}).check();
  await d.getByLabel('使用自动优选大模型').check();
  await d.getByLabel('gemini · Google 连接').check();
  await d.getByLabel('gpt · 测试服务商').check();
  assert.equal(await d.getByLabel('gemini · 测试服务商').count(), 0);
  handlers.set('PUT /api/virtual-keys/key-a', route => {Object.assign(access.virtual_keys[0], route.request().postDataJSON()); return route.fulfill({json:{}});});
  await d.getByRole('button', { name: '保存', exact: true }).click();
  await page.getByRole('status').filter({hasText:'虚拟 Key 权限已更新'}).waitFor();
  assert.deepEqual(writes.at(-1).body.model_bindings, {gpt:['provider-a'],gemini:['b']});
  await edit(); assert.ok(await d.getByLabel('gemini · Google 连接').isChecked());
  await d.getByLabel('Google 连接', {exact:true}).uncheck();
  assert.equal(await d.getByLabel('gemini · Google 连接').count(), 0);
});

test('空白名单不等于支持全部模型；按连接目录与 Gemini 实际等级显示组合', async t => {
  const model = (id, upstream, efforts) => ({id, name:id, upstream, upstream_efforts:efforts, provider_type:'openai', enabled:true});
  const { page, access, handlers, writes } = await setup(t, { credentials:true, modelConfig:true,
    initialModels:[model('astra','gpt-astra'), model('neon','gemini-4-neon',['low','medium'])] });
  access.providers[0].name = '郭毅';
  access.providers.push({...access.providers[0], id:'jeq', name:'Jeq01'});
  access.virtual_keys[0].provider_ids.push('jeq');
  await page.reload();
  let attempts=0;
  handlers.set('POST /api/providers/provider-a/models', route => route.fulfill({json:{data:[{id:'gpt-astra'}]}}));
  handlers.set('POST /api/providers/jeq/models', route => ++attempts===1 ? route.fulfill({status:503,json:{}}) : route.fulfill({json:{data:[{id:'gemini-4-neon-medium'}]}}));
  await page.getByRole('row').filter({hasText:'开发凭证'}).getByRole('button',{name:'编辑',exact:true}).click();
  const d=page.getByRole('dialog');
  await d.getByLabel('astra · 郭毅',{exact:true}).waitFor();
  assert.equal(await d.getByLabel('neon · 郭毅').count(),0);
  await d.getByRole('button',{name:'重试读取目录'}).waitFor();
  assert.equal(await d.getByLabel('neon · Jeq01').count(),0);
  await d.getByRole('button',{name:'重试读取目录'}).click();
  await d.getByLabel('neon · Jeq01',{exact:true}).check();
  assert.equal(await d.getByLabel('astra · Jeq01').count(),0);
  handlers.set('PUT /api/virtual-keys/key-a', route=>route.fulfill({json:{}}));
  await d.getByRole('button',{name:'保存',exact:true}).click();
  await page.getByRole('status').filter({hasText:'虚拟 Key 权限已更新'}).waitFor();
  assert.deepEqual(writes.at(-1).body.model_bindings,{neon:['jeq']});
});

test('模型映射展示 272K 封顶提示，支持自定义上下文窗口和自动压缩阈值并拦截越界保存', async t => {
  const initialModels = [
    { id: 'sol62', name: 'sol', upstream: 'gpt-6.2-sol', provider_type: 'openai', enabled: true, description: 'Sol' },
    { id: 'neon', name: 'gemini-4-neon', upstream: 'gemini-4-neon', provider_type: 'openai', enabled: true, description: 'Gemini' },
  ];
  const { page, handlers, btn, writes } = await setup(t, { credentials: true, modelConfig: true, initialModels });
  handlers.set('GET /api/model-catalog', route => route.fulfill({
    json: {
      synced_at: 1796299383,
      model_count: 15,
      syncing: false,
      auto_sync_enabled: true,
      refresh_interval_seconds: 86400,
      default_max_context_window: 272000,
      default_fallback_context_window: 128000,
      context_windows: { 'gpt-6.2-sol': 500000, 'gpt-6.3-astra': 272000 },
    },
  }));
  handlers.set('GET /api/quota/reference-prices', route => route.fulfill({
    json: { providers: [{ id: 'openai', name: 'OpenAI', models: [{ id: 'gpt-6.2-sol' }] }] },
  }));
  handlers.set('PUT /api/config', route => route.fulfill({ json: route.request().postDataJSON() }));

  await page.getByRole('link', { name: '模型名单及映射', exact: true }).click();
  await page.getByText('默认 272,000（官方 500,000 已封顶）').waitFor();

  await page.getByLabel('sol62 上下文窗口', { exact: true }).fill('500000');
  await page.getByText('已放开至 500,000（超 272,000 可能触发长上下文加价）').waitFor();

  // Invalid compact > context_window blocks saving before hitting backend.
  await page.getByLabel('sol62 自动压缩阈值', { exact: true }).fill('600000');
  await page.getByText('压缩阈值不能大于上下文窗口').waitFor();
  await btn('保存配置').click();
  await page.getByText('模型「sol」的自动压缩阈值不能大于上下文窗口。').waitFor();
  assert.equal(writes.filter(w => w.path === '/api/config').length, 0);

  // Fix compact limit and save.
  await page.getByLabel('sol62 自动压缩阈值', { exact: true }).fill('240000');
  await btn('保存配置').click();
  await page.getByText('配置已保存', { exact: true }).waitFor();
  const savedModels = writes.filter(w => w.method === 'PUT' && w.path === '/api/config').at(-1).body.models;
  const savedSol = savedModels.find(m => m.id === 'sol62');
  assert.equal(savedSol.context_window, 500000);
  assert.equal(savedSol.auto_compact_token_limit, 240000);
});
