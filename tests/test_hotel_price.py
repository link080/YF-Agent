"""独立查价的业务边界测试；不访问模型 API 或酒店官网。"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from hotel_price import parser, service
from hotel_price.server import create_app
from utils import hotel_tools

HOTELS = [
    {"酒店名": "全季上海虹桥机场酒店", "酒店ID": "1", "城市名": "上海", "品牌名": "全季"},
    {"酒店名": "全季上海虹桥古北路酒店", "酒店ID": "2", "城市名": "上海", "品牌名": "全季"},
]
TODAY = datetime(2026, 10, 26, 15, 0, tzinfo=parser.SHANGHAI)


class ParserTests(unittest.TestCase):
    def extract(self, text):
        return parser.extract(text, use_llm=False, today=TODAY)[0]

    def test_sentence(self):
        result = self.extract("帮我查全季上海虹桥机场酒店，明天入住，高级大床房，住两晚")
        self.assertEqual(result, {"hotel_name": "全季上海虹桥机场酒店", "room_type": "高级大床房", "check_in": "2026-10-27", "nights": 2})

    def test_weekend_and_weekday(self):
        self.assertEqual(parser.parse_date("下周五", TODAY), "2026-11-06")
        self.assertEqual(parser.parse_date("这周末", TODAY), "2026-10-31")
        self.assertEqual(parser.parse_date("周五", TODAY), "2026-10-30")

    def test_month_day_today_does_not_roll_year(self):
        self.assertEqual(parser.parse_date("10月26日", TODAY), "2026-10-26")

    def test_date_range_and_relative_word_order(self):
        result = self.extract("后天到大后天")
        self.assertEqual(result["check_in"], "2026-10-28")
        self.assertEqual(result["check_out"], "2026-10-29")
        result = self.extract("2026-11-03入住，2026-11-05退房")
        self.assertEqual(result["check_in"], "2026-11-03")
        self.assertEqual(result["check_out"], "2026-11-05")

    def test_incremental_room_only(self):
        self.assertEqual(self.extract("改成双床房"), {"room_type": "双床房"})

    def test_labels_before_dates_and_reversed_order(self):
        for sentence in ("入住11月1日，离店11月2日", "离店日期：11月2日，入住日期：11月1日"):
            result = self.extract(sentence)
            self.assertEqual(result["check_in"], "2026-11-01")
            self.assertEqual(result["check_out"], "2026-11-02")


class QueryTests(unittest.TestCase):
    def setUp(self):
        for target, kwargs in [
            ("hotel_price.service.hotel_database", {"return_value": HOTELS}),
            ("hotel_price.service.now_local", {"return_value": TODAY}),
            ("hotel_price.service.extract", {"side_effect": lambda text: parser.extract(text, use_llm=False, today=TODAY)}),
        ]:
            patcher = patch(target, **kwargs); patcher.start(); self.addCleanup(patcher.stop)
        self.crawl = patch("utils.hotel_tools.search_hotel_price").start()
        self.addCleanup(patch.stopall)
        self.crawl.return_value = json.dumps({
            "酒店名": HOTELS[0]["酒店名"], "城市": "上海", "品牌": "全季",
            "房型": [{"房型名": "高级大床房", "价格": "¥389"}, {"房型名": "双床房", "价格": "¥409"}],
            "来源": "https://hrewards.huazhu.com/hotel/detail?hotelId=1",
        })

    def request(self, **fields):
        base = {"hotel_name": HOTELS[0]["酒店名"], "room_type": "大床房", "check_in": "2026-10-27"}
        base.update(fields)
        return {"fields": base}

    def test_exact_hotel_and_room_filter_default_one_night(self):
        response = service.query(self.request())
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["state"]["check_out"], "2026-10-28")
        self.assertTrue(response["state"]["checkout_defaulted"])
        self.assertEqual(len(response["result"]["rooms"]), 1)
        self.crawl.assert_called_once_with(HOTELS[0]["酒店名"], "2026-10-27", "2026-10-28", hotel_id="1")

    def test_ambiguous_hotel_does_not_crawl(self):
        response = service.query(self.request(hotel_name="全季上海虹桥"))
        self.assertEqual(response["status"], "select_hotel")
        self.assertEqual(len(response["candidates"]), 2)
        self.crawl.assert_not_called()
        response = service.query({"state": response["state"], "selected_hotel_id": "2"})
        self.assertEqual(response["state"]["hotel_id"], "2")
        self.assertEqual(self.crawl.call_args.kwargs["hotel_id"], "2")

    def test_missing_details_and_followup(self):
        response = service.query({"message": "全季上海虹桥机场酒店"})
        self.assertEqual(response["status"], "needs_input")
        self.crawl.assert_not_called()
        response = service.query({"state": response["state"], "message": "明天入住，大床房，住两晚"})
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["state"]["check_out"], "2026-10-29")
        self.assertFalse(response["state"]["checkout_defaulted"])

    def test_change_date_preserves_stay(self):
        response = service.query(self.request(check_out="2026-10-30"))
        response = service.query({"state": response["state"], "message": "改到下周五入住"})
        self.assertEqual(response["state"]["check_in"], "2026-11-06")
        self.assertEqual(response["state"]["check_out"], "2026-11-09")

    def test_nights_survive_followup_before_dates(self):
        response = service.query({"message": "全季上海虹桥机场酒店，住两晚"})
        response = service.query({"state": response["state"], "message": "明天入住，大床房"})
        self.assertEqual(response["result"]["nights"], 2)
        self.assertFalse(response["state"]["checkout_defaulted"])

    def test_clear_checkout_returns_to_one_night(self):
        response = service.query(self.request(check_out="2026-10-30"))
        response = service.query({"state": response["state"], "fields": {"check_out": ""}})
        self.assertEqual(response["result"]["nights"], 1)
        self.assertTrue(response["state"]["checkout_defaulted"])

    def test_invalid_past_and_reversed_dates(self):
        for fields in ({"check_in": "2026-02-30"}, {"check_in": "2026-10-25"}, {"check_out": "2026-10-26"}, {"check_out": "2026-12-28"}):
            with self.subTest(fields=fields):
                self.assertEqual(service.query(self.request(**fields))["status"], "needs_input")
        self.crawl.assert_not_called()

    def test_failed_dates_can_be_corrected(self):
        response = service.query(self.request(check_out="2026-10-26"))
        response = service.query({"state": response["state"], "message": "明天入住，住两晚"})
        self.assertEqual(response["status"], "success")

    def test_no_matching_room_does_not_invent_quote(self):
        response = service.query(self.request(room_type="豪华套房"))
        self.assertEqual(response["status"], "unavailable")
        self.assertFalse(response["result"]["matched"])
        self.assertEqual(len(response["result"]["rooms"]), 2)

    def test_empty_price_does_not_mean_success(self):
        self.crawl.return_value = json.dumps({"酒店名": "测试", "城市": "上海", "品牌": "全季", "房型": [{"房型名": "大床房", "价格": ""}]})
        self.assertEqual(service.query(self.request())["status"], "unavailable")

    def test_crawler_error_is_not_a_result(self):
        self.crawl.return_value = json.dumps({"error": "页面加载超时"})
        response = service.query(self.request())
        self.assertEqual(response["status"], "error")
        self.assertNotIn("result", response)

    def test_name_keeps_branch_in_parentheses(self):
        hotels = [{**HOTELS[0], "酒店名": "全季酒店（上海虹桥机场店）"}, {**HOTELS[1], "酒店名": "全季酒店（北京三元桥店）"}]
        self.assertEqual(service.candidates_for("全季上海虹桥机场", hotels)[0]["hotel_id"], "1")

    def test_blank_name_never_matches_first_hotel(self):
        self.assertIsNone(hotel_tools._find_hotel_by_name(HOTELS, "酒店"))

    def test_api_and_page(self):
        client = create_app().test_client()
        self.assertEqual(client.get("/").status_code, 200)
        with client.get("/static/app.js") as response:
            self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get("/health").json["status"], "ok")
        self.assertEqual(client.post("/api/query", json=[]).status_code, 400)
        self.assertEqual(client.post("/api/query", json={"fields": {"hotel_name": []}}).status_code, 400)
        self.assertEqual(client.post("/api/query", json={"state": "invalid"}).status_code, 400)
        self.assertEqual(client.post("/api/query", json=self.request()).json["status"], "success")


class SharedToolsTests(unittest.TestCase):
    def test_save_different_checkout_dates_separately(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "prices.xlsx")
            args = ("酒店", "1", "2026-11-01")
            rooms = [{"房型名": "大床房", "价格": "300"}]
            hotel_tools._save_price_to_excel(*args, "2026-11-02", rooms, path=path)
            hotel_tools._save_price_to_excel(*args, "2026-11-03", rooms, path=path)
            hotel_tools._save_price_to_excel(*args, "2026-11-02", [{"房型名": "大床房", "价格": "350"}], path=path)
            wb = load_workbook(path)
            rows = list(wb.active.values)
            wb.close()
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[-1][5], "350")

    def test_navigation_error_dict_does_not_reach_excel(self):
        with patch.object(hotel_tools, "_run_async", side_effect=lambda coro: (coro.close(), {"error": "timeout"})[1]), \
             patch.object(hotel_tools, "_load_hotel_db", return_value=HOTELS), \
             patch.object(hotel_tools, "_save_price_to_excel") as save:
            result = json.loads(hotel_tools.search_hotel_price("全季上海虹桥机场酒店", "2026-11-01", "2026-11-02"))
            self.assertEqual(result["error"], "timeout")
            save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
