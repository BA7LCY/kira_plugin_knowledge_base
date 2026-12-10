import sys
from types import ModuleType, SimpleNamespace as N

import pytest

from ..adapters.chat_feedback import ChatFeedback
from ..application.feedback_store import FeedbackStore
from .test_feedback_store import sample_sources


def part(kind, **kwargs):
    return N(type=N(name=kind), **kwargs)


def event(turn="question", user="u", sid="test:gm:group", text="请查型号", reply=None):
    chain = [part("Text", text=text)]
    if reply is not None:
        chain.insert(0, part("Reply", message_id=reply))
    return N(sid=sid, event_id=turn, messages=[N(sender=N(user_id=user), chain=chain, message_str=text)])


@pytest.fixture
def provider_tools(monkeypatch):
    # 宿主类型契约的薄替身；安装检查另外验证真实注册与路由。
    class BaseTool:
        @classmethod
        def get_schema(cls):
            return dict(name=cls.name, description=cls.description, parameters=cls.parameters)

    class ToolSet:
        def __init__(self, tools=None):
            self.tools = list(tools or [])

        def add(self, tool):
            self.remove(tool.name)
            self.tools.append(tool)

        def get(self, name):
            return next((tool for tool in self.tools if tool.name == name), None)

        def remove(self, name):
            self.tools = [t for t in self.tools if t.name != name]

        def to_list(self):
            return [{'type': 'function', 'function': t.get_schema()} for t in self.tools]

    for modname, key, cls in [('core.utils.tool_utils', 'BaseTool', BaseTool), ('core.agent.tool', 'ToolSet', ToolSet)]:
        mod = ModuleType(modname)
        setattr(mod, key, cls)
        monkeypatch.setitem(sys.modules, modname, mod)
    return ToolSet


@pytest.mark.asyncio
async def test_request_local_offer_expires_at_ten_minutes_and_cannot_be_replayed(tmp_path, provider_tools):
    clock = N(now=1_000.0)
    store = FeedbackStore(tmp_path / "feedback.sqlite3", clock=lambda: clock.now)
    adapter = ChatFeedback(store)
    found = event()
    await adapter.remember(found, "型号", 5, sample_sources())
    await adapter.sent(found, [part("Text", text="已经发送的答案")], N(ok=True, message_id="msg-a"))
    follow = event("follow", text="型号的第二段有误", reply="msg-a")
    row = store.recent_snapshots(found.sid, "u")[0]
    clock.now += 599.99
    tool, prompt = await adapter.offer(follow)
    assert tool.name == "kira_kb_feedback" and row["id"] in prompt
    assert sample_sources()[2]["content"] not in prompt
    assert await adapter.offer(event("participant-b", user="b")) is None
    assert await adapter.offer(event("other-room", sid="test:gm:another")) is None
    assert "未提交" in await tool.execute(event("other-sid", sid="test:gm:other"), "拒绝串单", True)
    assert "未提交" in await tool.execute(found, "不能把工具借到另一个请求", True)
    assert "请填写用户原话" in await tool.execute(follow, "伪造原话", True, user_reported=True)
    assert "实际返回" in await tool.execute(follow, "型号的第二段有误", True, row["id"], source_index=7)
    assert "已记录" in await tool.execute(follow, "型号的第二段有误", True, row["id"], source_index=2, user_reported=True)
    entry, = store.list_tickets("pending")["items"]
    assert store.get_ticket(entry["id"])["snapshot"]["answer"] == "已经发送的答案"
    assert entry["source"] == "user_via_tool"
    clock.now += 0.01
    assert await adapter.offer(follow) is None
    assert "超过十分钟" in await tool.execute(follow, "已过期不能写", True, row["id"])
    assert store.list_tickets("pending")["total"] == 1


@pytest.mark.asyncio
async def test_unknown_quote_does_not_borrow_the_latest_reply(tmp_path, provider_tools):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    adapter = ChatFeedback(store)
    first = event()
    await adapter.remember(first, "第一人的查找", 5, sample_sources())
    await adapter.sent(first, [], N(ok=True, message_id="msg-a"))
    second = event("another", user="b")
    await adapter.remember(second, "第二人的查找", 5, sample_sources())
    await adapter.sent(second, [], N(ok=True, message_id="msg-b"))
    old_id = store.recent_snapshots(first.sid, "u")[0]["id"]
    next_turn = event("reply", text="这条不对", reply="msg-b")
    await adapter.remember(next_turn, "普通模式这轮又查了一次", 5, sample_sources())
    tool, prompt = await adapter.offer(next_turn)
    assert old_id not in prompt and prompt.endswith('[]')
    assert "不适用" in await tool.execute(next_turn, "这条不对", True, old_id)
    assert "弱反馈" in await tool.execute(next_turn, "这条不对", False, user_reported=True)
    item, = store.list_tickets("weak")["items"]
    assert store.get_ticket(item["id"])["snapshot"] is None
    mixed = event("mixed")
    mixed.messages.extend(second.messages)
    await adapter.remember(mixed, "多人消息，不猜谁在问", 5, sample_sources())
    assert await adapter.offer(mixed) is None


@pytest.mark.asyncio
async def test_failed_send_does_not_authorize_next_turn(tmp_path, provider_tools):
    adapter = ChatFeedback(FeedbackStore(tmp_path / "feedback.sqlite3"))
    first = event()
    await adapter.remember(first, "查资料", 5, [])
    assert await adapter.offer(first) is not None
    await adapter.sent(first, [], N(ok=False, message_id="not-delivered"))
    assert await adapter.offer(event("follow")) is None
