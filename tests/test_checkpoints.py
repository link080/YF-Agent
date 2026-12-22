import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from admin.server import create_app
from context_manager import ChatContextManager
from customer import booking, screenshots
from customer.runtime import Inbox, Incoming, Sessions
from main import XianyuLive


class TraceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CHAT_LLM_REPLIES="1", API_KEY="secret-test-key"))
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(root) / "messages.db")
        live = self.live = XianyuLive.__new__(XianyuLive)
        live.context_manager = ChatContextManager(5, self.path)
        live.sessions = Sessions(self.path)
        live.myid = "seller"
        live.ocr_slots = asyncio.Semaphore(1)
        live.simulate_human_typing = False
        live.send_msg = AsyncMock()
        live.inbox = Inbox(live._process_batch)
        live.inbox.window = 0
        self.client = create_app(live=live, db_path=self.path).test_client()
        self.info = dict(hotel_name="测试酒店", room_type="大床房", check_in="2030-12-20", check_out="2030-12-22")
        self.model = self.enterContext(patch("xianyu_graph._build_llm")).return_value
        self.model.ainvoke = AsyncMock(return_value=SimpleNamespace(content="错误文案不应保存"))

    def msg(self, text, chat="a", photo=None):
        return Incoming(chat, "buyer", "name", "", text, photo, None)

    def traces(self, chat="a"):
        return self.client.get("/api/traces", query_string={"chat": chat}).json["turns"]

    async def test_image_validation_annotation_and_cleanup(self):
        with patch.object(screenshots, "recognize", return_value={**self.info, "raw": "OCR_PRIVATE"}):
            self.live.inbox.push(self.msg("一晚", photo=b"PRIVATE_IMAGE"))
            await asyncio.gather(*self.live.inbox.tasks)
        t, = self.traces()
        self.assertEqual(t["messages"], ["[图片]一晚"])
        self.assertEqual(t["after"]["离店"], "2030-12-21")
        self.assertEqual(t["source"], "fallback")
        self.assertEqual(t["reply"], self.live.send_msg.await_args.args[-1])
        steps = {s["name"]:s for s in t["steps"]}
        self.assertIn("截图识别", steps)
        self.assertIn("拒绝原因", steps["措辞校验"]["info"])
        self.assertEqual(steps["模型生成措辞"]["depth"], 1)
        self.assertGreaterEqual(t["total_ms"], steps["回复措辞"]["ms"])
        self.assertIn("发送回复", steps)
        for secret in ["OCR_PRIVATE","PRIVATE_IMAGE","错误文案不应保存","secret-test-key"]:
            self.assertNotIn(secret, json.dumps(t, ensure_ascii=False))
        url = f"/api/traces/{t['id']}/issue"
        self.assertEqual(self.client.post(url,json={"node":"不存在"}).status_code, 400)
        self.assertEqual(self.client.post(url,json={"node":"措辞校验","note":"标记缺失"}).status_code, 200)
        self.client.post(f"/api/conversations/a/feedback/{t['reply_id']}",
                         json={"rating":"corrected","correction":"建议回复"})
        refreshed, = self.traces()
        self.assertEqual(refreshed["issue_note"], "标记缺失")
        self.assertEqual(refreshed["correction"], "建议回复")
        self.client.delete("/api/conversations/a")
        self.assertFalse(self.traces())

    async def test_parallel_chats_and_silent_handoff(self):
        with patch.object(screenshots, "recognize", return_value=self.info):
            self.model.ainvoke.side_effect = TimeoutError("do not log text")
            await asyncio.gather(self.live._process_batch([self.msg("",photo=b"image")]),
                                 self.live._process_batch([self.msg("转人工","b")]))
        a, = self.traces()
        b, = self.traces("b")
        self.assertEqual(b["outcome"], "静默转人工")
        self.assertIsNone(b["reply_id"])
        self.assertEqual(b["messages"], ["转人工"])
        self.assertNotIn("模型生成措辞", [s["name"] for s in b["steps"]])
        self.assertIn("模型请求超时", str(a))
        self.assertNotIn("do not log text",str(a))
        self.assertEqual(self.live.send_msg.await_count, 1)
        with patch.object(booking, "_candidates", return_value=[]):
            await self.live._process_batch([self.msg("对")])
        last = self.traces()[0]
        self.assertIn("门店未匹配", last["handoff"])
        self.assertEqual(last["before"]["酒店"], "测试酒店")
        self.assertEqual(next(s for s in last["steps"] if s["name"]=="本地门店匹配")["info"]["匹配数"], 0)
        self.assertEqual(self.live.send_msg.await_count, 1)

    async def test_intent_and_model_interpretation(self):
        self.model.ainvoke.return_value = SimpleNamespace(content="可以帮您看看。")
        with patch("xianyu_graph._predict",return_value={"intent":"常规咨询","confidence":0.36}), patch(
            "xianyu_graph._llm_fallback_intent",return_value="常规咨询"
        ):
            await self.live._process_batch([self.msg("你好")])
        t, = self.traces()
        steps = {s["name"]:s for s in t["steps"]}
        self.assertEqual(steps["本地意图模型"]["info"]["置信度"], "36.0%")
        self.assertIn("低置信度复判",steps)
        self.assertIn("模型理解消息",steps)
        self.assertEqual(t["source"],"direct")

    async def test_failed_trace_storage_does_not_block_reply(self):
        with self.live.sessions.db() as db:
            db.execute("DROP TABLE reply_traces")
        with patch.object(screenshots,"recognize",return_value=self.info):
            await self.live._process_batch([self.msg("",photo=b"image")])
        self.live.send_msg.assert_awaited_once()

    async def test_photo_during_typing_replaces_unsent_text(self):
        self.live.inbox.window = 0.01
        started = asyncio.Event()
        self.live.simulate_human_typing = True
        async def delay(seconds):
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()

        async def respond(payload):
            if payload["has_image"]:
                self.assertEqual(payload["image_fields"], self.info)
                self.assertEqual(payload["user_msg"], "明天多少钱")
                return booking.reset(response="核对截图")
            return booking.reset(response="旧报价")

        with (
            patch("main.asyncio", SimpleNamespace(sleep=delay, wait_for=asyncio.wait_for, to_thread=asyncio.to_thread)),
            patch("main.xianyu_graph.ainvoke", side_effect=respond),
            patch.object(screenshots, "recognize", return_value=self.info) as read,
        ):
            self.live.inbox.push(self.msg("明天多少钱"))
            await asyncio.wait_for(started.wait(), 3)
            self.live.inbox.push(self.msg("", photo=b"image"))
            await asyncio.wait_for(asyncio.gather(*self.live.inbox.tasks), 3)
        self.live.send_msg.assert_awaited_once_with(None, "a", "buyer", "核对截图")
        read.assert_called_once()
        t, = self.traces()
        self.assertEqual(t["messages"], ["明天多少钱", "[图片]"])
        self.assertEqual(t["images"], 1)
        self.assertIn("按最新消息重新生成", str(t["steps"]))

    async def test_late_message_cannot_cross_item_boundary(self):
        self.live.inbox.window = 0.01
        started, resume = asyncio.Event(), asyncio.Event()
        async def respond(payload):
            started.set()
            await resume.wait()
            return booking.reset(response=payload["user_msg"])

        with patch("main.xianyu_graph.ainvoke", side_effect=respond):
            first = self.msg("第一家酒店")
            first.item = "1"
            self.live.context_manager.save_item_info("1", {"title": "酒店"})
            self.live.build_item_description = lambda _: ""
            self.live.inbox.push(first)
            await asyncio.wait_for(started.wait(), 3)
            self.live.inbox.push(self.msg("另一家酒店"))
            resume.set()
            await asyncio.wait_for(asyncio.gather(*self.live.inbox.tasks), 3)
        self.assertEqual([c.args[-1] for c in self.live.send_msg.await_args_list], ["第一家酒店", "另一家酒店"])
