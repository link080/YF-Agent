"""Resolve explicit booking corrections without treating OCR text as customer instructions."""

import json
import re
from datetime import date, timedelta

from customer import booking


_ROOM = re.compile(
    r"(?:高级|豪华|商务|标准|行政|景观|舒适|精选|家庭|零压){0,2}"
    r"(?:大床房?|双床房?|标间|单人间|双人间|家庭房|亲子房|套房|标准间)"
)
_NUMBER = r"[1-9]\d?|[一二两三四五六七八九十]"
_COUNT = re.compile(rf"({_NUMBER})(?:个)?(间房?|位成人|成人|位|人|晚)")
_DIGITS = dict(zip("一二三四五六七八九十", range(1, 11)))
_DIGITS["两"] = 2
_DAY = re.compile(r"(入住|离店|退房)?(?:(20\d\d)[年./-])?(\d{1,2})[月./-](\d{1,2})[日号]?(入住|离店|退房)?")
_SAME = re.compile(r"按图|看图|如图|同上|其他(?:条件|的)?(?:一样|不变)|其余不变|这个酒店|确认截图|确认")
_ASK = re.compile(r"(?:这个|这个酒店|你这边|帮我|麻烦)?(?:查价|查一下价格|多少钱|什么价|啥价|报价)(?:呢|吗)?")
_DAY_OFFSET = {"今天": 0, "今晚": 0, "明天": 1, "明晚": 1, "后天": 2, "后晚": 2}
_WHEN = "|".join(_DAY_OFFSET)
_RELATIVE_STAY = re.compile(rf"({_WHEN})(?:入住)?(?:住?({_NUMBER})(?:天|晚))?")
_RELATIVE_ROOM = re.compile(
    rf"(?:请问)?(?:这[个家]酒店|这家|图上这家)?"
    rf"(?:({_ROOM.pattern})({_WHEN})(?:入住)?|({_WHEN})(?:入住)?的?({_ROOM.pattern}))"
    rf"(?:住?({_NUMBER})晚)?(多少钱|什么价|啥价|怎么卖)?(?:啊|呢)?"
)


def explicit_edits(text, candidate):
    """Only handle fully understood clauses. Leave negation and free text to the model."""
    changes = {}
    nights = None
    asks_price = False
    for part in re.split(r"[\s,，。！!？?、；;]+", text.strip()):
        if not part or _SAME.fullmatch(part):
            continue
        if _ASK.fullmatch(part):
            asks_price = True
            continue
        if match := _RELATIVE_STAY.fullmatch(part):
            day, duration = match.groups()
            changes["check_in"] = (date.today() + timedelta(days=_DAY_OFFSET[day])).isoformat()
            if duration:
                nights = int(_DIGITS.get(duration, duration))
            continue
        if match := _RELATIVE_ROOM.fullmatch(part):
            room_first, day_after, day_first, room_after, duration, question = match.groups()
            days = _DAY_OFFSET[day_after or day_first]
            changes["check_in"] = (date.today() + timedelta(days=days)).isoformat()
            changes["room_type"] = room_first or room_after
            if duration:
                nights = int(_DIGITS.get(duration, duration))
            asks_price |= bool(question)
            continue
        part = re.sub(r"^(?:麻烦|请)?(?:帮我)?(?:我要|我想要|要|订|改为|换成|改成|改到|换|改)?", "", part)
        if _ROOM.fullmatch(part):
            changes["room_type"] = part
        elif match := _COUNT.fullmatch(part.removeprefix("住") if part.endswith("晚") else part):
            n, unit = match.groups()
            value = str(_DIGITS.get(n, n))
            if unit == "晚":
                nights = int(value)
            else:
                changes["room_count" if unit.startswith("间") else "guest_count"] = value
        elif match := _DAY.fullmatch(part):
            before, year, month, day, after = match.groups()
            if not (before or after) or (before and after and before != after):
                return None
            today = date.today()
            try:
                dt = date(int(year or today.year), int(month), int(day))
                if not year and dt < today:
                    dt = dt.replace(year=dt.year + 1)
            except ValueError:
                return None
            changes["check_in" if (before or after) == "入住" else "check_out"] = dt.isoformat()
        else:
            return None
    if nights is not None:
        start = changes.get("check_in") or candidate.get("check_in")
        if not start or "check_out" in changes or nights > 30:
            return None
        try:
            changes["check_out"] = (date.fromisoformat(start) + timedelta(days=nights)).isoformat()
        except (ValueError, OverflowError):
            return None
    intent = "查询价格" if asks_price else ("info_update" if changes else "截图核对")
    return intent, changes


def model_input(state, candidate):
    # Only the six booking fields are useful for resolving references. Exclude prices and OCR text.
    return json.dumps({
        "当前日期": date.today().isoformat(),
        "历史订房条件": booking.merge({}, state.get("key_info") or {}),
        "上轮待核对": booking.merge({}, state.get("screenshot") or {}),
        "本轮截图": booking.merge({}, state.get("image_fields") or {}),
        "待修改条件": booking.merge({}, candidate),
        "本轮用户原文": state["user_msg"],
    }, ensure_ascii=False)


def parse_edits(content):
    block = re.search(r"```json\s*(\{.*?\})\s*```", content, re.S)
    data = json.loads(block.group(1) if block else content)
    if not isinstance(data, dict) or not data.keys() & (booking.FIELDS.keys() | {"intent"}):
        raise ValueError("invalid edits")
    for key in ("room_count", "guest_count"):
        if type(data.get(key)) is int:
            data[key] = str(data[key])
    changes = booking.merge({}, data)
    if any(data.get(key) and key not in changes for key in booking.FIELDS):
        raise ValueError("invalid booking field")
    for key in ("check_in", "check_out"):
        if key in changes:
            changes[key] = date.fromisoformat(changes[key]).isoformat()
    intent = data.get("intent")
    if intent not in ("查询价格", "下单预订", "议价砍价", "常规咨询", "info_update"):
        intent = "info_update" if changes else "截图核对"
    return intent, changes
