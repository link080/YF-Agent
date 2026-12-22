"""Per-turn diagnostics. Independent of LangGraph state and model context."""
import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import wraps

from loguru import logger

_current = ContextVar("reply_trace", default=None)
_active_step = ContextVar("reply_trace_step", default=None)
_fields = {"hotel_name": "酒店", "room_type": "房型", "check_in": "入住", "check_out": "离店",
           "room_count": "间数", "guest_count": "人数", "nights": "晚数"}
_routes = {"intent": "意图识别", "image_review": "图文合并", "quote": "查价", "finish": "生成回复"}
_tasks = {"collect": "补全条件", "review": "截图核对", "choose": "选择门店或房型", "quote": "报价", "room_prices": "分房型报价",
          "final": "最终核对", "clarify": "澄清修改", "expired": "报价过期", "unreadable": "截图不清"}


def fields(info):
    """Only store known booking fields, never OCR text or unrestricted graph state."""
    values = {}
    for key, label in _fields.items():
        value = (info or {}).get(key)
        if not isinstance(value, (str, int)) or not value:
            continue
        text = str(value)[:80]
        if key in ("hotel_name", "room_type"):
            text = re.sub(r"https?://\S+|\d{7,}|[\w.+-]+@[\w.-]+", "＊＊＊", text)
        values[label] = text
    return values


def _ms(seconds):
    return round(max(0, seconds) * 1000, 2)


class Turn:
    def __init__(self, batch, mode):
        self.chat = batch[0].chat
        now = time.perf_counter()
        self.start = batch[0].arrived or now
        self.started = time.time() - (now - self.start)
        self.inputs = []
        self.reply = None
        self.outcome = "未投递"
        self.steps = []
        queued = batch[0].dequeued or self.start
        last = batch[-1].arrived or self.start
        self.data = dict(mode=mode, steps=self.steps, count=len(batch),
                         images=sum(m.image is not None for m in batch),
                         queue_ms=_ms(queued - self.start), merge_ms=_ms(now - queued),
                         last_ms=_ms(last - self.start), source="", before={}, after=None)
        if batch[0].arrived:
            self.steps.append(dict(name="排队", start=0, ms=self.data["queue_ms"], depth=0, info={}))
            self.steps.append(dict(name="合并消息", start=self.data["queue_ms"], ms=self.data["merge_ms"],
                                   depth=0, info={"消息数": len(batch), "图片数": self.data["images"]}))

    def extend(self, batch):
        self.data.update(count=len(batch), images=sum(m.image is not None for m in batch),
                         last_ms=_ms(batch[-1].arrived - self.start))

    def stored(self, result, committed):
        if not committed:
            self.outcome = "状态已更新，停止回复"
            return
        handoff = result.get("handoff")
        self.data.update(
            after=fields(result.get("screenshot") or result.get("key_info")),
            intent=result.get("intent"), task=_tasks.get(result.get("reply_task")),
            source="silent" if handoff else result.get("reply_source", "direct"),
            stage=result.get("booking_status"), handoff=handoff[1] if handoff else None,
        )
        if handoff:
            self.outcome = "静默转人工"
        elif result.get("response") == "-":
            self.outcome = "无需回复"

    def save(self, path):
        self.data["total_ms"] = _ms(time.perf_counter() - self.start)
        self.data["outcome"] = self.outcome
        try:
            # A timed-out OCR worker can finish after its awaiting coroutine was cancelled.
            self.data["steps"] = [s for s in self.steps if "ms" in s]
            payload = json.dumps(self.data, ensure_ascii=False, allow_nan=False)
            with closing(sqlite3.connect(path, timeout=0.1)) as db, db:
                db.execute(
                    """INSERT INTO reply_traces(chat_id,started,inputs,reply_id,payload)
                       SELECT ?,?,?,?,? WHERE EXISTS
                       (SELECT 1 FROM conversation_status WHERE chat_id=?)""",
                    (self.chat, self.started, json.dumps(self.inputs), self.reply, payload, self.chat),
                )
        except Exception as exc:
            logger.warning("检查点保存失败 {}", type(exc).__name__)


@contextmanager
def turn(sessions, batch, mode):
    trace = Turn(batch, mode)
    token = _current.set(trace)
    parent = _active_step.set(None)
    try:
        yield trace
    except asyncio.CancelledError:
        trace.outcome = "已中断"
        raise
    except Exception as exc:
        trace.outcome = "执行失败"
        trace.data["error"] = type(exc).__name__
        raise
    finally:
        _active_step.reset(parent)
        _current.reset(token)
        trace.save(sessions.path)


@contextmanager
def step(name, **info):
    trace = _current.get()
    parent = _active_step.get()
    if trace is None or (parent and "ms" in parent):
        yield info
        return
    start = time.perf_counter()
    entry = dict(name=name, start=_ms(start - trace.start), depth=parent["depth"] + 1 if parent else 0, info=info)
    trace.steps.append(entry)
    token = _active_step.set(entry)
    try:
        yield info
    except (Exception, asyncio.CancelledError) as exc:
        entry["error"] = type(exc).__name__
        raise
    finally:
        entry["ms"] = _ms(time.perf_counter() - start)
        _active_step.reset(token)


def note(**info):
    entry = _active_step.get()
    if entry and "ms" not in entry:
        entry["info"].update(info)


def model():
    return os.getenv("MODEL_NAME", "qwen-max")[:80]


def node(label):
    def decorate(fn):
        @wraps(fn)
        async def run(state, *args, **kwargs):
            with step(label) as info:
                result = await fn(state, *args, **kwargs)
                if result.get("next_step"):
                    info["去向"] = _routes.get(result["next_step"])
                if result.get("intent"):
                    info["意图"] = result["intent"]
                if result.get("reply_task"):
                    info["任务"] = _tasks.get(result["reply_task"])
                if result.get("handoff"):
                    info["接管原因"] = result["handoff"][1]
                if "key_info" in result or "screenshot" in result:
                    info["订房条件"] = fields(result.get("screenshot") or result.get("key_info"))
                return result
        return run
    return decorate


def input_id(mid):
    trace = _current.get()
    if trace and isinstance(mid, int):
        trace.inputs.append(mid)


def sent(mid):
    trace = _current.get()
    if trace:
        trace.reply = mid if isinstance(mid, int) else None
        trace.outcome = "已回复"


def committed(result, success):
    trace = _current.get()
    if trace:
        trace.stored(result, success)
    return success
