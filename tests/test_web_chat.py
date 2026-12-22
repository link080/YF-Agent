"""Local browser simulation. No network or account required."""

import asyncio
import io
import json
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import test_chat_graph as terminal
from admin.server import create_app


class BrowserChatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", CHAT_LLM_REPLIES="0"))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = str(Path(folder) / "chat.db")
        self.sim = terminal.BrowserChat(terminal.ChatContextManager(100, self.db), terminal.Sessions(self.db))
        self.addAsyncCleanup(self.sim.stop)
        self.client = create_app(db_path=self.db, simulation=self.sim).test_client()

    async def post(self, action, **data):
        data.setdefault("chat", self.sim.chat)
        return await asyncio.to_thread(
            self.client.post, "/api/simulation/" + action, data=data, headers={"X-Chat-Simulation": "1"}
        )

    async def test_isolation(self):
        self.assertEqual(self.client.get("/").location, "/simulation")
        self.assertIn("闲鱼模拟聊天", self.client.get("/simulation").get_data(as_text=True))
        self.assertEqual(self.client.post("/api/simulation/new").status_code, 403)
        self.assertEqual(self.client.get("/api/simulation/state",
                         environ_base={"REMOTE_ADDR": "192.0.2.1"}).status_code, 403)
        production = create_app(live=Mock(), db_path=self.db, simulation=self.sim).test_client()
        self.assertEqual(production.get("/").location, "/dashboard")
        self.assertEqual(production.get("/simulation").status_code, 404)
        self.assertEqual(production.get("/api/simulation/state").status_code, 404)
        self.assertEqual(production.post("/api/simulation/new").status_code, 404)

    async def test_merge_review_and_unknown_hotel(self):
        self.sim.inbox.window = 0.3
        fields = dict(hotel_name="福州火车站城际酒店", room_type="大床房",
                      check_in="2030-12-20", check_out="2030-12-22")
        with patch.object(terminal, "read_screenshot", return_value=fields):
            first = await self.post("message", image=(io.BytesIO(b"data"), "test.png"))
            self.assertTrue(first.json["state"]["messages"][0]["image"])
            self.assertTrue(first.json["state"]["phase"])
            second = await self.post("message", text="一晚")
            self.assertEqual(len(second.json["state"]["messages"]), 2)
            await asyncio.gather(*self.sim.inbox.tasks)
        result = await asyncio.to_thread(self.client.get, "/api/simulation/state")
        self.assertEqual([m["role"] for m in result.json["messages"]], ["user", "user", "assistant"])
        self.assertEqual(result.json["details"]["ocr"]["check_out"], "2030-12-22")
        self.assertEqual(result.json["details"]["fields"]["check_out"], "2030-12-21")
        self.assertEqual(result.json["details"]["batch"], 2)
        self.assertEqual(result.json["phase"], "")
        with patch.object(terminal.booking, "_candidates", return_value=[]):
            await self.post("message", text="对")
            await asyncio.gather(*self.sim.inbox.tasks)
        self.assertTrue(self.sim.sessions.manual(self.sim.chat))
        self.assertEqual(self.sim.details["stage"], "manual")
        self.assertIn("门店未匹配", self.sim.details["handoff"])
        self.assertEqual(self.sim.details["source"], "silent")
        self.assertEqual(self.sim.details["fields"]["hotel_name"], fields["hotel_name"])
        self.assertEqual(self.sim.details["fields"]["check_out"], "2030-12-21")
        self.assertEqual(self.sim.events[-1]["role"], "user")
        self.assertEqual((await self.post("message", text="还有早餐吗")).status_code, 202)
        await asyncio.gather(*self.sim.inbox.tasks)
        self.assertEqual([m["role"] for m in self.sim.events], ["user", "user", "assistant", "user", "user"])
        self.assertEqual(self.sim.history.get_context_by_chat(self.sim.chat)[-1]["content"], "还有早餐吗")
        detail = self.client.get("/api/conversations/" + self.sim.chat).json["conversation"]
        self.assertTrue(detail["is_manual"])
        self.assertTrue(detail["needs_human"])
        self.assertEqual(detail["alert_label"], "门店未匹配")
        route = "/api/conversations/" + self.sim.chat
        for action, manual in [("release", False), ("takeover", True)]:
            response = await asyncio.to_thread(
                self.client.post, route + "/" + action, headers={"X-Chat-Simulation": "1"}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.sim.sessions.manual(self.sim.chat), manual)
            self.assertEqual(bool(self.sim.details.get("handoff")), manual)
        self.assertEqual(len(self.sim.events), 5)

    async def test_error_goes_to_dashboard_without_notice(self):
        self.sim.inbox.window = 0
        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=TimeoutError):
            await self.post("message", text="请帮我查价")
            await asyncio.gather(*self.sim.inbox.tasks)
        self.assertEqual(len(self.sim.events), 1)
        self.assertEqual(self.sim.details["stage"], "manual")
        self.assertTrue(self.sim.sessions.manual(self.sim.chat))

    async def test_reset_cancels_old_reply_and_rejects_stale_tab(self):
        started = asyncio.Event()

        async def wait_forever(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.sim.inbox.window = 0
        old = self.sim.chat
        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=wait_forever):
            await self.post("message", text="测试")
            await asyncio.wait_for(started.wait(), 3)
            reset = await self.post("new")
        self.assertNotEqual(old, reset.json["chat"])
        self.assertEqual(reset.json["messages"], [])
        self.assertEqual(reset.json["details"], {})
        self.assertEqual((await self.post("message", chat=old, text="迟到")).status_code, 409)
        self.assertEqual((await self.post("new", chat=old)).status_code, 409)
        self.assertFalse(self.sim.events)

    async def test_price_followup_while_model_is_thinking_reuses_one_lookup(self):
        self.sim.inbox.window = 0.01
        started, resume = asyncio.Event(), asyncio.Event()
        info = dict(hotel_name="全季杭州四季青秋涛路酒店", room_type="双床房",
                    check_in="2030-10-26", check_out="2030-10-28")
        rooms = [{"房型名": "双床房", "价格": "549"}]
        data = {"酒店ID": "88", "入住日期": info["check_in"], "离店日期": info["check_out"],
                "房型": rooms, "逐晚房型": {"2030-10-26": rooms, "2030-10-27": rooms}}
        async def slow_model(messages):
            started.set()
            await resume.wait()
            return SimpleNamespace(content="```json\n" + json.dumps(dict(info, turn_goal='quote')) + "\n```")

        with (
            patch("xianyu_graph._predict", return_value={"intent": "查询价格", "confidence": 1}),
            patch("xianyu_graph._build_llm") as build,
            patch("customer.booking._candidates", return_value=[{"酒店名": info["hotel_name"], "酒店ID": "88"}]),
            patch("customer.booking._query", return_value=data) as query,
        ):
            model = build.return_value.ainvoke = AsyncMock(side_effect=slow_model)
            await self.post("message", text="10.26入住，10.28离开，双床房")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="多少钱呀")
            resume.set()
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 4)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(model.await_count, 2)
        self.assertIn("双床房\n多少钱呀", model.await_args.args[0][-1].content)
        self.assertEqual([m["role"] for m in self.sim.events], ["user", "user", "assistant"])
        self.assertEqual(self.sim.events[-1]["text"], "全季杭州四季青秋涛路酒店，双床房，入住2030-10-26，离店2030-10-28，549元一晚，合计1098元")
        self.assertEqual(self.sim.details["batch"], 2)
        history = self.sim.history.get_context_by_chat(self.sim.chat)
        self.assertEqual([m["content"] for m in history], [m["text"] for m in self.sim.events])
        trace, = self.client.get("/api/traces", query_string={"chat": self.sim.chat}).json["turns"]
        self.assertEqual(trace["messages"], ["10.26入住，10.28离开，双床房", "多少钱呀"])
        self.assertIn("按最新消息重新生成", str(trace["steps"]))

    async def test_correction_interrupts_draft_but_keeps_initial_context(self):
        self.sim.inbox.window = 0.01
        started = asyncio.Event()
        cancelled = asyncio.Event()
        seen = []

        async def slow(payload, **kwargs):
            seen.append((payload["user_msg"], payload["formatted_context"]))
            if len(seen) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return terminal.booking.reset(response="按大床房查价")

        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=slow):
            await self.post("message", text="明天住两晚双床房")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="改成大床房，多少钱呀")
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 3)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(seen[-1], ("明天住两晚双床房\n改成大床房，多少钱呀", ""))
        self.assertEqual([m["text"] for m in self.sim.events if m["role"]=="assistant"], ["按大床房查价"])
        history = self.sim.history.get_context_by_chat(self.sim.chat)
        self.assertEqual(len(history), 3)
        self.assertFalse(self.sim.inbox._drafts)

    async def test_price_followup_requires_new_draft_when_first_did_not_answer_price(self):
        self.sim.inbox.window = 0.01
        started, resume = asyncio.Event(), asyncio.Event()

        async def slow(payload, **kwargs):
            started.set()
            await resume.wait()
            return terminal.booking.reset(response=payload["user_msg"])

        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=slow):
            await self.post("message", text="你好")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="多少钱呀？")
            resume.set()
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 3)
            await self.post("message", text="重新查价")
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 3)
        self.assertEqual([m["text"] for m in self.sim.events if m["role"]=="assistant"],
                         ["你好\n多少钱呀？", "重新查价"])

    async def test_new_question_during_wording_reuses_rates_but_replaces_answer(self):
        self.sim.inbox.window = 0.01
        started = asyncio.Event()
        info = dict(hotel_name="测试酒店", room_type="双床房", check_in="2030-10-26", check_out="2030-10-27")
        data = {"酒店ID": "88", "入住日期": info["check_in"], "离店日期": info["check_out"],
                "房型": [{"房型名": "双床房", "价格": "549"}]}

        async def model(messages):
            if "【当前消息】" in messages[-1].content:
                extra = "早餐" in messages[-1].content
                fields = dict(info, turn_goal="quote_and_consult" if extra else "quote")
                return SimpleNamespace(content=("早餐是否包含还需要核实。\n" if extra else "")
                                       + "```json\n" + json.dumps(fields) + "\n```")
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            return SimpleNamespace(content=terminal.booking.rates.SINGLE)

        with (
            patch.dict("os.environ", CHAT_LLM_REPLIES="1"),
            patch("xianyu_graph._predict", return_value={"intent": "查询价格", "confidence": 1}),
            patch("xianyu_graph._build_llm") as build,
            patch("customer.booking._candidates", return_value=[{"酒店名": info["hotel_name"], "酒店ID": "88"}]),
            patch("customer.booking._query", return_value=data) as query,
        ):
            build.return_value.ainvoke = AsyncMock(side_effect=model)
            await self.post("message", text="双床房多少钱")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="另外早餐算在里面吗")
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 4)
        self.assertEqual(query.call_count, 1)
        self.assertEqual([m["text"] for m in self.sim.events if m["role"] == "assistant"],
                         ["测试酒店，双床房，入住2030-10-26，离店2030-10-27，549元一晚，合计549元\n早餐是否包含还需要核实。"])
        trace, = self.client.get("/api/traces", query_string={"chat": self.sim.chat}).json["turns"]
        self.assertIn("本轮条件未变，复用查价", str(trace["steps"]))

    async def test_urgent_request_interrupts_during_rewrite(self):
        self.sim.inbox.window = 0.01
        started, restarted = asyncio.Event(), asyncio.Event()
        original = terminal.xianyu_graph.ainvoke

        async def slow(payload, **kwargs):
            if payload["user_msg"] == "转人工":
                return await original(payload, **kwargs)
            (restarted if started.is_set() else started).set()
            await asyncio.Event().wait()

        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=slow):
            await self.post("message", text="住两晚")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="再加一天")
            await asyncio.wait_for(restarted.wait(), 3)
            await self.post("message", text="转人工")
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 3)
        self.assertTrue(self.sim.sessions.manual(self.sim.chat))
        self.assertEqual([m["role"] for m in self.sim.events], ["user"] * 3)
        self.assertFalse(self.sim.inbox._drafts)

    async def test_disabling_merge_preserves_separate_turns(self):
        self.sim.inbox.window = 0
        started, resume = asyncio.Event(), asyncio.Event()
        async def slow(payload, **kwargs):
            started.set()
            await resume.wait()
            return terminal.booking.reset(response=payload["user_msg"])
        with patch.object(terminal.xianyu_graph, "ainvoke", side_effect=slow):
            await self.post("message", text="先问房价")
            await asyncio.wait_for(started.wait(), 3)
            await self.post("message", text="再问早餐")
            resume.set()
            await asyncio.wait_for(asyncio.gather(*self.sim.inbox.tasks), 3)
        self.assertEqual([m["text"] for m in self.sim.events if m["role"] == "assistant"],
                         ["先问房价", "再问早餐"])
