"""Chat-only room rates. Use exact daily prices; round only the displayed mean."""
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

SINGLE = "【酒店】，【房型】，【入住】，【离店】，【每晚价格】，【合计】"
LIST = "【酒店】，【入住】，【离店】\n【房价列表】"


def money(value):
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f").rstrip("0").rstrip(".")


def _price(value):
    raw = str(value).strip()
    match = re.fullmatch(r"[￥¥]?\s*(\d{1,6}|[1-9]\d{0,2},\d{3})(\.\d{1,2})?\s*元?", raw)
    if not match:
        return None
    amount = Decimal(match[1].replace(",", "") + (match[2] or ""))
    return amount if amount > 0 else None


def _rooms(rows):
    prices = {}
    for row in rows:
        name = row.get("房型名")
        if not isinstance(name, str) or not name.strip() or re.search(r"[\r\n【】]", name):
            continue
        name = name.strip()
        amount = _price(row.get("价格"))
        if name in prices and prices[name] != amount:
            prices[name] = None
        else:
            prices[name] = amount
    return prices


def verified(data, info):
    """Only rooms available for the full stay with a unique price on every night."""
    start = date.fromisoformat(info["check_in"])
    nights = (date.fromisoformat(info["check_out"]) - start).days
    full = _rooms(data["房型"])
    if nights == 1:
        by_day = [full]
    else:
        daily = data.get("逐晚房型") or {}
        expected = [(start + timedelta(days=i)).isoformat() for i in range(nights)]
        if set(daily) != set(expected):
            raise ValueError("incomplete stay")
        by_day = [_rooms(daily[day]) for day in expected]
    count = int(info.get("room_count") or 1)
    if not 1 <= count <= 99:
        raise ValueError("invalid room count")
    offers = {}
    for name, amount in full.items():
        if not amount or not all(day.get(name) for day in by_day):
            continue
        prices = [day[name] for day in by_day]
        subtotal = sum(prices)
        offers[name] = dict(price=money(subtotal / nights), total=money(subtotal * count),
                            nights=nights, room_count=count, daily=[money(p) for p in prices])
    return full, offers


def summary(offer):
    prefix = "每间" if offer["room_count"] > 1 else ""
    return f"{prefix}{offer['price']}元一晚，合计{offer['total']}元"


def layout(info, offers):
    slots = {
        "【酒店】": info["hotel_name"],
        "【入住】": "入住" + info["check_in"],
        "【离店】": "离店" + info["check_out"],
    }
    room = info.get("room_type")
    if not room:
        slots["【房价列表】"] = "\n".join(
            f"{name}，{offer['price']}元一晚" for name, offer in offers.items()
        )
        return LIST, slots
    offer = offers[room]
    count = offer["room_count"]
    slots["【房型】"] = room if count == 1 else f"{room}（{count}间）"
    slots["【每晚价格】"] = ("" if count == 1 else "每间") + offer["price"] + "元一晚"
    slots["【合计】"] = "合计" + offer["total"] + "元"
    return SINGLE, slots


def render(template, slots):
    return re.sub(r"【[^【】\n]+】", lambda match: slots[match[0]], template)
