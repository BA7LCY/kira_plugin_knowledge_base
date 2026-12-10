import { test } from 'node:test';
import assert from 'node:assert/strict';
import { providerApi, configApi, knowledgeApi } from '../api.js';

// 模拟传输层，不替换被测的 raw 或页面适配器。
function api(t, handler) {
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const response = handler(url.split('/').pop(), init);
    return Response.json(response, { status: response.detail ? 400 : 200 });
  });
}
Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: () => null } });

test('两个下拉框按类型分组，显示名称，提交精确的模型引用', async t => {
  const embedding = { id: 'embedding:vendor-a:shared', name: '供应商 A / 文本嵌入' };
  const alternative = { id: 'embedding:vendor-b:shared', name: '供应商 B / 文本嵌入' };
  const rerank = { id: 'rerank:vendor-a:rank:v2', name: '供应商 A / 重排' };
  const llm = { id: 'llm:vendor-a:dialog', name: '对话模型' };
  api(t, (path, init) => {
    if (path === 'models') return { status: 'ok', data: { embedding: [embedding, alternative], rerank: [rerank], llm: [llm], defaults: {} } };
    assert.equal(path, 'knowledge-bases');
    assert.deepEqual(JSON.parse(init.body), { kb_name: '样例', embedding_provider_id: alternative.id, rerank_provider_id: rerank.id });
    return { status: 'ok', data: { kb_id: 'example' } };
  });
  const { data: { data: rows } } = await providerApi.listByProviderType('embedding,rerank');
  assert.deepEqual(rows, [{ ...embedding, provider_type: 'embedding' }, { ...alternative, provider_type: 'embedding' }, { ...rerank, provider_type: 'rerank' }]);
  await knowledgeApi.create({ kb_name: '样例', embedding_provider_id: rows[1].id, rerank_provider_id: rows[2].id });
  assert.deepEqual((await providerApi.listByProviderType('chat_completion')).data.data, [{ ...llm, provider_type: 'chat_completion' }]);
});

test('无已配置模型是一份成功的空列表', async t => {
  api(t, () => ({ status: 'ok', data: { embedding: [], rerank: [], llm: [], defaults: {} } }));
  assert.deepEqual((await providerApi.listByProviderType('embedding,rerank')).data.data, []);
});

test('模型请求失败不能伪装成没有模型', async t => {
  api(t, () => ({ detail: '模型列表暂不可用' }));
  await assert.rejects(providerApi.listByProviderType('embedding,rerank'), /模型列表暂不可用/);
});

test('文档分块翻页使用页面传入的 document_id', async t => {
  const requests=[];
  t.mock.method(globalThis, 'fetch', async url => { requests.push(new URL(url,'https://example.invalid').searchParams); return Response.json({status:'ok',data:{items:[]}}); });
  for(const page of [1,2]) await knowledgeApi.chunks('kb',{document_id:'doc/&A',page,page_size:10});
  assert.deepEqual(requests.map(q=>[q.get('document_id'),q.get('page'),q.get('page_size')]),[['doc/&A','1','10'],['doc/&A','2','10']]);
});

test('服务器返回非 JSON 的 500 时，不再误报 KiraAI 离线', async t => {
  t.mock.method(globalThis, 'fetch', async () => new Response('Internal Server Error', { status: 500 }));
  await assert.rejects(configApi.get(), /HTTP 500/);
});

test('使用同一传输层的配置读取及保存也只解包一次', async t => {
  api(t, () => ({ status: 'ok', data: { tavily_configured: true } }));
  for (const response of [await configApi.get(), await configApi.update({}), await configApi.tavily(['example'], 'append')]) {
    assert.deepEqual(response.data, { status: 'ok', data: { tavily_configured: true } });
  }
});
