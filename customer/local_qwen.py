"""One local model per process, serialized across chat sessions. No remote fallback."""

import asyncio
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from customer.qwen_tasks import (
    ANSWERS,
    BASE,
    FIELDS,
    LABELS,
    RUN,
    answer,
    encode,
    turn,
    wording,
)


def enabled():
    return os.getenv("CHAT_LOCAL_QWEN", "0") == "1"


class Engine:
    def __init__(self, folder):
        path = Path(folder) / "adapter"
        if not (path / "adapter_model.safetensors").is_file():
            raise FileNotFoundError(f"Missing local adapter in {path}")
        import torch
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        self.tok = AutoTokenizer.from_pretrained(BASE, local_files_only=True, padding_side="left")
        quant = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_use_double_quant=True,
        )
        base = AutoModelForCausalLM.from_pretrained(
            BASE, local_files_only=True, device_map={"": 0}, dtype=torch.bfloat16, quantization_config=quant
        )
        self.net = PeftModel.from_pretrained(base, path, local_files_only=True).eval()

    def generate(self, task, payloads):
        import torch

        prompts = [encode(self.tok, task, p) for p in payloads]
        x = self.tok(prompts, padding=True, return_tensors="pt", add_special_tokens=False)
        length = x.input_ids.shape[1]
        if length > 512:
            raise ValueError("Oversize input")
        with torch.inference_mode():
            out = self.net.generate(
                **x.to("cuda"),
                max_new_tokens=96 if task == "parse" else 64,
                do_sample=False,
                pad_token_id=self.tok.pad_token_id,
                temperature=None,
                top_p=None,
                top_k=None,
            )
        return self.tok.batch_decode(out[:, length:], skip_special_tokens=True)


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-qwen")


@lru_cache(maxsize=1)
def engine():
    return Engine(os.getenv("CHAT_QWEN_RUN") or RUN)


async def preload():
    await asyncio.get_running_loop().run_in_executor(_worker, engine)


async def generate(task, payload):
    from loguru import logger

    from customer import checkpoints as cp

    timeout = 20 if engine.cache_info().currsize else 120
    deadline = time.monotonic() + timeout

    def run():
        if time.monotonic() >= deadline:
            raise TimeoutError()
        return engine().generate(task, [payload])[0].strip()

    with cp.step("本地 Qwen", 任务=task) as detail:
        try:
            return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(_worker, run), timeout)
        except (TimeoutError, OSError, RuntimeError, ValueError, ImportError) as exc:
            detail["回退"] = type(exc).__name__
            logger.warning("本地 Qwen {} 回退 {}", task, type(exc).__name__)
            return ""


def parse(raw):
    obj = json.loads(raw)
    if (
        not isinstance(obj, dict)
        or set(obj) != {"intent", "slots"}
        or obj["intent"] not in (*LABELS, "info_update")
    ):
        raise ValueError("Invalid task")
    slots = obj["slots"]
    if not isinstance(slots, dict) or any(
        k not in FIELDS or not isinstance(v, str) or not v.strip() for k, v in slots.items()
    ):
        raise ValueError("Invalid slots")
    return obj["intent"], slots


def _day(value):
    from customer import image_turn as it

    today = date.today()
    if value in it._DAY_OFFSET:
        return today + timedelta(days=it._DAY_OFFSET[value])
    match = it._DAY.fullmatch(value)
    if not match:
        raise ValueError("Unsupported date")
    _, year, month, day, _ = match.groups()
    dt = date(int(year or today.year), int(month), int(day))
    return dt.replace(year=dt.year + 1) if not year and dt < today else dt


def grounded(text, slots, known):
    """Reject ungrounded values before passing any changes to the booking state machine."""
    from customer import image_turn as it

    changes = {}
    units = {"guest_count": "(?:个)?(?:位|人|成人)", "room_count": "间", "nights": "晚"}
    if slots and re.search(r"别订|不是|不要|不住|不选|不用|或者|还是.*[？?]", text):
        raise ValueError("Conflicting edits")
    if "room_type" not in slots and it._ROOM.search(text):
        raise ValueError("Missing room")
    for key, pattern in (
        ("room_count", r"[一两三四五六七八九十\d]间"),
        ("guest_count", r"[一两三四五六七八九十\d](?:个)?[人位]"),
        ("nights", r"[一两三四五六七八九十\d]晚"),
    ):
        if key not in slots and re.search(pattern, text):
            raise ValueError("Missing count")
    if re.search(r"今晚|明晚|明天|今天|后天|后晚|\d月\d|周[一二三四五六日天]", text) and not (
        "check_in" in slots or "check_out" in slots
    ):
        raise ValueError("Missing date")
    for key, v in slots.items():
        if v not in text or len(v) > 72:
            raise ValueError("Not a literal span")
        if key in units:
            if not re.fullmatch(it._NUMBER, v) or not re.search(
                r"(?<![一二两三四五六七八九十\d])" + re.escape(v) + units[key], text
            ):
                raise ValueError("Unexpected unit")
            changes[key] = str(it._DIGITS.get(v, v))
        elif key in ("check_in", "check_out"):
            if key == "check_in" and re.search(re.escape(v) + r"(离店|退房)", text):
                raise ValueError("Departure is not arrival")
            changes[key] = _day(v).isoformat()
        elif key == "room_type":
            rooms = it._ROOM.findall(text)
            if not it._ROOM.fullmatch(v) or not rooms or v != rooms[-1]:
                raise ValueError("Invalid room type")
            changes[key] = v
        elif key == "hotel_name":
            if not re.fullmatch(r"[\w·（）() -]{2,60}", v) or re.search(r"\d{7}|验证码|电话|地址|支付", v):
                raise ValueError("Invalid hotel")
            changes[key] = v
    nights = changes.pop("nights", None)
    if nights:
        start = changes.get("check_in", known.get("check_in"))
        if not start or int(nights) > 30:
            raise ValueError("Missing date")
        end = (date.fromisoformat(start) + timedelta(days=int(nights))).isoformat()
        if changes.get("check_out", end) != end:
            raise ValueError("Inconsistent dates")
        changes["check_out"] = end
    return changes


def _nearby_request(text):
    """Recover explicit '地标附近的品牌' spans when the model splits off a city or drops the landmark."""
    if not re.search(r"附近|周边|旁边", text) or re.search(r"不|别|换|改|或者|还是|取消", text):
        return None
    from hotel_price import parser
    from utils import hotel_tools

    # Only accept literal fields. No default dates, external model, or inferred hotel name.
    fields, _ = parser.extract(text, use_llm=False)
    name = fields.get("hotel_name", "")
    brand, location = hotel_tools.split_brand(hotel_tools.hotel_key(name))
    if (
        not brand
        or len(location) < 2
        or name not in text
        or not re.fullmatch(
            r"[\w·（）() -]{2,48}(?:附近|周边|旁边)的?" + re.escape(brand) + r"(?:酒店)?", name, re.IGNORECASE
        )
    ):
        return None
    dates = parser.DATE_PATTERN.findall(text)
    stays = re.findall(r"(\d+|[一二两三四五六七八九十])晚", text)
    if len(dates) > 1 or len(stays) > 1 or "check_out" in fields:
        return None
    slots = {"hotel_name": name}
    if room := fields.get("room_type"):
        slots["room_type"] = room
    if dates:
        slots["check_in"] = dates[0]
    if stays:
        slots["nights"] = stays[0]
    return slots


async def extract(state, known):
    text = state["user_msg"]
    try:
        nearby = _nearby_request(text) if not state.get("has_image") else None
        if nearby:
            return "info_update", grounded(text, nearby, known)
        raw = await generate("parse", turn(text, known, state.get("formatted_context", "")))
        intent, slots = parse(raw)
        return intent, grounded(text, slots, known)
    except (ValueError, OverflowError):
        return None


def topic_for(text):
    for topic, pattern in (
        ("停车", "停车|车位"),
        ("早餐", "早餐|含早"),
        ("退改", "退款|退订|退改|取消"),
        ("发票", "发票|开票"),
    ):
        if re.search(pattern, text):
            return topic
    return ""


async def respond(topic, text):
    output = await generate("answer", answer(topic, text))
    if output in ANSWERS[topic]:
        return output, "local"
    return ANSWERS[topic][0], "fallback"


async def understand(state):
    from customer import booking
    from customer import checkpoints as cp

    text = state["user_msg"]
    prior = state.get("key_info") or {}
    topic = topic_for(text)
    asks = bool(re.search(r"查价|报价|多少钱|啥价|什么价|重查|总价|一晚多少", text))
    deal = bool(re.search(r"便宜|折扣|优惠|砍价|打折|能少|太贵|降价|抹零", text))
    result = await extract(state, prior)
    clarify = booking.reset(
        response="麻烦再说一下酒店、日期或要修改的条件，我重新核对。",
        reply_source="fallback",
        next_step="finish",
    )
    if result is None:
        if not asks and (topic or deal or state["intent"] == "议价砍价"):
            text_out, src = await respond(topic or "议价", text)
            return booking.reset(response=text_out, reply_source=src, next_step="finish")
        return clarify
    prediction, changes = result
    intent = state["intent"] if (state.get("raw_confidence", 0) >= 0.8 and not changes) else prediction
    if topic and not asks:
        intent = "常规咨询"
    elif deal:
        intent = "议价砍价"
    elif asks:
        intent = "查询价格"
    elif changes and prediction not in LABELS[:2]:
        intent = "info_update"
    cp.note(Qwen意图=prediction, 提取结果=cp.fields(changes))
    if (booking.MODIFY.search(text) or intent == "info_update") and not changes and not topic and not deal:
        return clarify
    info = booking.merge(prior, changes)
    updates = booking.reset(intent=intent, next_step="finish", key_info=info)
    updates["bargain_count"] = max(
        0, state.get("bargain_count", 0) - int(state["intent"] == "议价砍价")
    ) + int(intent == "议价砍价")
    if intent in (*LABELS[:2], "info_update"):
        # Never keep a stale quote for an ambiguous correction.
        if not changes and prior and re.search(r"酒店|[房间晚]|周[一二三四五六日]|入住|退房", text):
            return clarify
        if booking.MODIFY.search(text) and info == prior:
            return clarify
        if topic and asks:
            extra, _ = await respond(topic, text)
            # The booking prompt asks for missing fields; do not repeat the question.
            updates["extra_answer"] = re.sub(r"，[^。？]*？$", "。", extra)
        return {**updates, "booking_status": "collecting", "quote_requested": True, "next_step": "quote"}
    if intent == "议价砍价":
        topic = "议价"
    if booking.valid(state) and info == prior:
        updates.update(booking_status="quoted", quote=state["quote"])
    updates["response"], updates["reply_source"] = await respond(topic or "咨询", text)
    return updates


async def word(task, plan):
    output = await generate("word", wording(task, plan.slots))
    if output == "请问【缺项】是什么？":
        return "方便补充一下【缺项】吗？"
    if task in ("collect", "unreadable") and not re.search("请问|方便|提供|补充|核对", output):
        return ""
    if re.search("收集|缺项是什么|标记|任务|输出|指令", output):
        return ""
    return output
