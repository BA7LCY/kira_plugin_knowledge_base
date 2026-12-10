from types import SimpleNamespace as N
from ..adapters.tool_projection import project_search


class Tools:
    def __init__(self, names):
        self.tools = [N(name=n) for n in names]

    def get(self, n):
        return next((v for v in self.tools if v.name == n), None)

    def remove(self, n):
        self.tools = [t for t in self.tools if t.name != n]

    def add(self, t):
        self.remove(t.name)
        self.tools.append(t)

    def to_list(self):
        return [{"function": {"name": t.name}} for t in self.tools]


def test_only_original_tool_on_agentic_turn():
    registry = Tools(["existing", "kira_kb_search"])
    ctx = N(tool_mgr=N(tool_set=registry))
    req = N(tool_set=registry, tool_choice="auto")
    project_search(req, ctx, False)
    assert [t.name for t in req.tool_set.tools] == ["existing"] and len(
        registry.tools
    ) == 2
    project_search(req, ctx, True)
    assert [s["function"]["name"] for s in req.tools] == ["existing", "kira_kb_search"]
    req = N(tool_set=None, tool_choice="none")
    project_search(req, ctx, True)
    assert [t.name for t in req.tool_set.tools] == ["kira_kb_search"]
