"""Booking rules for the chat channel only. All amounts come from the existing tool."""

import asyncio
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from functools import lru_cache

from utils import hotel_tools
from customer import checkpoints as cp, rates

FIELDS = {
    "hotel_name": "酒店",
    "room_type": "房型",
    "check_in": "入住",
    "check_out": "离店",
    "room_count": "间数",
    "guest_count": "人数",
}
REQUIRED = ("hotel_name", "check_in", "check_out")
_PENDING = {}
_TURN_PRICES = ContextVar("turn_prices", default=None)


@contextmanager
def quote_scope():
    """A retry can reuse the lookup, never the earlier draft, until this turn ends."""
    cache = {}
    token = _TURN_PRICES.set(cache)
    try:
        yield
    finally:
        cache.clear()
        _TURN_PRICES.reset(token)


REJECT = re.compile(r"不订|不要了|不下单|不确认|先等等|再想想|算了|先别|取消预订|^取消[。！!]*$")
MODIFY = re.compile(r"改|换|延长|提前|推迟|续住|变更|重新|加一|多住")
CONFIRM = re.compile(r"(?:确认下单|确认预订|确认预定)[。!！]*")
IMAGE_CONFIRM = re.compile(r"(?:对的?|是的?|没错|没问题|正确|确认|确认截图|截图正确)[。!！]*")
AGREE = re.compile(
    r"(?:好[的啊]?|行|可以|就这[个样]|订吧|帮我订|我要订|预订|下单|确认|确认下单|确认预订|确认预定)[。!！]*"
)


def describe(info):
    return "，".join(label + str(info[k]) for k, label in FIELDS.items() if info.get(k))


def merge(previous, changes):
    changes = {
        k: v.strip()
        for k, v in changes.items()
        if k in FIELDS and isinstance(v, str) and 0 < len(v.strip()) <= 72
    }
    result = dict(previous)
    if result.get("hotel_name") and changes.get("hotel_name", result["hotel_name"]) != result["hotel_name"]:
        result.pop("room_type", None)
    if result.get("check_in") and changes.get("check_in", result["check_in"]) != result["check_in"]:
        result.pop("check_out", None)
    result.update(changes)
    for key in ("guest_count", "room_count"):
        if key in result and not re.fullmatch("[1-9][0-9]?", result[key]):
            result.pop(key)
    return result


def missing(info):
    required = [FIELDS[k] for k in REQUIRED if not info.get(k)]
    if required:
        return "请补充" + "、".join(required) + "，我来查价。"
    try:
        start, end = (date.fromisoformat(info[k]) for k in ("check_in", "check_out"))
        if start >= date.today() and 0 < (end - start).days <= 30:
            return ""
    except ValueError:
        pass
    return "请核对入住、离店日期，住宿时间需为1到30晚。"


def valid(state):
    q = state.get("quote")
    return bool(
        q
        and q["expires"] > time.time()
        and q["fields"] == state.get("key_info")
        and not missing(q["fields"])
        and q["fields"].get("room_type")
        and q.get("total")
        and q["price"]
        and q["hotel_id"]
    )


def valid_prices(state):
    offers = state.get("room_prices") or {}
    info = state.get("key_info") or {}
    return bool(
        offers and state.get("rates_expire", 0) > time.time()
        and list(offers) == state.get("choices")
        and not info.get("room_type") and not missing(info)
    )


def reset(stage="active", **extra):
    return (
        dict(booking_status=stage, quote=None, screenshot=None, choices=[], quote_requested=False)
        | extra
    )


def image_candidate(state):
    """同一会话内，截图只补充或覆盖已有订房字段，不能带入旧报价。"""
    current = state.get("image_fields") or {}
    pending = state.get("screenshot") or {}
    if state.get("has_image") and not any(current.get(k) for k in FIELDS):
        return {}
    fields = merge(merge({}, pending), state.get("key_info") or {})
    fields = merge(fields, current)
    source = current if state.get("has_image") else pending
    if source.get("nights"):
        fields["nights"] = source["nights"]
    return fields


def review_image(state, changes=None, *, uncertain=False):
    candidate = image_candidate(state)
    fields = merge(candidate, changes or {})
    if any(fields.get(k) != candidate.get(k) for k in ("check_in", "check_out")):
        fields.pop("nights", None)
        if fields.get("check_in") and fields.get("check_out"):
            try:
                nights = (date.fromisoformat(fields["check_out"]) - date.fromisoformat(fields["check_in"])).days
                if 0 < nights <= 30:
                    fields["nights"] = str(nights)
            except ValueError:
                pass
    if not any(k in fields for k in FIELDS):
        return reset(key_info={}, reply_task="unreadable", response="图片没能识别清楚，请发酒店全名、入住和离店日期。")
    reply = describe(fields)
    if state.get("has_image") and not state.get("image_fields"):
        reply = "截图没能识别清楚，按您发的文字记录了" + reply
    issue = missing(fields)
    if uncertain:
        task = "clarify"
        reply += "。我没能确定您要修改哪些条件，请直接发需要更改的内容。"
    elif issue:
        task = "collect"
        reply += "。" + issue
    else:
        task = "review"
        reply += "对吗？"
    return reset("review_image", key_info={}, screenshot=fields, reply_task=task, response=reply)


def cancelled(text):
    return any(
        REJECT.search(line)
        and not re.search(r"吗|么|如何|怎么|[?？]|政策|查价|报价|多少钱", line)
        and not re.search(r"不订.{0,12}(?:改为|改成|换成|改订|我要)", line)
        for line in text.splitlines()
    )


def handoff(state, kind, reason):
    """Record an internal alert without generating a buyer-facing message."""
    return reset(
        "manual", response="-", handoff=(kind, reason),
        key_info=state.get("key_info") or {}, screenshot=state.get("screenshot"),
    )


def guard(state):
    from admin.escalation import detect_user_request

    text = state["user_msg"].strip()
    stage = state.get("booking_status", "active")
    if detect_user_request(text):
        return handoff(state, "user_request", "客户请求人工")
    if cancelled(text):
        return reset(
            "cancelled", key_info={}, response="好的，先不继续预订。已有订单如需取消，请联系人工核实。"
        )
    if state.get("has_image"):
        # 有配文时先融合，不能把同批的“确认”应用到旧截图或旧报价。
        return None if text else review_image(state)
    if stage == "review_image" and IMAGE_CONFIRM.fullmatch(text):
        return reset(
            "collecting", key_info=merge({}, state.get("screenshot") or {}), intent="查询价格"
        ) | {"quote_requested": True}
    if text in ("不行", "不行。", "不要", "不用了", "先不", "再等等", "再考虑一下", "暂时不需要"):
        return reset("cancelled", key_info={}, response="好的，先不继续预订。")
    if (
        text in ("重新查价", "重新报价", "再查一下")
        and state.get("key_info")
        and stage != "review_image"
    ):
        return reset("collecting", intent="查询价格", quote_requested=True)
    if stage in ("quoted", "awaiting_final") and AGREE.fullmatch(text):
        if not valid(state):
            return reset("collecting", reply_task="expired", response="原报价已失效，请回复“重新查价”核实最新价格。")
        if stage == "awaiting_final" and CONFIRM.fullmatch(text):
            return {
                "booking_status": "pending_manual",
                "intent": "下单预订",
                "handoff": ("booking_done", "客户确认报价，等待人工核实和下单"),
                "response": "-",
            }
        return {
            "booking_status": "awaiting_final",
            "reply_task": "final",
            "intent": "下单预订",
            "response": describe(state["key_info"])
            + "，" + rates.summary(state["quote"])
            + "。确认无误请回复“确认下单”，由人工核实。",
        }
    if stage in ("choose_hotel", "choose_room"):
        choices = state.get("choices", [])
        if stage == "choose_room" and AGREE.fullmatch(text):
            return {"response": "您想订哪种房型？", "intent": "查询价格"}
        selected = text
        if re.fullmatch(r"[1-9][0-9]?", text) and int(text) <= len(choices):
            selected = choices[int(text) - 1]
        elif stage == "choose_hotel" and text not in choices:
            # Accept a unique branch suffix such as 沪太路店, never a shared fragment.
            short = _hotel_key(re.sub(r"(?:那家|这家|吧)$", "", text))
            hits = [name for name in choices if _hotel_key(name).endswith(short)]
            if len(short) >= 2 and len(hits) == 1:
                selected = hits[0]
        if selected in choices:
            key = "hotel_name" if stage == "choose_hotel" else "room_type"
            return reset(
                "collecting", key_info={**state["key_info"], key: selected}, intent="查询价格"
            ) | {"quote_requested": True}
    return None


_hotel_key = hotel_tools.hotel_key


@lru_cache(maxsize=1)
def _hotels(mtime):
    return hotel_tools._load_hotel_db()


def _candidates(name):
    hotels = _hotels(hotel_tools.hotel_database_version())
    return hotel_tools.hotel_matches(hotels, name)[1]


@lru_cache(maxsize=1)
def _slots():
    # main.py reads .env after importing the graph.
    return threading.BoundedSemaphore(max(1, int(os.getenv("CHAT_PRICE_CONCURRENCY", "2"))))


def _query(name, start, end, hotel_id):
    with _slots():
        return json.loads(hotel_tools.search_hotel_price(name, start, end, hotel_id=hotel_id, with_nightly=True))


async def _shared(key):
    try:
        return await asyncio.to_thread(_query, *key)
    finally:
        _PENDING.pop(key, None)


def select(kind, names):
    choices = list(dict.fromkeys(names))[:5]
    label = "门店" if kind == "hotel" else "房型"
    text = (
        "请选择"
        + label
        + "，回复序号或补充全名：\n"
        + "\n".join(f"{i}. {n}" for i, n in enumerate(choices, 1))
    )
    return reset("choose_" + kind, response=text, reply_task="choose") | {"choices": choices}


async def fetch_quote(state):
    info = dict(state.get("key_info", {}))
    issue = missing(info)
    try:
        hotels = []
        if info.get("hotel_name"):
            with cp.step("本地门店匹配") as detail:
                hotels = await asyncio.to_thread(_candidates, info["hotel_name"])
                detail["匹配数"] = len(hotels)
        if len({h["酒店名"] for h in hotels}) > 1:
            return select("hotel", [h["酒店名"] for h in hotels])
        if issue:
            return reset("collecting", response=issue, reply_task="collect") | {"quote_requested": True}
        if not hotels:
            return handoff(state, "unknown_hotel", "门店未匹配，请人工核价")
        if len(hotels) > 1:
            raise ValueError("duplicate hotel name")
        hotel = hotels[0]
        key = (hotel["酒店名"], info["check_in"], info["check_out"], hotel["酒店ID"])
        cache = _TURN_PRICES.get()
        terms = (key, info.get("room_type"), info.get("room_count"), info.get("guest_count"))
        ttl = max(1, int(os.getenv("QUOTE_TTL_SECONDS", "300")))
        now = time.time()
        if cache is not None and terms in cache and cache[terms][1] > now:
            lookup, expires = cache[terms]
            source = "本轮条件未变，复用查价"
        else:
            source = "合并查询" if key in _PENDING else "新查询"
            if key not in _PENDING:
                _PENDING[key] = asyncio.create_task(_shared(key))
            lookup, expires = _PENDING[key], now + ttl
            if cache is not None:
                cache.clear()
                cache[terms] = lookup, expires
        with cp.step("获取房价", 请求=source) as detail:
            data = await asyncio.shield(lookup)
        with cp.step("核验门店、日期与价格") as detail:
            if (
                data.get("error")
                or not hotel["酒店ID"]
                or data.get("酒店ID") != key[3]
                or data.get("入住日期") != key[1]
                or data.get("离店日期") != key[2]
            ):
                raise ValueError("unverified quote")
            full, offers = rates.verified(data, info)
            room = info.get("room_type")
            if not offers or (room in full and room not in offers):
                raise ValueError("incomplete or ambiguous price")
            detail.update(可选房型数=len(offers), 核价晚数=next(iter(offers.values()))["nights"])
            info["hotel_name"] = key[0]
            if room not in offers:
                info.pop("room_type", None)
            text = rates.render(*rates.layout(info, offers))
    except Exception as exc:
        from loguru import logger

        cp.note(失败类型=type(exc).__name__)
        logger.warning("查价未取得唯一有效报价 {}", type(exc).__name__)
        return handoff(state, "tool_failure", "查价失败或房价有歧义")
    now = time.time()
    if room not in offers:
        return reset(
            "choose_room", key_info=info, reply_task="room_prices", response=text,
            choices=list(offers), room_prices=offers, rates_expire=expires,
        )
    quote = dict(
        id=uuid.uuid4().hex, hotel_id=key[3], fields=info, created=now, expires=expires, **offers[room]
    )
    return reset("quoted", reply_task="quote", key_info=info, response=text, quote=quote)
