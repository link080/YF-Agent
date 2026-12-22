"""CPU-only tests. No external tools, model weights or customer data."""

import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from customer import booking
from customer import local_qwen as local
from customer.qwen_tasks import ANSWERS
from models.yf_data import build, norm
from xianyu_graph import finish, xianyu_graph


class Dataset(unittest.TestCase):
    def test_splits(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            train = build(path)
            test = list(map(json.loads, (path / "test.jsonl").read_text("utf8").splitlines()))
            held = {norm(r["payload"]["本轮"]) for r in test}
            self.assertEqual(len(test), 88)
            self.assertEqual({r["task"] for r in train}, {"parse", "answer", "word"})
            for row in train:
                self.assertNotIn(norm(row["payload"].get("本轮", "")), held)
                if row["task"] == "parse":
                    _, fields = local.parse(row["target"])
                    for v in fields.values():
                        self.assertIn(v, row["payload"]["本轮"])

    def test_grounding(self):
        self.assertEqual(
            local.grounded("明晚住两晚，两间", {"check_in": "明晚", "nights": "两", "room_count": "两"}, {}),
            {
                "check_in": (date.today() + timedelta(days=1)).isoformat(),
                "check_out": (date.today() + timedelta(days=3)).isoformat(),
                "room_count": "2",
            },
        )
        for text, slots in [
            ("两个人", {"room_count": "两"}),
            ("海景酒店四人住", {"room_type": "四"}),
            ("四人住", {"room_type": "海景房"}),
            ("大床房改双床房", {"room_type": "大床房"}),
            ("今晚一间", {"room_count": "一"}),
            ("明晚退房", {"check_in": "明晚"}),
            ("住三晚", {"nights": "三"}),
            ("改双床房", {}),
            ("十一间", {"room_count": "一"}),
        ]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                local.grounded(text, slots, {})

    def test_schema(self):
        for raw in [
            '{"intent":"查询价格","slots":{"price":"1"}}',
            '{"intent":"confirm_booking","slots":{}}',
            '{"intent":"下单预订","slots":{},"response":"已预订"}',
            '{"intent":"查询价格","slots":null}',
        ]:
            with self.assertRaises(ValueError):
                local.parse(raw)


class Failure(unittest.IsolatedAsyncioTestCase):
    async def test_timeout(self):
        with patch.object(local, "engine") as fake:
            fake.return_value.generate.side_effect = TimeoutError()
            self.assertEqual(await local.generate("parse", {}), "")


class LocalFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", CHAT_LOCAL_QWEN="1", CHAT_LLM_REPLIES="1"))
        self.cloud = self.enterContext(
            patch("xianyu_graph.ChatOpenAI", side_effect=AssertionError("Cloud contacted"))
        )
        self.enterContext(
            patch("xianyu_graph._predict", return_value={"intent": "查询价格", "confidence": 0.1})
        )
        self.generate = self.enterContext(patch.object(local, "generate", new_callable=AsyncMock))
        self.tool = self.enterContext(
            patch.object(booking, "_query", side_effect=AssertionError("tool contacted"))
        )

    def tearDown(self):
        self.cloud.assert_not_called()
        self.tool.assert_not_called()

    async def test_bargain(self):
        self.generate.side_effect = ['{"intent":"议价砍价","slots":{}}', "没问题，给您减100元"]
        r = await xianyu_graph.ainvoke({"user_msg": "能优惠吗"})
        self.assertEqual(r["reply_source"], "fallback")
        self.assertIn(r["response"], ANSWERS["议价"])

    async def test_consultation(self):
        self.generate.side_effect = ['{"intent":"常规咨询","slots":{}}', ANSWERS["停车"][0]]
        r = await xianyu_graph.ainvoke({"user_msg": "有车位吗"})
        self.assertEqual(r["reply_source"], "local")
        self.assertEqual(r["response"], ANSWERS["停车"][0])

    async def test_merged(self):
        self.generate.side_effect = [
            '{"intent":"查询价格","slots":{"room_type":"双床房"}}',
            ANSWERS["早餐"][0],
            "请问【缺项】是什么？",
        ]
        r = await xianyu_graph.ainvoke({"user_msg": "双床房多少钱\n含早吗", "message_count": 2})
        self.assertEqual(r["key_info"], {"room_type": "双床房"})
        self.assertIn("酒店", r["response"])
        self.assertIn("早餐", r["response"])

    async def test_booking(self):
        self.generate.side_effect = ['{"intent":"下单预订","slots":{"room_type":"大床房"}}', "已经下单。"]
        r = await xianyu_graph.ainvoke({"user_msg": "订大床房"})
        self.assertEqual(r["booking_status"], "collecting")
        self.assertEqual(r["reply_source"], "fallback")
        self.assertNotIn("下单", r["response"])

    async def test_malformed_with_previous_quote(self):
        self.generate.return_value = "bad output"
        r = await xianyu_graph.ainvoke(
            {"user_msg": "换个酒店", "quote": {"id": "old"}, "booking_status": "quoted"}
        )
        self.assertIsNone(r["quote"])
        self.assertEqual(r["reply_source"], "fallback")

    async def test_local_image(self):
        self.generate.side_effect = [
            '{"intent":"info_update","slots":{"room_type":"双床房"}}',
            "请问【缺项】是什么？",
        ]
        r = await xianyu_graph.ainvoke(
            {
                "user_msg": "图上的房型改为双床房吧",
                "has_image": True,
                "image_fields": {"hotel_name": "海景酒店"},
            }
        )
        self.assertEqual(r["screenshot"]["room_type"], "双床房")

    async def test_expired_quote(self):
        res = await finish({"response": "过期金额", "reply_task": "quote"})
        self.assertNotIn("金额", res["response"])
        self.generate.assert_not_awaited()
