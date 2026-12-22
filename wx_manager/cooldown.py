import datetime as dt
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import pandas as pd
from openpyxl.utils.exceptions import InvalidFileException


HOTEL_CD_DAYS = 30
BEIJING = dt.timezone(dt.timedelta(hours=8))


def cd_today():
    return dt.datetime.now(BEIJING).date()


def recorded_date(value):
    if pd.isna(value) or not isinstance(value, (str, dt.date)):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.date()


def load_stay_sheet(path):
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"找不到记录表 {path.name}")
    try:
        sheet = pd.read_excel(path, engine="openpyxl")
    except (BadZipFile, InvalidFileException, ParseError, KeyError, IndexError) as exc:
        raise ValueError("记录表不是可读的 Excel 文件") from exc
    missing = {"日期", "酒店名"} - set(sheet.columns)
    if missing:
        raise ValueError(f"缺少列 {'、'.join(sorted(missing))}")
    sheet["日期"] = pd.to_datetime(sheet["日期"].map(recorded_date), errors="coerce")
    return sheet


@dataclass(frozen=True)
class HotelCD:
    hotel: str
    latest: dt.date | None
    has_invalid_date: bool

    @property
    def available_on(self):
        return self.latest + dt.timedelta(days=HOTEL_CD_DAYS) if self.latest else None

    def state(self, today):
        if self.has_invalid_date:
            return "review"
        return "active" if self.available_on > today else "expired"

    def remaining(self, today):
        return max((self.available_on - today).days, 0) if self.available_on else None

    def block_reason(self, today):
        if self.has_invalid_date:
            return "日期无效，需人工核对"
        if self.state(today) == "active":
            return (f"酒店 CD 未满，最近记录 {self.latest}，"
                    f"{self.available_on} 起可用，还需 {self.remaining(today)} 天")
        return None


def hotel_records(sheet):
    """同账号同酒店以最新日期计算，保留坏日期以避免误放行。"""
    latest = {}
    bad_dates = set()
    for raw_date, raw_hotels in sheet[["日期", "酒店名"]].itertuples(index=False, name=None):
        if pd.isna(raw_hotels) or not str(raw_hotels).strip():
            continue
        date = recorded_date(raw_date)
        # 沿用记录表格式，同一个单元格中的多个酒店用空白分隔。
        for hotel in str(raw_hotels).split():
            if date is None:
                bad_dates.add(hotel)
            elif hotel not in latest or date > latest[hotel]:
                latest[hotel] = date
    return {
        name: HotelCD(name, latest.get(name), name in bad_dates)
        for name in sorted(latest.keys() | bad_dates)
    }


def _search_key(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def search_cooldowns(config, query="", account_id="", today=None):
    today = today or cd_today()
    query = query.strip()
    query_key = _search_key(query)
    accounts = config["accounts"]
    if account_id:
        accounts = [account for account in accounts if account["id"] == account_id]
        if not accounts:
            raise ValueError("选中的账户已不存在，请刷新页面")
    results = []
    counts = {"active": 0, "expired": 0, "review": 0, "unreadable": 0}
    for account in accounts:
        entry = {"account": account["name"], "enabled": account["enabled"], "level": account["level"]}
        try:
            records = hotel_records(load_stay_sheet(account["workbook"]))
        except (ValueError, OSError) as exc:
            results.append({**entry, "state": "unreadable", "detail": str(exc)})
            counts["unreadable"] += 1
            continue
        found = False
        for record in records.values():
            state = record.state(today)
            if query_key and query_key not in _search_key(record.hotel):
                continue
            if not query_key and state == "expired":
                continue
            found = True
            counts[state] += 1
            results.append({
                **entry, "hotel": record.hotel, "state": state,
                "latest": record.latest.isoformat() if record.latest else None,
                "available_on": record.available_on.isoformat() if record.available_on else None,
                "remaining": record.remaining(today) if state != "review" else None,
                "detail": "有记录日期无法识别" if state == "review" else "",
            })
        if query_key and not found:
            results.append({**entry, "state": "no_record"})
    state_order = {"active": 0, "review": 1, "expired": 2, "no_record": 3, "unreadable": 4}
    results.sort(key=lambda row: (state_order[row["state"]], row.get("available_on") or "", row["account"], row.get("hotel", "")))
    return {"query": query, "today": today.isoformat(), "counts": counts, "rows": results}
