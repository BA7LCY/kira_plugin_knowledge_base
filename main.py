"""KiraAI 入口：只处理生命周期、认证路由及聊天事件。"""

import asyncio
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from fastapi import HTTPException, Request
from core.plugin import BasePlugin, PageMenu, PluginPage, logger, on, register
from core.prompt_manager import Prompt
from .adapters.providers import KiraProviders
from .adapters.chat_feedback import ChatFeedback
from .adapters.tool_projection import add_request_tool, project_search
from .application.corrections import ChunkCorrections, CorrectionConflict
from .application.feedback_review import FeedbackReview
from .application.feedback_store import FeedbackStore
from .application.index_versions import IndexVersions
from .application.dashboard import KnowledgeBaseService, KnowledgeBaseServiceError
from .application.import_body import read_import_form, read_import_json
from .application.multipart import split_form
from .engine.knowledge_base.import_budget import (
    ImportBusyError, ImportLimitError, MAX_IMPORT_JSON_BYTES, MAX_URL_JSON_BYTES,
)
from .application.chat_settings import chat_settings_patch, effective_chat_settings, read_chat_settings
from .application.validation import checked as _checked
from .engine.knowledge_base.kb_mgr import KnowledgeBaseManager


async def json_object(request: Request, max_bytes: int | None = None) -> dict:
    try:
        data = await request.json() if max_bytes is None else await read_import_json(request, max_bytes)
    except ImportLimitError:
        raise
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "请提交有效的 JSON 对象。") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "请提交有效的 JSON 对象。")
    return data


def checked(data, *, partial_chunks=False):
    try:
        return _checked(data, partial_chunks=partial_chunks)
    except (ValueError, KnowledgeBaseServiceError) as exc:
        raise HTTPException(400, str(exc)) from exc


class KnowledgePlugin(BasePlugin):
    def __init__(self, ctx, cfg):
        super().__init__(ctx, cfg)
        self.settings = cfg
        self.manager = self.service = None
        self.versions = None
        self.feedback = self.chat_feedback = self.feedback_cleanup = None
        self.corrections = None

    async def initialize(self):
        root = Path(self.ctx.get_plugin_data_dir())
        self.providers = KiraProviders(self.ctx, root)
        self.manager = KnowledgeBaseManager(self.providers, root / "libraries")
        try:
            await self.manager.initialize()
        except BaseException:
            await self.manager.terminate()
            self.manager = None
            raise
        self.service = KnowledgeBaseService(
            self.manager, root / "uploads", log_upload_summary=logger.info
        )
        self.versions = IndexVersions(self.manager)
        self.corrections = ChunkCorrections(self.manager)
        try:
            store = await asyncio.to_thread(FeedbackStore, root / "feedback.sqlite3")
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.warning(f"无法打开知识库反馈记录：{type(exc).__name__}")
        else:
            self.feedback = FeedbackReview(store, self.corrections)
            self.chat_feedback = ChatFeedback(store)
            self.feedback_cleanup = asyncio.create_task(self._prune_feedback(store))

    @staticmethod
    async def _prune_feedback(store):
        while True:
            await asyncio.sleep(3600)
            try:
                await asyncio.to_thread(store.prune_expired)
            except sqlite3.Error as exc:
                logger.warning(f"清理过期检索记录失败：{type(exc).__name__}")

    async def terminate(self):
        if self.service is not None:
            self.service.stop_accepting()
        if self.versions is not None:
            self.versions.stop_accepting()
        if self.feedback_cleanup is not None:
            self.feedback_cleanup.cancel()
            await asyncio.gather(self.feedback_cleanup, return_exceptions=True)
            self.feedback_cleanup = None
        self.feedback = self.chat_feedback = self.corrections = None
        if self.versions:
            await self.versions.close()
        if self.service:
            await self.service.close()
            self.service = None
        if self.manager:
            await self.manager.terminate()
            self.manager = None

    @register.page(
        "/dashboard",
        auth=True,
        menu=PageMenu(
            label={"zh": "知识库", "en": "Knowledge Base"},
            icon="Collection",
            order=88,
        ),
    )
    def dashboard(self):
        return PluginPage.from_folder("./web")

    def chat_names(self, event):
        return effective_chat_settings(self.settings, event.sid)["chat_libraries"]

    async def _retrieve_context(self, event, query):
        cfg = effective_chat_settings(self.settings, event.sid)
        if not cfg["chat_libraries"] or not self.manager:
            return None
        libraries = [await self.manager.get_kb_by_name(name) for name in cfg["chat_libraries"]]
        if not any(h and (h.kb.doc_count != 0 or h.kb.chunk_count != 0) for h in libraries):
            return None
        result = await self.manager.retrieve(query=query, kb_names=cfg["chat_libraries"],
            top_k_fusion=cfg["kb_fusion_top_k"], top_m_final=cfg["kb_final_top_k"])
        if self.chat_feedback:
            try:
                await self.chat_feedback.remember(event, query, cfg["kb_final_top_k"],
                                                  (result or {}).get("results", []))
            except (sqlite3.Error, ValueError) as exc:
                logger.warning(f"保存知识库检索记录失败：{type(exc).__name__}")
        return result.get("context_text") if result else None

    @register.tool(
        name="kira_kb_search",
        description="Query the knowledge base for facts or relevant context. "
                    "Use this tool when the user's question requires factual information, "
                    "definitions, background knowledge, or previously indexed content. "
                    "Only send short keywords or a concise question as the query.",
        params={"type": "object", "properties": {"query": {"type": "string",
            "description": "A concise keyword query for the knowledge base."}}, "required": ["query"]},
    )
    async def kira_kb_search(self, event, query: str):
        if not query:
            return "error: Query parameter is empty."
        return await self._retrieve_context(event, query) or "No relevant knowledge found."

    @on.llm_request(priority=-50)
    async def attach_reference(self, event, req, *_):
        agentic = self.settings.get("chat_mode") == "agent"
        project_search(req, self.ctx, agentic)
        if not agentic:
            query = " ".join(str(m.message_str or "") for m in event.messages if not getattr(m, "is_notice", False)).strip()
            if query:
                try:
                    context = await self._retrieve_context(event, query)
                    if context:
                        req.user_prompt.append(Prompt("[Related Knowledge Base Results]:\n" + context,
                            name="kb_sources", source="user", persist=False, render_template=False))
                except Exception as exc:
                    logger.warning(f"知识库检索不可用：{type(exc).__name__}")
        if self.chat_feedback:
            try:
                offer = await self.chat_feedback.offer(event)
                if offer:
                    tool, prompt = offer
                    add_request_tool(req, tool)
                    req.user_prompt.append(Prompt(prompt, name="kb_feedback", source="user",
                                                  persist=False, render_template=False))
            except (sqlite3.Error, ImportError) as exc:
                logger.warning(f"知识库反馈工具不可用：{type(exc).__name__}")

    @on.message_sent()
    async def bind_feedback_answer(self, event, action, result):
        if self.chat_feedback:
            try:
                await self.chat_feedback.sent(event, action, result)
            except sqlite3.Error as exc:
                logger.warning(f"保存知识库回答记录失败：{type(exc).__name__}")

    @register.api(method="GET", path="/config", auth=True)
    async def config(self):
        return {
            "status": "ok",
            "data": {
                **read_chat_settings(self.settings),
                **self.providers.tavily.status(),
            },
        }

    @register.api(method="PUT", path="/config", auth=True)
    async def update_config(self, request: Request):
        try:
            allowed = chat_settings_patch(checked(await json_object(request)))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        saved = await self.ctx.plugin_mgr.update_plugin_config(
            "kira_plugin_knowledge_base", allowed
        )
        self.settings = saved
        return {"status": "ok", "data": {"saved": sorted(allowed)}}

    @register.api(method="PUT", path="/tavily-key", auth=True)
    async def set_tavily_key(self, request: Request):
        payload = checked(await json_object(request))
        try:
            if set(payload) == {"key"}:  # 兼容旧版替换一把密钥的请求。
                count = self.providers.tavily.save("replace", [payload["key"]])
            elif set(payload) == {"mode", "keys"}:
                count = self.providers.tavily.save(payload["mode"], payload["keys"])
            else:
                raise ValueError("请选择追加或替换密钥。")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"status": "ok", "data": {"tavily_configured": True, "tavily_key_count": count}}

    async def _run(self, method, *args, **kwargs):
        if not self.service:
            raise HTTPException(503, "知识库尚未就绪。")
        try:
            import inspect

            value = getattr(self.service, method)(*args, **kwargs)
            if inspect.isawaitable(value):
                value = await value
            obj, msg = value if isinstance(value, tuple) else (value, "")
            return {"status": "ok", "data": obj, "message": msg}
        except (ImportBusyError, ImportLimitError):
            raise
        except (ValueError, KnowledgeBaseServiceError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @contextmanager
    def _import_slot(self):
        if not self.service:
            raise HTTPException(503, "知识库尚未就绪。")
        try:
            with self.service.import_slot():
                yield
        except ImportBusyError as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": "1"}) from exc
        except ImportLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except KnowledgeBaseServiceError as exc:
            raise HTTPException(400, str(exc)) from exc

    @register.api(method="GET", path="/models", auth=True)
    async def models(self):
        return {"status": "ok", "data": self.providers.catalog()}

    @register.api(method="GET", path="/knowledge-bases", auth=True)
    async def list_libraries(self, page: int = 1, page_size: int = 20):
        return await self._run(
            "list_kbs", page=max(1, page), page_size=max(1, min(page_size, 1000))
        )

    @register.api(method="POST", path="/knowledge-bases", auth=True)
    async def create_library(self, request: Request):
        return await self._run("create_kb", checked(await json_object(request)))

    @register.api(method="GET", path="/knowledge-bases/tasks/{task_id}", auth=True)
    async def task(self, task_id: str):
        return await self._run("get_upload_progress", task_id)

    @register.api(method="GET", path="/knowledge-bases/{kb_id}", auth=True)
    async def get_library(self, kb_id: str):
        return await self._run("get_kb", kb_id)

    @register.api(method="PUT", path="/knowledge-bases/{kb_id}", auth=True)
    async def update_library(self, kb_id: str, request: Request):
        return await self._run(
            "update_kb", {**checked(await json_object(request), partial_chunks=True), "kb_id": kb_id}
        )

    @register.api(method="DELETE", path="/knowledge-bases/{kb_id}", auth=True)
    async def delete_library(self, kb_id: str):
        return await self._run("delete_kb", {"kb_id": kb_id})

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/stats", auth=True)
    async def statistics(self, kb_id: str):
        return await self._run("get_kb_stats", kb_id)

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/documents", auth=True)
    async def documents(
        self, kb_id: str, page: int = 1, page_size: int = 100, search: str | None = None
    ):
        return await self._run(
            "list_documents",
            kb_id=kb_id,
            page=max(1, page),
            page_size=max(1, min(1000, page_size)),
            search=search,
        )

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/documents", auth=True)
    async def upload(self, kb_id: str, request: Request):
        with self._import_slot():
            async with read_import_form(request) as form:
                fields, files = split_form(form)
                return await self._run(
                    "upload_document",
                    content_type="multipart/form-data",
                    form_data={**checked({k: fields.get(k) for k in fields.keys()}), "kb_id": kb_id},
                    files=files,
                )

    @register.api(
        method="POST", path="/knowledge-bases/{kb_id}/documents/import", auth=True
    )
    async def import_chunks(self, kb_id: str, request: Request):
        with self._import_slot():
            payload = await json_object(request, MAX_IMPORT_JSON_BYTES)
            return await self._run("import_documents", {**checked(payload), "kb_id": kb_id})

    @register.api(
        method="POST", path="/knowledge-bases/{kb_id}/documents/import-url", auth=True
    )
    async def import_url(self, kb_id: str, request: Request):
        with self._import_slot():
            payload = await json_object(request, MAX_URL_JSON_BYTES)
            return await self._run("upload_document_from_url", {**checked(payload), "kb_id": kb_id})

    @register.api(
        method="GET", path="/knowledge-bases/{kb_id}/documents/{doc_id}", auth=True
    )
    async def get_document(self, kb_id: str, doc_id: str):
        return await self._run("get_document", kb_id=kb_id, doc_id=doc_id)

    @register.api(
        method="DELETE", path="/knowledge-bases/{kb_id}/documents/{doc_id}", auth=True
    )
    async def delete_document(self, kb_id: str, doc_id: str):
        return await self._run("delete_document", {"kb_id": kb_id, "doc_id": doc_id})

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/chunks", auth=True)
    async def list_chunks(
        self,
        kb_id: str,
        document_id: str | None = None,
        doc_id: str | None = None,
        page: int = 1,
        page_size: int = 100,
        search: str | None = None,
    ):
        # 上游接口同时接受 document_id 和 doc_id 两种叫法，这里保持一致
        target = document_id or doc_id
        if not target:
            raise HTTPException(400, "缺少参数 document_id")
        return await self._run(
            "list_chunks",
            kb_id=kb_id,
            doc_id=target,
            page=max(1, page),
            page_size=max(1, min(1000, page_size)),
            search=search,
        )

    @register.api(
        method="DELETE", path="/knowledge-bases/{kb_id}/chunks/{chunk_id}", auth=True
    )
    async def delete_chunk(
        self,
        kb_id: str,
        chunk_id: str,
        document_id: str | None = None,
        doc_id: str | None = None,
    ):
        # 同上游：doc_id 是 document_id 的别名
        target = document_id or doc_id
        if not target:
            raise HTTPException(400, "缺少参数 document_id")
        return await self._run(
            "delete_chunk",
            {"kb_id": kb_id, "chunk_id": chunk_id, "doc_id": target},
        )

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/retrieve", auth=True)
    async def retrieve(self, kb_id: str, request: Request):
        payload = checked(await json_object(request))
        names = payload.get("kb_names")
        if not isinstance(names, list) or not names:
            # 请求体没带库名时，退回路径上的这个库，保持旧调用方式可用
            kb = (await self._run("get_kb", kb_id))["data"]
            names = [kb["kb_name"]]
        return await self._run("retrieve", {**payload, "kb_names": names})

    async def _index_call(self, fn, *args):
        try:
            return {"status":"ok", "data":await fn(*args)}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/indexes", auth=True)
    async def index_list(self, kb_id: str):
        return await self._index_call(self.versions.listing, kb_id)

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes", auth=True)
    async def index_build(self, kb_id: str, request: Request):
        return await self._index_call(self.versions.create, kb_id, (await json_object(request)).get('model'))

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/trial", auth=True)
    async def index_trial(self, kb_id: str, ident: str, request: Request):
        return await self._index_call(self.versions.trial, kb_id, ident, (await json_object(request)).get('query'))

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/activate", auth=True)
    async def index_activate(self, kb_id: str, ident: str):
        return await self._index_call(self.versions.activate, kb_id, ident)

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/cancel", auth=True)
    async def index_cancel(self, kb_id: str, ident: str):
        return await self._index_call(self.versions.cancel, kb_id, ident)

    @register.api(method="DELETE", path="/knowledge-bases/{kb_id}/indexes/{ident}", auth=True)
    async def index_delete(self, kb_id: str, ident: str, request: Request):
        return await self._index_call(self.versions.delete, kb_id, ident, (await json_object(request)).get('confirmed_version'))

    @staticmethod
    async def _review_call(fn, *args):
        try:
            return {"status": "ok", "data": await fn(*args)}
        except CorrectionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            logger.warning(f"知识库反馈或订正暂不可用：{type(exc).__name__}")
            raise HTTPException(503, "反馈或订正暂不可用，请稍后重试。") from exc

    def _review(self):
        if self.feedback is None:
            raise HTTPException(503, "反馈记录暂不可用。")
        return self.feedback

    @register.api(method="GET", path="/feedback", auth=True)
    async def feedback_list(self, status: str = "pending", page: int = 1, page_size: int = 30):
        return await self._review_call(self._review().listing, status, page, page_size)

    @register.api(method="DELETE", path="/feedback", auth=True)
    async def delete_feedback(self, request: Request):
        return await self._review_call(self._review().delete, checked(await json_object(request)))

    @register.api(method="GET", path="/feedback/{ident}", auth=True)
    async def feedback_detail(self, ident: str):
        return await self._review_call(self._review().ticket, ident)

    @register.api(method="PUT", path="/feedback/{ident}", auth=True)
    async def feedback_update(self, ident: str, request: Request):
        return await self._review_call(self._review().update, ident, checked(await json_object(request)))

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/documents/{document_id}/chunks/{chunk_id}", auth=True)
    async def correction_get(self, kb_id: str, document_id: str, chunk_id: str):
        return await self._review_call(self.corrections.get, kb_id, document_id, chunk_id)

    @register.api(method="PUT", path="/knowledge-bases/{kb_id}/documents/{document_id}/chunks/{chunk_id}", auth=True)
    async def correction_save(self, kb_id: str, document_id: str, chunk_id: str, request: Request):
        return await self._review_call(self._review().save, kb_id, document_id, chunk_id, checked(await json_object(request)))
