"""验证并发执行、有界排队、任务隔离与接口轮询。"""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from hotel_price.jobs import QueryJobs
from hotel_price.server import create_app
from hotel_price import service
from utils import hotel_tools


class JobTests(unittest.TestCase):
    def manager(self, handler, **kwargs):
        manager = QueryJobs(handler, **kwargs)
        self.addCleanup(manager.shutdown)
        return manager

    def test_three_jobs_run_while_later_jobs_queue_and_keep_inputs(self):
        started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        active = 0
        peak = 0

        def handler(payload):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 3:
                    started.set()
            try:
                self.assertTrue(release.wait(3))
                return {"status": "success", "state": payload["state"]}
            finally:
                with lock:
                    active -= 1

        manager = self.manager(handler, workers=3)
        try:
            payloads = [{"state": {"hotel_name": f"酒店-{n}"}} for n in range(5)]
            ids = [manager.submit(payload)["id"] for payload in payloads]
            self.assertTrue(started.wait(3), "应有三条任务同时运行")
            snapshots = manager.snapshots(ids)
            self.assertEqual([j["status"] for j in snapshots], ["running"] * 3 + ["queued"] * 2)
            self.assertEqual([j["queue_position"] for j in snapshots[-2:]], [1, 2])
            payloads[-1]["state"]["hotel_name"] = "后来编辑的酒店"
        finally:
            release.set()
            manager.shutdown()
        results = manager.snapshots(ids)
        self.assertEqual(peak, 3)
        self.assertEqual([j["response"]["state"]["hotel_name"] for j in results], [f"酒店-{n}" for n in range(5)])

    def test_completion_order_does_not_mix_results(self):
        release = threading.Event()
        second_done = threading.Event()

        def handler(payload):
            if payload["number"] == 1:
                release.wait(3)
            else:
                second_done.set()
            return {"number": payload["number"]}

        manager = self.manager(handler, workers=2)
        try:
            first = manager.submit({"number": 1})["id"]
            second = manager.submit({"number": 2})["id"]
            self.assertTrue(second_done.wait(3))
        finally:
            release.set()
            manager.shutdown()
        results = manager.snapshots([second, first])
        self.assertEqual([j["response"]["number"] for j in results], [2, 1])

    def test_capacity_rejects_excess_without_dropping_accepted_jobs(self):
        release = threading.Event()
        manager = self.manager(lambda payload: release.wait(3), workers=1, capacity=2)
        try:
            ids = [manager.submit({})["id"] for _ in range(2)]
            with self.assertRaises(OverflowError):
                manager.submit({})
        finally:
            release.set()
            manager.shutdown()
        self.assertTrue(all(j["status"] == "completed" for j in manager.snapshots(ids)))

    def test_failed_task_does_not_block_next(self):
        def handler(payload):
            if payload["bad"]:
                raise ValueError("无效日期")
            return {"status": "success"}
        manager = self.manager(handler, workers=1)
        ids = [manager.submit({"bad": value})["id"] for value in (True, False)]
        manager.shutdown()
        results = manager.snapshots(ids)
        self.assertEqual([j["status"] for j in results], ["failed", "completed"])
        self.assertEqual(results[0]["error"], "无效日期")

    def test_completed_results_expire(self):
        manager = self.manager(lambda payload: {}, workers=1)
        job_id = manager.submit({})["id"]
        manager.shutdown()
        with patch("hotel_price.jobs.time.time", return_value=time.time() + 3601):
            self.assertEqual(manager.snapshots([job_id])[0]["status"], "expired")

    def test_async_api_returns_before_handler_finishes(self):
        release = threading.Event()
        manager = self.manager(lambda payload: (release.wait(3), {"state": payload})[1], workers=1, capacity=1)
        client = create_app(manager).test_client()
        try:
            self.assertEqual(client.post("/api/jobs", json=[]).status_code, 400)
            response = client.post("/api/jobs", json={"hotel_name": "A"})
            self.assertEqual(response.status_code, 202)
            job_id = response.json["id"]
            self.assertEqual(client.post("/api/jobs", json={}).status_code, 429)
            self.assertEqual(client.get("/api/jobs?ids=bad").status_code, 400)
        finally:
            release.set()
            manager.shutdown()
        result = client.get(f"/api/jobs?ids={job_id}").json
        self.assertEqual(result["jobs"][0]["response"]["state"]["hotel_name"], "A")
        self.assertEqual(result["workers"], 1)


class SharedConcurrencyTests(unittest.TestCase):
    def test_concurrent_excel_saves_preserve_every_hotel(self):
        hotels = [{"酒店名": f"酒店-{n}", "酒店ID": str(n), "城市名": "上海", "品牌名": "全季"} for n in range(6)]
        save = hotel_tools._save_price_to_excel
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "prices.xlsx")
            def save_here(*args):
                save(*args, path=path)
            def crawl(coro):
                coro.close()
                return [{"房型名": "大床房", "价格": "￥300"}]
            with patch.object(hotel_tools, "_load_hotel_db", return_value=hotels), \
                 patch.object(hotel_tools, "_run_async", side_effect=crawl), \
                 patch.object(hotel_tools, "_save_price_to_excel", side_effect=save_here), \
                 ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda h: json.loads(hotel_tools.search_hotel_price(
                    h["酒店名"], "2030-11-01", "2030-11-02", hotel_id=h["酒店ID"])), hotels))
            self.assertTrue(all("error" not in result for result in results))
            wb = load_workbook(path)
            rows = list(wb.active.values)
            wb.close()
            self.assertEqual({str(row[1]) for row in rows[1:]}, {str(n) for n in range(6)})

    def test_service_serial_limit_is_removed(self):
        release = threading.Event()
        started = threading.Barrier(3)
        hotels = [{"酒店名": "测试酒店", "酒店ID": "1", "城市名": "上海", "品牌名": "全季"}]
        def crawl(*args, **kwargs):
            started.wait(timeout=3)
            release.wait(3)
            return json.dumps({"酒店名": "测试酒店", "城市": "上海", "品牌": "全季", "房型": [{"房型名": "大床房", "价格": "300"}]})
        payload = {"fields": {"hotel_name": "测试酒店", "room_type": "大床房", "check_in": "2030-11-01"}}
        with patch.object(service, "hotel_database", return_value=hotels), \
             patch.object(service, "_QUERY_SLOT", threading.BoundedSemaphore(3)), \
             patch.object(hotel_tools, "search_hotel_price", side_effect=crawl), \
             ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(service.query, payload) for _ in range(3)]
            release.set()
            self.assertTrue(all(future.result(timeout=4)["status"] == "success" for future in futures))
