"""Regression cases from hotel detail pages. No customer images required."""

import unittest
from datetime import date

from customer import booking, screenshots


class HotelTitleTests(unittest.TestCase):
    def test_brand_sign_and_branch_title(self):
        detail = {}
        values = screenshots.extract_fields(
            ["全季酒店", "复制商户名称", "全季酒店（长沙洋湖国际创富中心店）", "高档型2024年开业"],
            diagnostics=detail,
        )
        self.assertEqual(values["hotel_name"], "全季酒店(长沙洋湖国际创富中心店)")
        self.assertEqual(detail["店名候选数"], 2)
        self.assertEqual(detail["去重后门店数"], 1)
        self.assertEqual(booking._hotel_key(values["hotel_name"]), booking._hotel_key("全季长沙洋湖国际创富中心酒店"))

    def test_split_title_and_aliases(self):
        for lines, expected in [
            (["汉庭酒店", "（杭州西湖店）"], "汉庭酒店(杭州西湖店)"),
            (["亚朵上海虹桥酒店", "亚朵酒店"], "亚朵上海虹桥酒店"),
            (["如家酒店(北京站店)", "如家北京站酒店"], "如家酒店(北京站店)"),
            (["福州火车站城际酒店", "福州火车站城际酒店"], "福州火车站城际酒店"),
        ]:
            with self.subTest(lines=lines):
                self.assertEqual(screenshots.extract_fields(lines)["hotel_name"], expected)

    def test_competing_branches_are_not_guessed(self):
        for lines in [
            ["全季酒店", "全季酒店(长沙南站店)", "全季酒店(长沙洋湖国际创富中心店)"],
            ["全季酒店(长沙南站店)", "汉庭酒店(长沙南站店)"],
            ["全季酒店", "汉庭长沙火车站酒店"],
        ]:
            with self.subTest(lines=lines):
                self.assertNotIn("hotel_name", screenshots.extract_fields(lines))

    def test_filter_row_and_room_card(self):
        def box(y, text):
            return ([[0, y], [100, y], [100, y+30], [0, y+30]], text)

        lines = screenshots._content_lines([
            box(101, "大床房"), box(100, "双床房"), box(102, "筛选"),
            box(200, "高级大床房（巨幕电视投屏）"), box(245, "1张1.8米大床30㎡2人入住"),
            box(300, "高级大床房（巨幕电视投屏"),
        ])
        self.assertEqual(screenshots.extract_fields(lines), {"room_type": "高级大床房"})
        self.assertNotIn("room_type", screenshots.extract_fields(lines + ["高级双床房"]))

    def test_rating_bed_size_and_expired_weekday(self):
        lines = ["4.7", "10月29日 周四", "4晚", "11月02日 周一", "1张1.8米大床30m²2人入住",
                 "2份早餐 10月28日23:00前可免费取消"]
        self.assertEqual(screenshots.extract_fields(lines, date(2026, 10, 1)), {
            "nights": "4", "check_in": "2026-10-29", "check_out": "2026-11-02",
        })
        detail = {}
        self.assertEqual(screenshots.extract_fields(lines, date(2026, 12, 14), diagnostics=detail), {"nights": "4"})
        self.assertIn("日期待核对", detail)
