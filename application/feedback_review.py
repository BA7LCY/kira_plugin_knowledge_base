"""鉴权入口之后的反馈审核与订正用例。"""

import asyncio
import sqlite3

from .corrections import CorrectionConflict


class FeedbackReview:
    def __init__(self, store, corrections):
        self.store = store
        self.corrections = corrections

    async def listing(self, status, page, page_size):
        size = max(1, min(100, page_size))
        return await asyncio.to_thread(self.store.list_tickets, status, limit=size,
                                       offset=(max(1, min(1_000_000, page)) - 1) * size)

    async def ticket(self, ident):
        ticket = await asyncio.to_thread(self.store.get_ticket, ident)
        if ticket is None:
            raise LookupError("找不到反馈工单。")
        return ticket

    async def update(self, ident, data):
        return await asyncio.to_thread(
            self.store.update_ticket, ident, status=data.get("status"),
            decision=data.get("decision", ""), note=data.get("note", ""),
        )

    async def delete(self, data):
        deleted = await asyncio.to_thread(self.store.delete_tickets, data.get("ticket_ids"))
        return {"deleted_count": deleted}

    async def _match_ticket(self, key, ident):
        if ident is None:
            return None
        if not isinstance(ident, str) or not ident:
            raise ValueError("工单编号无效。")
        ticket = await self.ticket(ident)
        sources = (ticket["snapshot"] or {}).get("sources", [])
        if not any((s["kb_id"], s["doc_id"], s["chunk_id"]) == key for s in sources):
            raise ValueError("这个文本块不在工单证据中。")
        return ticket

    async def save(self, kb_id, doc_id, chunk_id, data):
        key = (kb_id, doc_id, chunk_id)
        ticket = await self._match_ticket(key, data.get("feedback_id"))
        result = await self.corrections.apply(*key, data.get("text"), data.get("revision"))
        if ticket:
            try:
                result["feedback_moved_to_retest"] = await asyncio.to_thread(self.store.mark_corrected, ticket["id"])
            except sqlite3.Error:
                result["feedback_moved_to_retest"] = False
        return result
