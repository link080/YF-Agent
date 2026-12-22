"""Per-chat serialization, bounded aggregation and versioned SQLite state."""

import asyncio
import json
import os
import sqlite3
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from itertools import islice

from loguru import logger
from customer.merge_settings import MergeSettings
from customer import checkpoints as cp


@dataclass
class Incoming:
    chat: str
    sender: str
    name: str
    item: str
    text: str
    image: str | bytes | None
    ws: object
    urgent: bool = False
    arrived: float = 0
    dequeued: float = 0
    received_at: str = ""
    merge_limit: int | None = None


def record_batch(history, batch):
    """Keep the original message boundaries. Never save attachment locations or OCR text."""
    for m in batch:
        mid = history.add_message_by_chat(
            m.chat, m.sender, m.item, "user", ("[图片]" if m.image is not None else "") + m.text,
            received_at=m.received_at or None,
        )
        cp.input_id(mid)
    return "\n".join(m.text for m in batch if m.text)


async def image_input(batch, text, reader, slots):
    from admin.escalation import detect_user_request
    from customer import booking

    images = [m.image for m in batch if m.image is not None]
    fields = {}
    if images:
        with cp.step("截图识别", 图片数=len(images)) as detail:
            if len(images) == 1 and not detect_user_request(text) and not booking.cancelled(text):
                try:
                    async with slots:
                        fields = await asyncio.wait_for(asyncio.to_thread(reader, images[0]), 25)
                    detail["识别结果"] = cp.fields(fields) or "未提取到字段"
                except Exception as exc:
                    detail["失败"] = type(exc).__name__
                    logger.warning("截图未识别 {}", type(exc).__name__)
            else:
                detail["跳过"] = "同批多图" if len(images) > 1 else "优先处理人工请求或取消"
    return {"has_image": bool(images), "image_fields": fields}


class Inbox:
    def __init__(self, handler):
        self.handler = handler
        self.settings = MergeSettings.from_env()
        self.queues = {}
        self.tasks = set()
        self._drafts = {}

    @property
    def window(self):
        return self.settings.wait(False)

    @window.setter
    def window(self, seconds):
        # Legacy callers set one interval for both text and images.
        self.settings = MergeSettings(seconds, seconds, self.settings.max_seconds, self.settings.max_messages)

    def push(self, msg):
        loop = asyncio.get_running_loop()
        if msg.chat not in self.queues:
            queue = deque()
            event = asyncio.Event()
            self.queues[msg.chat] = queue, event
            task = loop.create_task(self._run(msg.chat, queue, event))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        queue, event = self.queues[msg.chat]
        msg.arrived = time.perf_counter()
        msg.received_at = datetime.now().isoformat()
        queue.append((msg.arrived, msg))
        event.set()
        active = self._drafts.get(msg.chat)
        if active and not msg.urgent:
            batch, limit, changed = active
            if not changed.done() and any(m is msg for m in self._pending(batch, limit)):
                changed.set_result(None)

    def _pending(self, batch, limit):
        first = batch[0]
        queue, _ = self.queues[first.chat]
        for _, msg in islice(queue, max(0, limit - len(batch))):
            if msg.urgent or (msg.sender, msg.item, msg.ws) != (first.sender, first.item, first.ws):
                break
            yield msg

    async def resolve(self, batch, history, trace, generate, current):
        """Only commit a draft once it covers the buyer's messages through the send boundary."""
        chat = batch[0].chat
        limit = batch[0].merge_limit or self.settings.max_messages
        text = "\n".join(m.text for m in batch if m.text)
        if chat not in self.queues or any(m.urgent for m in batch):
            return await generate(text)
        queue, _ = self.queues[chat]
        # Respect batches already separated by a deadline, identity change or configured cap.
        if queue or len(batch) >= limit:
            result = await generate(text)
            return None if self.urgent_pending(chat) else result
        while True:
            changed = asyncio.get_running_loop().create_future()
            self._drafts[chat] = batch, limit, changed
            draft = asyncio.create_task(generate(text))
            try:
                await asyncio.wait((draft, changed), return_when=asyncio.FIRST_COMPLETED)
            finally:
                self._drafts.pop(chat, None)
                changed.cancel()
                if not draft.done():
                    draft.cancel()
                    await asyncio.gather(draft, return_exceptions=True)
            if draft.cancelled() and not self.urgent_pending(chat):
                # A short pause collects consecutive corrections without another full merge window.
                with cp.step("等待连续补充"):
                    await asyncio.sleep(min(0.25, self.settings.wait(False)))
            if self.urgent_pending(chat) or not current():
                trace.outcome = "已中断"
                return None
            result = None if draft.cancelled() else draft.result()
            extra = list(self._pending(batch, limit))
            if not extra:
                return result
            with cp.step("生成中合并消息", 追加条数=len(extra), 处理="按最新消息重新生成"):
                appended = record_batch(history, extra)
                for _ in extra:
                    queue.popleft()
                batch.extend(extra)
                trace.extend(batch)
                text = "\n".join(part for part in (text, appended) if part)

    def urgent_pending(self, chat):
        current = self.queues.get(chat)
        return bool(current and any(m.urgent for _, m in current[0]))

    async def _run(self, chat, queue, event):
        try:
            while queue:
                settings = self.settings
                start, first = queue.popleft()
                first.dequeued = time.perf_counter()
                first.merge_limit = settings.max_messages if settings.wait(False) else 1
                batch = [first]
                last = start
                while len(batch) < settings.max_messages and not batch[-1].urgent:
                    wait = settings.wait(batch[-1].image is not None)
                    deadline = min(start + settings.max_seconds, last + wait)
                    if not wait:
                        break
                    if not queue:
                        delay = deadline - time.perf_counter()
                        if delay <= 0:
                            break
                        event.clear()
                        try:
                            await asyncio.wait_for(event.wait(), delay)
                        except asyncio.TimeoutError:
                            break
                    # Use arrival timestamps even when a previous response occupied the worker.
                    received, msg = queue[0]
                    if received > deadline:
                        break
                    if (msg.sender, msg.item, msg.ws) != (first.sender, first.item, first.ws):
                        break
                    last = received
                    batch.append(queue.popleft()[1])
                try:
                    if any(m.urgent for m in batch):
                        await self.handler(batch)
                    else:
                        # Stop waiting for a slow API when the buyer cancels or asks for a person.
                        processing = asyncio.create_task(self.handler(batch))
                        try:
                            while not processing.done() and not self.urgent_pending(chat):
                                event.clear()
                                arrival = asyncio.create_task(event.wait())
                                try:
                                    await asyncio.wait(
                                        (processing, arrival), return_when=asyncio.FIRST_COMPLETED
                                    )
                                finally:
                                    arrival.cancel()
                                    await asyncio.gather(arrival, return_exceptions=True)
                            if processing.done():
                                await processing
                        finally:
                            if not processing.done():
                                processing.cancel()
                                await asyncio.gather(processing, return_exceptions=True)
                except Exception:
                    logger.exception("会话处理失败 {}", chat)
                del batch, first
        finally:
            self.queues.pop(chat, None)


class Sessions:
    def __init__(self, path):
        self.path = path
        self.idle = max(1, int(os.getenv("CHAT_IDLE_SECONDS", "1800")))
        self.manual_seconds = max(1, int(os.getenv("MANUAL_MODE_TIMEOUT", "3600")))
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            existing = {r[1] for r in db.execute("PRAGMA table_info(conversation_status)")}
            for col, kind in {
                "runtime": "TEXT",
                "revision": "INTEGER DEFAULT 0",
                "last_input": "REAL",
                "manual_until": "REAL",
                "history_start": "INTEGER DEFAULT 0",
            }.items():
                if col not in existing:
                    db.execute(f"ALTER TABLE conversation_status ADD COLUMN {col} {kind}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inbound_ids (id TEXT PRIMARY KEY, ts REAL);
                CREATE INDEX IF NOT EXISTS inbound_time ON inbound_ids(ts);
                CREATE TABLE IF NOT EXISTS quotes (id TEXT PRIMARY KEY, chat_id TEXT, payload TEXT,
                  created REAL, expires REAL, status TEXT);
                CREATE INDEX IF NOT EXISTS quotes_chat ON quotes(chat_id,created);
                CREATE TABLE IF NOT EXISTS reply_feedback (message_id INTEGER PRIMARY KEY,
                  chat_id TEXT, rating TEXT, correction TEXT, updated REAL);
                CREATE INDEX IF NOT EXISTS chat_messages ON messages(chat_id,id);
                CREATE TABLE IF NOT EXISTS reply_traces (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, started REAL NOT NULL,
                  inputs TEXT NOT NULL, reply_id INTEGER, payload TEXT NOT NULL,
                  issue_node TEXT, issue_note TEXT);
                CREATE INDEX IF NOT EXISTS traces_chat ON reply_traces(chat_id,id);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def claim(self, key):
        with self.db() as db:
            return (
                db.execute("INSERT OR IGNORE INTO inbound_ids VALUES (?,?)", (key, time.time())).rowcount
                == 1
            )

    @staticmethod
    def invalidate(db, chat):
        db.execute("UPDATE quotes SET status='invalid' WHERE chat_id=? AND status='valid'", (chat,))

    def manual(self, chat, enable=None):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT is_manual,manual_until FROM conversation_status WHERE chat_id=?", (chat,)
            ).fetchone()
            if enable is None:
                if not row or not row[0]:
                    return False
                if not row[1] or row[1] > now:
                    return True
                enable = False
            db.execute(
                "INSERT OR IGNORE INTO conversation_status(chat_id,last_active) VALUES (?,?)",
                (chat, now),
            )
            db.execute(
                """UPDATE conversation_status SET is_manual=?,manual_until=?,revision=revision+1,
                       runtime=NULL, booking_status=?,needs_human=0,alert_type=NULL,alert_reason=NULL,
                       history_start=(SELECT coalesce(max(id),0) FROM messages WHERE chat_id=?)
                       WHERE chat_id=?""",
                (
                    int(enable),
                    now + self.manual_seconds if enable else None,
                    "manual" if enable else "active",
                    chat,
                    chat,
                ),
            )
            self.invalidate(db, chat)
            return enable

    def expire(self, busy=()):
        now = time.time()
        with self.db() as db:
            db.execute("DELETE FROM inbound_ids WHERE ts<?", (now - 600,))
            db.execute("UPDATE quotes SET status='expired' WHERE status='valid' AND expires<=?", (now,))
            rows = db.execute(
                """SELECT chat_id,is_manual FROM conversation_status WHERE
                (last_input IS NOT NULL AND last_input<=? AND is_manual=0 AND booking_status!='idle')
                OR (is_manual=1 AND manual_until<=?)""",
                (now - self.idle, now),
            ).fetchall()
            for chat, _manual in rows:
                if chat in busy:
                    continue
                self.invalidate(db, chat)
                db.execute(
                    """UPDATE conversation_status SET runtime=NULL,revision=revision+1,
                           booking_status='idle',is_manual=0,manual_until=NULL,key_info=NULL,summary=NULL,
                           bargain_count=0,intent=NULL,confidence=NULL,
                           history_start=(SELECT coalesce(max(id),0) FROM messages WHERE chat_id=?)
                           WHERE chat_id=?""",
                    (chat, chat),
                )
                db.execute("DELETE FROM chat_bargain_counts WHERE chat_id=?", (chat,))

    async def sweep(self, inbox):
        while True:
            try:
                await asyncio.to_thread(self.expire, set(inbox.queues))
            except sqlite3.Error:
                logger.exception("清理超时会话失败")
            await asyncio.sleep(min(30, self.idle))

    def begin(self, msg):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO conversation_status(chat_id) VALUES (?)", (msg.chat,))
            row = db.execute("SELECT * FROM conversation_status WHERE chat_id=?", (msg.chat,)).fetchone()
            reset = not row["is_manual"] and (
                now - (row["last_input"] or 0) >= self.idle
                or (row["item_id"] and row["item_id"] != msg.item)
                or row["user_id"] != msg.sender
            )
            floor = row["history_start"]
            if reset:
                floor = db.execute(
                    "SELECT coalesce(max(id),0) FROM messages WHERE chat_id=?", (msg.chat,)
                ).fetchone()[0]
                self.invalidate(db, msg.chat)
                db.execute("DELETE FROM chat_bargain_counts WHERE chat_id=?", (msg.chat,))
            db.execute(
                """UPDATE conversation_status SET user_id=?,user_name=?,item_id=?,last_input=?,
                         last_active=?,history_start=?,revision=revision+1,runtime=?,summary=NULL
                         WHERE chat_id=?""",
                (
                    msg.sender,
                    msg.name,
                    msg.item,
                    now,
                    now,
                    floor,
                    None if reset else row["runtime"],
                    msg.chat,
                ),
            )
            if reset:
                db.execute(
                    "UPDATE conversation_status SET booking_status='active',key_info=NULL,bargain_count=0 WHERE chat_id=?",
                    (msg.chat,),
                )
            return row["revision"] + 1, floor, {} if reset else json.loads(row["runtime"] or "{}")

    def valid(self, chat, revision, allow_manual=False):
        with self.db() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM conversation_status WHERE chat_id=? AND revision=? AND (is_manual=0 OR ?)",
                    (chat, revision, allow_manual),
                ).fetchone()
            )

    def commit(self, chat, revision, result):
        with cp.step("保存会话") as detail:
            success = self._commit(chat, revision, result)
            detail["结果"] = "已保存" if success else "版本已更新"
            return cp.committed(result, success)

    def _commit(self, chat, revision, result):
        from admin.escalation import detect_escalation
        from admin.event_bus import event_bus

        state = snapshot(result)
        stage = state.get("booking_status", "active")
        quote = state.get("quote")
        handoff = bool(result.get("handoff"))
        alert = result.get("handoff") or detect_escalation(result)
        encode = lambda x: json.dumps(x, ensure_ascii=False)
        now = time.time()
        with self.db() as db:
            ok = db.execute(
                """UPDATE conversation_status SET runtime=?,booking_status=?,key_info=?,
                intent=?,confidence=?,bargain_count=?,is_manual=?,manual_until=?,needs_human=?,
                alert_type=?,alert_reason=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP
                WHERE chat_id=? AND revision=? AND is_manual=0""",
                (
                    encode(state),
                    stage,
                    encode(state.get("key_info", {})),
                    result.get("intent"),
                    result.get("confidence"),
                    result.get("bargain_count", 0),
                    int(handoff),
                    now + self.manual_seconds if handoff and stage != "pending_manual" else None,
                    int(bool(alert)),
                    *(alert or (None, None)),
                    chat,
                    revision,
                ),
            ).rowcount
            if not ok:
                return False
            db.execute(
                "UPDATE quotes SET status='invalid' WHERE chat_id=? AND status='valid' AND id!=?",
                (chat, quote["id"] if quote else ""),
            )
            if quote:
                db.execute(
                    "INSERT OR IGNORE INTO quotes VALUES(?,?,?,?,?,?)",
                    (quote["id"], chat, encode(quote), quote["created"], quote["expires"], "valid"),
                )
                if stage == "pending_manual":
                    db.execute("UPDATE quotes SET status='submitted' WHERE id=?", (quote["id"],))
            if alert:
                db.execute(
                    "INSERT INTO alerts(chat_id,alert_type,reason) VALUES (?,?,?)", (chat, *alert)
                )
        event_bus.publish({"type": "state_update", "chat_id": chat, "booking_status": stage})
        return True


def snapshot(state):
    return {
        k: state[k]
        for k in (
            "booking_status",
            "key_info",
            "quote",
            "screenshot",
            "bargain_count",
            "choices",
            "quote_requested",
        )
        if k in state
    }
