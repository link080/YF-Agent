import asyncio
import base64
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from admin.server import create_app
from context_manager import ChatContextManager
from customer import booking, screenshots
from customer.runtime import Sessions, Incoming, Inbox, snapshot
from main import XianyuLive
from xianyu_graph import xianyu_graph

INFO = dict(
    hotel_name="全季上海虹桥酒店", room_type="高级大床房", check_in="2030-12-18", check_out="2030-12-20"
)
HOTEL = {"酒店名": INFO["hotel_name"], "酒店ID": "123"}
PRICE = {
    "酒店ID": "123",
    "入住日期": INFO["check_in"],
    "离店日期": INFO["check_out"],
    "房型": [{"房型名": INFO["room_type"], "价格": "¥389"}],
    "逐晚房型": {day: [{"房型名": INFO["room_type"], "价格": "¥389"}]
                 for day in ("2030-12-18", "2030-12-19")},
}


class Flow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", CHAT_LLM_REPLIES="0"))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "history.db")
        self.history = ChatContextManager(3, self.path)
        self.sessions = Sessions(self.path)
        self.msg = Incoming("abc", "customer", "name", "item", "hello", None, None)

    async def test_history_and_expiry(self):
        version, floor, state = self.sessions.begin(self.msg)
        for i in range(5):
            self.history.add_message_by_chat("abc", "customer", "item", "user", str(i))
        self.assertEqual(
            [m["content"] for m in self.history.get_context_by_chat("abc")], ["2", "3", "4"]
        )
        self.assertTrue(
            self.sessions.commit("abc", version, {"booking_status": "review_image", "screenshot": INFO})
        )
        other = Sessions(self.path)
        self.assertEqual(other.begin(self.msg)[2]["screenshot"], INFO)
        with patch("customer.runtime.time.time", return_value=time.time() + 1801):
            other.expire({"abc"})
            with other.db() as db:
                self.assertIsNotNone(db.execute("SELECT runtime FROM conversation_status").fetchone()[0])
            other.expire()
            with other.db() as db:
                self.assertIsNone(db.execute("SELECT runtime FROM conversation_status").fetchone()[0])
                self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 5)
            _, floor, state = other.begin(self.msg)
            self.assertEqual(state, {})
            self.assertFalse(self.history.get_context_by_chat("abc", floor))

    async def test_takeover(self):
        v, _, _ = self.sessions.begin(self.msg)
        self.sessions.manual("abc", True)
        self.assertFalse(self.sessions.commit("abc", v, {"booking_status": "quoted"}))
        self.assertTrue(Sessions(self.path).manual("abc"))
        self.sessions.manual("abc", False)
        self.assertFalse(self.sessions.valid("abc", v))

    async def test_natural_image_confirmation(self):
        fields = dict(hotel_name="福州火车站城际酒店", room_type="大床", check_in="2030-12-15",
                      check_out="2030-12-16", reference_price="549")
        result = await xianyu_graph.ainvoke(dict(user_msg="", has_image=True, image_fields=fields))
        self.assertEqual(result["response"], "酒店福州火车站城际酒店，房型大床，入住2030-12-15，离店2030-12-16对吗？")
        for text in ("对", "对的。", "是的", "没错！", "没问题", "确认截图"):
            decision = booking.guard(dict(snapshot(result), user_msg=text))
            self.assertTrue(decision["quote_requested"])
            self.assertEqual(decision["booking_status"], "collecting")
        for text in ("对吗？", "对，但改成双床", "不对"):
            self.assertIsNone(booking.guard(dict(snapshot(result), user_msg=text)))

    async def test_choices_and_confirmation(self):
        first = await xianyu_graph.ainvoke(
            dict(user_msg="", has_image=True, image_fields=INFO | {"reference_price": "15"})
        )
        self.assertEqual(first["booking_status"], "review_image")
        self.assertFalse(first.get("quote"))
        wait = AsyncMock()
        with (
            patch.object(booking, "_candidates", return_value=[HOTEL]),
            patch.object(booking, "_query", return_value=PRICE),
        ):
            quoted = await xianyu_graph.ainvoke(
                dict(snapshot(first), user_msg="确认截图"),
                config={"configurable": {"notify_wait": wait}},
            )
        wait.assert_awaited_once()
        self.assertEqual(quoted["quote"]["price"], "389")
        self.assertNotIn("reference_price", quoted["key_info"])
        review = await xianyu_graph.ainvoke(dict(snapshot(quoted), user_msg="好的"))
        self.assertEqual(review["booking_status"], "awaiting_final")
        for text in (
            "先不订",
            "好贵",
            "不行",
            "可以改期吗",
            "订两间改到周五",
            "确认下单？",
            "确认下单\n再等等",
        ):
            self.assertNotEqual(
                (booking.guard(dict(snapshot(review), user_msg=text)) or {}).get("booking_status"),
                "pending_manual",
            )
        final = await xianyu_graph.ainvoke(dict(snapshot(review), user_msg="确认下单"))
        self.assertEqual(final["booking_status"], "pending_manual")
        v, _, _ = self.sessions.begin(self.msg)
        self.sessions.commit("abc", v, final)
        self.assertTrue(self.sessions.manual("abc"))
        with patch("customer.booking.time.time", return_value=time.time() + 5000):
            self.assertFalse(booking.valid(review))
            self.assertTrue(self.sessions.manual("abc"))
        self.assertFalse(booking.valid({**review, "key_info": INFO | {"room_count": "2"}}))

    async def test_bad_price(self):
        with (
            patch.object(booking, "_candidates", return_value=[HOTEL]),
            patch.object(booking, "_query", return_value={"error": "失败"}),
        ):
            res = await booking.fetch_quote({"key_info": INFO})
            self.assertFalse(res.get("quote"))
            self.assertTrue(res["handoff"])
        self.assertTrue(booking.missing(INFO | {"check_out": INFO["check_in"]}))

    async def test_merge_isolation_and_cleanup(self):
        received = []

        async def reply(batch):
            received.append([(m.chat, m.text) for m in batch])
            await asyncio.sleep(0.01)

        inbox = Inbox(reply)
        inbox.window = 0.01
        for chat, text in [("a", "上海"), ("b", "北京"), ("a", "全季")]:
            inbox.push(Incoming(chat, "u", "n", "i", text, None, None))
        await asyncio.gather(*inbox.tasks)
        self.assertCountEqual(received, [[("a", "上海"), ("a", "全季")], [("b", "北京")]])
        self.assertFalse(inbox.queues)

    def _photo_client(self):
        live = XianyuLive.__new__(XianyuLive)
        live.sessions = self.sessions
        live.context_manager = self.history
        live.myid = "seller"
        live.ocr_slots = asyncio.Semaphore(1)
        live.simulate_human_typing = False
        live.message_expire_time = 300000
        live.inbox = Inbox(live._process_batch)
        live.inbox.window = 0.01
        return live

    async def test_live_handoff_never_sends_wait_or_reply(self):
        live = self._photo_client()
        live.send_msg = AsyncMock()
        cases = [
            ("missing", "对", "unknown_hotel"),
            ("failure", "对", "tool_failure"),
            ("request", "转人工", "user_request"),
            ("booking", "确认下单", "booking_done"),
        ]
        for chat, text, kind in cases:
            with self.subTest(chat=chat):
                msg = Incoming(chat, "customer", "name", "", text, None, None)
                state = booking.review_image({"has_image": True, "image_fields": INFO})
                if chat == "booking":
                    with patch.object(booking, "_candidates", return_value=[HOTEL]), patch.object(
                        booking, "_query", return_value=PRICE
                    ):
                        state = await booking.fetch_quote({"key_info": INFO})
                    state["booking_status"] = "awaiting_final"
                revision, _, _ = self.sessions.begin(msg)
                self.sessions.commit(chat, revision, state)
                with patch.object(booking, "_candidates", return_value=[] if chat == "missing" else [HOTEL]), patch.object(
                    booking, "_query", return_value={"error": "查价失败"}
                ):
                    await live._process_batch([msg])
                self.assertTrue(self.sessions.manual(chat))
                with self.sessions.db() as db:
                    row = db.execute("SELECT * FROM conversation_status WHERE chat_id=?", (chat,)).fetchone()
                    self.assertTrue(row["needs_human"])
                    self.assertEqual(row["alert_type"], kind)
                    if chat == "booking":
                        self.assertEqual(row["booking_status"], "pending_manual")
                        self.assertEqual(db.execute("SELECT status FROM quotes WHERE chat_id=?", (chat,)).fetchone()[0],
                                         "submitted")
                msg.text = "补充消息"
                await live._process_batch([msg])
                self.assertEqual([m["role"] for m in self.history.get_context_by_chat(chat)], ["user", "user"])
                live.send_msg.assert_not_awaited()

    async def test_live_handler_timeout_is_silent(self):
        live = self._photo_client()
        live.send_msg = AsyncMock()
        msg = Incoming("timeout", "customer", "name", "", "查价", None, None)
        with patch.object(xianyu_graph, "ainvoke", side_effect=TimeoutError):
            await live._process_batch([msg])
        self.assertTrue(self.sessions.manual(msg.chat))
        live.send_msg.assert_not_awaited()

    async def test_incoming_photos(self):
        live = self._photo_client()
        live.send_msg = AsyncMock()
        url = "https://img.alicdn.com/abc.jpg"
        encode = lambda raw: base64.b64encode(json.dumps(raw).encode()).decode()
        image = {"contentType": 2, "image": {"pics": [{"url": url}]}}
        body = {
            "2": "abc@goofish",
            "5": int(time.time() * 1000),
            "10": {"senderUserId": "customer", "reminderContent": "[图片]", "xyGoodsId": "item"},
            "6": {"3": {"5": encode(image)}},
        }
        entry = {"data": encode({"1": body})}
        failed = {"data": encode({"1": {**body, "2": "other@goofish", "6": {}}})}
        with patch.object(screenshots, "recognize", side_effect=lambda s: INFO if s == url else {}):
            await live.handle_message(
                {"body": {"syncPushPackage": {"data": [entry, entry, failed]}}}, None
            )
            await asyncio.gather(*live.inbox.tasks)
        sent = {c.args[1]: c.args[-1] for c in live.send_msg.await_args_list}
        self.assertEqual(live.send_msg.await_count, 2)
        self.assertTrue(sent["abc"].endswith("对吗？"))
        self.assertIn("识别清楚", sent["other"])
        self.assertNotIn(url, str(self.history.get_context_by_chat("abc")))
        self.assertFalse(live.inbox.queues)

    async def test_photo_transport_text_replies(self):
        live = self._photo_client()
        ws = AsyncMock()
        url = "https://img.alicdn.com/booking.png"
        photo = {"contentType": 2, "image": {"pics": [{"url": url}]}}
        encoded = base64.b64encode(json.dumps(photo).encode()).decode().rstrip("=")
        body = {
            "2": "plain@goofish",
            "5": int(time.time() * 1000),
            "10": {"senderUserId": "customer"},
            "6": {"contentType": 101, "custom": {"type": 2, "data": encoded}},
        }
        entries = [
            {"data": json.dumps({"1": body})},
            {"data": {"1": {**body, "2": "object@goofish"}}},
            {"1": {**body, "2": "direct@goofish"}},
        ]
        with patch.object(screenshots, "download", return_value=b"png") as download, patch.object(
            screenshots, "read_image", return_value=INFO
        ):
            await live.handle_message({"body": {"syncPushPackage": {"data": entries}}}, ws)
            await asyncio.gather(*live.inbox.tasks)
            self.assertEqual([c.args for c in download.call_args_list], [(url,)] * 3)

        expired = {"data": {"1": {**body, "2": "expired@goofish"}}}
        with patch.object(screenshots.requests, "get") as get:
            get.return_value.__enter__.return_value.status_code = 403
            await live.handle_message({"body": {"syncPushPackage": {"data": [expired]}}}, ws)
            await asyncio.gather(*live.inbox.tasks)
            get.assert_called_once_with(url, stream=True, timeout=(4, 5), allow_redirects=False)
        replies = {}
        for call in ws.send.await_args_list:
            msg = json.loads(call.args[0])["body"][0]
            custom = msg["content"]["custom"]
            payload = json.loads(base64.b64decode(custom["data"]))
            self.assertEqual((custom["type"], payload["contentType"]), (1, 1))
            replies[msg["cid"]] = payload["text"]["text"]
        self.assertEqual(ws.send.await_count, 4)
        for chat in ("plain", "object", "direct"):
            self.assertIn(INFO["room_type"], replies[chat + "@goofish"])
        self.assertIn("没能识别清楚", replies["expired@goofish"])

    async def test_interrupt_slow_quote(self):
        running = asyncio.Event()
        completed = []

        async def handle(batch):
            if not batch[0].urgent:
                running.set()
                await asyncio.sleep(20)
            completed.append(batch[0].text)

        inbox = Inbox(handle)
        inbox.window = 0
        inbox.push(self.msg)
        await asyncio.wait_for(running.wait(), 2)
        inbox.push(Incoming("abc", "customer", "name", "item", "转人工", None, None, True))
        await asyncio.wait_for(asyncio.gather(*inbox.tasks), 2)
        self.assertEqual(completed, ["转人工"])
        self.assertFalse(inbox.queues)

    async def test_correct_screenshot(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        llm = Mock()
        fields = {"room_type": "双床房", "price": "9", "confirmed": "true"}
        block = chr(96) * 3
        llm.ainvoke = AsyncMock(
            return_value=SimpleNamespace(content="已下单" + block + "json" + json.dumps(fields) + block)
        )
        with (
            patch("xianyu_graph._predict", return_value={"intent": "下单预订", "confidence": 0.99}),
            patch("xianyu_graph._build_llm", return_value=llm),
        ):
            corrected = await xianyu_graph.ainvoke(
                dict(user_msg="两张床那种可以吗", booking_status="review_image", screenshot=INFO)
            )
        llm.ainvoke.assert_awaited_once()
        request = json.loads(llm.ainvoke.await_args.args[0][-1].content)
        self.assertEqual(request["上轮待核对"], INFO)
        self.assertEqual(request["本轮用户原文"], "两张床那种可以吗")
        self.assertEqual(corrected["screenshot"], INFO | {"room_type": "双床房"})
        self.assertEqual(corrected["booking_status"], "review_image")
        self.assertNotIn("已下单", corrected["response"])
        self.assertFalse(corrected["quote"])

    async def test_mixed_photo_inbox(self):
        self.history.max_history = 4  # 三条客户消息和一条客服回复
        live = self._photo_client()
        live.send_msg = AsyncMock()
        url = "https://img.alicdn.com/booking.jpg"
        with (
            patch.object(screenshots, "recognize", return_value=INFO) as ocr,
            patch("xianyu_graph._build_llm") as model,
            patch.object(booking, "fetch_quote") as quote,
        ):
            for chat, entries in (
                ("first", ["", "我要双床房", "其他条件一样"]),
                ("last", ["我要双床房", "其他条件一样", ""]),
            ):
                for text in entries:
                    live.inbox.push(Incoming(chat, "u", "", "item", text, None if text else url, None))
            await asyncio.gather(*live.inbox.tasks)
            self.assertEqual(ocr.call_count, 2)
            self.assertEqual(live.send_msg.await_count, 2)
            for call in live.send_msg.await_args_list:
                self.assertIn("双床房", call.args[-1])
                self.assertTrue(call.args[-1].endswith("对吗？"))
                self.assertNotIn("大床房", call.args[-1])
            history = self.history.get_context_by_chat("first")
            self.assertEqual([m["content"] for m in history[:3]], ["[图片]", "我要双床房", "其他条件一样"])
            self.assertNotIn(url, str(history))
            model.assert_not_called()
            quote.assert_not_called()

    async def test_image_priority_and_later_confirmation(self):
        state = dict(
            key_info=INFO | {"room_count": "1", "guest_count": "2"},
            screenshot={"guest_count": "1", "room_count": "3"},
            has_image=True, image_fields={"room_type": "标准间", "room_count": "4", "reference_price": "50"},
            user_msg="我要双床房，其他一样\n你这边多少钱",
            quote={"price": "88"}, booking_status="quoted",
        )
        with patch.object(booking, "fetch_quote", return_value={"response": "已查价"}) as quote:
            res = await xianyu_graph.ainvoke(state)
            self.assertEqual(res["intent"], "查询价格")
            expected = INFO | {"room_type": "双床房", "guest_count": "2", "room_count": "4"}
            self.assertEqual(res["screenshot"], expected)
            self.assertFalse(res["quote"])
            self.assertEqual(res["key_info"], {})
            corrected = await xianyu_graph.ainvoke(dict(snapshot(res), user_msg="改成两间，三人"))
            self.assertEqual(corrected["screenshot"], expected | {"room_count": "2", "guest_count": "3"})
            quote.assert_not_awaited()
            await xianyu_graph.ainvoke(dict(snapshot(corrected), user_msg="确认截图"))
            quote.assert_awaited_once()
            self.assertEqual(quote.await_args.args[0]["key_info"], corrected["screenshot"])

    async def test_terminal_photo_window(self):
        import test_chat_graph as terminal

        file = Path(self.path).with_name("模拟 订单.png")
        file.touch()
        self.assertEqual(terminal.split_input(f'"{file}" 改成两间'), (file, "改成两间"))
        with (
            patch("builtins.input", side_effect=[f'"{file}"', "双床房", "/quit"]),
            patch.object(terminal, "read_screenshot", return_value=INFO),
            patch.dict("os.environ", CHAT_MERGE_SECONDS="0.25"),
            patch("xianyu_graph._build_llm") as model,
        ):
            inbox = terminal.make_inbox(self.history, self.sessions, self.msg)
            await terminal.conversation(inbox, self.sessions, self.msg)
            model.assert_not_called()
        history = self.history.get_context_by_chat(self.msg.chat)
        self.assertEqual([m["role"] for m in history], ["user", "user", "assistant"])
        self.assertEqual(history[0]["content"], "[图片]")
        self.assertIn("双床房", history[-1]["content"])

    async def test_simulation_missing_image_and_paste(self):
        import test_chat_graph as terminal
        from datetime import date, timedelta

        text = "这个酒店明天的大床房多少钱"
        inbox = terminal.make_inbox(self.history, self.sessions, self.msg)
        inbox.window = 0
        with (
            patch("xianyu_graph._build_llm") as model,
            patch.object(booking, "fetch_quote") as quote,
            patch.object(terminal, "clipboard_image", return_value=b"png") as clipboard,
            patch.object(screenshots, "read_image", return_value={"hotel_name": "汉庭北京南站酒店"}) as ocr,
            patch("builtins.input", side_effect=["/paste " + text, "/quit"]),
        ):
            terminal.submit(inbox, self.msg, text, None)
            await asyncio.gather(*inbox.tasks)
            first = self.history.get_context_by_chat(self.msg.chat)[-1]["content"]
            self.assertIn("全名", first)
            clipboard.assert_not_called()
            await terminal.conversation(inbox, self.sessions, self.msg)
            clipboard.assert_called_once()
            ocr.assert_called_once_with(b"png")
            messages = self.history.get_context_by_chat(self.msg.chat)
            self.assertEqual(messages[-2]["content"], "[图片]" + text)
            answer = messages[-1]["content"]
            self.assertIn("汉庭北京南站酒店", answer)
            self.assertIn((date.today() + timedelta(days=1)).isoformat(), answer)
            self.assertIn("大床房", answer)
            self.assertNotIn("上海虹桥", answer)
            model.assert_not_called()
            quote.assert_not_called()

    async def test_web_simulation_accepts_only_explicit_test_messages(self):
        from unittest.mock import Mock

        send = Mock()
        route = "/api/simulation/message"
        client = create_app(db_path=self.path, simulation=send).test_client()
        headers = {"X-Chat-Simulation": "1"}
        self.assertEqual(client.post(route, data={"text": "测试"}).status_code, 403)
        self.assertEqual(client.post(route, data={"text": "测试"}, headers=headers,
                                     environ_base={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
        self.assertEqual(client.post(route, headers=headers, data={
            "image": (io.BytesIO(b"bad"), "bad.txt"), "text": "报价",
        }).status_code, 415)
        send.assert_not_called()
        response = client.post(route, headers=headers, data={
            "image": (io.BytesIO(b"png"), "test.png"), "text": "报价",
        })
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json["has_image"])
        send.assert_called_once_with("报价", b"png")
        live = create_app(live=Mock(), db_path=self.path, simulation=send).test_client()
        self.assertEqual(live.post(route, headers=headers, data={"text": "测试"}).status_code, 404)
        self.assertNotIn('id="sim-form"', live.get("/dashboard").get_data(as_text=True))

    async def test_image_dates_and_stale_quote(self):
        base = dict(has_image=True, image_fields=INFO | {"nights": "2", "reference_price": "88"})
        updated = await xianyu_graph.ainvoke(dict(base, user_msg="改到2030年12月23日入住，住三晚"))
        self.assertEqual(updated["screenshot"]["check_out"], "2030-12-26")
        self.assertNotIn("reference_price", updated["screenshot"])
        self.assertEqual(updated["screenshot"]["nights"], "3")
        partial = await xianyu_graph.ainvoke(dict(base, user_msg="2030年12月24日入住"))
        self.assertNotIn("check_out", partial["screenshot"])
        unreadable = await xianyu_graph.ainvoke(
            dict(has_image=True, image_fields={}, key_info=INFO, user_msg="我要双床房")
        )
        self.assertEqual(unreadable["screenshot"], {"room_type": "双床房"})
        self.assertIn("没能识别清楚", unreadable["response"])
        self.assertIn("请补充", unreadable["response"])
        filled = booking.review_image(snapshot(unreadable), {"hotel_name": INFO["hotel_name"]})
        self.assertEqual(filled["screenshot"]["room_type"], "双床房")
        changed = booking.review_image(snapshot(filled), {"hotel_name": "全季北京南站酒店"})
        self.assertNotIn("room_type", changed["screenshot"])

    async def test_image_model_and_failure(self):
        from unittest.mock import Mock

        model = Mock()
        model.ainvoke = AsyncMock(side_effect=[
            Mock(content=json.dumps({"intent": "查询价格", "guest_count": 3, "price": "1", "confirmed": True})),
            TimeoutError(), Mock(content="已下单"),
        ])
        state = dict(has_image=True, image_fields=INFO | {"reference_price": "238"},
                     user_msg="算上我朋友一共仨人，费用呢")
        with patch("xianyu_graph._build_llm", return_value=model), patch.object(booking, "fetch_quote") as query:
            res = await xianyu_graph.ainvoke(state)
            request = json.loads(model.ainvoke.await_args.args[0][-1].content)
            self.assertEqual(request["本轮截图"], INFO)
            self.assertEqual(res["screenshot"], INFO | {"guest_count": "3"})
            for _ in range(2):
                failed = await xianyu_graph.ainvoke(state)
                self.assertEqual(failed["booking_status"], "review_image")
                self.assertIn("没能确定", failed["response"])
                self.assertNotIn("已下单", failed["response"])
            query.assert_not_awaited()

    async def test_image_control_messages(self):
        with patch("xianyu_graph._build_llm") as model, patch.object(booking, "fetch_quote") as quote:
            for text, stage in (("确认截图", "review_image"), ("多少钱\n算了", "cancelled"), ("转人工", "manual")):
                result = await xianyu_graph.ainvoke(
                    dict(user_msg=text, has_image=True, image_fields=INFO, booking_status="review_image")
                )
                self.assertEqual(result["booking_status"], stage)
            model.assert_not_called()
            quote.assert_not_awaited()

    async def test_concurrent_graph_wait_callbacks(self):
        sent = []

        async def run(name):
            async def notify(text):
                await asyncio.sleep(0)
                sent.append(name)

            return await xianyu_graph.ainvoke(
                dict(user_msg="重新查价", key_info=INFO),
                config={"configurable": {"notify_wait": notify}},
            )

        def slow(*a):
            time.sleep(0.15)
            return PRICE

        with (
            patch.object(booking, "_candidates", return_value=[HOTEL]),
            patch.object(booking, "_query", side_effect=slow) as query,
        ):
            a, b = await asyncio.gather(run("one"), run("two"))
        self.assertCountEqual(sent, ["one", "two"])
        self.assertNotEqual(a["quote"]["id"], b["quote"]["id"])
        self.assertEqual(query.call_count, 1)
        self.assertEqual(booking._PENDING, {})

    async def test_admin(self):
        self.sessions.begin(self.msg)
        self.history.add_message_by_chat("abc", "me", "item", "assistant", "测试")
        client = create_app(db_path=self.path).test_client()
        self.assertEqual(client.get("/api/conversations/abc").status_code, 200)
        self.assertEqual(
            client.post(
                "/api/conversations/abc/feedback/1", json={"rating": "corrected", "correction": "更正"}
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get("/api/conversations/abc/history").json["history"][0]["correction"], "更正"
        )
        self.assertEqual(client.get("/api/stats").json["feedback"], 1)


class OCR(unittest.TestCase):
    def test_attachment_selection(self):
        url = "https://img.alicdn.com/file"
        meta = {"senderAvatar": url, "reminderContent": url}
        self.assertIsNone(screenshots.image_attachment({"1": {"10": meta}}))
        meta.update(contentType=2, msgContent=url)
        self.assertEqual(screenshots.image_attachment({"1": {"10": meta}}), url)
        body = {"imageUrls": ["https://example.org/a.jpg", url[6:]]}
        self.assertEqual(screenshots.image_attachment({"1": body}), url)
        self.assertEqual(screenshots.image_attachment({"1": {"imageUrl": "https://bad/a"}}), "")

    def test_local_ocr(self):
        from PIL import Image, ImageDraw, ImageFont

        if not Path("C:/Windows/Fonts/msyh.ttc").exists():
            self.skipTest("Windows font required for test fixture")
        image = Image.new("RGB", (860, 840), "white")
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype("msyh.ttc", 38)
        for i, line in enumerate(
            [
                "酒店预订",
                "全季上海虹桥酒店",
                "高级大床房",
                "2030年12月18日 入住",
                "2030年12月20日 离店",
                "2晚 1间 2人",
                "房费合计 ￥640",
                "含双早",
                "联系人 13800000000",
            ]
        ):
            draw.text((60, 36 + 95 * i), line, font=font, fill="#333333")
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        self.assertEqual(
            screenshots.read_image(buf.getvalue()),
            INFO | dict(nights="2", guest_count="2", room_count="1"),
        )

    def test_untrusted(self):
        for url in (
            "http://img.alicdn.com/a",
            "https://img.alicdn.com.evil.org/a",
            "https://127.0.0.1/a",
        ):
            with self.assertRaises(ValueError):
                screenshots.download(url)
        fields = screenshots.extract_fields(
            ["高级大床房", "豪华双床房", "￥100", "￥500", "订单号123456789"]
        )
        self.assertEqual(fields, {})
