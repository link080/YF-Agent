"""Local OCR. Persist only normalized booking candidates, never image bytes or links."""

import base64
import io
import json
import re
import threading
import time
import unicodedata
from datetime import date, timedelta
from urllib.parse import urlsplit

import requests

if __package__:
    from .checkpoints import step
else:
    from checkpoints import step

MAX_BYTES = 8 * 1024 * 1024
_LOCK = threading.Lock()
_engine = None


def image_attachment(message):
    """Return None for text, '' for an image without a usable attachment."""
    body = message.get("1", {})
    meta = body.get("10", {})
    typed_image = any(str(obj.get("contentType")) == "2" for obj in (body, meta))
    marker = typed_image or str(meta.get("reminderContent", "")).strip() in (
        "[图片]",
        "图片消息",
        "[图片消息]",
        "[图片信息]",
    )
    urls = []
    budget = 240

    def walk(value, depth=0, picture=False):
        nonlocal marker, budget
        budget -= 1
        if depth > 10 or budget < 0:
            return
        if isinstance(value, dict):
            if str(value.get("contentType")) == "2":
                marker = picture = True
            for k, v in value.items():
                if k in (
                    "image",
                    "images",
                    "imageUrls",
                    "imageUrl",
                    "picUrl",
                    "picList",
                    "pics",
                    "imageInfos",
                ):
                    marker = True
                    walk(v, depth + 1, True)
                elif k not in ("reminderUrl", "reminderContent", "avatar", "senderAvatar", "logo"):
                    walk(v, depth + 1, picture)
        elif isinstance(value, list):
            for part in value[:15]:
                walk(part, depth + 1, picture)
        elif isinstance(value, str) and 0 < len(value) < 200000:
            value = value.strip()
            if value.startswith(("https://", "//")) and len(value) < 4096:
                if picture or (marker and re.search(r"\.(?:jpg|jpeg|png|webp)(?:[?_]|$)", value, re.I)):
                    urls.append("https:" + value if value.startswith("//") else value)
            elif value.startswith(("{", "[", "ey", "W3")):
                try:
                    raw = (
                        base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
                        if value.startswith(("ey", "W3"))
                        else value
                    )
                    walk(json.loads(raw), depth + 1, picture)
                except (ValueError, RecursionError):
                    pass

    for key in ("6", "content", "msgContent", "3", "4", "image", "imageUrls", "imageUrl", "picUrl"):
        if body.get(key):
            walk({key: body[key]}, picture=typed_image and key not in ("3", "4"))
    for key in ("imageUrls", "imageUrl", "picUrl", "msgContent", "content", "image"):
        if meta.get(key):
            walk({key: meta[key]}, picture=typed_image)
    if not marker:
        return None
    return next((url for url in urls if _allowed_url(url)), "")


def _allowed_url(url):
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and bool(re.fullmatch(r"[\w-]+(?:\.[\w-]+)*\.alicdn\.com", parts.hostname or "", re.ASCII))
            and parts.port in (None, 443)
            and parts.username is None
            and "\\" not in url
        )
    except ValueError:
        return False


def download(url):
    if not _allowed_url(url):
        raise ValueError("unsupported image host")
    deadline = time.monotonic() + 12
    with requests.get(url, stream=True, timeout=(4, 5), allow_redirects=False) as response:
        if response.status_code != 200 or int(response.headers.get("Content-Length", 0)) > MAX_BYTES:
            raise ValueError("image unavailable")
        data = bytearray()
        for chunk in response.iter_content(65536):
            if len(data) + len(chunk) > MAX_BYTES or time.monotonic() > deadline:
                raise ValueError("image limit")
            data.extend(chunk)
        return bytes(data)


def read_image(data):
    from PIL import Image, ImageOps
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    global _engine
    if len(data) > MAX_BYTES:
        raise ValueError("image size")
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
        if image.width * image.height > 16000000:
            raise ValueError("too many pixels")
        image.thumbnail((1500, 3000))
        pixels = np.ascontiguousarray(
            np.asarray(ImageOps.exif_transpose(image).convert("RGB"))[:, :, ::-1]
        )
    with _LOCK:
        if _engine is None:
            with step("加载识图模型"):
                _engine = RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1)
        with step("识别图片文字") as detail:
            results, _ = _engine(pixels)
            accepted = [(box, s) for box, s, confidence in (results or []) if confidence >= 0.78]
            detail.update(识别行数=len(results or []), 通过置信度筛选=len(accepted))
    with step("提取截图字段") as detail:
        lines = _content_lines(accepted)
        detail["忽略筛选栏文字数"] = len(accepted) - len(lines)
        return extract_fields(lines, diagnostics=detail)


def _content_lines(accepted):
    """Room filters often appear as separate OCR boxes on the same horizontal row."""
    filters = []
    for box, text in accepted:
        if re.search(r"筛\s*选", text):
            ys = [point[1] for point in box]
            filters.append((min(ys), max(ys)))
    return [
        text for box, text in accepted
        if not any(top <= sum(p[1] for p in box) / len(box) <= bottom for top, bottom in filters)
    ]


_BRANDS = "全季|汉庭|桔子|橘子|美居|宜必思|海友|星程|亚朵|如家|维也纳"
_BRAND_ONLY = re.compile(rf"({_BRANDS})酒店")
_BRANCH = re.compile(r"(.+?)(?:酒店|宾馆)\(([^()]+店)\)")
_INLINE_NAME = re.compile(
    rf"(?:{_BRANDS}|"
    r"[\u4e00-\u9fa5]{2,16}酒店)[\u4e00-\u9fa5A-Za-z0-9·()]{0,32}?"
    r"(?:酒店(?:\([^()]{1,24}\))?|店\)?|宾馆)"
)
_ROOM_SPEC = re.compile(r"\d+张\d+(?:\.\d+)?米|\d+(?:\.\d+)?米(?:大床|双床)|\d+(?:m2|平米)\d+人入住", re.I)


def _hotel_candidates(names):
    """Collapse a sign and its branch title; never rank competing branches by length."""
    candidates = set(names)
    for name in names:
        branch = _BRANCH.fullmatch(name)
        if branch:
            base, location = branch.groups()
            candidates.discard(name.split("(")[0])
            # Some pages repeat the title in the inventory's brand + location + 酒店 form.
            if name.startswith(base + "酒店("):
                candidates.discard(base + location.removesuffix("店") + "酒店")
        brand = _BRAND_ONLY.fullmatch(name)
        if brand and any(other != name and other.startswith(brand[1]) and other.endswith("酒店")
                         for other in names):
            candidates.discard(name)
    return candidates


def extract_fields(lines, today=None, *, diagnostics=None):
    today = today or date.today()
    lines = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)) for s in lines]
    # Preserve a title before the bed description, but don't count room capacity as requested guests.
    lines = [
        _ROOM_SPEC.split(s, maxsplit=1)[0]
        for s in lines
        if not re.search(r"电话|姓名|联系人|入住人|订单号|身份证|\d{9,}|验证码|支付密码", s)
    ]
    values = {}
    hotels, rooms, dates = [], [], []
    weekday_conflict = False
    for i, s in enumerate(lines):
        s = re.sub(r"^酒店名称:?", "", s)
        if i + 1 < len(lines) and s.endswith(("酒店", "宾馆")) and re.fullmatch(
            r"\([\u4e00-\u9fa5A-Za-z0-9·]{1,23}店\)", lines[i + 1]
        ):
            s += lines[i + 1]
        if re.fullmatch(
            r"[\u4e00-\u9fa5A-Za-z0-9·]{2,28}(?:酒店|宾馆|度假村)(?:\([\u4e00-\u9fa5A-Za-z0-9·]{1,24}\))?",
            s,
        ):
            hotels.append(s)
        elif h := _INLINE_NAME.search(s):
            hotels.append(h.group())
        r = re.search(
            r"(?:高级|豪华|商务|舒适|精选|景观|标准|行政|特价|智能|舒雅|亲子|家庭|雅致|零压|优享|超级|山景|湖景|城景){0,3}(?:大床房?|双床房?|标间|单人间|双人间|家庭房|亲子房|套房|标准间)",
            s,
        )
        if r:
            rooms.append(r.group())
        if re.search(r"取消|截止|下单时间|预订时间|开票|优惠券|订单创建", s) or re.fullmatch(r"[0-5]\.\d(?:分|棒|很好)?", s):
            continue
        for y, m, d, weekday in re.findall(
            r"(?<!\d)(?:(20\d{2})[年./-])?(\d{1,2})[月./-](\d{1,2})日?(?!\d)(?:(?:周|星期)([一二三四五六日天]))?",
            re.sub(r"[¥￥][0-9.]+", "", s),
        ):
            try:
                dt = date(int(y or today.year), int(m), int(d))
                if not y and dt < today:
                    dt = dt.replace(year=dt.year + 1)
                if not y and weekday and "一二三四五六日"[dt.weekday()] != weekday.replace("天", "日"):
                    weekday_conflict = True
                if dt >= today and dt not in dates:
                    dates.append(dt)
            except ValueError:
                pass
    candidates = _hotel_candidates(hotels)
    if diagnostics is not None:
        diagnostics.update(店名候选数=len(set(hotels)), 去重后门店数=len(candidates))
        if weekday_conflict:
            diagnostics["日期待核对"] = "推算年份与截图星期不符"
    for key, options in (("hotel_name", candidates), ("room_type", set(rooms))):
        if len(options) == 1:
            values[key] = next(iter(options))
    for key, unit in (("room_count", "间"), ("guest_count", "位成人|成人|人"), ("nights", "晚")):
        options = set(re.findall(r"(?<!\d)([1-9]\d?)(?:" + unit + r")", " ".join(lines)))
        if len(options) == 1:
            values[key] = options.pop()
    if not weekday_conflict and 1 <= len(dates) <= 2:
        values["check_in"] = dates[0].isoformat()
        if len(dates) == 2 and 0 < (dates[1] - dates[0]).days <= 30:
            values["check_out"] = dates[1].isoformat()
        elif len(dates) == 1 and 0 < int(values.get("nights", 0)) <= 30:
            values["check_out"] = (dates[0] + timedelta(days=int(values["nights"]))).isoformat()
    if "check_out" in values:
        nights = (date.fromisoformat(values["check_out"]) - date.fromisoformat(values["check_in"])).days
        if values.get("nights", str(nights)) != str(nights):
            values.pop("check_out")
            values.pop("nights")
        else:
            values["nights"] = str(nights)
    return values


def recognize(url):
    if not url:
        return {}
    with step("获取图片"):
        data = download(url)
    return read_image(data)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="本地读取订房截图，输出候选字段")
    parser.add_argument("image", type=Path)
    args = parser.parse_args()
    with args.image.open("rb") as handle:
        print(json.dumps(read_image(handle.read(MAX_BYTES + 1)), ensure_ascii=False, indent=2))
