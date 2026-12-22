import ast
import contextlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

ROOT = Path(__file__).resolve().parent


class CDPolicyTests(unittest.TestCase):
    def setUp(self):
        self.ns = {}
        exec(compile((ROOT / "cd_policy_cell.py").read_text(encoding="utf-8"), "cd_policy_cell.py", "exec"), self.ns)
        self.account = SimpleNamespace(name="刘春云", level="铂金", block=["钟点"])
        self.ns.update(
            accounts=[self.account],
            accdata=[SimpleNamespace(name="刘春云", block=["HA美仑酒店"])],
            df=[pd.DataFrame({"日期": ["2026-10-12"], "酒店名": ["HA美仑酒店"]})],
            listen_msg_list=["2晚"], updateDF=Mock(),
        )
        self.message = "@所有人\nHA美仑酒店\n来1个。"

    def decide(self, content=None, today="2026-10-27", **kwargs):
        return self.ns["select_reply_accounts"](content or self.message, today=today, **kwargs)

    def test_user_example_task_only_is_blocked(self):
        decision = self.decide()
        self.assertFalse(decision["should_reply"])
        self.assertEqual(decision["man_acc"], "任务：")
        self.assertIn("2026-11-11", str(decision["blocked"]))
        self.assertIn("15 天", str(decision["blocked"]))

    def test_keyword_cannot_bypass_cd(self):
        self.assertFalse(self.decide(self.message + "2晚")["should_reply"])

    def test_exact_thirty_day_boundary(self):
        self.assertFalse(self.decide(today="2026-11-10")["should_reply"])
        self.assertTrue(self.decide(today="2026-11-11")["should_reply"])
        self.assertIn("刘春云", self.decide(today="2026-11-11")["man_acc"])
        self.assertEqual(self.account.block, ["钟点"])

    def test_future_record_never_uses_absolute_days(self):
        self.ns["df"][0].loc[0, "日期"] = "2026-12-15"
        self.assertFalse(self.decide()["should_reply"])
        self.assertFalse(self.ns["isFull"]({"日期": "2026-12-15"}, today="2026-10-27"))

    def test_invalid_dates_block_matching_hotel(self):
        for value in [None, "not-a-date"]:
            with self.subTest(value=value):
                self.ns["df"][0].loc[0, "日期"] = value
                self.assertFalse(self.decide()["should_reply"])

    def test_task_does_not_borrow_unrelated_account(self):
        self.ns["accounts"].append(SimpleNamespace(name="其他账号", level="铂金", block=[]))
        self.ns["df"].append(pd.DataFrame(columns=["日期", "酒店名"]))
        self.assertFalse(self.decide()["should_reply"])
        decision = self.decide(self.message + "2晚")
        self.assertTrue(decision["should_reply"])
        self.assertIn("其他账号", decision["use_acc"])
        self.assertNotIn("刘春云", decision["use_acc"])
        self.assertEqual(decision["man_acc"], "任务：")

    def test_removed_account_cannot_trigger_task(self):
        self.ns.update(accounts=[], df=[])
        self.assertFalse(self.decide()["should_reply"])

    def test_static_and_tier_restrictions_apply_to_tasks(self):
        for suffix in ["钟点", "金卡"]:
            with self.subTest(suffix=suffix):
                self.assertFalse(self.decide(self.message + suffix, today="2026-11-11")["should_reply"])

    def test_refresh_reloads_changes_before_each_decision(self):
        def refresh():
            self.ns["df"] = [pd.DataFrame({"日期": ["2026-11-01"], "酒店名": ["HA美仑酒店"]})]
        self.ns["updateDF"] = Mock(side_effect=refresh)
        self.assertFalse(self.decide(today="2026-11-11")["should_reply"])
        self.ns["updateDF"].assert_called_once()

    def test_data_errors_do_not_allow_reply(self):
        self.ns["updateDF"] = Mock(side_effect=OSError("Excel unreadable"))
        with self.assertRaises(OSError):
            self.decide()
        self.ns["updateDF"] = Mock()
        self.ns["df"] = []
        with self.assertRaises(ValueError):
            self.decide()

    def test_latest_of_multiple_records_controls_cd(self):
        self.ns["df"][0] = pd.DataFrame({
            "日期": ["2026-09-01", "2026-10-12"],
            "酒店名": ["HA美仑酒店", "HA美仑酒店"],
        })
        self.assertFalse(self.decide()["should_reply"])

    def test_no_trigger_does_not_send_or_read_excel(self):
        self.assertFalse(self.decide("普通消息没有触发词")["should_reply"])
        self.ns["updateDF"].assert_not_called()

    def test_listener_never_sends_for_cd_blocked_task(self):
        # 执行实际监听循环的一轮，用假的聊天/发送器验证 gate 在发送前。
        tree = ast.parse((ROOT / "listener_cell.py").read_text(encoding="utf-8"))
        loop = next(node for node in tree.body if isinstance(node, ast.While))
        fixed_selector = self.ns["select_reply_accounts"]
        send = Mock(return_value=True)
        chat = SimpleNamespace(who="积分5群")
        message = SimpleNamespace(content=self.message, sender="积分13")
        class StopLoop(Exception):
            pass
        self.ns.update(
            update_cooldown=Mock(), retry_listeners=Mock(), flag=[True], listen_members=["积分13"],
            assistant="lei", send_number=send, notify=Mock(),
            select_reply_accounts=lambda content: fixed_selector(content, today="2026-10-27"),
            wx=SimpleNamespace(GetListenMessage=lambda: {"chat": [message]}),
            # dict 的 key 需要可哈希的聊天对象。
            time=SimpleNamespace(sleep=Mock(side_effect=StopLoop)),
        )
        class FakeChat:
            who = chat.who
        self.ns["wx"].GetListenMessage = lambda: {FakeChat(): [message]}
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(StopLoop):
            exec(compile(ast.Module(body=[loop], type_ignores=[]), "listener_loop", "exec"), self.ns)
        send.assert_not_called()
        self.ns["notify"].assert_not_called()

    def test_generated_notebook_has_latest_config_and_one_policy(self):
        nb = json.loads((ROOT / "wx_cd_fixed.ipynb").read_text(encoding="utf-8"))
        all_code = "\n".join("".join(c.get("source", [])) for c in nb["cells"] if c["cell_type"] == "code")
        tree = ast.parse(all_code)
        for name in ["whichAccount", "whichMan", "isFull", "getBlock"]:
            self.assertEqual(sum(isinstance(n, ast.FunctionDef) and n.name == name for n in tree.body), 1)
        self.assertIn('"HA美仑酒店"', all_code)
        self.assertNotIn("accounts[id].block.extend(block)", all_code)
        self.assertNotIn("acc.block + getBlock", all_code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
