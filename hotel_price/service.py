"""查价用例：收集条件 → 确认酒店 → 复用实时抓取 → 筛选房型。"""
import difflib
import json
import os
import re
import threading
from datetime import date, timedelta
from functools import lru_cache

from utils import hotel_tools
from .parser import extract, now_local

FIELDS = ("hotel_name", "room_type", "check_in", "check_out")
try:
    QUERY_WORKERS = max(1, min(8, int(os.getenv("HOTEL_QUERY_WORKERS", "3"))))
except ValueError:
    QUERY_WORKERS = 3
_QUERY_SLOT = threading.BoundedSemaphore(QUERY_WORKERS)


normalize_name = hotel_tools.hotel_key


@lru_cache(maxsize=2)
def _database(version):
    return hotel_tools._load_hotel_db()


def hotel_database():
    return _database(hotel_tools.hotel_database_version())


def candidates_for(keyword, hotels):
    needle = normalize_name(keyword)
    if not needle:
        return []
    kind, matches = hotel_tools.hotel_matches(hotels, keyword)
    brand, _ = hotel_tools.split_brand(needle)
    candidates = []
    for hotel in matches or hotels:
        name = normalize_name(hotel["酒店名"])
        if not name:
            continue
        # Similarity is only for suggestions. Never propose another brand.
        if not matches and brand and normalize_name(hotel.get("品牌名") or "") != brand:
            continue
        exact = kind == "exact"
        contains = bool(matches)
        score = 1.0 if exact else (0.9 if contains else difflib.SequenceMatcher(None, needle, name).ratio())
        if score >= 0.55:
            candidates.append({
                "hotel_id": hotel["酒店ID"], "hotel_name": hotel["酒店名"],
                "city": hotel["城市名"], "brand": hotel["品牌名"],
                "score": round(score, 3), "exact": exact, "contains": contains,
            })
    return sorted(candidates, key=lambda h: (-h["score"], h["hotel_name"]))[:5]


def room_matches(requested, actual):
    def clean(value):
        value = re.sub(r"\s|[()（）]", "", value).replace("标间", "标准间")
        return value.replace("大床房", "大床").replace("双床房", "双床")
    return clean(requested) in clean(actual)


def query(payload):
    state_in = payload.get("state", {})
    if not isinstance(state_in, dict):
        raise ValueError("state 必须是对象")
    state = {k: str(state_in.get(k) or "").strip()[:160] for k in FIELDS}
    state["hotel_id"] = str(state_in.get("hotel_id") or "")[:80]
    state["checkout_defaulted"] = state_in.get("checkout_defaulted") is True
    state["nights_explicit"] = state_in.get("nights_explicit") is True or bool(
        state["check_out"] and not state["checkout_defaulted"])
    message = payload.get("message", "")
    if not isinstance(message, str) or len(message) > 2000:
        raise ValueError("消息应为 2000 字以内的文字")
    fields = payload.get("fields", {})
    if not isinstance(fields, dict) or any(k not in FIELDS for k in fields):
        raise ValueError("查询条件格式不正确")
    if any(not isinstance(v, str) or len(v) > 160 for v in fields.values()):
        raise ValueError("查询条件应为 160 字以内的文字")
    updates, notice = extract(message) if message.strip() else ({}, None)
    updates.update(fields)
    if "nights" in updates or updates.get("check_out"):
        state["nights_explicit"] = True
    if "check_out" in updates and not updates["check_out"]:
        del updates["check_out"]
        updates["nights"] = 1
        state["check_out"] = ""
        state["checkout_defaulted"] = True
        state["nights_explicit"] = False
    if "hotel_name" in updates:
        state["hotel_id"] = ""
    # 改入住日期后，沿用此前晚数；绝不沿用一个过期的离店日期。
    nights = state_in.get("nights", 1)
    if not isinstance(nights, int) or isinstance(nights, bool):
        nights = 1
    try:
        nights = (date.fromisoformat(state["check_out"]) - date.fromisoformat(state["check_in"])).days
    except ValueError:
        pass
    if not 1 <= nights <= 30:
        nights = 1
    for key in FIELDS:
        if key in updates:
            state[key] = updates[key].strip()
    if "nights" in updates:
        nights = updates["nights"]
    if not 1 <= nights <= 30:
        return _reply("needs_input", "请将住宿晚数设为 1 至 30 晚。", state, notice)
    state["nights"] = nights
    if "check_out" in updates:
        state["checkout_defaulted"] = False
    elif state["check_in"] and ("check_in" in updates or "nights" in updates or not state["check_out"]):
        try:
            start = date.fromisoformat(state["check_in"])
            state["check_out"] = (start + timedelta(days=nights)).isoformat()
            state["checkout_defaulted"] = not state["nights_explicit"]
        except ValueError:
            state["check_out"] = ""
    missing = [label for key, label in (("hotel_name", "酒店名称（建议包含城市和分店）"),
                                        ("room_type", "房型"), ("check_in", "入住日期")) if not state[key]]
    if missing:
        return _reply("needs_input", "请补充" + "、".join(missing) + "，我会继续查询。", state, notice)
    try:
        start, end = date.fromisoformat(state["check_in"]), date.fromisoformat(state["check_out"])
        if start < now_local().date():
            raise ValueError("入住日期不能早于今天")
        if not 1 <= (end - start).days <= 30:
            raise ValueError("离店日期必须晚于入住日期，且住宿不超过 30 晚")
    except ValueError as exc:
        return _reply("needs_input", f"请检查日期：{exc}。可填写 YYYY-MM-DD，或说“明天入住”。", state, notice)
    state["nights"] = (end - start).days

    hotels = hotel_database()
    if not hotels:
        return _reply("error", "酒店库为空，请确认 data/hotels.xlsx 存在且包含酒店记录。", state, notice)
    selected = None
    selected_id = payload.get("selected_hotel_id") or state["hotel_id"]
    if selected_id:
        selected = next((h for h in hotels if h["酒店ID"] == str(selected_id)), None)
        if not selected:
            return _reply("needs_input", "该酒店已不在当前酒店库中，请重新输入酒店名称。", state, notice)
    if not selected:
        candidates = candidates_for(state["hotel_name"], hotels)
        if not any(h["contains"] for h in candidates):
            from .discovery import discover
            city_keys = sorted({h.get("城市名", "").removesuffix("市") for h in hotels if h.get("城市名")}, key=len, reverse=True)
            cities = [city for city in city_keys if len(city) >= 2 and city in state["hotel_name"]]
            # 有明确城市才访问官网，避免默认搜索上海等错误城市。
            lookup_notice = "请补充城市以便检索官网"
            if cities:
                city = cities[0]
                online, lookup_notice = discover(state["hotel_name"], city, state["check_in"], state["check_out"])
                verified = []
                brand, _ = hotel_tools.split_brand(normalize_name(state["hotel_name"]))
                for hotel in online:
                    actual_brand, _ = hotel_tools.split_brand(normalize_name(hotel["酒店名"]))
                    if city in normalize_name(hotel["酒店名"]) and (not brand or actual_brand == brand):
                        verified.append(hotel)
                if verified:
                    hotels = list({str(h["酒店ID"]): h for h in [*hotels, *verified]}.values())
                    candidates = candidates_for(state["hotel_name"], hotels)
                    # 仅补录通过名称匹配的官方候选，不把其他城市/品牌的搜索结果写入库。
                    ids = {h["hotel_id"] for h in candidates}
                    if ids:
                        try:
                            hotel_tools.cache_discovered_hotels([h for h in verified if h["酒店ID"] in ids])
                        except OSError:
                            return _reply("error", "官网已找到门店，但补录酒店库失败，请检查 data 目录写入权限后重试。", state, notice)
        if not candidates:
            return _reply("not_found", f"本地酒店库暂未收录这家门店；{lookup_notice}。未将相同地名的其他品牌当作目标酒店，请稍后重试或补充华住会的标准门店名称。", state, notice)
        exact = [h for h in candidates if h["exact"]]
        if len(exact) == 1 or (len(candidates) == 1 and candidates[0]["contains"]):
            selected = next(h for h in hotels if h["酒店ID"] == (exact or candidates)[0]["hotel_id"])
        else:
            response = _reply("select_hotel", "找到以下相近门店，请选择要查询的一家；也可以补充地名缩小范围。", state, notice)
            response["candidates"] = candidates
            return response
    state.update(hotel_name=selected["酒店名"], hotel_id=selected["酒店ID"])
    # 线程池外的同步接口也共享浏览器并发上限；超额请求等待，避免直接丢弃查询。
    _QUERY_SLOT.acquire()
    try:
        raw = json.loads(hotel_tools.search_hotel_price(
            state["hotel_name"], state["check_in"], state["check_out"], hotel_id=state["hotel_id"]
        ))
    finally:
        _QUERY_SLOT.release()
    if raw.get("error"):
        response = _reply("error", "本次未取得实时房价：" + raw["error"], state, notice)
        return response
    rooms = raw.get("房型") or []
    matching = [room for room in rooms if room_matches(state["room_type"], room["房型名"])]
    available = [room for room in matching if str(room.get("价格") or "").strip()]
    status = "success" if available else "unavailable"
    text = (f"已取得 {len(available)} 个符合“{state['room_type']}”的房型报价。" if available else
            "官网未返回该房型的可用报价。下方列出抓取到的房型供你核对；这不能直接判定为满房。")
    response = _reply(status, text, state, notice or raw.get("warning"))
    response["result"] = {
        "hotel_name": raw["酒店名"], "city": raw["城市"], "brand": raw["品牌"],
        "check_in": state["check_in"], "check_out": state["check_out"],
        "rooms": matching if available else rooms,
        "queried_at": raw.get("查询时间") or now_local().isoformat(timespec="seconds"),
        "source_url": raw.get("来源"), "matched": bool(available),
        "nights": (end - start).days,
    }
    return response


def _reply(status, text, state, notice=None):
    return {"status": status, "reply": text, "state": state, "notice": notice}
