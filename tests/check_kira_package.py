"""从 ZIP 核对真实 KiraAI 的安装、组件注册、路由与页面资源，不启动真实实例。

用法：python tests/check_kira_package.py --kira ../KiraAI --archive dist/插件.zip
"""

import argparse
import asyncio
import importlib
import json
import logging
import re
import sys
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient


def namespace(name, path=None, **attrs):
    module = ModuleType(name)
    if path is not None:
        module.__path__ = [str(path)]
    vars(module).update(attrs)
    sys.modules[name] = module
    return module


def real_plugin_context():
    """加载宿主本身的调用模块识别逻辑，隔离此检查用不到的聊天/工作流组件。"""
    from unittest.mock import patch

    deps = {
        "core.agent.base_agent_executor": "AgentStepResult BaseAgentExecutionContext",
        "core.agent.config": "AgentExecutionConfig ToolExecutionConfig",
        "core.agent.func_tool_manager": "FuncToolManager",
        "core.agent.hooks": "AgentExecutionHooks", "core.agent.main_agent_runs": "MainAgentRuns",
        "core.agent.message": "OpenAIMessage", "core.agent.tool": "ToolSet", "core.agent.tool_executor": "ToolExecutor",
        "core.chat": "Group KiraIMMessage KiraIMSentResult KiraMessageEvent MessageChain Session User",
        "core.chat.message_elements": "BaseMessageElement",
        "core.chat.message_router": "MessageRouter", "core.chat.session_manager": "SessionManager",
        "core.chat.session_buffer": "SessionBuffer",
        "core.config": "KiraConfig", "core.event_bus": "EventBus", "core.persona": "PersonaManager",
        "core.sticker_manager": "StickerManager",
        "core.workflow.src.im.batching": "publish_buffered_messages",
        "core.adapter": "AdapterManager BaseAdapter BaseCapability IMCapability",
        "core.provider": "EmbeddingModelClient LLMModelClient LLMRequest LLMResponse ModelType ProviderManager",
        "core.plugin.plugin_agent_executor": "PluginAgentExecutor", "core.plugin.subagent": "SubAgentPreset",
    }
    from core.utils import path_utils  # 与稍后 init_paths 使用同一份隔离路径状态
    with patch.dict(sys.modules):
        for mod, names in deps.items():
            namespace(mod, **dict.fromkeys(names.split(), object))
        sys.modules["core.agent.config"].AgentExecutionConfig = SimpleNamespace(max_steps=1, final_step_hint=1)
        sys.modules["core.agent.config"].ToolExecutionConfig = SimpleNamespace(
            max_tool_calls_per_step=1, tool_call_timeout=1, max_tool_output_tokens=1,
        )
        from core.plugin.plugin_context import PluginContext
        return PluginContext


def check(kira, archive, tmp):
    # 只装配单独的宿主组件，不读取用户配置，也不写进宿主仓库。
    for pkg in (
        "core",
        "core.utils",
        "core.config",
        "core.plugin",
        "webui",
        "webui.routes",
    ):
        namespace(pkg, kira.joinpath(*pkg.split(".")))
    namespace(
        "core.logging_manager", get_logger=lambda name, color: logging.getLogger(name)
    )
    context_class = real_plugin_context()
    namespace("core.plugin.plugin_context", PluginContext=context_class)
    namespace("core.prompt_manager", Prompt=object)

    def offline(*args, **kwargs):
        raise AssertionError("离线验收不得访问网络")

    namespace(
        "core.utils.github_api", parse_github_url=offline, pick_fastest_source=offline
    )
    namespace("core.utils.network", download_file=offline)
    from core.utils.path_utils import init_paths
    from core.plugin.plugin_installer import (
        install_from_zip,
        PluginAlreadyInstalledError,
    )

    init_paths(data_dir=str(tmp / "data"))
    with zipfile.ZipFile(archive) as zf:
        (manifest_path,) = (
            n
            for n in zf.namelist()
            if n.count("/") <= 1 and n.endswith("manifest.json")
        )
        pid = json.loads(zf.read(manifest_path))["plugin_id"]
        prefix = manifest_path[: -len("manifest.json")]
        expected = {
            n[len(prefix) :]: zf.read(n) for n in zf.namelist() if not n.endswith("/")
        }
    plugins = tmp / "plugins"
    dest = asyncio.run(
        install_from_zip(archive.read_bytes(), plugins, expected_plugin_id=pid)
    )
    assert dest == plugins / pid
    assert all((dest / rel).read_bytes() == data for rel, data in expected.items())
    try:
        asyncio.run(
            install_from_zip(
                archive.read_bytes(),
                plugins,
                is_plugin_installed=lambda key: key == pid,
            )
        )
    except PluginAlreadyInstalledError:
        pass
    else:
        raise AssertionError("同名插件应拒绝覆盖")
    from core.plugin import decorators, pages, base, registry

    api = sys.modules["core.plugin"]
    api.BasePlugin = base.BasePlugin
    api.PageMenu, api.PluginPage = pages.PageMenu, pages.PluginPage
    api.on, api.register, api.logger = (
        decorators.on,
        decorators.register,
        logging.getLogger("mock_host"),
    )
    namespace("plugins", plugins)
    plugin_mod = importlib.import_module(f"plugins.{pid}.main")
    registry._module_to_plugin[plugin_mod.__name__] = pid
    ctx = object.__new__(context_class)
    ctx.plugin_mgr = SimpleNamespace(get_plugin_id_for_module=registry._module_to_plugin.get, get_plugin_config=lambda _: {})
    ctx.provider_mgr = SimpleNamespace(get_all_providers=lambda: {})
    instance = plugin_mod.KnowledgePlugin(ctx, {})
    comp = registry._plugin_components[pid]
    assert len(comp.pages) == 1 and comp.pages[0]["auth"] and len(comp.hooks) == 2
    assert set(comp.tools) == {"kira_kb_search"}
    assert comp.tools["kira_kb_search"]["description"] == ("Query the knowledge base for facts or relevant context. "
        "Use this tool when the user's question requires factual information, definitions, background knowledge, "
        "or previously indexed content. Only send short keywords or a concise question as the query.")
    assert comp.tools["kira_kb_search"]["parameters"] == {"type":"object", "properties":{"query":{"type":"string",
        "description":"A concise keyword query for the knowledge base."}}, "required":["query"]}
    assert comp.pages[0]["menu"].label["zh"] == "知识库"
    from core.config.config_field import InfoField, build_fields
    notice, = build_fields(json.loads(expected["schema.json"]))
    assert isinstance(notice, InfoField) and notice.name == "设置请到插件页面设置"
    assert len(comp.api_routes) == 49
    assert sum(1 for r in comp.api_routes if r["auth"]) == 47
    assert sum(1 for r in comp.api_routes if not r["auth"]) == 2
    token = uuid4().hex

    def verify(value, state):
        if value != token:
            raise ValueError("无效的临时测试会话")

    async def require_auth(request: Request):
        if request.cookies.get("kira_token") != token:
            raise HTTPException(401)

    namespace("webui.utils", verify_session_token=verify)
    namespace("webui.routes.auth", require_auth=require_auth)
    from webui.plugin_bindings import PluginWebBindings

    enabled = True
    mgr = SimpleNamespace(
        get_plugin_inst=lambda key: instance,
        get_plugin_components=lambda: registry._plugin_components,
        get_plugin_module_path=lambda key: dest,
        is_plugin_enabled=lambda key: enabled,
    )

    @asynccontextmanager
    async def lifespan(app):
        await instance.initialize()
        try:
            yield
        finally:
            await instance.terminate()

    app = FastAPI(lifespan=lifespan)
    binder = PluginWebBindings(mgr, app)
    binder.register_pages(pid)
    binder.register_apis(pid)
    page = f"/page/plugin/{pid}/dashboard/"
    endpoint = f"/api/plugin/{pid}/knowledge-bases"
    feedback = f"/api/plugin/{pid}/feedback"
    correction = endpoint + "/test-kb/documents/test-doc/chunks/test-chunk"
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.get(page).status_code == 401
            and client.get(endpoint).status_code == 401
            and client.get(feedback).status_code == 401
            and client.request("DELETE", feedback, json={"ticket_ids": ["test-ticket"]}).status_code == 401
            and client.put(feedback + "/test-ticket", json={}).status_code == 401
            and client.put(correction, json={}).status_code == 401
        )
        client.cookies.set("kira_token", token)
        res = client.get(page)
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        (asset,) = re.findall(r'<script[^>]+src="([^"\s]+)"', res.text)
        probe = client.get(page + asset)
        assert probe.status_code == 200, asset
        assert '下载本版源码' not in res.text and './source.zip' not in res.text
        assert 'web/source.zip' not in expected
        assert '<title>知识库</title>' in res.text
        assert '根据原文问答' not in probe.text
        assert 'docs.astrbot.app/use/knowledge-base.html' not in probe.text
        assert json.loads(expected['manifest.json'])['repo'] == 'https://github.com/BA7LCY/kira_plugin_knowledge_base'
        assert client.get(endpoint).json()["data"]["total"] == 0
        assert client.get(feedback).json()["data"]["total"] == 0
        assert client.get(correction).status_code == 404
        assert (tmp / "data" / "plugin_data" / pid / "feedback.sqlite3").is_file()
        cfg = client.get(f"/api/plugin/{pid}/config")
        print(f"真实宿主目录解析：库列表 200，设置 GET {cfg.status_code}，{cfg.headers.get('content-type')}")
        assert cfg.status_code == 200, cfg.text[:100]
        assert not cfg.json()["data"]["tavily_configured"]
        saved_key = client.put(f"/api/plugin/{pid}/tavily-key", json={"key": "local-fixture-only"})
        assert saved_key.status_code == 200
        assert (tmp / "data" / "plugin_data" / pid / "tavily_key.txt").is_file()
        api_path = f"/api/plugin/{pid}"
        second_key = client.put(api_path + "/tavily-key", json={"mode": "append", "keys": ["second-fixture-only"]})
        assert second_key.status_code == 200 and second_key.json()["data"]["tavily_key_count"] == 2
        meta = client.get(api_path + "/config")
        assert meta.json()["data"]["tavily_configured"] and meta.json()["data"]["tavily_key_count"] == 2
        assert "local-fixture-only" not in meta.text and "second-fixture-only" not in meta.text
        enabled = False
        assert (
            client.get(page).status_code == 404
            and client.get(endpoint).status_code == 404
        )
    print(
        f"安装文件逐字节一致：{len(expected)}；重复安装拒绝覆盖；{len(comp.api_routes)} 条 API（{sum(1 for r in comp.api_routes if r['auth'])} 鉴权、{sum(1 for r in comp.api_routes if not r['auth'])} 签名直链）、1 页面、1 个常驻注册工具、2 钩子；未登录 401 / 登录 200 / 停用 404；静态脚本 200。"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kira", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        check(args.kira.resolve(), args.archive.resolve(), Path(temp))
