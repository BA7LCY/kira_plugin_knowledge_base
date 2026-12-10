import test from 'node:test';
import assert from 'node:assert/strict';
import { configApi, knowledgeApi } from '../api.js';
import { pollUploadTask } from '../uploadPolling.js';

function fakeClock() {
  const pending = new Map();
  let seq = 0;
  return {
    setTimeout(fn, delay) { pending.set(++seq, { fn, delay }); return seq; },
    clearTimeout(id) { pending.delete(id); },
    delays() { return [...pending.values()].map(timer => timer.delay); },
    fire() {
      const first = pending.entries().next().value;
      assert.ok(first, '无可触发的计时器');
      const [id, { fn }] = first;
      pending.delete(id);
      return fn();
    },
  };
}

function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}

function supply(t, name, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
}

test('慢读取在结束前不启动下一次轮询，终态只交付一次', async () => {
  const clock = fakeClock();
  const wait = deferred();
  const states = [];
  let calls = 0;
  pollUploadTask(() => ++calls === 1 ? wait.promise : Promise.resolve({ status: 'completed' }), {
    onState: state => states.push(state.status), onLost: assert.fail,
  }, clock);
  assert.deepEqual(clock.delays(), [500]);
  const reading = clock.fire();
  assert.equal(calls, 1);
  assert.deepEqual(clock.delays(), [15_000]);
  wait.resolve({ status: 'processing' });
  await reading;
  assert.deepEqual(clock.delays(), [500]);
  await clock.fire();
  assert.equal(calls, 2);
  assert.deepEqual(states, ['processing', 'completed']);
  assert.deepEqual(clock.delays(), []);
});

test('切换或卸载停止读取，旧响应不能派发状态', async () => {
  const clock = fakeClock();
  const wait = deferred();
  let signal;
  const stop = pollUploadTask(input => { signal = input; return wait.promise; }, {
    onState: assert.fail, onLost: assert.fail,
  }, clock);
  const reading = clock.fire();
  stop();
  assert.equal(signal.aborted, true);
  wait.resolve({ status: 'completed' });
  await reading;
  assert.deepEqual(clock.delays(), []);
});

test('暂时失败退避，最多连续重试到第三次失败', async () => {
  const clock = fakeClock();
  const lost = [];
  let calls = 0;
  pollUploadTask(async () => {
    calls++;
    throw Object.assign(new Error('暂时不可用'), { status: 503 });
  }, { onState: assert.fail, onLost: error => lost.push(error) }, clock);
  await clock.fire();
  assert.deepEqual(clock.delays(), [1000]);
  await clock.fire();
  assert.deepEqual(clock.delays(), [2000]);
  await clock.fire();
  assert.equal(calls, 3);
  assert.deepEqual(clock.delays(), []);
  assert.deepEqual(lost.map(error => error.status), [503]);
});

test('失去权限和不存在的任务立即结束跟踪，坏形状也不会挂起', async () => {
  for (const status of [400, 401, 403, 404, undefined]) {
    const clock = fakeClock();
    const lost = [];
    pollUploadTask(async () => {
      if (status !== undefined) throw Object.assign(new Error('终态'), { status });
      return {};
    }, { onState: assert.fail, onLost: error => lost.push(error?.status) }, clock);
    await clock.fire();
    assert.deepEqual(lost, [status]);
    assert.deepEqual(clock.delays(), []);
  }
});

test('非 JSON 的 HTTP 错误保留状态，轮询请求携带 AbortSignal', async t => {
  supply(t, 'localStorage', { getItem() { return null; } });
  const signal = new AbortController().signal;
  supply(t, 'fetch', async (url, options) => {
    assert.ok(url.endsWith('/tasks/example'));
    assert.equal(options.signal, signal);
    return new Response('not JSON', { status: 401 });
  });
  await assert.rejects(knowledgeApi.task('example', signal), { status: 401, message: /重新登录 KiraAI/ });
});

test('原生会话形状校验，不展示缺失或非字符串的会话 ID', async t => {
  supply(t, 'localStorage', { getItem() { return null; } });
  let payload;
  supply(t, 'fetch', async () => new Response(JSON.stringify(payload)));
  payload = { sessions: null };
  await assert.rejects(configApi.sessions(), /未返回有效会话列表/);
  payload = { sessions: [null, { id: 42 }, { id: '' }, { id: 'one', title: '会话' }, { id: 'two', title: { unexpected: true } }] };
  assert.deepEqual(await configApi.sessions(), [
    { value: 'one', title: '会话 · one' }, { value: 'two', title: 'two' },
  ]);
});


test('待调度回执是非终态，仍继续读取同一任务', async () => {
  const clock = fakeClock(), seen = [];
  let calls = 0;
  pollUploadTask(async () => ({ status: ++calls === 1 ? 'pending' : 'completed' }), {
    onState: state => seen.push(state.status), onLost: assert.fail,
  }, clock);
  await clock.fire();
  assert.deepEqual(clock.delays(), [500]);
  await clock.fire();
  assert.deepEqual(seen, ['pending', 'completed']);
});

test('未响应取消的底层读取也不会无限占住任务跟踪', async () => {
  const clock = fakeClock(), wait = deferred(), lost = [];
  let signal;
  pollUploadTask(input => { signal = input; return wait.promise; }, {
    onState: assert.fail, onLost: error => lost.push(error?.name),
  }, clock);
  const reading = clock.fire();
  clock.fire();
  assert.equal(signal.aborted, true);
  assert.deepEqual(lost, ['TimeoutError']);
  assert.deepEqual(clock.delays(), []);
  wait.resolve({ status: 'completed' });
  await reading;
  assert.deepEqual(lost, ['TimeoutError']);
});
