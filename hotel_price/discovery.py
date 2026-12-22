"""本地缺失门店时，通过官网名称检索接口补录真实酒店 ID。"""
import threading
import time

from utils import hotel_tools

_LOCK = threading.Lock()
_RECENT = {}
SEARCH_URL = "https://hweb-hotel.huazhu.com/hotels/search/search"


class OfficialSearchError(ValueError):
    def __init__(self, message, *, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def discover(keyword, city, check_in, check_out):
    key = (hotel_tools.hotel_key(keyword), city)
    with _LOCK:
        cached = _RECENT.get(key)
        if cached and time.monotonic() - cached[0] < (600 if cached[1] else 30):
            return cached[1], cached[2]
        try:
            hotels = _search(keyword, city)
            message = None if hotels else "官网搜索暂未返回可核实的门店记录"
        except Exception:
            hotels, message = [], "官网搜索暂时不可用"
        _RECENT[key] = (time.monotonic(), hotels, message)
        if len(_RECENT) > 200:
            _RECENT.pop(next(iter(_RECENT)))
        return hotels, message


def records_from_response(data):
    """只接收官网 hotelList 中同时具备名称和 ID 的门店。"""
    if not isinstance(data, dict):
        return []
    records = data.get("hotelList")
    autocomplete = isinstance(data.get("content"), list)
    if autocomplete:
        records = data["content"]
    if records is None:
        return records_from_response(data.get("data"))
    if not isinstance(records, list):
        return []
    hotels = []
    for record in records:
        if not isinstance(record, dict):
            continue
        if autocomplete:
            if record.get("type") != "Hotel" or record.get("searchKey") != "HotelIds":
                continue
            name, hotel_id = record.get("name"), str(record.get("id") or "")
            if record.get("searchValue") and str(record["searchValue"]) != hotel_id:
                continue
        else:
            name, hotel_id = record.get("hotelName"), str(record.get("hotelId") or "")
        if not isinstance(name, str) or not name.strip() or not hotel_id.isdigit():
            continue
        brand = hotel_tools.split_brand(hotel_tools.hotel_key(name))[0]
        hotels.append({"酒店名": name.strip(), "酒店ID": hotel_id,
                       "城市名": str(record.get("cityName") or ""), "城市ID": str(record.get("cityId") or ""),
                       "品牌名": brand, "品牌类型": str(record.get("hotellevelName") or "")})
    return hotels


def _search(keyword, city):
    brand, location = hotel_tools.split_brand(hotel_tools.hotel_key(keyword))
    return records_from_response(search_official(city, brand + location + "酒店"))


def search_official(city, keyword, *, session=None):
    """调用官网搜索框使用的门店名称检索接口。"""
    import requests

    client = session or requests
    response = client.get(SEARCH_URL,
                          params={"cityName": city, "keyword": keyword},
                          headers={"Referer": "https://hrewards.huazhu.com/"},
                          timeout=(4, 10), allow_redirects=False)
    if response.status_code != 200:
        retry_after = response.headers.get("Retry-After")
        detail = f"，Retry-After 为 {retry_after}" if retry_after else ""
        raise OfficialSearchError(f"官网返回 HTTP {response.status_code}{detail}",
                                  status=response.status_code, retry_after=retry_after)
    try:
        data = response.json()
    except ValueError as exc:
        raise OfficialSearchError("官网返回了非 JSON 页面") from exc
    if not isinstance(data, dict) or data.get("code") != 200 or not isinstance(data.get("content"), list):
        raise OfficialSearchError("官网搜索未返回有效的门店列表")
    return data
