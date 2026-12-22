import ast
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = Path.home() / "Desktop" / "wx.ipynb"


def prepare():
    original = SOURCE.read_bytes()
    (ROOT / "wx_before_notifications.ipynb").write_bytes(original)
    (ROOT / "notification_source_sha256.txt").write_text(hashlib.sha256(original).hexdigest(), encoding="ascii")
    nb = json.loads(original.decode("utf-8"))
    listener = (ROOT / "listener_cell.py").read_text(encoding="utf-8")
    lines = listener.splitlines(keepends=True)
    node = next(n for n in ast.parse(listener).body if isinstance(n, ast.FunctionDef) and n.name == "send_number")
    lines[node.lineno - 1:node.end_lineno] = [
        'def send_number(chat, number):\n',
        '    number = str(number)\n',
        '    if not re.fullmatch(r"[0-9]+", number):\n',
        '        raise ValueError("这里只接受数字回复")\n',
        '    return safe_send_text(wx, msg=number, who=chat.who)\n',
    ]
    listener = "".join(lines)
    listener = listener.replace('wx = WeChat()\n',
        'if globals().get("WX_SEND_VERSION") != "2026.10.29.1" or not callable(globals().get("select_reply_accounts")):\n'
        '    raise RuntimeError("请先从头执行文本发送和 CD 规则单元格，再启动监听")\n\n'
        'wx = WeChat()\n')
    (ROOT / "listener_cell.py").write_text(listener, encoding="utf-8")
    for cell in nb["cells"]:
        if cell["cell_type"] != "code":
            continue
        source = "".join(cell["source"])
        if "GetListenMessage" in source:
            source = listener
        else:
            source = source.replace("wx.SendMsg(", "safe_send_text(wx, ")
            if "def func(" in source:
                source = source.replace("except :", "except Exception as exc:")
                source = source.replace("except  :", "except Exception as exc:")
                source = source.replace("except Exception as exc:\n", 'except Exception as exc:\n            print("【指令处理失败】", repr(exc))\n')
                source = source.replace("if(order[0] in content):\n", "if(order[0] in content):\n        sleep_time = None\n")
        cell["source"] = source.splitlines(keepends=True)
        cell["execution_count"], cell["outputs"] = None, []
    # 在其他函数定义之前加载发送函数，定义时没有微信操作。
    nb["cells"].insert(3, {
        "cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
        "source": (ROOT / "send_text_cell.py").read_text(encoding="utf-8").splitlines(keepends=True),
    })
    nb["cells"][0]["source"].extend([
        "\n发送修复版本 2026.10.29.1：入住通知、助手指令和数字回复统一直接输入；发送失败记录到当前输出，不再次发送错误提示。启动时显示版本号。\n"
    ])
    for index, cell in enumerate(nb["cells"]):
        if cell["cell_type"] == "code":
            source = "".join(cell["source"])
            tree = ast.parse(source, filename=f"cell_{index}")
            assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "SendMsg" for n in ast.walk(tree)), f"Unconverted SendMsg in cell {index}"
    data = json.dumps(nb, ensure_ascii=False, indent=1) + "\n"
    for name in ["wx_notification_fixed.ipynb", "wx_fixed.ipynb", "wx_cd_fixed.ipynb"]:
        (ROOT / name).write_text(data, encoding="utf-8")
    print("Prepared notebook; all executable SendMsg calls replaced; original not yet overwritten.")


if __name__ == "__main__":
    prepare()
