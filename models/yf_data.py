"""Build a reproducible, offline pilot. No customer DB, cloud labels or model-generated gold."""

import json
import random
import re
from collections import Counter
from itertools import combinations
from pathlib import Path

from customer.qwen_tasks import ANSWERS, LABELS, RUN, answer, compact, turn, wording

HERE = Path(__file__).resolve().parent
PRICE, BOOK, DEAL, ASK = LABELS
HOLD = json.loads((HERE / "intent_cases.json").read_text("utf8"))
HOTELS = [
    "全季上海虹桥酒店",
    "汉庭北京西站店",
    "南京南站桔子酒店",
    "上海徐家汇全季酒店",
    "广州白云机场酒店",
    "杭州西湖酒店",
    "苏州园区汉庭酒店",
    "成都春熙路酒店",
    "深圳北站酒店",
    "武汉光谷酒店",
]
ROOMS = ["大床房", "双床房", "标准间", "商务大床房", "高级双床房", "家庭房", "亲子房", "套房"]
DAYS = ["明晚", "今晚", "明天", "后天", "后晚", "今天", "1月8日", "12月22日", "2030-06-01"]
NUM = list("一两三四五12345")


def norm(t):
    return re.sub(r"[^\w]", "", t)


def parse_row(source, text, label, slots=None, prior=None, history=""):
    return {
        "source": source,
        "task": "parse",
        "payload": turn(text, prior, history),
        "target": compact({"intent": label, "slots": slots or {}}),
    }


def synthetic(rng, count):
    seen = set()
    while len(seen) < count:
        h, r, d, n, k, g = map(rng.choice, (HOTELS, ROOMS, DAYS, NUM, NUM, NUM))
        goal = rng.choice([PRICE, PRICE, BOOK, "info_update", "info_update"])
        prior = {"hotel_name": rng.choice(HOTELS)} if goal == "info_update" or rng.random() < 0.25 else {}
        slots = {
            "hotel_name": h,
            "room_type": r,
            "check_in": d,
            "nights": n,
            "room_count": k,
            "guest_count": g,
        }
        units = [h, r, d, "住" + n + "晚", k + "间", g + "人"]
        keys = list(slots)
        group = rng.choice(
            [
                [0, 2, 3, 1],
                [0, 2, 3],
                [2, 3, 1],
                [4, 1, 5],
                [0, 1],
                [2, 3],
                [0, 2, 3, 4, 1, 5],
                [0],
                [1],
                [2],
                [3],
                [4],
                [5],
                [4, 1],
                [0, 2],
                [1, 2],
            ]
        )
        if 0 in group:
            prior = {}
        slots = {key: slots[key] for i, key in enumerate(keys) if i in group}
        sep = rng.choice(["", "", "，", " ", "\n"])
        text = sep.join(units[i] for i in group)
        if goal == PRICE:
            text = (
                rng.choice(["", "帮我看看", "请问", "查下"])
                + text
                + rng.choice(["多少钱", "啥价", "怎么卖", "查价", "报价", "一共多少", "价格呢"])
            )
        elif goal == BOOK:
            text = rng.choice(["我要订", "预订", "安排一下预订", "帮我订", "想订"]) + text
        else:
            text = rng.choice(["", "改成", "换成", "还是要", "只要"]) + text
        history = rng.choice(["", "assistant: 请补充订房条件。", "assistant: 您想改哪项？"]) if prior else ""
        if norm(text) not in seen:
            seen.add(norm(text))
            yield parse_row("synthetic", text, goal, slots, prior, history)


def corrections(rng):
    """Explicit edits in context. Never copy unchanged booking fields into the target."""
    for _ in range(550):
        hotel, other = rng.sample(HOTELS, 2)
        room, new = rng.sample(ROOMS, 2)
        known = {"hotel_name": hotel, "room_type": room, "check_in": "2031-01-10", "check_out": "2031-01-11"}
        d = rng.choice(DAYS)
        n, g = rng.choice(NUM), rng.choice(NUM)
        text, edits = rng.choice(
            [
                (f"{room}换成{new}", {"room_type": new}),
                (f"改去{other}住{n}晚", {"hotel_name": other, "nights": n}),
                (f"日期换到{d}，住{n}晚", {"check_in": d, "nights": n}),
                (f"入住时间改成{d}，其他不变", {"check_in": d}),
                (f"要{n}间{new}，{g}个人", {"room_count": n, "room_type": new, "guest_count": g}),
                (f"还是{hotel}，改成{new}", {"room_type": new}),
                (f"只改离店时间，改到2月{rng.randint(1, 9)}日", None),
                (f"想改到{d}入住，{new}", {"check_in": d, "room_type": new}),
            ]
        )
        if edits is None:
            edits = {"check_out": text.split("改到")[1]}
        history = f"assistant: {hotel}的{room}，请核对入住条件。"
        yield parse_row(
            "edits", rng.choice(["", "麻烦", "我想", "这次"]) + text, "info_update", edits, known, history
        )


def crosswoz(limit=180):
    # Only literal, single-hotel price requests. No conversion of unreviewed pseudo labels.
    path = HERE / "dataset/crosswoz_hotel_v1/processed/hotel_user_turns/train.jsonl"
    if not path.exists():
        return
    seen = set()
    with path.open(encoding="utf8") as f:
        for line in f:
            row = json.loads(line)
            acts, text = row["hotel_acts"], row["text"]
            names = [v for a, _, s, v in acts if a == "Inform" and s == "名称" and v and v in text]
            if (
                len(names) != 1
                or len(acts) != 2
                or not any(a == "Request" and s == "价格" for a, _, s, _ in acts)
                or row["conversation_id"] in seen
                or row["legacy_overlap"]
            ):
                continue
            seen.add(row["conversation_id"])
            history = "\n".join(m["role"] + ": " + m["content"] for m in row["history_messages"][-2:])
            yield parse_row("crosswoz", text, PRICE, {"hotel_name": names[0]}, history=history)
            if len(seen) >= limit:
                break


def replies(rng):
    topics = {
        "停车": "停车场",
        "早餐": "早餐",
        "退改": "取消预订",
        "发票": "发票",
        "咨询": "其他服务",
        "议价": "优惠",
    }
    for topic, name in topics.items():
        for prefix in ["想了解", "请问", "你们酒店", "我想问", "这里", "能介绍一下", "我想知道"]:
            for suffix in ["什么情况", "有吗", "呢", "可以吗", "怎么说"]:
                yield {
                    "task": "answer",
                    "source": "policy",
                    "payload": answer(topic, prefix + name + suffix),
                    "target": rng.choice(ANSWERS[topic]),
                }
    fields = ["【酒店】", "【房型】", "【入住】", "【离店】", "【间数】", "【人数】"]
    for size in range(7):
        for combo in combinations(fields, size):
            info = "，".join(combo)
            if combo:
                yield "review", combo, info + "，对吗？"
                yield "clarify", combo, info + "，请问您想改哪项？"
            yield "collect", (*combo, "【缺项】"), (info + "。" if info else "") + "请问【缺项】是什么？"
            yield (
                "final",
                (*combo, "【报价】", "【确认口令】", "【处理方式】"),
                (info + "，" if info else "") + "【报价】，【处理方式】，无误请回复【确认口令】，可以吗？",
            )
    yield "choose", (), "您想选哪个？"
    yield "expired", ("【重查】",), "请问需要【重查】吗？"
    yield "collect", ("【日期要求】",), "请核对【日期要求】，可以吗？"
    yield "unreadable", ("【缺项】",), "图片没看清，方便发下【缺项】吗？"


def holdout():
    for label, texts in HOLD.items():
        for text in texts:
            yield parse_row("intent48", text, label)
    for h in ("厦门海景酒店", "西安钟楼酒店", "青岛栈桥酒店", "长沙火车站酒店"):
        for r in ("豪华大床房", "商务双床房"):
            for d in ("明晚", "后天"):
                yield parse_row(
                    "slots",
                    f"{h}，{r}，{d}住两晚要多少钱呀",
                    PRICE,
                    {"hotel_name": h, "room_type": r, "check_in": d, "nights": "两"},
                )
            yield parse_row(
                "slots",
                f"{r}帮我订三间吧",
                BOOK,
                {"room_type": r, "room_count": "三"},
                {"hotel_name": h},
                "assistant: 需要什么房型？",
            )
            yield parse_row("slots", f"那就换{r}好了", "info_update", {"room_type": r}, {"hotel_name": h})
        yield parse_row(
            "slots",
            f"订房选{h}，12月26日入住住3晚",
            BOOK,
            {"hotel_name": h, "check_in": "12月26日", "nights": "3"},
        )
        yield parse_row(
            "slots",
            f"{h}今晚两间四人住什么价",
            PRICE,
            {"hotel_name": h, "check_in": "今晚", "room_count": "两", "guest_count": "四"},
        )


def build(folder=RUN, seed=42, *, version=2):
    if (folder / "adapter").exists():
        raise FileExistsError("Choose a new folder to preserve the adapter's training and evaluation data.")
    rng = random.Random(seed)
    test = list(holdout())
    held = {norm(r["payload"]["本轮"]) for r in test}
    train = []
    seen = set(held)

    def add(row):
        text = norm(row["payload"].get("本轮", ""))
        if text in held or (row["task"] == "parse" and text in seen):
            return False
        seen.add(text)
        train.append(row)
        return True

    for row in synthetic(rng, 1050):
        add(row)
    if version == 2:
        for row in corrections(rng):
            add(row)
    for row in crosswoz():
        add(row)
    legacy = json.loads((HERE / "output/data_preprocessing/sampled_labels.json").read_text("utf8"))
    rng.shuffle(legacy)
    counts = Counter()
    for row in legacy:
        t, label = row["text"], row["intent"]
        # Unannotated slot values must not teach the model to suppress explicit dates/counts.
        if counts[label] < 150 and not re.search(
            "今晚|明晚|后天|今天|明天|[一二三两四五0-9][间晚人]|大床房|双床房", t
        ):
            counts[label] += add(parse_row("legacy", t, label))
    for item in replies(rng):
        if isinstance(item, tuple):
            task, slots, target = item
            item = {"task": "word", "source": "policy", "payload": wording(task, slots), "target": target}
        add(item)
    # Reweight frequent prompts, which otherwise appear just once among hundreds of slot combinations.
    for task, marker, target in (
        ("collect", "【缺项】", "请问【缺项】是什么？"),
        ("unreadable", "【缺项】", "图片没看清，方便发下【缺项】吗？"),
        ("collect", "【日期要求】", "请核对【日期要求】，可以吗？"),
        ("expired", "【重查】", "请问需要【重查】吗？"),
        ("choose", "", "您想选哪个？"),
    ):
        for _ in range(12 if version == 2 else 0):
            add(
                {
                    "task": "word",
                    "source": "weighted",
                    "payload": wording(task, [marker] if marker else []),
                    "target": target,
                }
            )
    rng.shuffle(train)
    folder.mkdir(parents=True, exist_ok=True)
    for split, rows in [("train", train), ("test", test)]:
        print(split, Counter(r["source"] for r in rows), Counter(r["task"] for r in rows))
        (folder / (split + ".jsonl")).write_text("".join(compact(r) + "\n" for r in rows), encoding="utf8")
    return train


if __name__ == "__main__":
    build(RUN.parent / "yellowfish-data")
