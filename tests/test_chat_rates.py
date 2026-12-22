import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from customer import booking, rates
from customer.runtime import snapshot
from utils import hotel_tools
from xianyu_graph import xianyu_graph, finish


NAME = "全季长沙洋湖国际创富中心酒店"
INFO = dict(hotel_name=NAME, check_in="2030-12-28", check_out="2030-12-30")
DATES = "入住2030-12-28，离店2030-12-30"


def rooms(base, deluxe):
    return [{"房型名": "大床房", "价格": base}, {"房型名": "高级大床房", "价格": deluxe}]


def result():
    return {
        "酒店ID": "77", "入住日期": INFO["check_in"], "离店日期": INFO["check_out"],
        "房型": rooms("309", "395"),
        "逐晚房型": {"2030-12-28": rooms("¥309", "395"), "2030-12-29": rooms("309元", "425")},
    }


class ChatPrices(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", CHAT_LLM_REPLIES="1"))
        self.enterContext(patch.object(booking, "_candidates", return_value=[{"酒店名": NAME, "酒店ID": "77"}]))
        self.lookup = self.enterContext(patch.object(booking, "_query", return_value=result()))
        self.model = self.enterContext(patch("xianyu_graph._build_llm")).return_value
        self.model.ainvoke = AsyncMock(return_value=SimpleNamespace(content=rates.LIST))

    async def query(self, **fields):
        return await xianyu_graph.ainvoke(dict(user_msg="重新查价", key_info={**INFO, **fields}))

    async def test_list_then_reprice_by_name_or_index(self):
        listing = await self.query()
        self.assertEqual(listing["response"], f"{NAME}，{DATES}\n大床房，309元一晚\n高级大床房，410元一晚")
        self.assertEqual(listing["reply_source"], "model")
        prompt = self.model.ainvoke.await_args.args[0][0].content
        self.assertIn("309元一晚，合计618元", prompt)
        self.assertIn("大床房，309元一晚\n高级大床房，410元一晚", prompt)
        self.assertFalse(booking.valid(listing))
        saved = snapshot(listing)
        self.assertNotIn("room_prices", saved)
        reminder = await xianyu_graph.ainvoke(dict(user_msg="确认下单", **saved))
        self.assertNotIn("handoff", reminder)
        self.assertEqual(reminder["booking_status"], "choose_room")
        self.model.ainvoke.return_value.content = rates.SINGLE
        selected = await xianyu_graph.ainvoke(dict(user_msg="大床房", **saved))
        self.assertEqual(selected["response"], f"{NAME}，大床房，{DATES}，309元一晚，合计618元")
        self.lookup.return_value["逐晚房型"]["2030-12-29"] = rooms("309", "445")
        other = await xianyu_graph.ainvoke(dict(user_msg="2", **saved))
        self.assertEqual(other["response"], f"{NAME}，高级大床房，{DATES}，420元一晚，合计840元")
        self.assertEqual(self.lookup.call_count, 3)

    async def test_unmatched_room_and_missing_price(self):
        self.lookup.return_value["逐晚房型"]["2030-12-29"] = rooms("309", "售罄")
        listing = await self.query(room_type="大床")
        self.assertEqual(listing["response"], f"{NAME}，{DATES}\n大床房，309元一晚")
        self.assertNotIn("room_type", listing["key_info"])
        failed = await self.query(room_type="高级大床房")
        self.assertEqual(failed["response"], "-")
        self.assertEqual(failed["handoff"][0], "tool_failure")

    async def test_missing_night_is_silent(self):
        self.lookup.return_value["逐晚房型"].pop("2030-12-29")
        failed = await self.query()
        self.assertEqual(failed["reply_source"], "silent")
        self.model.ainvoke.assert_not_awaited()

    async def test_model_cannot_invent_totals_or_ask_followup(self):
        self.model.ainvoke.return_value.content = rates.SINGLE + "，合计1元。需要预订吗？"
        quote = await self.query(room_type="大床房")
        self.assertEqual(quote["reply_source"], "fallback")
        self.assertEqual(quote["response"], f"{NAME}，大床房，{DATES}，309元一晚，合计618元")
        self.model.ainvoke.side_effect = TimeoutError
        listing = await self.query()
        self.assertEqual(listing["response"], f"{NAME}，{DATES}\n大床房，309元一晚\n高级大床房，410元一晚")
        expired = await finish({**listing, "rates_expire": 0})
        self.assertNotIn("309", expired["response"])
        self.assertIn("过期", expired["response"])

    async def test_round_only_mean_and_multiply_total_by_room_count(self):
        self.lookup.return_value["逐晚房型"]["2030-12-29"] = rooms("310.01", "425")
        self.model.ainvoke.return_value.content = rates.SINGLE
        quote = await self.query(room_type="大床房", room_count="2")
        self.assertEqual(quote["response"], f"{NAME}，大床房（2间），{DATES}，每间309.51元一晚，合计1238.02元")

    async def test_plain_text_without_room_reaches_list(self):
        from xianyu_graph import understand
        self.model.ainvoke.return_value.content = '```json\n' + json.dumps(INFO) + '\n```'
        state = await understand({"intent": "查询价格", "user_msg": NAME + DATES + "多少钱"})
        self.assertEqual(state["next_step"], "quote")
        self.assertEqual((await booking.fetch_quote(state))["reply_task"], "room_prices")

    async def test_changed_dates_or_room_do_not_reuse_completed_price(self):
        with booking.quote_scope():
            first = await self.query(room_type="大床房")
            other = await self.query(room_type="高级大床房")
            self.lookup.return_value["入住日期"] = "2030-12-29"
            later = await self.query(room_type="高级大床房", check_in="2030-12-29")
        self.assertEqual(self.lookup.call_count, 3)
        self.assertEqual([r["quote"]["total"] for r in (first, other, later)], ["618", "820", "395"])

    async def test_merged_topic_change_or_unclear_request_never_sends_stale_price(self):
        with patch("xianyu_graph._predict", return_value={"intent": "查询价格", "confidence": 1}):
            for goal, answer in [("consult", "停车情况还需要核实。"), ("clarify", "您想住哪一天呢？"),
                                 ("invalid", "不应沿用旧报价")]:
                self.model.ainvoke.return_value.content = answer + "\n```json\n" + json.dumps(
                    dict(INFO, turn_goal=goal)) + "\n```"
                result = await xianyu_graph.ainvoke(dict(
                    user_msg="多少钱呀\n先不用看价格，我只想问能否停车", message_count=2, key_info=INFO))
                self.assertIn("turn_goal", self.model.ainvoke.await_args.args[0][0].content)
                if goal != "invalid":
                    self.assertEqual(result["response"], answer)
                else:
                    self.assertNotIn(answer, result["response"])
                self.assertIsNone(result["quote"])
        self.lookup.assert_not_called()


class NightlyLookup(unittest.IsolatedAsyncioTestCase):
    async def test_stay_and_each_night_are_checked(self):
        async def fetch(context, url, debug):
            if url == "stay":
                return rooms("309", "395")
            if "checkInDate=2030-12-28&checkOutDate=2030-12-29" in url:
                return rooms("309", "395")
            if "checkInDate=2030-12-29&checkOutDate=2030-12-30" in url:
                return rooms("309", "425")
            self.fail(url)

        with patch.object(hotel_tools, "_fetch_hotel_rooms", side_effect=fetch):
            full, daily = await hotel_tools._fetch_stay(
                None, "stay", "", date(2030, 12, 28), date(2030, 12, 30), "77"
            )
        self.assertEqual(full, result()["房型"])
        self.assertEqual(daily["2030-12-29"][1]["价格"], "425")
        self.assertEqual(len(daily), 2)
