// 轻量适配：请求 KiraAI 插件 API，返回 axios 风格 { data } 结构，便于沿用上游页面代码。
const base = "/api/plugin/kira_plugin_knowledge_base";
async function requestJson(url, method = "GET", body, signal) {
  const h = {};
  const token = localStorage.getItem("jwt_token");
  if (token) h.Authorization = "Bearer " + token;
  let payload = body;
  if (body && !(body instanceof FormData)) {
    h["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const resp = await fetch(url, { method, headers: h, credentials: "same-origin", body: payload, signal });
  let value;
  try { value = await resp.json(); } catch {
    const message = resp.status === 401 || resp.status === 403
      ? `登录状态无效或无权访问（HTTP ${resp.status}），请重新登录 KiraAI。`
      : `插件接口未返回有效数据（HTTP ${resp.status}），请重试或查看 KiraAI 日志。`;
    throw Object.assign(new Error(message), { status: resp.status });
  }
  if (!resp.ok) {
    const error = new Error(typeof value?.detail === 'string' ? value.detail : '请求失败（HTTP ' + resp.status + '）。');
    error.status = resp.status;
    throw error;
  }
  return value;
}
export async function raw(path, method = 'GET', body, signal) {
  const value = await requestJson(base + path, method, body, signal);
  if (value && value.status === "ok") return value.data;
  if (value && value.detail) throw new Error(value.detail);
  throw new Error(value?.message || "请求未成功，请刷新后重试。");
}
// raw 已处理插件响应；这里仅适配原页面使用的返回结构。
const pageResponse = (data) => ({ data: { status: "ok", data } });
export const knowledgeApi = {
  list: (params) => raw("/knowledge-bases?page=" + (params.page || 1) + "&page_size=" + (params.page_size || 20) + (params.refresh_stats ? "&refresh_stats=1" : ""), "GET").then(pageResponse),
  get: (id) => raw("/knowledge-bases/" + encodeURIComponent(id)).then(pageResponse),
  create: (body) => raw("/knowledge-bases", "POST", body).then(pageResponse),
  update: (id, body) => raw("/knowledge-bases/" + encodeURIComponent(id), "PUT", body).then(pageResponse),
  delete: (id) => raw("/knowledge-bases/" + encodeURIComponent(id), "DELETE").then(pageResponse),
  documents: (id, params) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/documents?page=" + (params.page || 1) + "&page_size=" + (params.page_size || 100) + (params.search ? "&search=" + encodeURIComponent(params.search) : "")).then(pageResponse),
  document: (id, docId) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/documents/" + encodeURIComponent(docId)).then(pageResponse),
  uploadDocument: (id, formData) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/documents", "POST", formData).then(pageResponse),
  importDocumentFromUrl: (id, payload) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/documents/import-url", "POST", payload).then(pageResponse),
  task: (taskId, signal) => raw("/knowledge-bases/tasks/" + encodeURIComponent(taskId), "GET", undefined, signal).then(pageResponse),
  deleteDocument: (id, docId) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/documents/" + encodeURIComponent(docId), "DELETE").then(pageResponse),
  chunks: (id, params) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/chunks?document_id=" + encodeURIComponent(params.document_id) + "&page=" + (params.page || 1) + "&page_size=" + (params.page_size || 100) + (params.search ? "&search=" + encodeURIComponent(params.search) : "")).then(pageResponse),
  deleteChunk: (id, chunkId, docId) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/chunks/" + encodeURIComponent(chunkId) + "?document_id=" + encodeURIComponent(docId), "DELETE").then(pageResponse),
  retrieve: (id, body) => raw("/knowledge-bases/" + encodeURIComponent(id) + "/retrieve", "POST", body).then(pageResponse),
};
export const providerApi = {
  listByProviderType: async (types) => {
    const catalog = await raw("/models");
    const rows = types.split(",").flatMap((kind) =>
      (catalog[kind === "chat_completion" ? "llm" : kind] || []).map((model) => ({ id: model.id, name: model.name, provider_type: kind }))
    );
    return pageResponse(rows);
  },
  listByProviderTypeAll: (types) => providerApi.listByProviderType(types),
};
export const configApi = {
  sessions: async () => {
    const payload = await requestJson('/api/sessions');
    if (!Array.isArray(payload?.sessions)) throw new Error('KiraAI 未返回有效会话列表，请刷新后重试。');
    return payload.sessions
      .filter(s => typeof s?.id === 'string' && s.id)
      .map(s => ({ value: s.id, title: typeof s.title === 'string' && s.title ? s.title + ' · ' + s.id : s.id }));
  },
  get: () => raw("/config").then(pageResponse),
  update: (config) => raw("/config", "PUT", config).then(pageResponse),
  tavily: (keys, mode) => raw("/tavily-key", "PUT", { keys, mode }).then(pageResponse),
};
