import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dotenv import dotenv_values

from admin.server import create_app
from customer import merge_settings
from customer.merge_settings import MergeSettings
from customer.runtime import Inbox, Incoming


def msg(text, image=None, urgent=False):
    return Incoming("chat", "buyer", "Buyer", "item", text, image, None, urgent)


class MergeTiming(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []

        async def handle(batch):
            self.received.append([m.text for m in batch])

        self.inbox = Inbox(handle)

    async def drain(self):
        await asyncio.wait_for(asyncio.gather(*self.inbox.tasks), 2)

    async def test_last_message_changes_window_and_batch_keeps_its_settings(self):
        self.inbox.settings = MergeSettings(0.05, 1, 2, 8)
        self.inbox.push(msg("photo", b"x"))
        await asyncio.sleep(0.12)
        self.assertFalse(self.received)
        self.inbox.settings = MergeSettings(0, 0, 0, 1)
        self.inbox.push(msg("caption"))
        self.inbox.push(msg("date"))
        await asyncio.wait_for(self.drain(), 0.7)
        self.assertEqual(self.received, [["photo", "caption", "date"]])
        self.inbox.push(msg("new"))
        self.inbox.push(msg("next"))
        await self.drain()
        self.assertEqual(self.received[-2:], [["new"], ["next"]])

    async def test_total_deadline_and_queued_timestamps(self):
        self.inbox.settings = MergeSettings(3, 5, 0.1, 8)
        for i in range(4):
            self.inbox.push(msg(str(i)))
        # Backlog from an earlier request. Consecutive gaps fit, but the first batch is full in time.
        queue = self.inbox.queues["chat"][0]
        start = time.perf_counter() - 1
        for i in range(len(queue)):
            queue[i] = (start + i * 0.065, queue[i][1])
        await self.drain()
        self.assertEqual(self.received, [["0", "1"], ["2", "3"]])

    async def test_count_limit_and_urgent_bypass(self):
        self.inbox.settings = MergeSettings(10, 15, 20, 2)
        self.inbox.push(msg("a"))
        self.inbox.push(msg("b", b"x"))
        await self.drain()
        self.inbox.push(msg("转人工", urgent=True))
        await self.drain()
        self.assertEqual(self.received, [["a", "b"], ["转人工"]])

    async def test_early_cap_and_disable(self):
        self.assertEqual(MergeSettings(3, 5, 4, 8).wait(True), 4)
        self.assertEqual(MergeSettings(0, 5, 10, 8).wait(True), 0)
        self.assertEqual(MergeSettings(3, 0, 10, 8).wait(True), 0)
        self.assertEqual(MergeSettings(3, 5, 10, 1).wait(False), 0)


class MergeConfig(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = folder / ".env"
        self.env.write_text("KEEP_ME='as is'\nCHAT_MERGE_SECONDS=1.5\n", encoding="utf8")
        self.enterContext(patch.object(merge_settings, "ENV_FILE", self.env))
        self.enterContext(patch.dict(os.environ))
        self.live = SimpleNamespace(inbox=Inbox(None))
        self.client = create_app(live=self.live, db_path=str(folder / "test.db")).test_client()
        self.url = "/api/settings/merge"
        self.headers = {"X-Chat-Settings": "1"}

    def test_save_updates_live_and_persists_only_merge_values(self):
        new = MergeSettings(2.25, 6, 11, 7)
        response = self.client.post(self.url, headers=self.headers, data={**new.values(), "KEEP_ME": "changed"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.live.inbox.settings, new)
        self.assertEqual(Inbox(None).settings, new)
        values = dotenv_values(self.env)
        self.assertEqual(values["KEEP_ME"], "as is")
        self.assertEqual(MergeSettings.parse(values), new)
        self.assertNotIn("KEEP_ME", response.get_data(as_text=True))

    def test_reject_invalid_and_external_writes(self):
        before = self.env.read_bytes()
        settings = self.live.inbox.settings
        self.assertEqual(self.client.post(self.url, data=settings.values()).status_code, 403)
        response = self.client.post(self.url, data=settings.values(), headers=self.headers,
                                    environ_base={"REMOTE_ADDR": "192.0.2.1"})
        self.assertEqual(response.status_code, 403)
        for data in ({}, {"CHAT_IMAGE_MERGE_SECONDS": "nan"}, {"CHAT_MERGE_MAX_MESSAGES": "2.5"},
                     {"CHAT_MERGE_MAX_SECONDS": "-2"}, {"CHAT_MERGE_SECONDS": "inf"}):
            form = {**settings.values(), **data} if data else {}
            self.assertEqual(self.client.post(self.url, headers=self.headers, data=form).status_code, 400)
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.live.inbox.settings, settings)

    def test_write_error_keeps_previous_settings(self):
        before = self.env.read_bytes()
        settings = self.live.inbox.settings
        with patch.object(merge_settings, "set_key", side_effect=PermissionError):
            response = self.client.post(self.url, headers=self.headers, data=MergeSettings(2, 3, 6, 5).values())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.env.read_bytes(), before)
        self.assertEqual(self.live.inbox.settings, settings)
