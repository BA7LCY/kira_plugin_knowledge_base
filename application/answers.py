"""网页和聊天共享原文与引用；不对排序分数再加工。"""

from collections import OrderedDict
from time import monotonic


def evidence(rows):
    return [
        {
            "ref": i,
            "document": row["doc_name"],
            "library": row["kb_name"],
            "chunk": row["chunk_index"],
            "text": row["content"],
        }
        for i, row in enumerate(rows, 1)
    ]


def format_evidence(items):
    return "\n\n".join(
        f"[{i['ref']}] {i['document']} · 文本块 #{i['chunk']}\n{i['text']}"
        for i in items
    )


class Citations:
    def __init__(self):
        self.items = OrderedDict()

    def remember(self, session, items):
        if not session:
            return
        self.items[session] = (monotonic(), items)
        self.items.move_to_end(session)
        while len(self.items) > 256:
            self.items.popitem(last=False)

    def get(self, session, ref, allowed):
        stamp, rows = self.items.get(session, (0, []))
        if monotonic() - stamp > 3600 or not 1 <= ref <= len(rows):
            return None
        row = rows[ref - 1]
        return row if row["library"] in allowed else None
