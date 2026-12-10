"""保存真实检索现场和待审工单；不依赖聊天框架、知识库写入或模型。"""

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

TOOL_WINDOW = 10 * 60
SNAPSHOT_TTL = 7 * 24 * 60 * 60
STATUSES = ("pending", "weak", "retest", "closed")
DECISIONS = ("", "content_error", "retrieval", "answer_style", "no_problem")
SOURCES = ("model_tool", "user_via_tool")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY NOT NULL,
    sid TEXT NOT NULL,
    speaker_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    question TEXT NOT NULL,
    query TEXT NOT NULL,
    result_limit INTEGER NOT NULL,
    sources TEXT NOT NULL,
    messages TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshot_scope ON snapshots(sid, speaker_id, created_at);
CREATE INDEX IF NOT EXISTS snapshot_event ON snapshots(sid, event_id);
CREATE INDEX IF NOT EXISTS snapshot_age ON snapshots(created_at);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY NOT NULL,
    sid TEXT NOT NULL,
    speaker_id TEXT NOT NULL,
    snapshot_id TEXT REFERENCES snapshots(id) ON DELETE RESTRICT,
    source TEXT NOT NULL,
    source_index INTEGER,
    feedback TEXT NOT NULL,
    supplement TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_snapshot ON tickets(snapshot_id);
CREATE INDEX IF NOT EXISTS ticket_queue ON tickets(status, created_at);
CREATE INDEX IF NOT EXISTS ticket_scope ON tickets(sid, speaker_id, snapshot_id);
PRAGMA user_version=1;
"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _snapshot(row):
    if row is None:
        return None
    value = dict(row)
    value["limit"] = value.pop("result_limit")
    value["sources"] = json.loads(value["sources"])
    value["messages"] = json.loads(value["messages"])
    value["answer"] = "\n".join(m["text"] for m in value["messages"] if m["text"])
    return value


class FeedbackStore:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            elif version != 1:
                raise ValueError("反馈数据版本不受当前插件支持。")
        self.prune_expired()

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def prune_expired(self):
        with self._db(write=True) as db:
            return self._prune(db, self.clock())

    @staticmethod
    def _prune(db, now):
        return db.execute(
            "DELETE FROM snapshots WHERE created_at <= ? AND NOT EXISTS "
            "(SELECT 1 FROM tickets WHERE snapshot_id = snapshots.id)", (now - SNAPSHOT_TTL,)
        ).rowcount

    def record_snapshot(self, *, sid, speaker_id, event_id, query, limit, sources, question=""):
        ident = uuid4().hex
        with self._db(write=True) as db:
            now = self.clock()
            self._prune(db, now)
            db.execute(
                "INSERT INTO snapshots(id,sid,speaker_id,event_id,question,query,result_limit,sources,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (ident, sid, speaker_id, event_id, question, query, limit, _json(sources), now),
            )
        return ident

    def record_sent(self, *, sid, event_id, message_id, text):
        with self._db(write=True) as db:
            rows = db.execute(
                "SELECT id,messages FROM snapshots WHERE sid=? AND event_id=? AND created_at>?",
                (sid, event_id, self.clock() - SNAPSHOT_TTL),
            ).fetchall()
            for row in rows:
                messages = json.loads(row["messages"])
                if not any(m["message_id"] == message_id for m in messages):
                    messages.append({"message_id": message_id, "text": text})
                    db.execute("UPDATE snapshots SET messages=? WHERE id=?", (_json(messages), row["id"]))

    def recent_snapshots(self, sid, speaker_id, *, max_age=TOOL_WINDOW, limit=10):
        with self._db() as db:
            now = self.clock()
            rows = db.execute(
                "SELECT * FROM snapshots WHERE sid=? AND speaker_id=? AND created_at>? AND created_at<=? "
                "ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (sid, speaker_id, now - min(max_age, SNAPSHOT_TTL), now, limit),
            )
            return [_snapshot(r) for r in rows]

    def submit_ticket(self, *, sid, speaker_id, snapshot_id, feedback, clear,
                      source="model_tool", source_index=None, ticket_id=None, window_id=None):
        if not isinstance(feedback, str) or not (0 < len(feedback.strip()) <= 4000):
            raise ValueError("反馈需要填写 1 到 4000 个字符。")
        if type(clear) is not bool or source not in SOURCES:
            raise ValueError("反馈类型无效。")
        if any(v is not None and (not isinstance(v, str) or not v) for v in (snapshot_id, ticket_id)):
            raise ValueError("记录编号无效。")
        feedback = feedback.strip()
        with self._db(write=True) as db:
            now = self.clock()
            target = db.execute(
                "SELECT * FROM snapshots WHERE sid=? AND speaker_id=? AND created_at>? AND created_at<=? "
                "AND (? IS NULL OR id=?) ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (sid, speaker_id, now - TOOL_WINDOW, now, snapshot_id or window_id, snapshot_id or window_id),
            ).fetchone()
            if target is None:
                raise ValueError("没有对应的检索记录，或已超过十分钟。")
            if source_index is not None and (
                snapshot_id is None or type(source_index) is not int
                or not 1 <= source_index <= len(json.loads(target["sources"]))
            ):
                raise ValueError("请从这次实际返回的原文中选择条目。")
            status = "pending" if clear and snapshot_id else "weak"
            if ticket_id is not None:
                prior = db.execute(
                    "SELECT * FROM tickets WHERE id=? AND sid=? AND speaker_id=?",
                    (ticket_id, sid, speaker_id),
                ).fetchone()
                if prior is None:
                    raise LookupError("找不到可补充的反馈。")
                if prior["status"] != "weak" or status != "pending":
                    raise ValueError("只能为弱反馈补充明确的反馈和检索记录。")
                if prior["snapshot_id"] not in (None, snapshot_id):
                    raise ValueError("不能替换此工单已有的证据。")
                db.execute(
                    "UPDATE tickets SET supplement=?,snapshot_id=?,source_index=?,status=?,updated_at=? WHERE id=?",
                    (feedback, snapshot_id, source_index, status, now, ticket_id),
                )
            else:
                prior = db.execute(
                    "SELECT id FROM tickets WHERE sid=? AND speaker_id=? AND snapshot_id IS ? "
                    "AND source=? AND source_index IS ? AND feedback=? LIMIT 1",
                    (sid, speaker_id, snapshot_id, source, source_index, feedback),
                ).fetchone()
                if prior:
                    return self._ticket(db, prior["id"])
                ticket_id = uuid4().hex
                db.execute(
                    "INSERT INTO tickets(id,sid,speaker_id,snapshot_id,source,source_index,feedback,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (ticket_id, sid, speaker_id, snapshot_id, source, source_index, feedback, status, now, now),
                )
            return self._ticket(db, ticket_id)

    @staticmethod
    def _ticket(db, ident):
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ident,)).fetchone()
        if row is None:
            return None
        ticket = dict(row)
        ticket["snapshot"] = _snapshot(db.execute(
            "SELECT * FROM snapshots WHERE id=?", (ticket["snapshot_id"],),
        ).fetchone())
        return ticket

    def get_ticket(self, ident):
        with self._db() as db:
            return self._ticket(db, ident)

    def list_tickets(self, status, *, limit=30, offset=0):
        if status not in STATUSES:
            raise ValueError("反馈队列不存在。")
        with self._db() as db:
            db.execute("BEGIN")
            counts = dict.fromkeys(STATUSES, 0)
            counts.update(db.execute("SELECT status,count(*) FROM tickets GROUP BY status"))
            rows = db.execute(
                "SELECT id,status,feedback,source,created_at FROM tickets WHERE status=? "
                "ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?", (status, limit, offset),
            )
            return {"items": [dict(r) for r in rows], "total": counts[status], "counts": counts}

    def delete_tickets(self, ticket_ids: list[str]) -> int:
        if (
            not isinstance(ticket_ids, list)
            or not 1 <= len(ticket_ids) <= 100
            or any(not isinstance(ident, str) or not ident.strip() or len(ident) > 128 for ident in ticket_ids)
            or len(set(ticket_ids)) != len(ticket_ids)
        ):
            raise ValueError("请选择 1 至 100 条不重复的反馈工单。")
        placeholders = ",".join("?" for _ in ticket_ids)
        with self._db(write=True) as db:
            deleted = db.execute(f"DELETE FROM tickets WHERE id IN ({placeholders})", ticket_ids).rowcount
            if deleted != len(ticket_ids):
                raise LookupError("部分工单已不存在，请刷新列表后重试。")
            return deleted

    def mark_corrected(self, ident):
        with self._db(write=True) as db:
            return bool(db.execute(
                "UPDATE tickets SET status='retest',decision='content_error',updated_at=? "
                "WHERE id=? AND status<>'closed'", (self.clock(), ident),
            ).rowcount)

    def update_ticket(self, ident, *, status, decision, note):
        if status not in STATUSES or decision not in DECISIONS:
            raise ValueError("反馈状态或审核结论无效。")
        if not isinstance(note, str) or len(note) > 4000:
            raise ValueError("审核备注最多 4000 个字符。")
        with self._db(write=True) as db:
            changed = db.execute(
                "UPDATE tickets SET status=?,decision=?,note=?,updated_at=? WHERE id=?",
                (status, decision, note.strip(), self.clock(), ident),
            ).rowcount
            if not changed:
                raise LookupError("找不到反馈工单。")
            return self._ticket(db, ident)
