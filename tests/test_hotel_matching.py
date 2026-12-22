"""Hotel aliases and branch confirmation without a browser, account or GPU."""

import unittest
from unittest.mock import patch

from customer import booking, local_qwen
from hotel_price import parser, service
from utils import hotel_tools

BRANCHES = ["海友上海大学沪太路酒店", "海友上海大学大场酒店", "海友上海大学城中路酒店"]
HOTELS = [
    {"酒店名": name, "酒店ID": str(index), "城市名": city, "品牌名": brand}
    for index, (name, city, brand) in enumerate(
        [
            *((name, "上海", "海友") for name in BRANCHES),
            ("全季上海大学沪太路酒店", "上海", "全季"),
            ("全季上海同济大学酒店", "上海", "全季"),
            ("海友苏州大学酒店", "苏州", "海友"),
            ("汉庭上海友谊路地铁站酒店", "上海", "汉庭"),
        ],
        start=1,
    )
]


class HotelLookup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(booking, "_hotels", return_value=HOTELS))

    def test_brand_position(self):
        for alias in ("上海大学海友酒店", "海友上海大学", "上海大学附近的海友酒店", "上海大学海友"):
            with self.subTest(alias=alias):
                self.assertEqual([h["酒店名"] for h in booking._candidates(alias)], BRANCHES)
                self.assertCountEqual(
                    [h["hotel_name"] for h in service.candidates_for(alias, HOTELS)], BRANCHES
                )
                self.assertIsNone(hotel_tools._find_hotel_by_name(HOTELS, alias))
        self.assertEqual(parser.extract("上海大学海友", use_llm=False)[0]["hotel_name"], "上海大学海友")

    def test_branch_and_location_boundaries(self):
        for name in ("上海大学海友大场店", "海友酒店（上海大学大场店）", BRANCHES[1]):
            self.assertEqual(booking._candidates(name), [HOTELS[1]])
            self.assertEqual(hotel_tools._find_hotel_by_name(HOTELS, name), HOTELS[1])
        self.assertEqual(booking._candidates("上海友谊路"), [HOTELS[-1]])
        self.assertEqual(booking._candidates("上海大学海友不存在路店"), [])
        self.assertEqual(booking._candidates("酒店"), [])

    def test_manual_selection_required(self):
        fields = {"hotel_name": "上海大学海友酒店", "check_in": "2099-03-02", "room_type": "大床房"}
        with (
            patch.object(service, "hotel_database", return_value=HOTELS),
            patch.object(hotel_tools, "search_hotel_price") as query,
        ):
            response = service.query({"fields": fields})
            self.assertEqual(response["status"], "select_hotel")
            self.assertEqual(len(response["candidates"]), 3)
            query.assert_not_called()

    async def test_no_auto_quote_and_short_branch_followup(self):
        info = {"hotel_name": "上海大学海友酒店", "room_type": "大床房"}
        with patch.object(booking, "_query") as tool:
            for dates in ({}, {"check_in": "2099-02-03", "check_out": "2099-02-04"}):
                state = {"key_info": info | dates}
                state.update(await booking.fetch_quote(state))
                self.assertEqual(state["booking_status"], "choose_hotel")
                self.assertEqual(state["choices"], BRANCHES)
                for text in ("大场", "大场店", "大场那家", "2"):
                    next_state = booking.guard({**state, "user_msg": text})
                    self.assertEqual(next_state["key_info"], {**info, **dates, "hotel_name": BRANCHES[1]})
                self.assertIsNone(booking.guard({**state, "user_msg": "上海大学"}))
            tool.assert_not_called()

    async def test_local_nearby(self):
        with patch.object(local_qwen, "generate", return_value="{}"):
            for text in ("上海大学附近的海友酒店", "帮我查一下上海大学附近的海友酒店，明天住一晚大床房"):
                _, fields = await local_qwen.extract({"user_msg": text}, {})
                self.assertEqual(len(booking._candidates(fields["hotel_name"])), 3)
            self.assertEqual(fields["room_type"], "大床房")
            self.assertGreater(fields["check_out"], fields["check_in"])
            self.assertIsNone(await local_qwen.extract({"user_msg": "不要上海大学附近的海友酒店"}, {}))
