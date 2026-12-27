"""KiraAI 入口：只处理生命周期、认证路由及聊天事件。"""

import asyncio
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from core.plugin import BasePlugin, PageMenu, PluginPage, logger, on, register
from core.prompt_manager import Prompt
from .adapters.providers import KiraProviders
from .adapters.chat_feedback import ChatFeedback
from .adapters.tool_projection import add_request_tool, project_search
from .application.backups import (
    BackupBusyError, BackupError, BackupManager, BackupNotFoundError, MAX_BACKUP_FILES,
    UPLOAD_CHUNK_BYTES, UPLOAD_TTL_SECONDS,
)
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
        self.root = None
        self.providers = self.backups = None
        self.manager = self.service = None
        self.versions = None
        self.feedback = self.chat_feedback = self.feedback_cleanup = None
        self.corrections = None
        self._maintenance = False
        self._maintenance_message = ""
        self._active_operations = 0
        self._drain_event = asyncio.Event()
        self._drain_event.set()

    async def initialize(self):
        self.root = Path(self.ctx.get_plugin_data_dir())
        self.providers = KiraProviders(self.ctx, self.root)
        self.backups = BackupManager(
            self.root,
            activity_check=self._backup_activity,
            model_probe=self.providers.describe_model,
        )
        await self._open_runtime()

    async def _open_runtime(self):
        manager = KnowledgeBaseManager(self.providers, self.root / "libraries")
        service = versions = None
        try:
            await manager.initialize()
            service = KnowledgeBaseService(
                manager, self.root / "uploads", log_upload_summary=logger.info
            )
            versions = IndexVersions(manager)
            corrections = ChunkCorrections(manager)
        except BaseException:
            for item in (versions, service):
                if item is not None:
                    try:
                        await item.close()
                    except Exception:
                        pass
            try:
                await manager.terminate()
            except Exception:
                pass
            raise
        self.manager = manager
        self.service = service
        self.versions = versions
        self.corrections = corrections
        self.backups.bind(manager)
        try:
            store = await asyncio.to_thread(FeedbackStore, self.root / "feedback.sqlite3")
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.warning(f"无法打开知识库反馈记录：{type(exc).__name__}")
        else:
            self.feedback = FeedbackReview(store, self.corrections)
            self.chat_feedback = ChatFeedback(store)
            self.feedback_cleanup = asyncio.create_task(self._prune_feedback(store))

    async def _close_runtime(self):
        if self.service is not None:
            self.service.stop_accepting()
        if self.versions is not None:
            self.versions.stop_accepting()
        if self.feedback_cleanup is not None:
            self.feedback_cleanup.cancel()
            await asyncio.gather(self.feedback_cleanup, return_exceptions=True)
            self.feedback_cleanup = None
        self.feedback = self.chat_feedback = self.corrections = None
        errors = []
        if self.versions is not None:
            try:
                await self.versions.close()
            except Exception as exc:
                errors.append(exc)
                logger.warning(f"关闭索引版本服务失败：{type(exc).__name__}")
            self.versions = None
        if self.service is not None:
            try:
                await self.service.close()
            except Exception as exc:
                errors.append(exc)
                logger.warning(f"关闭知识库服务失败：{type(exc).__name__}")
            self.service = None
        if self.manager is not None:
            try:
                await self.manager.terminate()
            except Exception as exc:
                errors.append(exc)
                logger.warning(f"关闭知识库管理器失败：{type(exc).__name__}")
            self.manager = None
        if errors:
            raise BackupError("关闭知识库服务失败，未执行恢复。")

    async def _backup_activity(self):
        if self.service is not None and (self.service.running or self.service._incoming):
            return "有导入任务正在进行，请先等待或取消后再备份。"
        if self.versions is not None and self.versions.jobs:
            return "有索引构建任务正在进行，请先等待或取消后再备份。"
        return None

    @staticmethod
    async def _prune_feedback(store):
        while True:
            await asyncio.sleep(3600)
            try:
                await asyncio.to_thread(store.prune_expired)
            except sqlite3.Error as exc:
                logger.warning(f"清理过期检索记录失败：{type(exc).__name__}")

    async def terminate(self):
        try:
            await self._close_runtime()
        except BackupError as exc:
            logger.warning(f"关闭知识库服务时出错：{type(exc).__name__}")

    @contextmanager
    def _operation(self):
        if self._maintenance:
            raise HTTPException(503, self._maintenance_message or "知识库正在维护，请稍后重试。")
        self._active_operations += 1
        self._drain_event.clear()
        try:
            yield
        finally:
            self._active_operations -= 1
            if self._active_operations == 0:
                self._drain_event.set()

    def _set_maintenance(self, message):
        self._maintenance = True
        self._maintenance_message = message

    def _clear_maintenance(self):
        self._maintenance = False
        self._maintenance_message = ""

    async def _wait_for_operations(self):
        if self._active_operations == 0:
            return
        try:
            await asyncio.wait_for(self._drain_event.wait(), timeout=15)
        except asyncio.TimeoutError as exc:
            raise BackupBusyError("仍有请求正在处理，请稍后重试。") from exc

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
        if self._maintenance or not self.manager:
            return None
        try:
            with self._operation():
                return await self._retrieve_context_now(event, query)
        except HTTPException:
            return None

    async def _retrieve_context_now(self, event, query):
        cfg = effective_chat_settings(self.settings, event.sid)
        if not cfg["chat_libraries"] or not self.manager:
            return None
        libraries = [await self.manager.get_kb_by_name(name) for name in cfg["chat_libraries"]]
        if not any(h and (h.kb.doc_count != 0 or h.kb.chunk_count != 0) for h in libraries):
            return None
        result = await self.manager.retrieve(query=query, kb_names=cfg["chat_libraries"],
            top_k_fusion=cfg["kb_fusion_top_k"], top_m_final=cfg["kb_final_top_k"],
            dense_weight=cfg["kb_dense_weight"])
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
        if self.chat_feedback and not self._maintenance:
            try:
                with self._operation():
                    offer = await self.chat_feedback.offer(event)
                    if offer:
                        tool, prompt = offer
                        add_request_tool(req, tool)
                        req.user_prompt.append(Prompt(prompt, name="kb_feedback", source="user",
                                                      persist=False, render_template=False))
            except HTTPException:
                pass
            except (sqlite3.Error, ImportError) as exc:
                logger.warning(f"知识库反馈工具不可用：{type(exc).__name__}")

    @on.message_sent()
    async def bind_feedback_answer(self, event, action, result):
        if self.chat_feedback and not self._maintenance:
            try:
                with self._operation():
                    await self.chat_feedback.sent(event, action, result)
            except HTTPException:
                pass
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
        with self._operation():
            return await self._run_now(method, *args, **kwargs)

    async def _run_now(self, method, *args, **kwargs):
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
        with self._operation():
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
        return await self._run(
            "retrieve",
            {
                **payload,
                "kb_names": names,
                "dense_weight": read_chat_settings(self.settings)["kb_dense_weight"],
            },
        )

    async def _index_call(self, fn, *args):
        with self._operation():
            try:
                return {"status":"ok", "data":await fn(*args)}
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

    def _versions(self):
        if self.versions is None:
            raise HTTPException(503, "知识库尚未就绪。")
        return self.versions

    def _backups(self):
        if self.backups is None:
            raise HTTPException(503, "知识库尚未就绪。")
        return self.backups

    async def _backup_call(self, fn, *args, **kwargs):
        try:
            return {"status": "ok", "data": await fn(*args, **kwargs)}
        except BackupBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except BackupNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except BackupError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            logger.warning(f"备份文件操作失败：{type(exc).__name__}")
            raise HTTPException(503, "备份文件读写失败，请检查存储空间或权限。") from exc
        except sqlite3.Error as exc:
            logger.warning(f"备份数据库操作失败：{type(exc).__name__}")
            raise HTTPException(503, "备份数据库暂不可用，请稍后重试。") from exc

    async def _restore_backup(self, name, plan):
        backups = self._backups()
        if self._maintenance:
            raise HTTPException(503, self._maintenance_message or "知识库正在维护，请稍后重试。")
        async with backups.exclusive():
            report = (await self._backup_call(backups.preflight_locked, name, plan))["data"]
            if not report.get("valid"):
                return {
                    "status": "ok",
                    "data": {"restored": False, "report": report},
                    "message": "备份预检未通过，未修改数据。",
                }
            self._set_maintenance("知识库正在恢复备份，请稍后重试。")
            transaction = None
            safety = None
            try:
                await self._wait_for_operations()
                activity = await self._backup_activity()
                if activity:
                    raise BackupBusyError(activity)
                await self._close_runtime()
                safety = await backups.create_safety_locked()
                transaction = await backups.prepare_restore_locked(name, plan)
                await asyncio.to_thread(transaction.apply)
                await backups.rewrite_media_paths(transaction.strict_kb_ids)
                await self._open_runtime()
                transaction.commit()
                self._clear_maintenance()
                return {
                    "status": "ok",
                    "data": {
                        "restored": True,
                        "plan": transaction.report.get("plan"),
                        "safety_backup": safety,
                        "warnings": transaction.report.get("warnings", []),
                        "backup": transaction.report.get("backup"),
                    },
                    "message": "备份已恢复。",
                }
            except BaseException as exc:
                rollback_error = None
                if transaction is not None:
                    try:
                        await asyncio.to_thread(transaction.rollback)
                    except Exception as rollback_exc:
                        rollback_error = rollback_exc
                        logger.error(f"恢复回滚失败：{type(rollback_exc).__name__}")
                if rollback_error is not None:
                    self._set_maintenance(
                        "知识库恢复回滚失败，请重启插件并使用恢复前的安全备份。"
                    )
                    raise HTTPException(
                        503, "知识库恢复回滚失败，请重启插件并使用恢复前的安全备份。"
                    ) from exc
                if self.manager is None and self.service is None:
                    try:
                        await self._open_runtime()
                    except Exception as open_exc:
                        logger.error(f"恢复后重新加载知识库失败：{type(open_exc).__name__}")
                        self._set_maintenance(
                            "知识库恢复失败，服务未重新加载。请重启插件或使用安全备份。"
                        )
                        raise HTTPException(
                            503,
                            "知识库恢复失败，服务未重新加载。请重启插件或使用安全备份。",
                        ) from exc
                self._clear_maintenance()
                if isinstance(exc, HTTPException):
                    raise
                if isinstance(exc, BackupBusyError):
                    raise HTTPException(409, str(exc)) from exc
                if isinstance(exc, BackupError):
                    raise HTTPException(400, str(exc)) from exc
                if isinstance(exc, (OSError, sqlite3.Error)):
                    logger.warning(f"恢复备份失败：{type(exc).__name__}")
                    raise HTTPException(
                        503, "恢复备份失败，数据已回滚。请检查存储空间或权限。"
                    ) from exc
                logger.error(f"恢复备份失败：{type(exc).__name__}")
                raise HTTPException(500, "恢复备份失败，数据已回滚。") from exc

    @register.api(method="GET", path="/knowledge-bases/{kb_id}/indexes", auth=True)
    async def index_list(self, kb_id: str):
        return await self._index_call(self._versions().listing, kb_id)

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes", auth=True)
    async def index_build(self, kb_id: str, request: Request):
        payload = await json_object(request)
        return await self._index_call(
            self._versions().create,
            kb_id,
            payload.get("model"),
            payload.get("force", False),
        )

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/verify", auth=True)
    async def index_verify(self, kb_id: str, ident: str, request: Request):
        payload = await json_object(request)
        return await self._index_call(
            self._versions().verify,
            kb_id,
            ident,
            payload.get("model"),
            payload.get("confirm", False),
            payload.get("force", False),
        )

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/trial", auth=True)
    async def index_trial(self, kb_id: str, ident: str, request: Request):
        return await self._index_call(self._versions().trial, kb_id, ident, (await json_object(request)).get('query'))

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/activate", auth=True)
    async def index_activate(self, kb_id: str, ident: str):
        return await self._index_call(self._versions().activate, kb_id, ident)

    @register.api(method="POST", path="/knowledge-bases/{kb_id}/indexes/{ident}/cancel", auth=True)
    async def index_cancel(self, kb_id: str, ident: str):
        return await self._index_call(self._versions().cancel, kb_id, ident)

    @register.api(method="DELETE", path="/knowledge-bases/{kb_id}/indexes/{ident}", auth=True)
    async def index_delete(self, kb_id: str, ident: str, request: Request):
        return await self._index_call(self._versions().delete, kb_id, ident, (await json_object(request)).get('confirmed_version'))

    async def _review_call(self, fn, *args):
        with self._operation():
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

    def _corrections(self):
        if self.corrections is None:
            raise HTTPException(503, "知识库尚未就绪。")
        return self.corrections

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
        return await self._review_call(self._corrections().get, kb_id, document_id, chunk_id)

    @register.api(method="PUT", path="/knowledge-bases/{kb_id}/documents/{document_id}/chunks/{chunk_id}", auth=True)
    async def correction_save(self, kb_id: str, document_id: str, chunk_id: str, request: Request):
        return await self._review_call(self._review().save, kb_id, document_id, chunk_id, checked(await json_object(request)))

    @register.api(method="GET", path="/backups", auth=True)
    async def list_backups(self):
        items = await self._backups().listing()
        return {
            "status": "ok",
            "data": {
                "items": items,
                "maintenance": self._maintenance,
                "maintenance_message": self._maintenance_message if self._maintenance else None,
                "max_upload_bytes": None,
                "backups_dir": str(self._backups().backups_dir),
                "upload_chunk_bytes": UPLOAD_CHUNK_BYTES,
                "upload_ttl_seconds": UPLOAD_TTL_SECONDS,
                "max_backup_files": MAX_BACKUP_FILES,
            },
        }

    @register.api(method="POST", path="/backups/uploads", auth=True)
    async def start_backup_upload(self, request: Request):
        payload = await json_object(request)
        with self._operation():
            return await self._backup_call(
                self._backups().start_upload,
                payload.get("name"),
                payload.get("size"),
                payload.get("fingerprint"),
            )

    @register.api(method="GET", path="/backups/uploads/{upload_id}", auth=True)
    async def backup_upload_status(self, upload_id: str):
        return await self._backup_call(self._backups().upload_status, upload_id)

    @register.api(method="PUT", path="/backups/uploads/{upload_id}/chunks/{index}", auth=True)
    async def write_backup_upload_chunk(self, upload_id: str, index: int, request: Request):
        with self._operation():
            return await self._backup_call(
                self._backups().write_upload_chunk,
                upload_id,
                index,
                request.stream(),
                request.headers.get("content-length"),
            )

    @register.api(method="POST", path="/backups/uploads/{upload_id}/complete", auth=True)
    async def complete_backup_upload(self, upload_id: str):
        with self._operation():
            return await self._backup_call(self._backups().complete_upload, upload_id)

    @register.api(method="DELETE", path="/backups/uploads/{upload_id}", auth=True)
    async def abort_backup_upload(self, upload_id: str):
        with self._operation():
            return await self._backup_call(self._backups().abort_upload, upload_id)

    @register.api(method="POST", path="/backups", auth=True)
    async def create_backup(self, request: Request):
        payload = await json_object(request)
        with self._operation():
            return await self._backup_call(
                self._backups().create, payload.get("scope"), payload.get("kb_id")
            )

    @register.api(method="GET", path="/backups/{name}/download", auth=True)
    async def download_backup(self, name: str):
        try:
            path = self._backups().download_path(name)
        except BackupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @register.api(method="HEAD", path="/backups/{name}/download", auth=True)
    async def head_download_backup(self, name: str):
        try:
            path = self._backups().download_path(name)
        except BackupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @register.api(method="POST", path="/backups/{name}/download-link", auth=True)
    async def create_backup_download_link(self, name: str, request: Request):
        payload = await json_object(request)
        with self._operation():
            return await self._backup_call(
                self._backups().create_download_ticket,
                name,
                payload.get("ttl_seconds"),
            )

    @register.api(method="GET", path="/backups/{name}/download-signed", auth=False)
    async def download_backup_signed(self, name: str, exp: int, sig: str):
        try:
            path = self._backups().verify_download_ticket(name, exp, sig)
        except BackupError as exc:
            message = str(exc)
            status = 404 if ("不存在" in message or "文件名" in message) else 403
            raise HTTPException(status, message) from exc
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @register.api(method="HEAD", path="/backups/{name}/download-signed", auth=False)
    async def head_download_backup_signed(self, name: str, exp: int, sig: str):
        try:
            path = self._backups().verify_download_ticket(name, exp, sig)
        except BackupError as exc:
            message = str(exc)
            status = 404 if ("不存在" in message or "文件名" in message) else 403
            raise HTTPException(status, message) from exc
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @register.api(method="DELETE", path="/backups/{name}", auth=True)
    async def delete_backup(self, name: str):
        with self._operation():
            return await self._backup_call(self._backups().delete, name)

    @register.api(method="POST", path="/backups/upload", auth=True)
    async def upload_backup(self, request: Request):
        async def accept():
            async with read_import_form(
                request, unlimited=True, timeout_seconds=None
            ) as form:
                _, files = split_form(form)
                upload = files.get("file")
                if upload is None:
                    raise HTTPException(400, "请选择要上传的备份文件。")
                return await self._backups().accept_upload(upload)

        try:
            with self._operation():
                return await self._backup_call(accept)
        except ImportLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except ImportBusyError as exc:
            raise HTTPException(429, str(exc), headers={"Retry-After": "1"}) from exc

    @register.api(method="POST", path="/backups/{name}/preflight", auth=True)
    async def preflight_backup(self, name: str, request: Request):
        plan = await json_object(request)
        with self._operation():
            return await self._backup_call(self._backups().preflight, name, plan)

    @register.api(method="POST", path="/backups/{name}/restore", auth=True)
    async def restore_backup(self, name: str, request: Request):
        plan = await json_object(request)
        return await self._restore_backup(name, plan)
