"""官网加载恢复测试，不访问外网。"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from utils import hotel_tools

QUOTE = [{"房型名": "高级大床房", "价格": "￥339"}]


def fake_page(**kwargs):
    defaults = dict(goto=AsyncMock(return_value=SimpleNamespace(status=200)),
                    close=AsyncMock(), screenshot=AsyncMock(), evaluate=AsyncMock())
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class HotelLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_uses_commit_and_business_data(self):
        page = fake_page()
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        with patch.object(hotel_tools, "_wait_for_hotel_rooms", AsyncMock(return_value=QUOTE)):
            result = await hotel_tools._fetch_hotel_rooms(context, "https://example.test", "unused")
        self.assertEqual(result, QUOTE)
        self.assertEqual(page.goto.call_args.kwargs["wait_until"], "commit")
        page.close.assert_awaited_once()
        page.screenshot.assert_not_awaited()

    async def test_navigation_timeout_does_not_discard_loaded_prices(self):
        page = fake_page(goto=AsyncMock(side_effect=PlaywrightTimeoutError("navigation timeout")))
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        with patch.object(hotel_tools, "_wait_for_hotel_rooms", AsyncMock(return_value=QUOTE)) as wait:
            result = await hotel_tools._fetch_hotel_rooms(context, "https://example.test", "unused")
        self.assertEqual(result, QUOTE)
        wait.assert_awaited_once_with(page)
        self.assertEqual(context.new_page.await_count, 1)
        page.close.assert_awaited_once()

    async def test_empty_first_page_retries_with_new_page(self):
        pages = [fake_page(), fake_page()]
        context = SimpleNamespace(new_page=AsyncMock(side_effect=pages))
        with patch.object(hotel_tools, "_wait_for_hotel_rooms", AsyncMock(side_effect=[[], QUOTE])), \
             patch("utils.hotel_tools.asyncio.sleep", AsyncMock()):
            result = await hotel_tools._fetch_hotel_rooms(context, "https://example.test", "unused")
        self.assertEqual(result, QUOTE)
        self.assertEqual(context.new_page.await_count, 2)
        for page in pages:
            page.close.assert_awaited_once()
            page.screenshot.assert_not_awaited()

    async def test_connection_error_retries_and_closes_pages(self):
        pages = [fake_page(goto=AsyncMock(side_effect=RuntimeError("net::ERR_CONNECTION_RESET"))), fake_page()]
        context = SimpleNamespace(new_page=AsyncMock(side_effect=pages))
        with patch.object(hotel_tools, "_wait_for_hotel_rooms", AsyncMock(return_value=QUOTE)), \
             patch("utils.hotel_tools.asyncio.sleep", AsyncMock()):
            result = await hotel_tools._fetch_hotel_rooms(context, "https://example.test", "unused")
        self.assertEqual(result, QUOTE)
        for page in pages:
            page.close.assert_awaited_once()

    async def test_final_failure_is_bounded_and_preserves_source(self):
        pages = [fake_page(), fake_page()]
        context = SimpleNamespace(new_page=AsyncMock(side_effect=pages))
        with patch.object(hotel_tools, "_wait_for_hotel_rooms", AsyncMock(return_value=[])), \
             patch("utils.hotel_tools.asyncio.sleep", AsyncMock()), \
             patch("utils.hotel_tools.os.makedirs"):
            result = await hotel_tools._fetch_hotel_rooms(context, "https://example.test", "unused")
        self.assertIn("已尝试 2 次", result["error"])
        self.assertEqual(result["来源"], "https://example.test")
        self.assertEqual(context.new_page.await_count, 2)
        pages[-1].screenshot.assert_awaited_once()
        for page in pages:
            page.close.assert_awaited_once()

    async def test_delayed_price_waits_for_stable_content(self):
        page = fake_page()
        with patch.object(hotel_tools, "_read_hotel_rooms", AsyncMock(side_effect=[
            [], [{"房型名": "高级大床房", "价格": ""}], QUOTE, QUOTE
        ])) as read:
            result = await hotel_tools._wait_for_hotel_rooms(page, timeout_ms=100, poll_interval=0.001)
        self.assertEqual(result, QUOTE)
        self.assertEqual(read.await_count, 4)

    async def test_no_rooms_finishes_at_deadline(self):
        with patch.object(hotel_tools, "_read_hotel_rooms", AsyncMock(return_value=[])):
            result = await hotel_tools._wait_for_hotel_rooms(fake_page(), timeout_ms=5, poll_interval=0.001)
        self.assertEqual(result, [])

    async def test_detached_frame_does_not_hide_other_frame(self):
        name = SimpleNamespace(text_content=AsyncMock(return_value="高级大床房"))
        price = SimpleNamespace(text_content=AsyncMock(return_value="￥339"))
        item = SimpleNamespace(query_selector=AsyncMock(side_effect=[name, price]))
        page = SimpleNamespace(frames=[
            SimpleNamespace(query_selector_all=AsyncMock(side_effect=RuntimeError("detached frame"))),
            SimpleNamespace(query_selector_all=AsyncMock(return_value=[item])),
        ])
        self.assertEqual(await hotel_tools._read_hotel_rooms(page), QUOTE)
