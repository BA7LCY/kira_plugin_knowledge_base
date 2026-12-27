"""隔离宿主契约，真实 FastAPI、数据库和索引，外部模型不联网。"""

import importlib
import json
from types import ModuleType, SimpleNamespace as NS
import sys
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from .offline import Providers
from pathlib import Path


def make_app(tmp, auth_dependency=None):
    routes = []

    class Register:
        @staticmethod
        def api(method, path, auth=True, **kwargs):
            def decorate(fn):
                routes.append((method, path, fn.__name__, auth))
                return fn

            return decorate

        def __getattr__(self, _):
            return lambda *a, **k: lambda fn: fn

    def module(name, **attrs):
        mod = ModuleType(name)
        vars(mod).update(attrs)
        sys.modules[name] = mod

    import logging

    class Base:
        def __init__(self, ctx, cfg):
            self.ctx = ctx
            self.plugin_cfg = cfg

    module("core")
    module(
        "core.plugin",
        BasePlugin=Base,
        PageMenu=lambda **k: k,
        PluginPage=NS(from_folder=lambda x: x),
        logger=logging.getLogger("test"),
        on=Register(),
        register=Register(),
    )
    module(
        "core.prompt_manager", Prompt=lambda content, **kw: NS(content=content, **kw)
    )
    module("core.provider", LLMRequest=lambda **kw: NS(**kw))
    name = __package__.rsplit(".", 1)[0] + ".main"
    sys.modules.pop(name, None)
    Main = importlib.import_module(name).KnowledgePlugin
    P = Providers()

    class Manager:
        def get_all_providers(self):
            return {"demo": self}

        def get_default_model_info(self, key):
            return self.info(key.removeprefix("default_"))

        def info(self, t):
            return NS(
                model_type=NS(value=t),
                model_id=t,
                provider_id="demo",
                provider_name="测试供应商",
                model_name="测试 " + t,
                model_config={},
            )

        def get_model_infos(self, pid):
            return [self.info(t) for t in ("embedding", "rerank", "llm")]

        def get_model_client(self, pid, mid, kind):
            assert mid == kind

            async def rerank(query, documents, top_n=None):
                return [
                    NS(index=x.index, score=x.relevance_score)
                    for x in await P.rp.rerank(query, documents, top_n)
                ]

            async def chat(req):
                return NS(
                    text_response="依据 [1] 回答（仅用于测试网页契约）",
                    status="success",
                )

            return NS(
                model=self.info(kind),
                embed=P.ep.get_embeddings,
                rerank=rerank,
                chat=chat,
            )

    # 隔离配置存储按宿主语义合并补丁；同一临时目录重开时读回。
    class PluginConfigs:
        path = tmp / "fixture-plugin-config.json"

        def get_plugin_config(self, key):
            if key != "kira_plugin_knowledge_base":
                return {}
            if self.path.is_file():
                return json.loads(self.path.read_text(encoding="utf-8"))
            return {"chat_libraries": "manuals"}

        async def update_plugin_config(self, key, patch):
            value = {**self.get_plugin_config(key), **patch}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            return value

    configs = PluginConfigs()
    mgr = Manager()
    ctx = NS(
        plugin_mgr=configs,
        provider_mgr=mgr,
        get_plugin_data_dir=lambda: tmp,
        get_default_llm_client=lambda: mgr.get_model_client("demo", "llm", "llm"),
    )
    plugin = Main(ctx, configs.get_plugin_config("kira_plugin_knowledge_base"))

    @asynccontextmanager
    async def lifespan(app):
        await plugin.initialize()
        yield
        await plugin.terminate()

    app = FastAPI(lifespan=lifespan)
    app.state.plugin = plugin
    for method, path, fn, auth in routes:
        app.add_api_route(
            "/api/plugin/kira_plugin_knowledge_base" + path,
            getattr(plugin, fn),
            methods=[method],
            dependencies=(
                [Depends(auth_dependency)] if auth_dependency and auth else None
            ),
        )

    @app.exception_handler(
        importlib.import_module(
            __package__.rsplit(".", 1)[0] + ".application.dashboard"
        ).KnowledgeBaseServiceError
    )
    async def on_bad(req, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": str(exc)}, status_code=400)

    app.mount(
        "/page/plugin/kira_plugin_knowledge_base/dashboard",
        StaticFiles(directory=Path(__file__).resolve().parents[1] / "web", html=True),
    )
    return app
