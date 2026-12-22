# 微信文本发送：数字、中文通知、指令反馈共用。仅定义函数，不主动发送。
import threading
import time
import traceback

WX_SEND_VERSION = "2026.11.21.1"
_wx_send_lock = threading.RLock()


def _wx_text_value(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _wx_literal_keys(text):
    # SendKeys 会解析花括号，消息中的 {Enter} 等必须作为普通文本输入。
    return "".join("{{}" if c == "{" else "{}}" if c == "}" else c for c in text)


class _WxDraftPresent(RuntimeError):
    pass


def _wx_write_and_send(chat, text):
    # 微信输入控件可能丢弃制表符，先改为空格再输入和校验。
    text = text.replace("\t", " ")
    chat._show()
    edit = chat.UiaAPI.EditControl()
    if not edit.Exists(maxSearchSeconds=1):
        raise RuntimeError("找不到聊天输入框")
    chat.editbox = edit
    edit.Click(simulateMove=False)
    edit.SetFocus()
    if not edit.HasKeyboardFocus:
        raise RuntimeError("输入框没有键盘焦点")
    if edit.GetValuePattern().Value:
        raise _WxDraftPresent()
    for index, line in enumerate(text.split("\n")):
        if not edit.HasKeyboardFocus:
            raise RuntimeError("输入时焦点变化")
        if index:
            edit.SendKeys("{Shift}{Enter}")
        if line:
            edit.SendKeys(_wx_literal_keys(line), charMode=True)
    deadline = time.monotonic() + 2
    while True:
        actual = _wx_text_value(edit.GetValuePattern().Value)
        if actual == text:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"输入框校验超时：期望 {text!r}，实际 {actual!r}")
        time.sleep(0.05)
    if not edit.HasKeyboardFocus:
        raise RuntimeError("输入后焦点变化，未执行发送回车")
    # 发送键最多执行一次；异常后不自动重发，避免重复消息。
    edit.SendKeys("{Enter}")
    return True


def safe_send_text(client, msg, who):
    """True 表示执行了发送回车，不表示服务端确认送达。失败返回 False。"""
    try:
        if not isinstance(msg, str) or not msg:
            raise ValueError("消息必须是非空字符串")
        if not isinstance(who, str) or not who:
            raise ValueError("必须指定完整聊天名称")
        with _wx_send_lock:
            chat = client.listen.get(who)
            if chat is None:
                client.AddListenChat(who=who)
                chat = client.listen[who]
            if chat.who != who:
                raise RuntimeError("聊天对象不一致，跳过发送")
            return _wx_write_and_send(chat, _wx_text_value(msg))
    except _WxDraftPresent:
        print(f"【发送跳过】{who}：输入框有草稿，本条未发送", flush=True)
        return False
    except Exception:
        print(f"【发送失败】{who}；本条不重发")
        print(f"【未确认发送的内容】{msg!r}")
        traceback.print_exc()
        return False
