import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vue from '@vitejs/plugin-vue';
import { createServer } from 'vite';
import { createRenderer, h, nextTick, reactive, ref, ssrContextKey } from 'vue';
import { routeLocationKey, routerKey } from 'vue-router';

let vite, DocumentsTab, IndexVersions, KBDetail;
before(async () => {
  vite = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    configFile: false,
    appType: 'custom',
    logLevel: 'error',
    plugins: [vue()],
    server: { middlewareMode: true, hmr: false, watch: null },
  });
  DocumentsTab = (await vite.ssrLoadModule('/views/knowledge-base/components/DocumentsTab.vue')).default;
  IndexVersions = (await vite.ssrLoadModule('/components/IndexVersions.vue')).default;
  KBDetail = (await vite.ssrLoadModule('/views/knowledge-base/KBDetail.vue')).default;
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

function mount(t, component, props, route = {}) {
  let state;
  // 运行真实 SFC 的 setup、watch、生命周期；不模拟 Vuetify 或浏览器像素。
  const Logic = {
    ...component,
    setup(args, ctx) {
      state = component.setup(args, ctx);
      return () => h('span');
    },
  };
  const app = createApp({ setup: () => () => h(Logic, props()) });
  app.provide(ssrContextKey, {});
  app.provide(routeLocationKey, route);
  app.provide(routerKey, { push: () => assert.fail('不该导航') });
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
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}
async function flush() {
  await nextTick();
  await new Promise(done => setImmediate(done));
}

function startUrl(state) {
  state.showUploadDialog.value = true;
  state.uploadMode.value = 'url';
  state.uploadUrl.value = 'https://example.test/article';
  return state.startUpload();
}

test('切库丢弃旧上传回执；缺 ID 不挂行；刷新保留多个在途任务', { timeout: 10_000 }, async t => {
  const held = Array.from({ length: 4 }, deferred);
  const posts = [];
  fakeApi(t, (path, { method, body }) => {
    if (path === '/models') return ok({ llm: [] });
    if (path === '/config') return ok({ tavily_configured: true, tavily_key_count: 1 });
    if (path.endsWith('/import-url') && method === 'POST') {
      posts.push([path, JSON.parse(body)]);
      return held[posts.length - 1].promise;
    }
    if (path.startsWith('/knowledge-bases/tasks/')) {
      return ok({ task_id: path.split('/').at(-1), status: 'processing' });
    }
    if (path.endsWith('/documents')) return ok({ items: [], total: 0 });
    assert.fail('未预期请求: ' + path);
  });
  const kid = ref('A');
  const state = mount(t, DocumentsTab, () => ({ kbId: kid.value, kb: { chunk_size: 64, chunk_overlap: 0 } }));
  await flush();
  state.initUploadSettings();
  const old = startUrl(state);
  await state.startUpload();
  assert.equal(posts.length, 1);
  assert.equal(posts[0][1].chunk_overlap, 0);
  assert.equal(posts[0][0], '/knowledge-bases/A/documents/import-url');
  kid.value = 'B';
  await flush();
  held[0].resolve(ok({ task_id: 'old-task' }));
  await old;
  assert.deepEqual(state.documents.value, []);
  assert.equal(state.taskPolls.size, 0);

  const missing = startUrl(state);
  held[1].resolve(ok({}));
  await missing;
  assert.match(state.snackbar.value.text, /未收到任务编号/);
  assert.equal(state.showUploadDialog.value, true);
  assert.deepEqual(state.documents.value, []);

  for (let index = 2; index < 4; index++) {
    const pending = startUrl(state);
    held[index].resolve(ok({ task_id: 'task-' + index, url: 'https://example.test/clean' }));
    await pending;
    assert.equal(posts[index][0], '/knowledge-bases/B/documents/import-url');
  }
  await state.loadDocuments();
  assert.deepEqual(state.documents.value.map(row => row.taskId), ['task-3', 'task-2']);
  assert.equal(state.taskPolls.size, 2);
  kid.value = 'C';
  await flush();
  assert.equal(state.taskPolls.size, 0);
  assert.deepEqual(state.documents.value, []);
});

test('文件上传显示请求限额、忙碌和单文件解析超限，不回显其他内部异常', { timeout: 10_000 }, async t => {
  let posts = 0;
  let rejection = [413, '导入请求超过上限，请分批上传。'];
  const terminal = deferred();
  fakeApi(t, (path, { method }) => {
    if (path === '/models') return ok({ llm: [] });
    if (path === '/config') return ok({ tavily_configured: false, tavily_key_count: 0 });
    if (path === '/knowledge-bases/A/documents') {
      if (method !== 'POST') return ok({ items: [], total: 0 });
      ++posts;
      return rejection ? Response.json({ detail: rejection[1] }, { status: rejection[0] }) : ok({ task_id: 'budget' });
    }
    if (path === '/knowledge-bases/tasks/budget') {
      terminal.resolve();
      return ok({ task_id: 'budget', status: 'completed', result: {
        success_count: 1, failed_count: 2, failed: [
          { error: '内部错误无需显示' },
          { code: 'import_limit', error: 'large.pdf：解析超限，请拆分后重试。' },
        ],
      } });
    }
    assert.fail('未预期请求: ' + path);
  });
  const state = mount(t, DocumentsTab, () => ({ kbId: 'A', kb: { chunk_size: 64, chunk_overlap: 0 } }));
  await flush();
  state.showUploadDialog.value = true;
  state.uploadMode.value = 'file';
  state.initUploadSettings();
  const first = new File(['abc'], 'small.md');
  const second = new File(['abc'], 'large.pdf');
  Object.defineProperty(second, 'size', { value: 512 * 1024 * 1024 });
  state.selectedFiles.value = [first, second];
  await state.startUpload();
  assert.equal(posts, 0);
  assert.match(state.snackbar.value.text, /合计超过 512 MiB/);

  state.selectedFiles.value = [first];
  await state.startUpload();
  assert.equal(posts, 1);
  assert.equal(state.snackbar.value.text, rejection[1]);
  assert.equal(state.showUploadDialog.value, true);
  rejection = [429, '导入任务已满，请等前一批结束。'];
  await state.startUpload();
  assert.equal(posts, 2);
  assert.equal(state.snackbar.value.text, rejection[1]);
  assert.equal(state.taskPolls.size, 0);

  rejection = null;
  await state.startUpload();
  await terminal.promise;
  await flush();
  assert.equal(posts, 3);
  assert.match(state.snackbar.value.text, /1 个成功, 2 个失败.*large.pdf.*请拆分/);
  assert.doesNotMatch(state.snackbar.value.text, /内部错误无需显示/);
  assert.equal(state.taskPolls.size, 0);
});

test('历史索引的旧启用回执不关闭新库的删除确认或清除其忙状态', { timeout: 10_000 }, async t => {
  const activation = deferred(), deletion = deferred();
  const writes = [], events = [];
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET') return ok([]);
    writes.push({ path, method, body });
    if (path === '/knowledge-bases/A/indexes/old/activate') return activation.promise;
    if (path === '/knowledge-bases/B/indexes/history') return deletion.promise;
    assert.fail('未预期请求: ' + path);
  });
  const kid = ref('A');
  const state = mount(t, IndexVersions, () => ({ kbId: kid.value, models: [], onUpdated: () => events.push(kid.value) }));
  await flush();
  const old = state.act('activate', { id: 'old' });
  await state.act('activate', { id: 'old' });
  assert.equal(writes.length, 1);
  kid.value = 'B';
  await flush();
  const candidate = { id: 'history' };
  state.confirm.value = { type: 'delete', v: candidate };
  const pending = state.act('delete', candidate);
  assert.equal(writes[1].method, 'DELETE');
  assert.deepEqual(JSON.parse(writes[1].body), { confirmed_version: 'history' });
  activation.resolve(ok({}));
  await old;
  assert.equal(state.busy.value, true);
  assert.equal(state.confirm.value.v.id, 'history');
  assert.equal(state.message.value, '');
  assert.deepEqual(events, []);
  deletion.resolve(ok({}));
  await pending;
  assert.equal(state.busy.value, false);
  assert.equal(state.confirm.value, null);
  assert.match(state.message.value, /已删除历史索引/);
});

test('详情统计刷新保留工作态，较旧及已离开页面的回执不覆盖标题', { timeout: 10_000 }, async t => {
  const held = Array.from({ length: 3 }, deferred);
  const titles = [];
  let reads = 0;
  fakeApi(t, (path, { method }) => {
    assert.equal(path, '/knowledge-bases/A');
    assert.equal(method, 'GET');
    if (reads++ === 0) return ok({ kb_id: 'A', kb_name: '初始标题' });
    return held[reads - 2].promise;
  });
  const route = reactive({ path: '/knowledge-bases/A', params: { kbId: 'A' } });
  const state = mount(t, KBDetail, () => ({ onTitleChange: title => titles.push(title) }), route);
  await flush();
  assert.equal(state.loading.value, false);
  assert.equal(state.kb.value.kb_name, '初始标题');
  state.activeTab.value = 'documents';
  const older = state.loadKB(), newer = state.loadKB();
  assert.equal(state.loading.value, false);
  assert.equal(state.activeTab.value, 'documents');
  held[1].resolve(ok({ kb_id: 'A', kb_name: '最新标题' }));
  await newer;
  held[0].resolve(ok({ kb_id: 'A', kb_name: '过期标题' }));
  await older;
  const afterLeave = state.loadKB();
  route.path = '/knowledge-bases/B';
  held[2].resolve(ok({ kb_id: 'A', kb_name: '离开后标题' }));
  await afterLeave;
  assert.deepEqual(titles, ['初始标题', '最新标题']);
  assert.equal(state.kb.value.kb_name, '最新标题');
});


test('迟到的版本列表成功不能清除新产生的动作错误', { timeout: 10_000 }, async t => {
  const listing = deferred(), action = deferred();
  let reads = 0;
  fakeApi(t, (path, { method }) => {
    if (method === 'GET') return ++reads === 1 ? ok([]) : listing.promise;
    assert.equal(path, '/knowledge-bases/A/indexes/build/cancel');
    return action.promise;
  });
  const state = mount(t, IndexVersions, () => ({ kbId: 'A', models: [] }));
  await flush();
  const refreshing = state.load();
  const cancelling = state.act('cancel', { id: 'build' });
  action.resolve(Response.json({ detail: '取消未完成' }, { status: 400 }));
  await cancelling;
  assert.match((state.actionError || state.error).value, /取消未完成/);
  listing.resolve(ok([]));
  await refreshing;
  assert.match((state.actionError || state.error).value, /取消未完成/);
});

test('试搜结果不贴到同一版本的新查询上', { timeout: 10_000 }, async t => {
  const searching = deferred();
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET') return ok([]);
    assert.equal(path, '/knowledge-bases/A/indexes/old/trial');
    assert.deepEqual(JSON.parse(body), { query: '旧查询' });
    return searching.promise;
  });
  const state = mount(t, IndexVersions, () => ({ kbId: 'A', models: [] }));
  await flush();
  const candidate = { id: 'old' };
  state.openTrial(candidate);
  state.query.value = '旧查询';
  const pending = state.act('trial', candidate);
  state.query.value = '新查询';
  searching.resolve(ok([{ chunk_id: 'old', content: '旧查询的结果' }]));
  await pending;
  assert.deepEqual(state.hits.value, []);
  assert.equal(state.busy.value, false);
});
