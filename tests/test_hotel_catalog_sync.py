"""补录、续跑与官网限流的回归测试。"""
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from hotel_price import service, sync_catalog
from hotel_price.discovery import OfficialSearchError
from utils import hotel_catalog


def result(city, hotel_id, kind="Hotel"):
    return {"type": kind, "searchKey": "HotelIds", "id": hotel_id,
            "searchValue": hotel_id, "name": f"全季{city}补录测试酒店", "cityName": city}


class CatalogSyncTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "hotel_catalog.db"
        self.db = self.enterContext(closing(hotel_catalog.open_catalog(self.path)))
        self.enterContext(redirect_stdout(StringIO()))

    def run_batch(self, search, *, budget=2, dry_run=False):
        plan = sync_catalog.search_plan(["长春", "上海"], [])
        return sync_catalog.run_batch(self.db, plan, {"100"}, interval=8, max_requests=budget,
                                      dry_run=dry_run, search=search)

    def test_correct_city_and_hotel_type_only_then_resumes(self):
        search = Mock(return_value={"content": [result("长春", "100"), result("长春", "101"),
                                                 result("长春市", "101"), result("上海", "102"),
                                                 result("长春", "103", "POI")]})
        self.assertEqual(self.run_batch(search, budget=1), 0)
        self.assertEqual([r["酒店ID"] for r in hotel_catalog.read_hotels(self.path)], ["101"])
        search.assert_called_once_with("长春", "长春")
        search.reset_mock()
        search.return_value = {"content": [result("上海", "102")]}
        with patch.object(sync_catalog.time, "sleep") as pause:
            self.assertEqual(self.run_batch(search, budget=1), 0)
            pause.assert_called_once()
            self.assertGreater(pause.call_args.args[0], 0)
        search.assert_called_once_with("上海", "上海")
        self.assertEqual([r["酒店ID"] for r in hotel_catalog.read_hotels(self.path)], ["101", "102"])

    def test_429_stops_batch_and_does_not_mark_failed_search_complete(self):
        search = Mock(side_effect=OfficialSearchError("HTTP 429", status=429, retry_after="3600"))
        self.assertEqual(self.run_batch(search), 2)
        self.assertEqual(self.run_batch(search), 2)
        search.assert_called_once()
        self.assertGreaterEqual(hotel_catalog.timestamp(self.db, "blocked_until") - sync_catalog.time.time(), 3599)
        self.assertEqual(self.db.execute("SELECT count(*) FROM searches").fetchone()[0], 0)

    def test_dry_run_leaves_no_completed_searches(self):
        search = Mock(return_value={"content": [result("长春", "101")]})
        self.assertEqual(self.run_batch(search, budget=1, dry_run=True), 0)
        self.assertEqual(hotel_catalog.read_hotels(self.path), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM searches").fetchone()[0], 0)

    def test_running_price_service_loads_new_catalog_without_restart(self):
        with patch.object(hotel_catalog, "CATALOG_PATH", self.path):
            original = {hotel["酒店ID"] for hotel in service.hotel_database()}
            store = sync_catalog.verified_hotels({"content": [result("长春", "123456789")]}, "长春")
            hotel_catalog.save_search(self.db, "长春", "长春", store, 1)
            updated = {hotel["酒店ID"] for hotel in service.hotel_database()}
        self.assertEqual(updated - original, {"123456789"})
