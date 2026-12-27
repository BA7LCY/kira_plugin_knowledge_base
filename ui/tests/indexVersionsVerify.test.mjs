import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vue from '@vitejs/plugin-vue';
import { createServer } from 'vite';
import { createRenderer, h, nextTick, ssrContextKey } from 'vue';

let vite, IndexVersions;
before(async () => {
  vite = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    configFile: false,
    appType: 'custom',
    logLevel: 'error',
    plugins: [vue()],
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true, include: [] },
  });
  IndexVersions = (await vite.ssrLoadModule('/components/IndexVersions.vue')).default;
});
after(async () => { await vite?.close(); });

const element = (type, text) => ({ type, text, children: [], parent: null });
function remove(node) {
  if (!node.parent) return;
  const siblings = node.parent.children;
  siblings.splice(siblings.indexOf(node), 1);
  node.parent = null;
}
const { createApp } = createRenderer({
  createElement: element,
  createText: text => element('#text', text),
  createComment: text => element('#comment', text),
  insert(node, parent, anchor) {
    remove(node);
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node);
    node.parent = parent;
  },
  remove,
  parentNode: node => node.parent,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
  setText: (node, text) => { node.text = text; },
  setElementText: (node, text) => { node.text = text; },
  patchProp() {},
});

function mount(t, component, props) {
  let state;
  const Logic = {
    ...component,
    setup(args, ctx) {
      state = component.setup(args, ctx);
      return () => h('span');
    },
  };
  const app = createApp({ setup: () => () => h(Logic, props()) });
  app.provide(ssrContextKey, {});
  app.mount(element('root'));
  t.after(() => app.unmount());
  assert.equal(typeof state, 'object');
  return state;
}

function fakeApi(t, respond) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: () => null } });
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, 'localStorage', descriptor);
    else delete globalThis.localStorage;
  });
  const prefix = '/api/plugin/kira_plugin_knowledge_base';
  t.mock.method(globalThis, 'fetch', (url, options) => {
    const pathname = new URL(url, 'http://fixture.invalid').pathname;
    assert.ok(pathname.startsWith(prefix));
    return Promise.resolve(respond(pathname.slice(prefix.length), options));
  });
}
const ok = data => Response.json({ status: 'ok', data });
async function flush() {
  await nextTick();
  await new Promise(done => setImmediate(done));
}

const fingerprintA = 'a'.repeat(64);
const fingerprintB = 'b'.repeat(64);
const fingerprintC = 'c'.repeat(64);
const source = {
  id: 'old',
  label: '旧模型',
  model: 'dense',
  dimension: 256,
  count: 3,
  state: 'ready',
  active: true,
  stale: false,
  tested: true,
  fingerprint: fingerprintA,
  revision: 'rev-1',
};
const compatible = { model: 'compatible', label: '兼容模型', dimension: 256, fingerprint: fingerprintB };
const incompatible = { model: 'incompatible', label: '不兼容模型', dimension: 384, fingerprint: fingerprintC };
const thresholds = {
  sample_size: 32,
  search_k: 5,
  mean_cosine: 0.999,
  min_cosine: 0.99,
  norm_ratio_min: 0.95,
  norm_ratio_max: 1.05,
  mean_rel_l2: 0.05,
  max_rel_l2: 0.1,
  self_topk: 0.95,
  topk_overlap: 0.8,
};
const passedReport = {
  passed: true,
  already: false,
  source: { ...source, revision: 'rev-1' },
  target: compatible,
  checks: [
    { key: 'dimension', label: '向量维度', value: '256 = 256', requirement: '与源索引一致', passed: true, skipped: false },
    { key: 'mean_cosine', label: '平均余弦', value: '1.000000', requirement: '≥ 0.999', passed: true, skipped: false },
  ],
  metrics: { sample_size: 3, total_chunks: 3, mean_cosine: 0.999999, min_cosine: 0.999999, norm_ratio: 1, mean_rel_l2: 0, max_rel_l2: 0, self_topk: 1, topk_overlap: 1 },
  thresholds,
  reason: '',
  verified_at: 1700000000,
};
const reused = {
  ...compatible,
  id: 'new',
  state: 'ready',
  count: 3,
  revision: 'rev-1',
  tested: false,
  reused_from: 'old',
  previous_bindings: [
    { version: 'old', model: 'dense', label: '旧模型', dimension: 256, fingerprint: fingerprintA },
  ],
  verification: passedReport,
};
const failedReport = {
  passed: false,
  already: false,
  source: { ...source, revision: 'rev-1' },
  target: incompatible,
  checks: [
    { key: 'dimension', label: '向量维度', value: '源 256 维，目标 384 维', requirement: '与源索引一致', passed: false, skipped: false },
  ],
  metrics: { sample_size: 0, total_chunks: 3 },
  thresholds,
  reason: '向量维度不同（源 256 维，目标 384 维），不能复用现有索引。',
  verified_at: 1700000001,
};

test('索引版本：自动验证、展示报告、确认复用并保留报告', { timeout: 10_000 }, async t => {
  const writes = [];
  let created = false;
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/knowledge-bases/A/indexes') {
      return ok(created ? [source, reused] : [source]);
    }
    if (method === 'POST' && path === '/knowledge-bases/A/indexes/old/verify') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      if (payload.model !== 'compatible') assert.fail('验证目标模型不正确: ' + payload.model);
      assert.equal(payload.force, false);
      if (payload.confirm) {
        created = true;
        return ok({ ...passedReport, version: reused, created: true, existing: false });
      }
      return ok({ ...passedReport, version: null, created: false, existing: false });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, IndexVersions, () => ({
    kbId: 'A',
    models: [{ id: 'compatible', name: '兼容模型' }, { id: 'incompatible', name: '不兼容模型' }],
  }));
  await flush();
  assert.equal(state.rows.value.length, 1);
  state.model.value = 'compatible';
  state.openVerify(state.rows.value[0]);
  await flush();
  assert.equal(state.verifyDialog.value.mode, 'verify');
  assert.equal(state.verifyDialog.value.report.passed, true);
  assert.equal(state.verifyDialog.value.report.checks[0].key, 'dimension');
  assert.equal(state.busy.value, false);
  assert.deepEqual(writes.map(w => w.payload.confirm), [false]);

  await state.runVerify(true);
  await flush();
  assert.equal(state.verifyDialog.value.report.created, true);
  assert.equal(state.verifyDialog.value.report.version.id, 'new');
  assert.match(state.verifyDialog.value.message, /已创建复用版本（new）/);
  assert.equal(state.rows.value.length, 2);
  assert.deepEqual(writes.map(w => w.payload.confirm), [false, true]);
  assert.deepEqual(state.oldBindings.value.map(b => b.model), ['dense']);

  state.verifyDialog.value = null;
  state.openReport(state.rows.value.find(v => v.id === 'new'));
  assert.equal(state.verifyDialog.value.mode, 'report');
  assert.deepEqual(state.verifyDialog.value.report, reused.verification);
  assert.deepEqual(state.oldBindings.value.map(b => b.model), ['dense']);
});

test('索引版本：验证失败后可从报告直接重新构建', { timeout: 10_000 }, async t => {
  const writes = [];
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/knowledge-bases/A/indexes') return ok([source]);
    if (method === 'POST' && path === '/knowledge-bases/A/indexes/old/verify') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.model, 'incompatible');
      assert.equal(payload.confirm, false);
      assert.equal(payload.force, false);
      return ok({ ...failedReport, version: null, created: false, existing: false });
    }
    if (method === 'POST' && path === '/knowledge-bases/A/indexes') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.force, undefined);
      return ok({ id: 'build-1', reused: false });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, IndexVersions, () => ({
    kbId: 'A',
    models: [{ id: 'compatible', name: '兼容模型' }, { id: 'incompatible', name: '不兼容模型' }],
  }));
  await flush();
  state.model.value = 'incompatible';
  state.openVerify(state.rows.value[0]);
  await flush();
  assert.equal(state.verifyDialog.value.report.passed, false);
  assert.match(state.verifyDialog.value.report.reason, /维度不同/);
  assert.equal(state.verifyDialog.value.report.checks[0].passed, false);

  await state.rebuild();
  await flush();
  assert.equal(state.verifyDialog.value, null);
  assert.equal(state.model.value, 'incompatible');
  assert.match(state.message.value, /已开始构建/);
  assert.deepEqual(writes.map(w => w.payload), [
    { model: 'incompatible', confirm: false, force: false },
    { model: 'incompatible' },
  ]);
});

const alreadyReport = {
  passed: true,
  already: true,
  forced: false,
  fingerprint_match: true,
  phase: 'verify',
  source: { ...source, revision: 'rev-1' },
  target: { model: 'dense', label: '旧模型', dimension: 256, fingerprint: fingerprintA },
  checks: [
    { key: 'dimension', label: '向量维度', value: '256 = 256', requirement: '与源索引一致', passed: true, skipped: false },
    { key: 'fingerprint', label: '模型指纹', value: '与目标模型一致，仍强制抽样', requirement: '一致', passed: true, skipped: false },
  ],
  metrics: { sample_size: 0, total_chunks: 3, documents_total: 1, documents_sampled: 0, kinds_total: ['en'], kinds_sampled: [], lengths_total: ['short'], lengths_sampled: [] },
  thresholds: { ...thresholds, sample_size: 3 },
  reason: '',
  verified_at: 1700000002,
};
const forcedPassReport = {
  ...alreadyReport,
  forced: true,
  checks: [
    ...alreadyReport.checks,
    { key: 'mean_cosine', label: '平均余弦', value: '1.000000', requirement: '≥ 0.999', passed: true, skipped: false },
  ],
  metrics: { ...alreadyReport.metrics, sample_size: 3, documents_sampled: 1, kinds_sampled: ['en'], lengths_sampled: ['short'], mean_cosine: 0.999999, sample_digest: 'abc123' },
  reason: '指纹一致，强制抽样通过，原版本可继续使用。',
  verified_at: 1700000003,
};
const forcedFailureReport = {
  ...forcedPassReport,
  passed: false,
  already: false,
  force_rebuild: true,
  checks: [
    ...alreadyReport.checks,
    { key: 'mean_cosine', label: '平均余弦', value: '0.500000', requirement: '≥ 0.999', passed: false, skipped: false },
  ],
  metrics: { ...forcedPassReport.metrics, mean_cosine: 0.5, sample_digest: 'def456' },
  reason: '平均余弦 0.500000 低于阈值 0.999。',
  verified_at: 1700000004,
};

test('索引版本：同指纹强制抽样通过不新建版本，并展示阶段与覆盖', { timeout: 10_000 }, async t => {
  const writes = [];
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/knowledge-bases/A/indexes') return ok([source]);
    if (method === 'POST' && path === '/knowledge-bases/A/indexes/old/verify') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.model, 'dense');
      assert.equal(payload.confirm, false);
      if (payload.force) {
        assert.equal(payload.force, true);
        return ok({ ...forcedPassReport, version: null, created: false, existing: false });
      }
      assert.equal(payload.force, false);
      return ok({ ...alreadyReport, version: null, created: false, existing: false });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, IndexVersions, () => ({
    kbId: 'A',
    models: [{ id: 'dense', name: '旧模型' }, { id: 'compatible', name: '兼容模型' }],
  }));
  await flush();
  state.model.value = 'dense';
  state.openVerify(state.rows.value[0]);
  await flush();
  const first = state.verifyDialog.value.report;
  assert.equal(first.already, true);
  assert.equal(first.forced, false);
  assert.equal(state.canForceVerify(first), true);
  assert.equal(state.canForceRebuild(first), false);
  assert.equal(state.phaseLabel(first), '指纹一致，未抽样');
  assert.match(state.coverageText(first), /文档 0 \/ 1/);
  assert.match(state.coverageText(first), /内容类型 0 \/ 1（—）/);
  assert.match(state.coverageText(first), /长度 0 \/ 1（—）/);
  assert.deepEqual(writes.map(w => w.payload), [
    { model: 'dense', confirm: false, force: false },
  ]);

  await state.runVerify(false, true);
  await flush();
  const forced = state.verifyDialog.value.report;
  assert.equal(forced.already, true);
  assert.equal(forced.forced, true);
  assert.equal(forced.version, null);
  assert.equal(state.canForceVerify(forced), false);
  assert.equal(state.phaseLabel(forced), '首次验证 · 强制抽样');
  assert.match(state.coverageText(forced), /文档 1 \/ 1/);
  assert.match(state.coverageText(forced), /内容类型 1 \/ 1（英文）/);
  assert.match(state.coverageText(forced), /长度 1 \/ 1（短）/);
  assert.match(state.verifyDialog.value.message, /强制抽样通过/);
  assert.equal(state.rows.value.length, 1);
  assert.deepEqual(writes.map(w => w.payload), [
    { model: 'dense', confirm: false, force: false },
    { model: 'dense', confirm: false, force: true },
  ]);
});

test('索引版本：同指纹强制抽样失败后可强制重建', { timeout: 10_000 }, async t => {
  const writes = [];
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/knowledge-bases/A/indexes') return ok([source]);
    if (method === 'POST' && path === '/knowledge-bases/A/indexes/old/verify') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.model, 'dense');
      assert.equal(payload.confirm, false);
      if (payload.force) {
        assert.equal(payload.force, true);
        return ok({ ...forcedFailureReport, version: null, created: false, existing: false });
      }
      assert.equal(payload.force, false);
      return ok({ ...alreadyReport, version: null, created: false, existing: false });
    }
    if (method === 'POST' && path === '/knowledge-bases/A/indexes') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.model, 'dense');
      assert.equal(payload.force, true);
      return ok({ id: 'forced-1', reused: false });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, IndexVersions, () => ({
    kbId: 'A',
    models: [{ id: 'dense', name: '旧模型' }],
  }));
  await flush();
  state.model.value = 'dense';
  state.openVerify(state.rows.value[0]);
  await flush();
  assert.equal(state.canForceVerify(state.verifyDialog.value.report), true);

  await state.runVerify(false, true);
  await flush();
  const failed = state.verifyDialog.value.report;
  assert.equal(failed.passed, false);
  assert.equal(failed.force_rebuild, true);
  assert.equal(failed.version, null);
  assert.equal(state.canForceVerify(failed), false);
  assert.equal(state.canForceRebuild(failed), true);
  assert.equal(state.phaseLabel(failed), '首次验证 · 强制抽样');
  assert.match(state.coverageText(failed), /文档 1 \/ 1/);

  await state.rebuild(true);
  await flush();
  assert.equal(state.verifyDialog.value, null);
  assert.equal(state.model.value, 'dense');
  assert.equal(state.busy.value, false);
  assert.match(state.message.value, /已开始强制重建/);
  assert.deepEqual(writes.map(w => w.payload), [
    { model: 'dense', confirm: false, force: false },
    { model: 'dense', confirm: false, force: true },
    { model: 'dense', force: true },
  ]);
});

const connectionSource = {
  ...source,
  connection: 'd'.repeat(64),
  connection_pending: true,
  connection_blocked: false,
  connection_error: null,
};
const connectionTarget = {
  model: 'dense',
  label: '旧模型',
  dimension: 256,
  fingerprint: fingerprintA,
  connection: 'e'.repeat(64),
};
const connectionChangedReport = {
  passed: true,
  already: true,
  forced: false,
  fingerprint_match: true,
  connection_match: false,
  connection_changed: true,
  connection_verified: true,
  phase: 'verify',
  source: { ...connectionSource, revision: 'rev-1' },
  target: connectionTarget,
  checks: [
    { key: 'fingerprint', label: '模型指纹', value: '与目标模型一致', requirement: '一致', passed: true, skipped: false },
    { key: 'mean_cosine', label: '平均余弦', value: '1.000000', requirement: '≥ 0.999', passed: true, skipped: false },
  ],
  metrics: { sample_size: 3, total_chunks: 3, documents_total: 1, documents_sampled: 1, kinds_total: ['en'], kinds_sampled: ['en'], lengths_total: ['short'], lengths_sampled: ['short'], mean_cosine: 0.999999, sample_digest: 'conn123' },
  thresholds: { ...thresholds, sample_size: 3 },
  reason: '模型指纹一致，连接抽样通过，原版本可继续使用。',
  verified_at: 1700000005,
};

test('索引版本：显示连接待验证状态与连接变化抽样结果', { timeout: 10_000 }, async t => {
  const writes = [];
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/knowledge-bases/A/indexes') return ok([connectionSource]);
    if (method === 'POST' && path === '/knowledge-bases/A/indexes/old/verify') {
      const payload = JSON.parse(body);
      writes.push({ path, payload });
      assert.equal(payload.model, 'dense');
      assert.equal(payload.confirm, false);
      assert.equal(payload.force, false);
      return ok({ ...connectionChangedReport, version: null, created: false, existing: false });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, IndexVersions, () => ({
    kbId: 'A',
    models: [{ id: 'dense', name: '旧模型' }],
  }));
  await flush();
  assert.equal(state.rows.value[0].connection_pending, true);
  assert.equal(state.rows.value[0].connection_blocked, false);
  assert.equal(state.rows.value[0].connection, 'd'.repeat(64));
  state.model.value = 'dense';
  state.openVerify(state.rows.value[0]);
  await flush();
  const report = state.verifyDialog.value.report;
  assert.equal(report.connection_changed, true);
  assert.equal(report.connection_verified, true);
  assert.equal(state.phaseLabel(report), '连接变化抽样 · 通过');
  assert.match(state.verifyDialog.value.message, /连接变化抽样通过/);
  assert.equal(state.rows.value.length, 1);
  assert.deepEqual(writes.map(w => w.payload), [
    { model: 'dense', confirm: false, force: false },
  ]);
});

test('索引版本：界面提供强制抽样、强制重建与覆盖展示', () => {
  const text = readFileSync(fileURLToPath(new URL('../components/IndexVersions.vue', import.meta.url)), 'utf8');
  assert.match(text, /强制抽样验证/);
  assert.match(text, /强制重建/);
  assert.match(text, /canForceVerify/);
  assert.match(text, /canForceRebuild/);
  assert.match(text, /runVerify\(false, true\)/);
  assert.match(text, /rebuild\(true\)/);
  assert.match(text, /抽样覆盖：/);
  assert.match(text, /阶段：/);
  assert.match(text, /强制抽样通过，原版本可继续使用，无需新建版本。/);
  assert.match(text, /当前索引和绑定不会改变/);
  assert.match(text, /强制抽样未通过后重建的新候选版本/);
  assert.match(text, /verifyDialog\.report\.passed && !verifyDialog\.report\.already/);
  assert.match(text, /连接指纹/);
  assert.match(text, /连接待验证/);
  assert.match(text, /连接验证未通过/);
  assert.match(text, /connection_pending/);
  assert.match(text, /connection_verified/);
  assert.match(text, /连接变化抽样通过/);
  assert.match(text, /连接信息待确认/);
});
