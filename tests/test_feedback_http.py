from functools import partial
from types import SimpleNamespace as N

from fastapi.testclient import TestClient

from ..adapters.chat_feedback import FEEDBACK_TOOL
from .host_fixture import make_app
from .test_feedback_chat import event, part, provider_tools  # noqa: F401

PREFIX = "/api/plugin/kira_plugin_knowledge_base"
ORIGINAL = "型号识别为 IC-73OO；扫描校对词为 wrongscan。"
CORRECTED = "型号订正为 IC-7300；扫描校对词为 rightscan。"


async def seed(plugin):
    helper = await plugin.manager.create_kb("manuals", embedding_provider_id="embedding:demo:embedding")
    doc = await helper.upload_document("radio.md", None, "md", pre_chunked_text=[
        ORIGINAL, "设备登记编号与资料版本。", "规格以制造商手册为准。",
    ])
    chunks = await helper.get_chunks_by_doc_id(doc.doc_id)
    return helper, doc, next(row for row in chunks if row["content"] == ORIGINAL)


def call(client, method, path, **kwargs):
    response = client.request(method, PREFIX + path, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def chunk_path(kb, doc, chunk):
    return f"/knowledge-bases/{kb.kb_id}/documents/{doc.doc_id}/chunks/{chunk['chunk_id']}"


def test_chat_to_maintainer_review_and_manual_save(tmp_path, provider_tools):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc, chunk = client.portal.call(seed, plugin)
        path = chunk_path(helper.kb, doc, chunk)
        current = call(client, 'GET', path)
        initial = event(text="请核对型号 wrongscan")
        expected = client.portal.call(partial(plugin.manager.retrieve, initial.messages[0].message_str, ["manuals"]))
        original_tools = provider_tools()
        req = N(user_prompt=[], tool_choice="none", tool_set=original_tools)
        client.portal.call(plugin.attach_reference, initial, req)
        assert req.tool_set.get(FEEDBACK_TOOL) is not None and original_tools.tools == []
        assert "kb_sources" in [p.name for p in req.user_prompt]
        assert all(not p.persist for p in req.user_prompt)
        client.portal.call(plugin.bind_feedback_answer, initial, [part("Text", text="已发出型号识别的回答。")], N(ok=True, message_id="bot-1"))
        plugin.settings["chat_mode"] = "agent"
        same = event('followup', text="扫描件型号两个 O 错了", reply="bot-1")
        req = N(user_prompt=[], tool_set=original_tools, tool_choice="none")
        client.portal.call(plugin.attach_reference, same, req)
        tool = req.tool_set.get(FEEDBACK_TOOL)
        snapshot, = client.portal.call(plugin.feedback.store.recent_snapshots, same.sid, 'u')
        ordinal = next(i for i, item in enumerate(snapshot['sources'], 1) if item['chunk_id'] == chunk['chunk_id'])
        assert '已记录' in client.portal.call(partial(tool.execute, same, same.messages[0].message_str,
            True, snapshot['id'], source_index=ordinal, user_reported=True))
        listing = call(client, 'GET', '/feedback?status=pending')
        assert listing['total'] == 1
        ident = listing['items'][0]['id']
        before = call(client, 'GET', '/feedback/' + ident)
        assert before['snapshot']['sources'] == expected['results']
        assert before['snapshot']['limit'] == 5 and len(before['snapshot']['sources']) == 3
        assert before['snapshot']['answer'] == "已发出型号识别的回答。"
        assert before['source_index'] == ordinal
        assert call(client, 'GET', path) == current
        after_ticket = client.portal.call(partial(plugin.manager.retrieve, initial.messages[0].message_str, ["manuals"]))
        assert after_ticket == expected
        saved = call(client, 'PUT', path, json={
            'revision': current['revision'], 'text': CORRECTED, 'feedback_id': ident,
        })
        assert saved['content'] == CORRECTED and saved['revision'] != current['revision']
        assert saved['feedback_moved_to_retest']
        after = call(client, 'GET', '/feedback/' + ident)
        assert after['status'] == 'retest' and after['snapshot'] == before['snapshot']
        assert call(client, 'GET', '/feedback?status=pending')['total'] == 0
        assert call(client, 'GET', '/feedback?status=retest')['total'] == 1
        assert client.put(PREFIX + path, json={'revision': current['revision'], 'text': '旧编辑器不能覆盖'}).status_code == 409
        after_retrieve = client.portal.call(partial(plugin.manager.retrieve, 'rightscan', ['manuals']))
        assert after_retrieve['results'][0]['chunk_id'] == chunk['chunk_id']
        assert after_retrieve['results'][0]['content'] == CORRECTED
        closed = call(client, 'PUT', '/feedback/' + ident, json={'status': 'closed', 'decision': 'content_error', 'note': '复测已确认'})
        assert closed['status'] == 'closed' and closed['note'] == '复测已确认'
        assert client.post(PREFIX + '/feedback', json={'feedback': '网页不提供提单入口'}).status_code == 405
    with TestClient(make_app(tmp_path)) as client:
        assert call(client, 'GET', path)['content'] == CORRECTED
        assert call(client, 'GET', '/feedback/' + ident)['snapshot'] == before['snapshot']


def test_delete_selected_feedback_atomically_and_preserve_shared_evidence(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc, chunk = client.portal.call(seed, plugin)
        path = chunk_path(helper.kb, doc, chunk)
        original = call(client, 'GET', path)
        retrieve = partial(plugin.manager.retrieve, 'wrongscan', ['manuals'])
        hits = client.portal.call(retrieve)
        store = plugin.feedback.store
        snap = store.record_snapshot(
            sid='chat', speaker_id='fixture', event_id='initial', query='wrongscan',
            limit=5, sources=hits['results'],
        )
        a, b, keep = [store.submit_ticket(
            sid='chat', speaker_id='fixture', snapshot_id=snap, feedback=text, clear=True,
        )['id'] for text in ('选中甲', '选中乙', '未选工单')]
        remaining = call(client, 'GET', '/feedback/' + keep)
        assert remaining['snapshot']['sources'] == hits['results']

        def remove(ids):
            return client.request('DELETE', PREFIX + '/feedback', json={'ticket_ids': ids})

        for invalid in ([], [a, a], a, [a, None], [str(i) for i in range(101)]):
            assert remove(invalid).status_code == 400
        assert remove([a, '已被别处清除的编号']).status_code == 404
        assert call(client, 'GET', '/feedback?status=pending')['total'] == 3
        assert remove([a, b]).json() == {'status': 'ok', 'data': {'deleted_count': 2}}
        for ident in (a, b):
            assert client.get(PREFIX + '/feedback/' + ident).status_code == 404
        assert call(client, 'GET', '/feedback?status=pending')['counts']['pending'] == 1
        assert call(client, 'GET', '/feedback/' + keep) == remaining
        assert call(client, 'GET', path) == original
        assert client.portal.call(retrieve) == hits
    with TestClient(make_app(tmp_path)) as client:
        assert call(client, 'GET', '/feedback/' + keep) == remaining
        assert client.get(PREFIX + '/feedback/' + a).status_code == 404
