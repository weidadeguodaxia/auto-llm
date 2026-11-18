// node --test web/tests/quota.test.mjs (Playwright + its Chromium must be installed;
// NODE_PATH may point at an existing offline Playwright installation.) No server is started.
import { after, before, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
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
async function setup(t, { width = 1100 } = {}) {
  const page = await browser.newPage({ viewport: { width, height: 900 }, serviceWorkers: 'block' });
  page.setDefaultTimeout(4500);
  const errors = [], writes = [], reads = [], data = structuredClone(initial);
  const handlers = new Map();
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
    const fixtures = { '/api/auth/status': { mode: 'managed', configured: true, authenticated: true, csrf_token: 'offline-csrf' },
      '/api/config': { default_policy: '', policies: [], models: [] }, '/api/config/revisions': {}, '/api/decision-settings': {},
      '/api/access': { revision: 1, providers: [], virtual_keys: [] }, '/api/quota': data };
    if (req.method() === 'GET' && Object.hasOwn(fixtures, path)) return route.fulfill({ json: fixtures[path] });
    errors.push('unexpected API: ' + req.method() + ' ' + path); return route.fulfill({ status: 500, json: {} });
  });
  await page.goto(origin + '/#keys');
  const btn = name => page.getByRole('button', { name, exact: true });
  const field = name => page.getByLabel(name, { exact: true });
  const text = s => page.getByText(s, { exact: true });
  const open = () => text('套餐额度').click();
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
  return { page, data, writes, reads, handlers, btn, field, text, open, write };
}

test('额度加载失败可重试；不会阻塞虚拟 Key 编辑或隐式启用', async t => {
  const { handlers, page, btn, open, writes, reads } = await setup(t);
  await btn('生成 API Key').waitFor(); assert.ok(!reads.includes('/api/quota'));
  let release; const gate = new Promise(r => { release = r; });
  handlers.set('GET /api/quota', async route => { await gate; return route.fulfill({ status: 503, json: { detail: '模拟额度库忙' } }); });
  await open(); await btn('生成 API Key').click(); await page.getByLabel('Key 名称').waitFor(); release();
  await page.getByRole('alert').filter({ hasText: '模拟额度库忙' }).waitFor(); handlers.delete('GET /api/quota');
  await btn('刷新额度').click(); await btn('开启全局额度拦截').waitFor(); assert.equal(await btn('开启全局额度拦截').isDisabled(), true);
  assert.deepEqual(writes, []);
});

test('套餐 CRUD、分配及跟随默认；周期时间与金额不丢精度', async t => {
  const { page, data, btn, field, text, open, write } = await setup(t);
  await open(); await btn('套餐管理').click(); assert.equal(await btn('删除套餐').count(), 0);
  await field('管理套餐').selectOption(''); await field('套餐名称').fill('开发组');
  const exact = '9007199254740993.123456789012345678';
  await field('5 小时上限（USD）').fill(exact); await field('7 天上限（USD）').fill('9900000000000000');
  const body = { name: '开发组', limit_5h_usd: exact, limit_7d_usd: '9900000000000000' };
  const p = { ...body, id: 'dev' };
  await write('保存套餐', 'POST', '/api/quota/plans', body, () => data.plans.push(p));
  await field('管理套餐').selectOption('dev'); assert.equal(await field('5 小时上限（USD）').inputValue(), exact);
  await field('套餐名称').fill('开发'); await write('保存套餐', 'PUT', '/api/quota/plans/dev', { ...body, name: '开发' }, () => { p.name = '开发'; });
  await btn('Key 额度').click(); await field('虚拟 Key').selectOption(keyId);
  await text('$0.000000000000000123 / $10').waitFor(); await text('$3 / 不限额').waitFor();
  await text(await page.evaluate(() => new Date(1795000000 * 1000).toLocaleString())).waitFor();
  for (const id of ['dev', '']) {
    await field('分配套餐').selectOption(id);
    await write('保存分配', 'PUT', '/api/quota/keys/key-a/plan', { plan_id: id || null }, () => Object.assign(data.keys[0], { plan_id: id || null, effective_plan_id: id || 'default' }));
    assert.equal(await btn('保存分配').isDisabled(), true);
  }
  await btn('套餐管理').click(); await write('删除套餐', 'DELETE', '/api/quota/plans/dev', {}, () => data.plans.pop(), /开发/);
});

test('单周期重置及缺账：原因、确认、按请求入账、审计与 Key 隔离', async t => {
  const { page, data, handlers, btn, field, text, open, write, writes } = await setup(t);
  await open(); await field('虚拟 Key').selectOption(keyId); await text('重置单个周期').click();
  await field('重置原因').fill('   '); assert.equal(await btn('重置所选周期').isDisabled(), true);
  await field('重置周期').selectOption('7d'); await field('重置原因').fill(' 管理员核实 ');
  page.once('dialog', d => d.dismiss()); await btn('重置所选周期').click(); assert.equal(writes.length, 0);
  await write('重置所选周期', 'POST', '/api/quota/keys/key-a/reset', { period: '7d', reason: '管理员核实' }, undefined, /key-a.*7 天/);
  let release; const gate = new Promise(r => { release = r; });
  handlers.set('GET /api/quota/keys/key-a/pending', async route => { await gate; await route.fulfill({ json: { requests: [{ request_id: 'r-1' }] } }); });
  await btn('查看待核对请求').click(); await text('正在读取缺账明细…').waitFor(); await field('虚拟 Key').selectOption('key-b'); release();
  handlers.set('GET /api/quota/keys/key-b/pending', route => route.fulfill({ json: { requests: [] } }));
  await btn('查看待核对请求').click(); await text('没有待核对请求。').waitFor(); assert.equal(await field('待核对请求').count(), 0);
  await field('虚拟 Key').selectOption(keyId); await btn('查看待核对请求').click(); await field('待核对请求').selectOption('r-1');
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
  await btn('更新价格快照').click(); assert.ok(await btn('更新价格快照').isDisabled()); release();
  await page.getByRole('alert').filter({ hasText: '模拟同步失败' }).waitFor(); await text('$0.12').waitFor();
  await write('更新价格快照', 'POST', '/api/usage/prices/sync', {}, () => { Object.assign(data.official_prices.models, {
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

test('写入响应失败时不假定未生效，不重放；只读刷新后显示服务端状态', async t => {
  const { handlers, data, btn, field, open, page, text, writes } = await setup(t);
  await open(); await field('虚拟 Key').selectOption(keyId); await field('分配套餐').selectOption('default');
  handlers.set('PUT /api/quota/keys/key-a/plan', route => {
    data.keys[0].plan_id = 'default'; return route.fulfill({ status: 503, json: { detail: '模拟写入响应失败' } });
  });
  await btn('保存分配').click(); await page.getByRole('alert').filter({ hasText: '请刷新额度' }).waitFor();
  assert.equal(await btn('保存分配').isDisabled(), true); await btn('刷新额度').click();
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
  const missing = page.getByText(/^配置模型未匹配价格：/);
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
  await btn('更新价格快照').click(); await text('快照版本：fixture-02 · 文本模型 0 个 · 图像模型 0 个').waitFor();
  await text('本版未收录图像报价。').waitFor(); assert.equal(await page.getByRole('table', { name: /图像报价/ }).count(), 0);
  assert.deepEqual(writes, [{ path: '/api/usage/prices/sync', method: 'POST', body: {}, csrf: 'offline-csrf' }]);
});
