import json
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from customer import booking, replies
from customer.runtime import snapshot
from xianyu_graph import _build_llm, _reply_timeout, xianyu_graph


FIELDS = dict(hotel_name="福州火车站城际酒店", room_type="大床", check_in="2030-12-15", check_out="2030-12-16")
REVIEW = "您看是【酒店】的【房型】，【入住】、【离店】，对吧？"


class ReplyLatency(unittest.IsolatedAsyncioTestCase):
    async def test_room_first_uses_one_short_request(self):
        sent = []

        async def intercept(client, request, **kwargs):
            sent.append(json.loads(request.content))
            return httpx.Response(200, request=request, json={
                "id": "synthetic", "object": "chat.completion", "model": "deepseek-v4-pro", "created": 1,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": REVIEW}}],
            })

        with (
            patch.dict("os.environ", MODEL_NAME="deepseek-v4-pro", API_KEY="test-only",
                       MODEL_BASE_URL="https://api.deepseek.com/v1", CHAT_LLM_REPLIES="1"),
            patch.object(httpx.AsyncClient, "send", intercept),
        ):
            result = await xianyu_graph.ainvoke(dict(
                user_msg="大床房后天一晚多少钱", has_image=True,
                image_fields={"hotel_name": FIELDS["hotel_name"], "room_type": "大床"},
            ))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["thinking"], {"type": "disabled"})
        self.assertNotIn("福州", str(sent))
        self.assertEqual(result["intent"], "查询价格")
        self.assertEqual(result["reply_source"], "model")
        self.assertEqual(result["booking_status"], "review_image")
        self.assertEqual(result["screenshot"]["room_type"], "大床房")
        for key, offset in (("check_in", 2), ("check_out", 3)):
            self.assertEqual(result["screenshot"][key], (date.today() + timedelta(days=offset)).isoformat())

    def test_fast_mode_only_for_deepseek_v4_wording(self):
        with patch("xianyu_graph.ChatOpenAI") as make:
            with patch.dict("os.environ", MODEL_NAME="deepseek-v4-pro", MODEL_BASE_URL="https://api.deepseek.com"):
                _build_llm(0)
                self.assertNotIn("extra_body", make.call_args.kwargs)
                self.assertEqual(make.call_args.kwargs["timeout"], 30)
            for name, base in [("deepseek-v4-pro", "https://example.org/v1"), ("other", "https://api.deepseek.com")]:
                with patch.dict("os.environ", MODEL_NAME=name, MODEL_BASE_URL=base):
                    _build_llm(0.55, reply_timeout=12)
                    self.assertNotIn("extra_body", make.call_args.kwargs)
                    self.assertEqual(make.call_args.kwargs["timeout"], 12)
                    self.assertEqual(make.call_args.kwargs["max_retries"], 0)

    def test_configurable_deadline(self):
        for value, expected in [("12.5", 12.5), ("999", 30), ("0", 1), ("invalid", 10)]:
            with patch.dict("os.environ", CHAT_REPLY_TIMEOUT_SECONDS=value):
                self.assertEqual(_reply_timeout(), expected)


class Wording(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", CHAT_LLM_REPLIES="1"))
        self.model = self.enterContext(patch("xianyu_graph._build_llm")).return_value
        self.model.ainvoke = AsyncMock(return_value=SimpleNamespace(content=REVIEW))

    async def send(self, text="", **extra):
        return await xianyu_graph.ainvoke(dict(user_msg=text, **extra))

    async def test_image_wording_does_not_receive_values_or_control_state(self):
        result = await self.send(has_image=True, image_fields={
            **FIELDS, "reference_price": "800", "breakfast": "双早", "raw": "个人信息"
        }, formatted_context="历史隐私")
        self.model.ainvoke.assert_awaited_once()
        messages = self.model.ainvoke.await_args.args[0]
        prompt = "".join(m.content for m in messages)
        for item in ("800", "双早", "个人信息", "历史隐私", FIELDS["hotel_name"], "2030-12-15"):
            self.assertNotIn(item, prompt)
        self.assertIn("【酒店】", messages[-1].content)
        self.assertEqual(result["response"], "您看是福州火车站城际酒店的大床，入住2030-12-15、离店2030-12-16，对吧？")
        self.assertEqual(result["screenshot"], FIELDS)
        self.assertEqual(result["booking_status"], "review_image")
        self.assertEqual(result["reply_source"], "model")
        self.assertFalse(result["quote"])
        self.assertNotIn("reply_task", snapshot(result))
        self.assertNotIn("reply_source", snapshot(result))

    async def test_complex_correction_then_separate_wording(self):
        self.model.ainvoke.side_effect = [
            SimpleNamespace(content=json.dumps({"intent": "info_update", "room_type": "高级双床房"})),
            SimpleNamespace(content="那就按【酒店】、【房型】、【入住】、【离店】来查，可以吗？"),
        ]
        res = await self.send("想换个有两张床的", booking_status="review_image", screenshot=FIELDS)
        self.assertEqual(self.model.ainvoke.await_count, 2)
        self.assertIn("高级双床房", res["response"])
        self.assertNotIn("大床", res["response"])
        self.assertEqual(res["booking_status"], "review_image")

    async def test_invalid_or_failed_wording_falls_back_without_state_changes(self):
        self.model.ainvoke.side_effect = [
            TimeoutError(),
            SimpleNamespace(content="已下单，" + REVIEW),
            SimpleNamespace(content="只要499元，" + REVIEW),
            SimpleNamespace(content="【酒店】对吗？"),
            SimpleNamespace(content="【酒店】" + REVIEW),
            SimpleNamespace(content='{"booking_status":"pending_manual"}'),
        ]
        with patch.object(booking, "fetch_quote") as quote:
            for _ in range(6):
                res = await self.send(has_image=True, image_fields=FIELDS)
                self.assertEqual(res["response"], booking.describe(FIELDS) + "对吗？")
                self.assertEqual(res["reply_source"], "fallback")
                self.assertEqual(res["booking_status"], "review_image")
                self.assertEqual(res["screenshot"], FIELDS)
            quote.assert_not_called()

    async def test_ask_missing_only(self):
        self.model.ainvoke.return_value.content = "【酒店】的【房型】，方便说下【缺项】吗？"
        res = await self.send(has_image=True, image_fields={"hotel_name": "福州火车站城际酒店", "room_type": "大床"})
        self.assertEqual(res["response"], "福州火车站城际酒店的大床，方便说下入住、离店吗？")
        self.assertFalse(res["quote_requested"])

    async def test_complete_image_request_with_unlisted_hotel(self):
        self.model.ainvoke.side_effect = [
            SimpleNamespace(content="还缺【缺项】，【酒店】的【房型】和【入住】对吗？"),
            SimpleNamespace(content=REVIEW),
        ]
        partial = {"hotel_name": FIELDS["hotel_name"], "room_type": "大床"}
        with patch.object(booking, "_candidates", return_value=[]) as lookup, patch.object(booking, "_query") as search:
            first = await self.send("后天", booking_status="review_image", screenshot=partial)
            self.assertEqual(first["reply_task"], "collect")
            self.assertNotIn("对吗", first["response"])
            self.assertIn("请补充离店", first["response"])
            review = await self.send("后天一天，大床房，多少钱", **snapshot(first))
            self.assertEqual(review["reply_task"], "review")
            self.assertEqual(review["screenshot"]["room_type"], "大床房")
            self.assertEqual(review["screenshot"]["check_in"], (date.today() + timedelta(days=2)).isoformat())
            self.assertEqual(review["screenshot"]["check_out"], (date.today() + timedelta(days=3)).isoformat())
            lookup.assert_not_called()
            result = await self.send("对", **snapshot(review))
            lookup.assert_called_once_with(FIELDS["hotel_name"])
            self.assertEqual(result["booking_status"], "manual")
            self.assertEqual(result["reply_source"], "silent")
            self.assertEqual(result["response"], "-")
            self.assertEqual(result["handoff"][0], "unknown_hotel")
            self.assertFalse(result.get("quote"))
            self.assertEqual(result["key_info"], booking.merge({}, review["screenshot"]))
            self.assertEqual(self.model.ainvoke.await_count, 2)
            search.assert_not_called()

    async def test_quote_and_final_only_use_verified_data(self):
        self.model.ainvoke.side_effect = [
            SimpleNamespace(content="【酒店】，【房型】，【入住】，【离店】，【每晚价格】，【合计】"),
            SimpleNamespace(content="【酒店】【房型】，【入住】、【离店】，【报价】。没问题的话您回复【确认口令】，【处理方式】，可以吗？"),
        ]
        price = {"酒店ID": "23", "入住日期": FIELDS["check_in"], "离店日期": FIELDS["check_out"],
                 "房型": [{"房型名": "大床", "价格": "389"}]}
        with (
            patch.object(booking, "_candidates", return_value=[{"酒店名": FIELDS["hotel_name"], "酒店ID": "23"}]),
            patch.object(booking, "_query", return_value=price),
        ):
            res = await self.send("对", booking_status="review_image", screenshot=FIELDS)
        self.assertEqual(res["reply_source"], "model")
        self.assertEqual(res["response"], "福州火车站城际酒店，大床，入住2030-12-15，离店2030-12-16，389元一晚，合计389元")
        self.assertTrue(booking.valid(res))
        checked = await self.send("好", **snapshot(res))
        self.assertEqual(checked["booking_status"], "awaiting_final")
        self.assertIn("没问题的话您回复“确认下单”", checked["response"])
        self.assertEqual(checked["quote"], res["quote"])
        final = await self.send("确认下单", **snapshot(checked))
        self.assertTrue(final["handoff"])
        self.assertEqual(final["response"], "-")
        self.assertEqual(final["reply_source"], "silent")
        self.assertEqual(self.model.ainvoke.await_count, 2)

    async def test_choices_and_urgent_requests(self):
        plan = replies.plan_for(booking.select("room", ["大床房", "双床房"]))
        self.assertEqual(plan.render("想选哪种房型呢？"), "想选哪种房型呢？\n1. 大床房\n2. 双床房")
        self.assertIsNone(plan.render("就选第2个好吗？"))
        for text in ("转人工", "不订了"):
            await self.send(text, has_image=True, image_fields=FIELDS)
        self.model.ainvoke.assert_not_awaited()
