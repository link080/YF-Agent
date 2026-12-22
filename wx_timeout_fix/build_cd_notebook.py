"""从用户当前原文件生成包含发送修复和统一 CD 检查的 notebook。"""
import ast
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = Path.home() / "Desktop" / "wx.ipynb"


def remove_functions(source, names):
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    ranges = [(node.lineno - 1, node.end_lineno) for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name in names]
    for start, end in sorted(ranges, reverse=True):
        del lines[start:end]
    return "".join(lines)


def build():
    raw = SOURCE.read_bytes()
    nb = json.loads(raw.decode("utf-8"))
    # 留下确切原始备份与摘要，应用前再确认原文件没有被其他程序改动。
    (ROOT / "wx_before_cd.ipynb").write_bytes(raw)
    (ROOT / "source_sha256.txt").write_text(hashlib.sha256(raw).hexdigest(), encoding="ascii")
    config = "".join(nb["cells"][0]["source"])
    config = remove_functions(config, {"whichAccount", "whichMan"})
    config = ("from pathlib import Path\n"
              f"DATA_DIR = Path({str(SOURCE.parent)!r})\n\n" + config)
    nb["cells"][0]["source"] = config.splitlines(keepends=True)
    helpers = "".join(nb["cells"][2]["source"])
    helpers = remove_functions(helpers, {"isFull", "getBlock"})
    helpers = helpers.replace("from wxauto4 import WeChat", "from wxauto import WeChat")
    helpers = helpers.replace("pd.read_excel(file_path)", "pd.read_excel(DATA_DIR / file_path)")
    helpers = helpers.replace(
        "df[id].to_excel(accounts[id].name+'.xlsx', index=False)",
        "df[id].to_excel(DATA_DIR / (accounts[id].name+'.xlsx'), index=False)")
    # extend(str) 会把酒店名拆成单个汉字，还会让 CD 永久留在静态屏蔽中。
    helpers = helpers.replace(
        "            accounts[id].block.extend(block)",
        "            # 酒店通过下面的 Excel 记录动态计算 CD，不修改静态屏蔽词。")
    nb["cells"][2]["source"] = helpers.splitlines(keepends=True)
    listener = (ROOT / "listener_cell.py").read_text(encoding="utf-8")
    nb["cells"][4]["source"] = listener.splitlines(keepends=True)
    policy = {
        "cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
        "source": (ROOT / "cd_policy_cell.py").read_text(encoding="utf-8").splitlines(keepends=True),
    }
    nb["cells"].insert(4, policy)
    nb["cells"].insert(0, {
        "cell_type": "markdown", "metadata": {}, "source": [
            "# 酒店 CD 与微信发送修复版\n",
            "先停止旧监听并重启 Test311 内核，再按顺序运行到监听单元格。不要同时运行原来的监听或后面的计时器示例。\n\n",
            "酒店词命中与 listen_msg_list 命中都必须通过账号的静态屏蔽、等级和酒店 CD 检查；定向酒店只使用对应姓名的可用账号。\n\n",
            "沿用原先的 30 天规则，按北京时间自然日计算：2026-10-12 的记录从 2026-11-11 起可用。未来记录、日期无效的酒店不会当作 CD 已满。\n\n",
            "每条候选消息重新读取 Excel 并计算 CD；CD 过期自动恢复，不加入永久屏蔽。Excel 读取失败时跳过本条回复。\n\n",
            "保留原配置的最新酒店词。Excel 默认位于桌面，可修改 DATA_DIR。数字回复绕开剪贴板，核对输入框后执行回车，不自动重发。\n",
        ],
    })
    for i, cell in enumerate(nb["cells"]):
        if cell["cell_type"] == "code":
            ast.parse("".join(cell["source"]), filename=f"cell_{i}")
            cell["execution_count"], cell["outputs"] = None, []
    data = json.dumps(nb, ensure_ascii=False, indent=1) + "\n"
    for name in ["wx_cd_fixed.ipynb", "wx_fixed.ipynb"]:
        (ROOT / name).write_text(data, encoding="utf-8")
    print(f"Built {ROOT / 'wx_cd_fixed.ipynb'}; original source not yet changed")


if __name__ == "__main__":
    build()
