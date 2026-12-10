from pathlib import Path

import faiss
import numpy as np
import pytest
from fastapi.testclient import TestClient

from ..engine.db.vec_db.faiss_impl.chunk_edit import _vector_at, _with_vector, body_hash
from ..engine.db.vec_db.faiss_impl.document_storage import PendingChunkEdit
from .host_fixture import make_app
from .test_feedback_http import CORRECTED, ORIGINAL, PREFIX, call, chunk_path, seed


async def sparse(vec, term):
    return await vec.document_storage.search_sparse([term], limit=10)


async def state(helper, ident):
    vec = await helper._ensure_vec_db()
    row = await vec.document_storage.get_document_by_doc_id(ident)
    index = vec.embedding_storage.index
    return row, _vector_at(index, row['id']), faiss.vector_to_array(index.id_map)


@pytest.mark.parametrize('after_replace', [False, True])
def test_failed_index_write_keeps_the_original_text_fts_and_vector(tmp_path, monkeypatch, after_replace):
    app = make_app(tmp_path)
    with TestClient(app) as c:
        helper, doc, chunk = c.portal.call(seed, app.state.plugin)
        ident = chunk['chunk_id']
        path = chunk_path(helper.kb, doc, chunk)
        old = call(c, 'GET', path)
        _, vector, order = c.portal.call(state, helper, ident)
        vec = helper.vec_db
        opened = c.portal.call(sparse, vec, 'wrongscan')
        assert opened
        save = vec.embedding_storage._write_index
        calls = []

        def interrupt(candidate, dst, **kwargs):
            calls.append(dst)
            if len(calls) == 1:
                if after_replace:
                    save(candidate, dst, **kwargs)
                raise OSError('模拟向量写入失败')
            save(candidate, dst, **kwargs)

        monkeypatch.setattr(vec.embedding_storage, '_write_index', interrupt)
        response = c.put(PREFIX + path, json={'revision': old['revision'], 'text': CORRECTED})
        assert response.status_code == 503, response.text
        assert calls
        assert call(c, 'GET', path) == old
        assert c.portal.call(sparse, vec, 'wrongscan') == opened
        assert not c.portal.call(sparse, vec, 'rightscan')
        _, restored, restored_order = c.portal.call(state, helper, ident)
        np.testing.assert_array_equal(restored, vector)
        np.testing.assert_array_equal(restored_order, order)
        monkeypatch.undo()
        assert call(c, 'PUT', path, json={'revision': old['revision'], 'text': CORRECTED})['content'] == CORRECTED
        assert c.portal.call(sparse, vec, 'rightscan')
        assert not c.portal.call(sparse, vec, 'wrongscan')
        row, current, _ = c.portal.call(state, helper, ident)
        expected = c.portal.call(vec.embedding_provider.get_embedding, 'radio\n\n' + CORRECTED)
        np.testing.assert_allclose(current, expected, rtol=1e-6)
        persisted = vec.embedding_storage._read_index(vec.embedding_storage.path)
        np.testing.assert_array_equal(_vector_at(persisted, row['id']), current)


def test_reopen_recovers_vector_if_body_transaction_never_committed(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as c:
        helper, doc, chunk = c.portal.call(seed, app.state.plugin)
        ident = chunk['chunk_id']
        kb_id = helper.kb.kb_id
        row, vector, order = c.portal.call(state, helper, ident)

        async def leave_interrupted_write():
            storage = helper.vec_db.embedding_storage
            async with helper.vec_db.document_storage.get_session() as session, session.begin():
                session.add(PendingChunkEdit(row_id=row['id'], chunk_id=ident,
                    index_file=Path(storage.path).name, text_hash=body_hash(ORIGINAL),
                    vector=vector.astype('<f4').tobytes()))
            replacement = np.zeros_like(vector)
            storage._write_index(_with_vector(storage.index, row['id'], replacement), storage.path)

        c.portal.call(leave_interrupted_write)
    reopened = make_app(tmp_path)
    with TestClient(reopened) as c:
        helper = reopened.state.plugin.manager.kb_insts[kb_id]
        current_row, current_vec, current_order = c.portal.call(state, helper, ident)
        assert current_row['text'] == ORIGINAL
        np.testing.assert_array_equal(current_vec, vector)
        np.testing.assert_array_equal(current_order, order)


def test_correction_does_not_write_on_bad_embedding_or_wrong_document(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    with TestClient(app) as c:
        helper, doc, chunk = c.portal.call(seed, app.state.plugin)
        path = chunk_path(helper.kb, doc, chunk)
        old = call(c, 'GET', path)
        wrong_path = path.replace('/documents/' + doc.doc_id + '/', '/documents/different-doc/')
        assert c.put(PREFIX + wrong_path, json={'revision': old['revision'], 'text': CORRECTED}).status_code == 404
        emb = helper.vec_db.embedding_provider

        async def unavailable(_):
            raise RuntimeError('模拟模型不可用')

        monkeypatch.setattr(emb, 'get_embedding', unavailable)
        r = c.put(PREFIX + path, json={'revision': old['revision'], 'text': CORRECTED})
        assert r.status_code == 400 and '原资料没有改动' in r.text
        assert call(c, 'GET', path) == old
