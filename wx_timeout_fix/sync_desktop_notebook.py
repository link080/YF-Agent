"""把已验证的修复合并进当前桌面版本，保留最新配置。准备阶段不修改桌面。"""
import ast
import datetime
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = Path.home() / "Desktop" / "wx.ipynb"


def remove_functions(source, names):
    lines = source.splitlines(keepends=True)
    nodes = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name in names]
    for node in sorted(nodes, key=lambda n: n.lineno, reverse=True):
        del lines[node.lineno - 1:node.end_lineno]
    return "".join(lines)


def config_signature(source):
    return [ast.dump(n, include_attributes=False) for n in ast.parse(source).body
            if not isinstance(n, (ast.Import, ast.ImportFrom))
            and not (isinstance(n, ast.FunctionDef) and n.name in {"whichAccount", "whichMan"})
            and not (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DATA_DIR" for t in n.targets))]


def prepare():
    raw = SOURCE.read_bytes()
    nb = json.loads(raw.decode("utf-8"))
    reference = json.loads((ROOT / "wx_notification_fixed.ipynb").read_text(encoding="utf-8"))
    send_source = (ROOT / "send_text_cell.py").read_text(encoding="utf-8")
    cd_source = (ROOT / "cd_policy_cell.py").read_text(encoding="utf-8")
    listener_source = (ROOT / "listener_cell.py").read_text(encoding="utf-8")
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = ROOT / f"wx_before_sync_{stamp}.ipynb"
    backup.write_bytes(raw)
    (ROOT / "sync_source_sha256.txt").write_text(hashlib.sha256(raw).hexdigest(), encoding="ascii")
    original_config = next("".join(c["source"]) for c in nb["cells"] if "class Account:" in "".join(c.get("source", [])))
    intro = json.loads(json.dumps(reference["cells"][0]))
    intro["source"] = [line.replace("2026.10.29.1", "2026.11.21.1") for line in intro["source"]]
    intro["source"].append("\n监听窗口注册失败会显示群名，其他群继续初始化，并在主循环每 30 秒重试。\n")
    result = [intro]
    installed_send = installed_cd = False
    for cell in nb["cells"]:
        if cell["cell_type"] != "code":
            result.append(cell)
            continue
        source = "".join(cell["source"])
        if "def safe_send_text" in source or "def select_reply_accounts" in source:
            continue
        if "class Account:" in source:
            source = remove_functions(source, {"whichAccount", "whichMan"})
            if "DATA_DIR =" not in source:
                source = f"from pathlib import Path\nDATA_DIR = Path({str(SOURCE.parent)!r})\n\n" + source
            assert config_signature(source) == config_signature(original_config), "Configuration must remain unchanged"
        if "def func(" in source:
            if not installed_send:
                result.append(code_cell(send_source))
                installed_send = True
            source = remove_functions(source, {"isFull", "getBlock"})
            source = source.replace("pd.read_excel(file_path)", "pd.read_excel(DATA_DIR / file_path)")
            source = source.replace("df[id].to_excel(accounts[id].name+'.xlsx', index=False)",
                                    "df[id].to_excel(DATA_DIR / (accounts[id].name+'.xlsx'), index=False)")
            source = source.replace("accounts[id].block.extend(block)", "# 酒店 CD 通过 Excel 动态计算，不加入静态屏蔽。")
            source = source.replace("except  :", "except Exception as exc:").replace("except :", "except Exception as exc:")
            source = source.replace("if(order[0] in content):\n", "if(order[0] in content):\n        sleep_time = None\n")
        if "GetListenMessage" in source:
            result.append(code_cell(cd_source))
            installed_cd = True
            source = listener_source
        source = source.replace("from wxauto4 import WeChat", "from wxauto import WeChat")
        source = source.replace("wx.SendMsg(", "safe_send_text(wx, ")
        result.append(code_cell(source, cell.get("metadata", {})))
    assert installed_send and installed_cd
    nb["cells"] = result
    for i, cell in enumerate(result):
        if cell["cell_type"] != "code":
            continue
        tree = ast.parse("".join(cell["source"]), filename=f"cell_{i}")
        assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "SendMsg" for n in ast.walk(tree))
    data = json.dumps(nb, ensure_ascii=False, indent=1) + "\n"
    for name in ["wx_synced.ipynb", "wx_notification_fixed.ipynb", "wx_cd_fixed.ipynb", "wx_fixed.ipynb"]:
        (ROOT / name).write_text(data, encoding="utf-8")
    print("Prepared synced notebook. Latest configuration preserved; syntax and send paths checked.")
    print("Backup:", backup)


def code_cell(source, metadata=None):
    return {"cell_type": "code", "metadata": metadata or {}, "source": source.splitlines(keepends=True),
            "execution_count": None, "outputs": []}


if __name__ == "__main__":
    prepare()
