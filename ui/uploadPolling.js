// 停止跟踪只终止进度读取，不撤销已接纳的后台任务。
export function pollUploadTask(read, { onState, onLost }, clock = globalThis) {
  let active = true;
  let next = null;
  let deadline = null;
  let request = null;
  let failures = 0;

  function stop() {
    if (!active) return;
    active = false;
    if (next !== null) clock.clearTimeout(next);
    if (deadline !== null) clock.clearTimeout(deadline);
    request?.abort();
  }

  async function tick() {
    next = null;
    if (!active) return;
    const controller = new AbortController();
    request = controller;
    deadline = clock.setTimeout(() => {
      if (!active) return;
      // 先停止本地跟踪；即使传输不响应取消，也不重叠读取或处理迟到响应。
      stop();
      onLost(Object.assign(new Error('读取任务进度超时。'), { name: 'TimeoutError' }));
    }, 15_000);
    let state;
    try {
      state = await read(request.signal);
    } catch (error) {
      if (!active) return;
      if ([400, 401, 403, 404].includes(error?.status) || ++failures >= 3) {
        stop();
        onLost(error);
      } else {
        next = clock.setTimeout(tick, 500 * 2 ** failures);
      }
      return;
    } finally {
      clock.clearTimeout(deadline);
      deadline = null;
      request = null;
    }
    if (!active) return;
    const status = state?.status;
    const ongoing = status === 'pending' || status === 'processing';
    if (!ongoing && status !== 'completed' && status !== 'failed') {
      stop();
      onLost();
      return;
    }
    failures = 0;
    if (!ongoing) stop();
    onState(state);
    if (active) next = clock.setTimeout(tick, 500);
  }

  next = clock.setTimeout(tick, 500);
  return stop;
}
