import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vue from '@vitejs/plugin-vue';
import { createServer } from 'vite';
import { createRenderer, h, nextTick, ssrContextKey } from 'vue';
import { routeLocationKey, routerKey } from 'vue-router';

let vite, KBList;
before(async () => {
  vite = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    configFile: false,
    appType: 'custom',
    logLevel: 'error',
    plugins: [vue()],
    server: { middlewareMode: true, hmr: false, watch: null },
  });
  KBList = (await vite.ssrLoadModule('/views/knowledge-base/KBList.vue')).default;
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

const ok = data => Response.json({ status: 'ok', data });
async function flush() {
  await nextTick();
  await new Promise(done => setImmediate(done));
}

test('知识库列表显示占用体积并在无法统计时显示占位', { timeout: 10_000 }, async t => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: { getItem: key => key === 'jwt_token' ? 'token-1' : null },
  });
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, 'localStorage', descriptor);
    else delete globalThis.localStorage;
  });
  const prefix = '/api/plugin/kira_plugin_knowledge_base';
  const items = [
    { kb_id: 'kb-a', kb_name: '无线电', doc_count: 2, chunk_count: 6625, size_bytes: 2.5 * 1024 ** 3 },
    { kb_id: 'kb-b', kb_name: '未知大小', doc_count: 0, chunk_count: 0, size_bytes: null },
    { kb_id: 'kb-c', kb_name: '小库', doc_count: 1, chunk_count: 2, size_bytes: 1536 },
  ];
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    const parsed = new URL(url, 'http://fixture.invalid');
    assert.equal(parsed.pathname, prefix + '/knowledge-bases');
    assert.equal(parsed.searchParams.get('refresh_stats'), '1');
    assert.equal(options.headers?.Authorization, 'Bearer token-1');
    return Promise.resolve(ok({ items, total: items.length }));
  });

  const state = mount(t, KBList, () => ({}));
  await flush();

  assert.deepEqual(state.kbList.value.map(item => item.kb_id), ['kb-a', 'kb-b', 'kb-c']);
  assert.equal(state.kbList.value[0].size_bytes, 2.5 * 1024 ** 3);
  assert.equal(state.formatBytes(0), '0 B');
  assert.equal(state.formatBytes(1536), '1.50 KB');
  assert.equal(state.formatBytes(2.5 * 1024 ** 3), '2.50 GB');
  assert.equal(state.formatBytes(15 * 1024 ** 2), '15.0 MB');
  assert.equal(state.formatBytes(null), '—');
  assert.equal(state.formatBytes(undefined), '—');
  assert.equal(state.formatBytes(-1), '—');
  assert.equal(state.formatBytes(Number.NaN), '—');
});

test('知识库列表模板和文案包含第三项空间占用', () => {
  const source = readFileSync(fileURLToPath(new URL('../views/knowledge-base/KBList.vue', import.meta.url)), 'utf8');
  assert.match(source, /mdi-harddisk/);
  assert.match(source, /t\('list\.space'\)/);
  assert.match(source, /formatBytes\(kb\.size_bytes\)/);
  assert.match(source, /t\('list\.spaceHint'\)/);
  const messages = JSON.parse(readFileSync(
    fileURLToPath(new URL('../i18n/locales/zh-CN/features/knowledge-base/index.json', import.meta.url)),
    'utf8',
  ));
  assert.equal(messages.list.space, '占用');
  assert.match(messages.list.spaceHint, /文档.*媒体.*索引版本/);
});
