import ast
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parent


class FakeEdit:
    def __init__(self, value="", focus=True):
        self.value, self.HasKeyboardFocus = value, focus
        self.keys = []
    def Exists(self, **kwargs): return True
    def Click(self, **kwargs): pass
    def SetFocus(self): pass
    def GetValuePattern(self): return SimpleNamespace(Value=self.value)
    def SendKeys(self, text, **kwargs):
        self.keys.append(text)
        if text == "{Shift}{Enter}": self.value += "\r\n"
        elif text != "{Enter}": self.value += text


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.ns = {}
        exec((ROOT / "send_text_cell.py").read_text(encoding="utf-8"), self.ns)
        self.edit = FakeEdit()
        self.chat = SimpleNamespace(who="lei", _show=Mock(), UiaAPI=SimpleNamespace(EditControl=lambda: self.edit))
        self.client = SimpleNamespace(listen={"lei": self.chat}, AddListenChat=Mock(), SendMsg=Mock(side_effect=TimeoutError("old API must not be called")))

    def test_multiline_notification_sends_once_without_clipboard(self):
        text = "今日入住信息\n刘春云：西安曲江美仑酒店  ！【入住】！"
        self.assertTrue(self.ns["safe_send_text"](self.client, text, "lei"))
        self.assertEqual(self.edit.keys.count("{Enter}"), 1)
        self.assertIn("{Shift}{Enter}", self.edit.keys)
        self.assertNotIn("{Ctrl}v", self.edit.keys)
        self.client.SendMsg.assert_not_called()

    def test_tab_in_multiline_notification_is_replaced_before_typing(self):
        text = "积分21 在 积分9 : @所有人\u2005\n甘肃美仑酒店\n2个   下单扣8！\n0:\t刘春云"
        self.assertTrue(self.ns["safe_send_text"](self.client, text, "lei"))
        self.assertEqual(self.edit.value, text.replace("\t", " ").replace("\n", "\r\n"))
        self.assertTrue(all("\t" not in keys for keys in self.edit.keys))
        self.assertEqual(self.edit.keys.count("{Enter}"), 1)

    def test_draft_and_focus_failure_do_not_send(self):
        for edit in [FakeEdit(value="manual draft"), FakeEdit(focus=False)]:
            self.edit = edit
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(self.ns["safe_send_text"](self.client, "消息", "lei"))
            self.assertNotIn("{Enter}", self.edit.keys)

    def test_timeout_is_logged_and_not_retried(self):
        writer = Mock(side_effect=TimeoutError("simulated write failure"))
        self.ns["_wx_write_and_send"] = writer
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(self.ns["safe_send_text"](self.client, "今日入住信息", "lei"))
        writer.assert_called_once()
        self.assertIn("今日入住信息", output.getvalue())

    def test_literal_braces_cannot_inject_send_keys(self):
        self.assertEqual(self.ns["_wx_literal_keys"]("a{Enter}b"), "a{{}Enter{}}b")

    def test_hi_notification_failure_does_not_send_second_error(self):
        nb = json.loads((ROOT / "wx_notification_fixed.ipynb").read_text(encoding="utf-8"))
        helpers = next("".join(c.get("source", [])) for c in nb["cells"] if "def func(" in "".join(c.get("source", [])))
        func = next(n for n in ast.parse(helpers).body if isinstance(n, ast.FunctionDef) and n.name == "func")
        self.ns.update(assistant="lei", df=[], listen_msg_list=[], get_today_new_hotel_names=Mock(return_value=["刘春云：西安曲江美仑酒店"]))
        writer = Mock(side_effect=TimeoutError("simulated notification timeout"))
        self.ns["_wx_write_and_send"] = writer
        exec(compile(ast.Module(body=[func], type_ignores=[]), "func", "exec"), self.ns)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.ns["func"](self.client, "hi", 0)
        writer.assert_called_once()
        self.client.SendMsg.assert_not_called()

    def test_close_still_exits_when_notice_fails(self):
        from wx_manager.install_notebook import update_notification_cell

        nb = json.loads((ROOT / "wx_notification_fixed.ipynb").read_text(encoding="utf-8"))
        helpers = next("".join(c.get("source", [])) for c in nb["cells"] if "def func(" in "".join(c.get("source", [])))
        updated = update_notification_cell(helpers)
        self.assertEqual(update_notification_cell(updated), updated)
        func = next(n for n in ast.parse(updated).body if isinstance(n, ast.FunctionDef) and n.name == "func")
        self.ns.update(assistant="lei", sys=sys)
        exec(compile(ast.Module(body=[func], type_ignores=[]), "func", "exec"), self.ns)
        self.edit.value = "未发送草稿"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.ns["func"](self.client, "关闭", 0)
        self.assertEqual(self.edit.value, "未发送草稿")
        self.assertEqual(self.edit.keys, [])
        self.assertIn("输入框有草稿，本条未发送", stdout.getvalue())
        self.assertIn("停止监听", stdout.getvalue())
        self.assertNotIn("监听继续", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

        self.edit.value = ""
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            self.ns["func"](self.client, "关闭", 0)
        self.assertEqual(self.edit.value, "已关闭！")
        self.assertEqual(self.edit.keys.count("{Enter}"), 1)


class ListenerRecoveryTests(unittest.TestCase):
    def setUp(self):
        import traceback
        self.ns = {"traceback": traceback}
        self.source = (ROOT / "listener_cell.py").read_text(encoding="utf-8")
        nodes = [n for n in ast.parse(self.source).body
                 if isinstance(n, ast.FunctionDef) and n.name in {"add_listener", "retry_listeners"}]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "listener_helpers", "exec"), self.ns)

    def test_failed_registration_cleans_partial_entry(self):
        client = SimpleNamespace(listen={})
        def register(who):
            client.listen[who] = object()
            raise TypeError("cannot unpack non-iterable NoneType object")
        client.AddListenChat = Mock(side_effect=register)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(self.ns["add_listener"](client, "bad"))
        self.assertNotIn("bad", client.listen)

    def test_already_registered_window_is_not_registered_again(self):
        client = SimpleNamespace(listen={"lei": object()}, AddListenChat=Mock())
        self.assertTrue(self.ns["add_listener"](client, "lei"))
        client.AddListenChat.assert_not_called()

    def test_pending_windows_retry_after_interval_and_recover(self):
        client = SimpleNamespace(listen={})
        clock = Mock(return_value=10)
        failing = {"bad"}
        def register(who):
            if who in failing:
                raise TypeError("window not ready")
            client.listen[who] = object()
        client.AddListenChat = Mock(side_effect=register)
        self.ns.update(wx=client, pending_listeners=["bad", "good"], next_listener_retry=0,
                       time=SimpleNamespace(monotonic=clock))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.ns["retry_listeners"]()
            self.assertEqual(self.ns["pending_listeners"], ["bad"])
            self.assertEqual(self.ns["next_listener_retry"], 40)
            self.ns["retry_listeners"]()
            self.assertEqual(client.AddListenChat.call_count, 2)
            clock.return_value = 40
            failing.clear()
            self.ns["retry_listeners"]()
        self.assertEqual(self.ns["pending_listeners"], [])
        self.assertIn("bad", client.listen)

    def test_startup_registration_failure_does_not_stop_other_groups(self):
        import math
        import re
        class StopLoop(Exception):
            pass
        client = SimpleNamespace(listen={}, GetListenMessage=Mock(return_value={}))
        def register(who):
            if who == "bad":
                raise TypeError("window not ready")
            client.listen[who] = SimpleNamespace(who=who)
        client.AddListenChat = Mock(side_effect=register)
        self.ns.update(WeChat=Mock(return_value=client), math=math, re=re,
                       accounts=[SimpleNamespace(name="test", block=[])],
                       getBlock=Mock(return_value=[]), getblock_msg_list=Mock(return_value=[]),
                       WX_SEND_VERSION="2026.11.21.1", select_reply_accounts=Mock(),
                       safe_send_text=Mock(return_value=True), daily=Mock(), assistant="lei",
                       listen_list=["lei", "bad", "good", "good"],
                       time=SimpleNamespace(monotonic=Mock(return_value=0), sleep=Mock(side_effect=StopLoop)))
        nodes = [n for n in ast.parse(self.source).body if not isinstance(n, (ast.Import, ast.ImportFrom))]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(StopLoop):
            exec(compile(ast.Module(body=nodes, type_ignores=[]), "listener_startup", "exec"), self.ns)
        self.assertEqual([call.kwargs["who"] for call in client.AddListenChat.call_args_list], ["lei", "bad", "good"])
        self.assertEqual(self.ns["pending_listeners"], ["bad"])
        client.GetListenMessage.assert_called_once()
        self.ns["daily"].assert_called_once()


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT.parent))
    unittest.main(verbosity=2)
