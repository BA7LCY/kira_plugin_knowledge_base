import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vue from '@vitejs/plugin-vue';
import { createServer } from 'vite';
import { createRenderer, h, nextTick, ssrContextKey } from 'vue';

let vite, BackupRestore;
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
  BackupRestore = (await vite.ssrLoadModule('/components/BackupRestore.vue')).default;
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
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: { getItem: key => key === 'jwt_token' ? 'token-1' : null },
  });
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, 'localStorage', descriptor);
    else delete globalThis.localStorage;
  });
  const prefix = '/api/plugin/kira_plugin_knowledge_base';
  t.mock.method(globalThis, 'fetch', (url, options = {}) => {
    const parsed = new URL(url, 'http://fixture.invalid');
    const pathname = parsed.pathname;
    assert.ok(pathname.startsWith(prefix));
    const isSigned = pathname.includes('/download-signed');
    if (isSigned) assert.equal(options.headers?.Authorization, undefined);
    else assert.equal(options.headers?.Authorization, 'Bearer token-1');
    return Promise.resolve(respond(pathname.slice(prefix.length) + parsed.search, options));
  });
}
const ok = data => Response.json({ status: 'ok', data });
async function flush() {
  await nextTick();
  await new Promise(done => setImmediate(done));
}
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};
const abortable = signal => new Promise((resolve, reject) => {
  if (signal?.aborted) {
    reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
    return;
  }
  signal?.addEventListener('abort', () => reject(Object.assign(new Error('Aborted'), { name: 'AbortError' })), { once: true });
});

const backup = (overrides = {}) => ({
  name: 'old.zip',
  size: 2048,
  modified_at: '2026-12-26T10:00:00Z',
  valid: true,
  scope: 'full',
  created_at: '2026-12-26T10:00:00Z',
  automatic: false,
  feedback: true,
  libraries: [
    { kb_id: 'kb1', kb_name: '手册' },
    { kb_id: 'kbB', kb_name: '资料 B' },
  ],
  path: 'D:\\backups\\old.zip',
  ...overrides,
});
const listing = (items = [backup()]) => ok({
  items,
  maintenance: false,
  maintenance_message: null,
  max_upload_bytes: null,
  backups_dir: 'D:\\backups',
  upload_chunk_bytes: 4 * 1024 * 1024,
  upload_ttl_seconds: 7 * 24 * 60 * 60,
  max_backup_files: 200000,
});
const knowledgeBases = () => ok({ items: [{ kb_id: 'kb1', kb_name: '手册' }], total: 1 });
const ticket = (overrides = {}) => ({
  name: 'old.zip',
  path: '/backups/old.zip/download-signed?exp=1&sig=abc',
  exp: 1,
  expires_at: '2026-12-26T10:10:00Z',
  ttl_seconds: 600,
  size: 2048,
  ...overrides,
});
function fakeAnchor(t) {
  const clicks = [];
  const link = {
    href: '',
    download: '',
    rel: '',
    click() { clicks.push({ href: this.href, download: this.download }); },
    remove() {},
  };
  const documentDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: { createElement: () => link, body: { appendChild() {} } },
  });
  const createObjectURL = URL.createObjectURL;
  const revokeObjectURL = URL.revokeObjectURL;
  URL.createObjectURL = () => 'blob:backup';
  URL.revokeObjectURL = () => {};
  t.after(() => {
    if (documentDescriptor) Object.defineProperty(globalThis, 'document', documentDescriptor);
    else delete globalThis.document;
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
  });
  return { link, clicks };
}

test('备份与恢复：列表、创建、分块上传、下载和删除', { timeout: 10_000 }, async t => {
  let backups = [backup()];
  const writes = [];
  let received = 0;
  fakeApi(t, (path, options = {}) => {
    const { method = 'GET', body } = options;
    if (method === 'GET' && path === '/backups') return listing(backups);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return knowledgeBases();
    if (method === 'POST' && path === '/backups') {
      const payload = JSON.parse(body);
      writes.push({ kind: 'create', payload });
      const created = backup({
        name: 'library-kb1.zip',
        scope: 'library',
        feedback: false,
        path: 'D:\\backups\\library-kb1.zip',
        libraries: [{ kb_id: 'kb1', kb_name: '手册' }],
      });
      backups = [created, ...backups];
      return ok(created);
    }
    if (method === 'POST' && path === '/backups/uploads') {
      const payload = JSON.parse(body);
      writes.push({ kind: 'upload-start', payload });
      assert.equal(payload.name, 'upload.zip');
      assert.equal(payload.size, 9);
      assert.equal(typeof payload.fingerprint, 'string');
      return ok({
        id: 'up1', name: 'upload.zip', size: 9, fingerprint: payload.fingerprint,
        chunk_size: 4, total_chunks: 3, received_chunks: 0, received_bytes: 0,
        next_chunk: 0, state: 'uploading', reused: false,
      });
    }
    if (method === 'PUT' && path === '/backups/uploads/up1/chunks/0') {
      assert.equal(options.headers['Content-Type'], 'application/octet-stream');
      assert.ok(body instanceof Blob);
      writes.push({ kind: 'upload-chunk' });
      received = 1;
      return ok({
        id: 'up1', name: 'upload.zip', size: 9, fingerprint: 'fp',
        chunk_size: 4, total_chunks: 3, received_chunks: received, received_bytes: 4,
        next_chunk: 1, state: 'uploading', reused: false,
      });
    }
    if (method === 'PUT' && path === '/backups/uploads/up1/chunks/1') {
      received = 2;
      return ok({
        id: 'up1', name: 'upload.zip', size: 9, fingerprint: 'fp',
        chunk_size: 4, total_chunks: 3, received_chunks: received, received_bytes: 8,
        next_chunk: 2, state: 'uploading', reused: false,
      });
    }
    if (method === 'PUT' && path === '/backups/uploads/up1/chunks/2') {
      received = 3;
      return ok({
        id: 'up1', name: 'upload.zip', size: 9, fingerprint: 'fp',
        chunk_size: 4, total_chunks: 3, received_chunks: received, received_bytes: 9,
        next_chunk: 3, state: 'uploading', reused: false,
      });
    }
    if (method === 'POST' && path === '/backups/uploads/up1/complete') {
      writes.push({ kind: 'upload-complete' });
      const imported = backup({ name: 'imported.zip', scope: 'library', feedback: false, path: 'D:\\backups\\imported.zip' });
      backups = [imported, ...backups];
      return ok({
        backup: { name: 'imported.zip', path: 'D:\\backups\\imported.zip' },
        uploaded: true,
        valid: true,
        fast: true,
        warnings: ['上传完成仅执行快速校验：索引内容与媒体文件深度校验将在恢复预检时进行。'],
      });
    }
    if (method === 'POST' && path === '/backups/old.zip/download-link') {
      writes.push({ kind: 'download-link' });
      return ok(ticket());
    }
    if (method === 'GET' && path.startsWith('/backups/old.zip/download-signed?')) {
      assert.equal(options.headers.Range, 'bytes=0-0');
      writes.push({ kind: 'download-probe' });
      return new Response(null, { status: 206, headers: { 'Content-Range': 'bytes 0-0/2048', ETag: '"v1"' } });
    }
    if (method === 'DELETE' && path === '/backups/old.zip') {
      writes.push({ kind: 'delete' });
      backups = backups.filter(item => item.name !== 'old.zip');
      return ok({ name: 'old.zip', deleted: true });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  assert.equal(state.items.value.length, 1);
  assert.equal(state.libraries.value.length, 1);
  assert.equal(state.maxUploadBytes.value, 0);
  assert.equal(state.backupsDir.value, 'D:\\backups');
  assert.equal(state.uploadChunkBytes.value, 4 * 1024 * 1024);

  state.scope.value = 'library';
  state.scopeKb.value = 'kb1';
  await state.createBackup();
  await flush();
  assert.deepEqual(writes.find(item => item.kind === 'create').payload, {
    scope: 'library',
    kb_id: 'kb1',
  });
  assert.match(state.message.value, /已创建备份：library-kb1\.zip/);
  assert.match(state.message.value, /服务端路径：D:\\backups\\library-kb1\.zip/);
  assert.equal(state.items.value[0].name, 'library-kb1.zip');

  state.uploadFile.value = new File(['zip-bytes'], 'upload.zip', { type: 'application/zip' });
  await state.uploadBackup();
  await flush();
  assert.ok(writes.some(item => item.kind === 'upload-start'));
  assert.ok(writes.some(item => item.kind === 'upload-chunk'));
  assert.ok(writes.some(item => item.kind === 'upload-complete'));
  assert.match(state.message.value, /已上传并保存备份：imported\.zip/);
  assert.match(state.message.value, /服务端路径：D:\\backups\\imported\.zip/);
  assert.deepEqual(state.noticeWarnings.value, ['上传完成仅执行快速校验：索引内容与媒体文件深度校验将在恢复预检时进行。']);
  assert.equal(state.uploadFile.value, null);
  assert.equal(state.uploadState.value, null);

  const { link, clicks } = fakeAnchor(t);
  await state.download(state.items.value.find(item => item.name === 'old.zip'));
  await flush();
  assert.ok(writes.some(item => item.kind === 'download-link'));
  assert.ok(writes.some(item => item.kind === 'download-probe'));
  assert.equal(clicks.length, 1);
  assert.equal(link.download, 'old.zip');
  assert.ok(link.href.includes('/backups/old.zip/download-signed?'));
  assert.match(state.message.value, /已交给浏览器下载/);

  state.deleteTarget.value = state.items.value.find(item => item.name === 'old.zip');
  await state.removeBackup();
  await flush();
  assert.ok(writes.some(item => item.kind === 'delete'));
  assert.match(state.message.value, /已删除备份：old\.zip/);
  assert.ok(!state.items.value.some(item => item.name === 'old.zip'));
});

test('备份与恢复：预检失败、冲突选择、恢复成功并刷新', { timeout: 10_000 }, async t => {
  const writes = [];
  const current = [{ kb_id: 'kbB', kb_name: '现有 B' }];
  let updated = 0;
  fakeApi(t, (path, { method, body }) => {
    if (method === 'GET' && path === '/backups') return listing([backup({ name: 'full.zip' })]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') {
      return ok({ items: current, total: current.length });
    }
    if (method === 'POST' && path === '/backups/full.zip/preflight') {
      const payload = JSON.parse(body);
      writes.push({ kind: 'preflight', payload });
      if (payload.mode === 'full') {
        return ok({
          valid: false,
          errors: ['备份中的文档数据库完整性检查未通过。'],
          warnings: [],
          backup: { name: 'full.zip' },
          plan: null,
        });
      }
      assert.equal(payload.kb_id, 'kbB');
      if (payload.conflict === 'overwrite') {
        return ok({
          valid: true,
          errors: [],
          warnings: ['知识库「资料 B」的嵌入模型指纹与备份索引不一致，恢复后可能需要重建索引。'],
          backup: { name: 'full.zip' },
          plan: {
            mode: 'library', kb_id: 'kbB', conflict: 'overwrite',
            source_kb_id: 'kbB', target_kb_id: 'kbB', target_kb_name: '现有 B',
          },
        });
      }
      return ok({
        valid: true, errors: [], warnings: [], backup: { name: 'full.zip' },
        plan: {
          mode: 'library', kb_id: 'kbB', conflict: 'new',
          source_kb_id: 'kbB', target_kb_id: 'new-id', target_kb_name: '资料 B（恢复）',
        },
      });
    }
    if (method === 'POST' && path === '/backups/full.zip/restore') {
      const payload = JSON.parse(body);
      writes.push({ kind: 'restore', payload });
      current.push({ kb_id: 'new-id', kb_name: '资料 B（恢复）' });
      return ok({
        restored: true,
        plan: { mode: 'library', kb_id: 'kbB', conflict: 'new', target_kb_id: 'new-id', target_kb_name: '资料 B（恢复）' },
        safety_backup: 'auto-before-restore-20261226.zip',
        warnings: ['备份中的重排模型当前不可用，恢复后需重新配置。'],
        backup: { name: 'full.zip' },
      });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({
    modelValue: true,
    onUpdated: () => { updated += 1; },
  }));
  await flush();
  state.openRestore(state.items.value[0]);
  assert.equal(state.plan.value.mode, 'full');
  assert.equal(state.planValid.value, true);

  await state.runPreflight();
  await flush();
  assert.equal(state.report.value.valid, false);
  assert.match(state.planError.value, /预检未通过/);
  assert.deepEqual(writes.at(-1).payload, { mode: 'full' });

  state.plan.value = { mode: 'library', kb_id: 'kbB', conflict: 'overwrite' };
  assert.equal(state.report.value, null);
  assert.equal(state.conflictKb.value.kb_name, '现有 B');
  assert.equal(state.planValid.value, true);
  await state.runPreflight();
  await flush();
  assert.equal(state.report.value.valid, true);
  assert.equal(state.report.value.plan.target_kb_name, '现有 B');
  assert.deepEqual(writes.at(-1).payload, { mode: 'library', kb_id: 'kbB', conflict: 'overwrite' });

  state.plan.value = { mode: 'library', kb_id: 'kbB', conflict: 'new' };
  assert.equal(state.report.value, null);
  await state.runPreflight();
  await flush();
  assert.equal(state.report.value.plan.target_kb_name, '资料 B（恢复）');

  await state.runRestore();
  await flush();
  assert.equal(writes.at(-1).kind, 'restore');
  assert.deepEqual(writes.at(-1).payload, { mode: 'library', kb_id: 'kbB', conflict: 'new' });
  assert.equal(state.restoreResult.value.safety_backup, 'auto-before-restore-20261226.zip');
  assert.equal(state.restoreResult.value.warnings.length, 1);
  assert.equal(updated, 1);
  assert.equal(state.libraries.value.length, 2);
});

test('备份与恢复：操作进行中显示进度状态', { timeout: 10_000 }, async t => {
  let resolveCreate;
  const pending = new Promise(resolve => { resolveCreate = resolve; });
  fakeApi(t, (path, { method }) => {
    if (method === 'GET' && path === '/backups') return listing([]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') {
      return ok({ items: [], total: 0 });
    }
    if (method === 'POST' && path === '/backups') return pending;
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  const running = state.createBackup();
  await flush();
  assert.equal(state.busy.value, 'create');
  assert.match(state.busyText.value, /正在创建备份/);
  resolveCreate(ok(backup({ name: 'new.zip' })));
  await running;
  await flush();
  assert.equal(state.busy.value, '');
  assert.match(state.message.value, /已创建备份：new\.zip/);
});

test('备份与恢复：分块上传可暂停并从下一缺失分块续传', { timeout: 10_000 }, async t => {
  let starts = 0;
  let received = 0;
  let chunkStarted;
  const chunkReady = new Promise(resolve => { chunkStarted = resolve; });
  fakeApi(t, (path, options = {}) => {
    const { method = 'GET', body } = options;
    if (method === 'GET' && path === '/backups') return listing([]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return ok({ items: [], total: 0 });
    if (method === 'POST' && path === '/backups/uploads') {
      const payload = JSON.parse(body);
      starts += 1;
      assert.equal(payload.size, 8);
      return ok({
        id: 'up2', name: 'paused.zip', size: 8, fingerprint: payload.fingerprint,
        chunk_size: 4, total_chunks: 2, received_chunks: received,
        received_bytes: received * 4, next_chunk: received, state: 'uploading', reused: starts > 1,
      });
    }
    if (method === 'PUT' && path === '/backups/uploads/up2/chunks/0') {
      chunkStarted();
      return abortable(options.signal);
    }
    if (method === 'PUT' && path === '/backups/uploads/up2/chunks/1') {
      assert.ok(body instanceof Blob);
      received = 2;
      return ok({
        id: 'up2', name: 'paused.zip', size: 8, fingerprint: 'fp',
        chunk_size: 4, total_chunks: 2, received_chunks: 2, received_bytes: 8,
        next_chunk: 2, state: 'uploading', reused: false,
      });
    }
    if (method === 'POST' && path === '/backups/uploads/up2/complete') {
      return ok({ backup: { name: 'paused.zip', path: 'D:\\backups\\paused.zip' }, uploaded: true, warnings: [] });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  state.uploadFile.value = new File(['12345678'], 'paused.zip', { type: 'application/zip' });
  const running = state.uploadBackup();
  await chunkReady;
  assert.equal(state.busy.value, 'upload');
  assert.equal(state.uploadState.value.status, 'uploading');
  state.pauseUpload();
  await running;
  await flush();
  assert.equal(state.busy.value, '');
  assert.equal(state.uploadState.value.status, 'paused');
  assert.equal(state.uploadActionLabel.value, '继续上传');
  assert.match(state.uploadStatusText.value, /上传已暂停/);

  received = 1;
  await state.uploadBackup();
  await flush();
  assert.equal(starts, 2);
  assert.equal(state.uploadState.value, null);
  assert.match(state.message.value, /已上传并保存备份：paused\.zip/);
});

test('备份与恢复：分块上传失败可重试，暂停后可取消', { timeout: 10_000 }, async t => {
  let attempts = 0;
  const writes = [];
  let pendingStarted;
  let pendingReady = new Promise(resolve => { pendingStarted = resolve; });
  fakeApi(t, (path, options = {}) => {
    const { method = 'GET', body } = options;
    if (method === 'GET' && path === '/backups') return listing([]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return ok({ items: [], total: 0 });
    if (method === 'POST' && path === '/backups/uploads') {
      const payload = JSON.parse(body);
      writes.push({ kind: 'start', payload });
      if (payload.name === 'retry.zip') {
        return ok({
          id: 'up3', name: 'retry.zip', size: 4, fingerprint: payload.fingerprint,
          chunk_size: 4, total_chunks: 1, received_chunks: 0, received_bytes: 0,
          next_chunk: 0, state: 'uploading', reused: false,
        });
      }
      return ok({
        id: 'up4', name: 'cancel.zip', size: 4, fingerprint: payload.fingerprint,
        chunk_size: 4, total_chunks: 1, received_chunks: 0, received_bytes: 0,
        next_chunk: 0, state: 'uploading', reused: false,
      });
    }
    if (method === 'PUT' && path === '/backups/uploads/up3/chunks/0') {
      attempts += 1;
      if (attempts === 1) return Response.json({ detail: '网络错误，请重试。' }, { status: 500 });
      return ok({
        id: 'up3', name: 'retry.zip', size: 4, fingerprint: 'fp',
        chunk_size: 4, total_chunks: 1, received_chunks: 1, received_bytes: 4,
        next_chunk: 1, state: 'uploading', reused: false,
      });
    }
    if (method === 'POST' && path === '/backups/uploads/up3/complete') {
      return ok({ backup: { name: 'retry.zip', path: 'D:\\backups\\retry.zip' }, uploaded: true, warnings: [] });
    }
    if (method === 'PUT' && path === '/backups/uploads/up4/chunks/0') {
      pendingStarted();
      return abortable(options.signal);
    }
    if (method === 'DELETE' && path === '/backups/uploads/up4') {
      writes.push({ kind: 'abort' });
      return ok({ id: 'up4', deleted: true });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  state.uploadFile.value = new File(['abcd'], 'retry.zip', { type: 'application/zip' });
  await state.uploadBackup();
  await flush();
  assert.equal(state.busy.value, '');
  assert.equal(state.uploadState.value.status, 'error');
  assert.match(state.uploadState.value.error, /网络错误/);
  await state.uploadBackup();
  await flush();
  assert.equal(attempts, 2);
  assert.equal(state.uploadState.value, null);
  assert.match(state.message.value, /已上传并保存备份：retry\.zip/);

  state.uploadFile.value = new File(['wxyz'], 'cancel.zip', { type: 'application/zip' });
  const running = state.uploadBackup();
  await pendingReady;
  state.pauseUpload();
  await running;
  await flush();
  assert.equal(state.uploadState.value.status, 'paused');
  await state.cancelUpload();
  await flush();
  assert.ok(writes.some(item => item.kind === 'abort'));
  assert.equal(state.uploadState.value, null);
  assert.equal(state.uploadFile.value, null);
});

test('备份与恢复：分块下载写入文件、暂停后可续传', { timeout: 10_000 }, async t => {
  const all = new Uint8Array([0, 1, 2, 3, 4, 5, 6, 7]);
  let written = new Uint8Array(0);
  let pickerCalls = 0;
  let secondStarted;
  let secondReady = new Promise(resolve => { secondStarted = resolve; });
  let secondAttempts = 0;
  const handle = {
    async queryPermission() { return 'granted'; },
    async createWritable() {
      return {
        async write({ position, data }) {
          const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
          const end = position + bytes.length;
          if (written.length < end) {
            const next = new Uint8Array(end);
            next.set(written);
            written = next;
          }
          written.set(bytes, position);
        },
        async close() {},
      };
    },
  };
  const pickerDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'showSaveFilePicker');
  Object.defineProperty(globalThis, 'showSaveFilePicker', {
    configurable: true,
    value: async () => { pickerCalls += 1; return handle; },
  });
  t.after(() => {
    if (pickerDescriptor) Object.defineProperty(globalThis, 'showSaveFilePicker', pickerDescriptor);
    else delete globalThis.showSaveFilePicker;
  });
  fakeApi(t, (path, options = {}) => {
    const { method = 'GET' } = options;
    if (method === 'GET' && path === '/backups') {
      return listing([backup({ name: 'range.zip', size: 8, path: 'D:\\backups\\range.zip' })]);
    }
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return ok({ items: [], total: 0 });
    if (method === 'GET' && path === '/backups/range.zip/download') {
      const range = options.headers.Range;
      if (range === 'bytes=0-3') {
        return new Response(all.slice(0, 4), {
          status: 206,
          headers: { 'Content-Range': 'bytes 0-3/8', ETag: '"v1"' },
        });
      }
      if (range === 'bytes=4-7') {
        secondAttempts += 1;
        if (secondAttempts === 1) {
          secondStarted();
          return abortable(options.signal);
        }
        return new Response(all.slice(4), {
          status: 206,
          headers: { 'Content-Range': 'bytes 4-7/8', ETag: '"v1"' },
        });
      }
      assert.fail('未预期 Range: ' + range);
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });

  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  state.uploadChunkBytes.value = 4;
  const item = state.items.value[0];
  const running = state.download(item);
  await secondReady;
  assert.equal(state.downloadState.value.status, 'downloading');
  assert.equal(state.downloadState.value.offset, 4);
  assert.equal(state.downloadPercent.value, 50);
  state.pauseDownload();
  await running;
  await flush();
  assert.equal(state.downloadState.value.status, 'paused');
  assert.equal(state.busy.value, '');
  assert.deepEqual([...written], [0, 1, 2, 3]);

  await state.resumeDownload();
  await flush();
  assert.equal(pickerCalls, 1);
  assert.equal(state.downloadState.value, null);
  assert.deepEqual([...written], [0, 1, 2, 3, 4, 5, 6, 7]);
  assert.match(state.message.value, /下载完成：range\.zip/);
});

test('备份与恢复：无 Cookie 时回退为带登录信息的整文件下载', { timeout: 10_000 }, async t => {
  const writes = [];
  fakeApi(t, (path, options = {}) => {
    const { method = 'GET' } = options;
    if (method === 'GET' && path === '/backups') return listing([backup()]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return ok({ items: [], total: 0 });
    if (method === 'POST' && path === '/backups/old.zip/download-link') return ok(ticket());
    if (method === 'GET' && path.startsWith('/backups/old.zip/download-signed?')) {
      return Response.json({ detail: '未登录' }, { status: 401 });
    }
    if (method === 'GET' && path === '/backups/old.zip/download') {
      writes.push({ kind: 'download' });
      return new Response(new Blob(['PK']), { status: 200, headers: { 'Content-Type': 'application/zip' } });
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const { link, clicks } = fakeAnchor(t);
  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  await state.download(state.items.value[0]);
  await flush();
  assert.ok(writes.some(item => item.kind === 'download'));
  assert.deepEqual(clicks, [{ href: 'blob:backup', download: 'old.zip' }]);
  assert.equal(link.href, 'blob:backup');
  assert.ok(state.noticeWarnings.value.some(item => item.includes('回退')));
  assert.match(state.message.value, /已下载备份：old\.zip/);
});

test('备份与恢复：签名链接与请求头复制', { timeout: 10_000 }, async t => {
  const clipboard = [];
  const navigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { clipboard: { writeText: async text => { clipboard.push(text); } } },
  });
  t.after(() => {
    if (navigatorDescriptor) Object.defineProperty(globalThis, 'navigator', navigatorDescriptor);
    else delete globalThis.navigator;
  });
  let linkFailure = false;
  fakeApi(t, (path, { method }) => {
    if (method === 'GET' && path === '/backups') return listing([backup()]);
    if (method === 'GET' && path === '/knowledge-bases?page=1&page_size=1000') return ok({ items: [], total: 0 });
    if (method === 'POST' && path === '/backups/old.zip/download-link') {
      if (linkFailure) return Response.json({ detail: '签名下载链接已过期，请重新生成。' }, { status: 403 });
      return ok(ticket());
    }
    assert.fail('未预期请求: ' + method + ' ' + path);
  });
  const state = mount(t, BackupRestore, () => ({ modelValue: true }));
  await flush();
  await state.openLinks(state.items.value[0]);
  assert.equal(state.linkInfo.value.ttl_seconds, 600);
  assert.ok(state.signedLinkUrl.value.endsWith('/api/plugin/kira_plugin_knowledge_base/backups/old.zip/download-signed?exp=1&sig=abc'));
  assert.ok(state.directLinkUrl.value.endsWith('/api/plugin/kira_plugin_knowledge_base/backups/old.zip/download'));
  await state.copyText(state.signedLinkUrl.value, '已复制签名直链。');
  assert.equal(clipboard.at(-1), state.signedLinkUrl.value);
  assert.equal(state.copyNotice.value, '已复制签名直链。');
  await state.copyAuthHeader();
  assert.equal(clipboard.at(-1), 'Authorization: Bearer token-1');
  assert.match(state.copyNotice.value, /已复制 Authorization 请求头/);
  assert.ok(!state.copyNotice.value.includes('token-1'));
  linkFailure = true;
  await state.openLinks(state.items.value[0]);
  await flush();
  assert.match(state.linkError.value, /已过期/);
});
