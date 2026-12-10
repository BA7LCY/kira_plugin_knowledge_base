"""把 AstrBot 的请求级知识库工具契约投影到 KiraAI；不修改全局工具集。"""

from copy import copy


def project_search(request, ctx, enabled):
    name = "kira_kb_search"
    tools = getattr(request, "tool_set", None)
    registry = getattr(getattr(ctx, "tool_mgr", None), "tool_set", None)
    if tools is None:
        if enabled and registry is not None:
            tools = copy(registry)
            tools.tools = []
        else:
            if not enabled and getattr(request, "tools", None):
                request.tools = [
                    s
                    for s in request.tools
                    if s.get("function", {}).get("name") != name
                ]
                if not request.tools:
                    request.tool_choice = "none"
            return
    else:
        tools = copy(tools)
        tools.tools = list(tools.tools)
    if enabled:
        tool = registry.get(name) if registry is not None else None
        if tool is not None:
            tools.add(tool)
    else:
        tools.remove(name)
    request.tool_set = tools
    request.tools = tools.to_list()
    if not request.tools:
        request.tool_choice = "none"
    elif enabled and getattr(request, "tool_choice", None) in (None, "none"):
        request.tool_choice = "auto"


def add_request_tool(request, tool):
    from core.agent.tool import ToolSet

    original = getattr(request, "tool_set", None)
    local = ToolSet(list(original.tools) if original is not None else [])
    local.add(tool)
    request.tool_set = local
    request.tools = local.to_list()
    if getattr(request, "tool_choice", None) in (None, "none"):
        request.tool_choice = "auto"
