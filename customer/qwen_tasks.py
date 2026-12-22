"""Shared training/serving contract. Only the current message supplies new field values."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "models/models--Qwen2.5-1.5B-Instruct"
RUN = ROOT / "models/output/yellowfish-v2"
LABELS = ("查询价格", "下单预订", "议价砍价", "常规咨询")
FIELDS = ("hotel_name", "room_type", "check_in", "check_out", "nights", "room_count", "guest_count")
SYSTEM = {
    "parse": "酒店客服。只输出JSON，intent为查询价格、下单预订、议价砍价、常规咨询或info_update。slots只摘录本轮明确新增的原文，键为hotel_name,room_type,check_in,check_out,nights,room_count,guest_count，数量不带单位。不要复制历史。",
    "answer": "酒店客服。按指定任务简短回复，不提供未经核实的信息，不承诺价格、优惠或下单。",
    "word": "按任务写简短问句，每个【标记】原样使用一次，不添加数字或承诺。只输出回复。",
}
# Reviewed responses for open-ended questions. Anything else requires verification.
ANSWERS = {
    "议价": ("目前不能直接改价，您想换个房型再查一下吗？", "这边不能直接打折，需要帮您看看其他日期吗？"),
    "停车": ("停车条件和收费需要向门店核实，您问的是哪家酒店？",),
    "早餐": ("早餐要看具体房型和预订方案，您想了解哪个房型？",),
    "退改": ("退改条件以订单页面为准，已有订单可以请人工核实。",),
    "发票": ("开票方式需要核实，请问您预订的是哪家酒店？",),
    "咨询": ("这个情况需要进一步核实，方便说下具体需求吗？",),
}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def messages(task, payload):
    return [
        {"role": "system", "content": SYSTEM[task]},
        {"role": "user", "content": compact(payload).replace("<|", "＜|")},
    ]


def encode(tokenizer, task, payload):
    return tokenizer.apply_chat_template(messages(task, payload), tokenize=False, add_generation_prompt=True)


def turn(text, prior=None, history=""):
    return {"已知": prior or {}, "上文": history[-160:], "本轮": text}


def wording(task, slots):
    return {"任务": task, "标记": list(slots)}


def answer(topic, text):
    return {"任务": topic, "本轮": text}
