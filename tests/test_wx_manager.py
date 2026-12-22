import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Response
from openpyxl import Workbook

from wx_manager.config import ConfigStore, import_notebook
from wx_manager.cooldown import search_cooldowns
from wx_manager.install_notebook import enable_live_trigger_templates
from wx_manager.runtime import LiveTriggerWords, load_notebook_config
from wx_manager.server import create_app


class Account:
    def __init__(self, **settings):
        vars(self).update(settings)


class ManagerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.notebook = self.root / "wx.ipynb"
        self.write_notebook()
        self.store = ConfigStore(self.root / "admin" / "config.json")
        self.app = create_app(self.store, self.notebook)
        self.client = self.app.test_client()
        self.account = self.store.read()["accounts"][0]

    def write_notebook(self):
        source = '''
class Account:
    pass
assistant = '助手'
listen_list = ['群聊', assistant]
listen_members = ['群成员', assistant]
listen_msg_list = ['2晚', '12倍']
normal_block = ['钟点', '周一']
accounts = []
accounts.append(Account(name='测试铂金', level='铂金', card='', phone='', token='preserve-locally', block=normal_block + ['停订']))
accdata = []
accdata.append(Account(name='测试铂金', level='铂金', card='', phone='', token='', block=['景德镇桔子水晶酒店', '太原美仑酒店']))
raise RuntimeError('this notebook must never run during import')
'''
        self.notebook.write_text(json.dumps({"cells": [{"cell_type": "code", "source": source}]}), encoding="utf-8")

    def write_sheet(self, rows):
        book = Workbook()
        book.active.append(["日期", "酒店名"])
        for row in rows:
            book.active.append(row)
        book.save(self.account["workbook"])
        book.close()

    def test_import_preserves_settings_without_executing_notebook(self):
        config = import_notebook(self.notebook)
        self.assertEqual(config["listen_list"], ["群聊", "助手"])
        self.assertEqual(config["accounts"][0]["block"], ["停订"])
        self.assertEqual(config["accounts"][0]["task_keywords"], ["景德镇桔子水晶酒店", "太原美仑酒店"])
        public = self.client.get("/api/config").get_json()
        self.assertNotIn("token", public["accounts"][0])

    def test_search_uses_latest_stay_and_inclusive_boundary(self):
        self.write_sheet([
            [dt.date(2026, 10, 24), "景德镇桔子水晶酒店"],
            [dt.date(2026, 10, 26), "景德镇桔子水晶酒店 太原美仑酒店"],
        ])
        config = self.store.read()
        active = search_cooldowns(config, "景德镇", today=dt.date(2026, 11, 24))["rows"][0]
        self.assertEqual((active["state"], active["latest"], active["available_on"], active["remaining"]),
                         ("active", "2026-10-26", "2026-11-25", 1))
        expired = search_cooldowns(config, "景德镇", today=dt.date(2026, 11, 25))["rows"][0]
        self.assertEqual((expired["state"], expired["remaining"]), ("expired", 0))

    def test_unreadable_sheet_and_bad_date_are_distinct_from_no_record(self):
        self.assertEqual(search_cooldowns(self.store.read(), "任意")["rows"][0]["state"], "unreadable")
        self.write_sheet([["不明确", "测试酒店"]])
        self.assertEqual(search_cooldowns(self.store.read(), "测试")["rows"][0]["state"], "review")
        self.assertEqual(search_cooldowns(self.store.read(), "无关")["rows"][0]["state"], "no_record")

    def test_save_and_reload_keep_workbook_path_and_token(self):
        self.write_sheet([[dt.date(2026, 10, 24), "景德镇桔子水晶酒店"]])
        config = self.store.public()
        config["normal_block"] = ["新的公共屏蔽"]
        config["accounts"][0]["name"] = "改名后"
        config["accounts"][0]["task_keywords"] = "景德镇桔子水晶酒店\n另一个酒店"
        saved = self.store.save(config)
        with patch("wx_manager.runtime.ConfigStore", return_value=self.store):
            runtime, accounts, task_accounts = load_notebook_config(Account, self.notebook)
        self.assertEqual(runtime["revision"], saved["revision"])
        self.assertEqual(accounts[0].workbook, Path(self.account["workbook"]))
        self.assertEqual(accounts[0].token, "preserve-locally")
        self.assertEqual(accounts[0].block, ["新的公共屏蔽", "停订"])
        self.assertEqual(task_accounts[0].name, "改名后")
        self.assertIn("另一个酒店", task_accounts[0].block)

    def test_only_active_trigger_template_supplies_ordinary_words(self):
        legacy = self.store.read()
        legacy.pop("trigger_templates")
        legacy.pop("active_trigger_template_id")
        self.store.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        config = self.store.public()
        self.assertEqual(config["trigger_templates"], [{"id": "default", "name": "默认模板", "words": ["2晚", "12倍"]}])
        config["trigger_templates"].extend([
            {"id": "weekday", "name": "工作日", "words": "杭州\n杭州\n成都"},
            {"id": "holiday", "name": "节假日", "words": ["西安"]},
        ])
        config = self.store.save(config)
        self.assertEqual(config["listen_msg_list"], ["2晚", "12倍"])
        config["active_trigger_template_id"] = "weekday"
        self.store.save(config)
        reloaded = ConfigStore(self.store.path).read()
        self.assertEqual(reloaded["listen_msg_list"], ["杭州", "成都"])
        self.assertEqual([template["id"] for template in reloaded["trigger_templates"]], ["default", "weekday", "holiday"])

    def test_existing_listener_loop_reloads_active_template_without_restart(self):
        watcher = LiveTriggerWords(self.store)
        calls = []

        class ChatReader:
            def GetListenMessage(inner):
                calls.append(namespace["listen_msg_list"][:])
                config = self.store.read()
                if len(calls) == 1:
                    config["trigger_templates"].append({"id": "weekend", "name": "周末", "words": ["周末"]})
                elif len(calls) == 3:
                    config["active_trigger_template_id"] = "weekend"
                else:
                    return
                self.store.save(config)

        source = """while len(calls) < 4:
    wx.GetListenMessage()
    if len(calls) == 1:
        listen_msg_list = listen_msg_list + ["临时词"]
"""
        instrumented = enable_live_trigger_templates(source)
        self.assertEqual(enable_live_trigger_templates(instrumented), instrumented)
        namespace = {"calls": calls, "wx": ChatReader(), "listen_msg_list": []}
        with (
            patch("wx_manager.runtime.LiveTriggerWords", return_value=watcher),
            patch("wx_manager.runtime.time.monotonic", side_effect=[0, 1, 2, 3]),
        ):
            exec(compile(instrumented, "listener fixture", "exec"), namespace)
        self.assertEqual(calls, [["2晚", "12倍"], ["2晚", "12倍", "临时词"], ["2晚", "12倍", "临时词"], ["周末"]])

    def test_new_account_can_create_an_empty_table(self):
        config = self.store.public()
        config["accounts"].append({"id": "new", "name": "新增账户", "level": "金卡", "enabled": True,
                                   "inherit_common_block": True, "block": [], "task_keywords": []})
        saved = self.store.save(config, ["new"])
        self.assertTrue((self.root / "新增账户.xlsx").is_file())
        row = search_cooldowns(saved, "测试酒店", "new")["rows"][0]
        self.assertEqual(row["state"], "no_record")

    def test_config_write_rejects_stale_data_and_checks_token(self):
        config = self.client.get("/api/config").get_json()
        payload = {"config": config}
        self.assertEqual(self.client.put("/api/config", json=payload).status_code, 403)
        html = self.client.get("/").get_data(as_text=True)
        token = re.search(r'name="wx-save-token" content="([^"]+)"', html).group(1)
        headers = {"X-WX-Manager-Token": token}
        self.assertEqual(self.client.put("/api/config", json=payload, headers=headers).status_code, 200)
        self.assertEqual(self.client.put("/api/config", json=payload, headers=headers).status_code, 409)

    def test_listener_buttons_control_a_repeatable_session(self):
        listener = self.app.extensions["wx_listener"]
        self.assertEqual(self.client.get("/api/listener").get_json()["state"], "stopped")
        self.assertEqual(self.client.post("/api/listener/start").status_code, 403)
        html = self.client.get("/").get_data(as_text=True)
        token = re.search(r'name="wx-save-token" content="([^"]+)"', html).group(1)
        headers = {"X-WX-Manager-Token": token}

        def run(notebook, config_path, *, checkpoint, ready):
            self.assertEqual(notebook, self.notebook)
            self.assertEqual(config_path, self.store.path)
            ready()
            self.assertEqual(self.client.get("/api/listener").get_json()["state"], "running")
            self.assertEqual(self.client.post("/api/listener/start", headers=headers).get_json()["state"], "running")
            self.assertEqual(self.client.post("/api/listener/stop", headers=headers).get_json()["state"], "stopping")
            checkpoint()
            self.fail("the listener kept running after stop")

        with patch("wx_manager.listener_control.run_notebook", side_effect=run) as execute:
            for _ in range(2):
                self.assertEqual(self.client.post("/api/listener/start", headers=headers).get_json()["state"], "starting")
                self.assertEqual(self.client.post("/api/listener/start", headers=headers).get_json()["state"], "starting")
                listener.run_next()
                self.assertEqual(self.client.get("/api/listener").get_json()["state"], "stopped")
            self.assertEqual(execute.call_count, 2)

            self.client.post("/api/listener/start", headers=headers)
            self.client.post("/api/listener/stop", headers=headers)
            listener.run_next()
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(self.client.get("/api/listener").get_json()["state"], "stopped")

    def test_web_assets_override_incorrect_system_file_types(self):
        with patch.dict(self.app.view_functions, {"static": lambda filename: Response("asset", mimetype="text/plain")}):
            for asset, mime in [("manager.js", "application/javascript"), ("manager.css", "text/css")]:
                response = self.client.get(f"/static/{asset}")
                self.assertEqual(response.mimetype, mime)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("manager.js?v=", html)
        self.assertIn('id="script-status"', html)


if __name__ == "__main__":
    unittest.main()
