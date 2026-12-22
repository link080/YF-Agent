"""将本机管理台接入已有发送和 CD 修复的 notebook。"""
import argparse
import ast
import datetime as dt
import hashlib
import json
import os
import tempfile
from pathlib import Path
from textwrap import indent

from .config import DEFAULT_CONFIG, DEFAULT_NOTEBOOK, ROOT, import_notebook


LINK_MARKER = "# wx_manager: shared configuration"
PREPARED_NOTEBOOK = DEFAULT_CONFIG.parent / "prepared" / "wx.ipynb"


def source(cell):
    return "".join(cell.get("source", []))


def replace_source(cell, content):
    compile(content, "wx.ipynb", "exec")
    cell["source"] = content.splitlines(keepends=True)
    cell["execution_count"] = None
    cell["outputs"] = []


def install_config(cell, notebook):
    script = source(cell)
    if LINK_MARKER in script:
        return
    replace_source(cell, script.rstrip() + f'''

{LINK_MARKER}
# 上方保留初始配置，首次启动时用于导入。后续配置在微信监听管理台保存。
import sys as _wx_sys

_wx_manager_root = {str(ROOT)!r}
if _wx_manager_root not in _wx_sys.path:
    _wx_sys.path.insert(0, _wx_manager_root)
from wx_manager.runtime import load_notebook_config


def reload_wx_manager_config():
    global DATA_DIR, accounts, accdata, normal_block, listen_msg_list, listen_list, listen_members, assistant
    settings, accounts, accdata = load_notebook_config(Account, Path({str(notebook)!r}))
    DATA_DIR = Path(settings["data_dir"])
    normal_block = settings["normal_block"]
    listen_msg_list = settings["listen_msg_list"]
    listen_list = settings["listen_list"]
    listen_members = settings["listen_members"]
    assistant = settings["assistant"]
    print(f"已加载管理台配置 v{{settings['revision']}}，启用账户 {{len(accounts)}} 个")


reload_wx_manager_config()
''')


def install_sheet_access(cell):
    script = source(cell)
    if "from wx_manager.cooldown import load_stay_sheet" in script:
        return
    begin = script.index("# 读取 Excel 文件\nsheet_names =")
    end = script.index("def getblock_msg_list():", begin)
    script = script[:begin] + '''from wx_manager.cooldown import load_stay_sheet


def updateDF():
    global df, sheet_names, file_paths
    file_paths = [account.workbook for account in accounts]
    df = [load_stay_sheet(path) for path in file_paths]
    sheet_names = [account.name for account in accounts]
    return df


updateDF()


''' + script[end:]
    script = script.replace("def getblock_msg_list():\n", "def getblock_msg_list():\n    if not accounts:\n        return []\n", 1)
    save = "df[id].to_excel(DATA_DIR / (accounts[id].name+'.xlsx'), index=False)"
    if script.count(save) != 1:
        raise ValueError("无法定位旧记录表写入逻辑，桌面文件未改动")
    script = script.replace(save, "df[id].to_excel(accounts[id].workbook, index=False)")
    script = script.replace("    updateDF()\n    print(df)\n    tomorrow", "    df_list = updateDF()\n    tomorrow")
    script = script.replace("    updateDF()\n    today = datetime.date.today()", "    df_list = updateDF()\n    today = datetime.date.today()")
    replace_source(cell, script)


def install_cd_policy(cell):
    script = source(cell)
    if "from wx_manager.cooldown import HOTEL_CD_DAYS" in script:
        return
    tail = script.index("def getBlock(")
    replace_source(cell, '''# 监听和管理台使用同一套酒店 CD 计算。
import pandas as pd
from wx_manager.cooldown import HOTEL_CD_DAYS, cd_today, hotel_records, recorded_date


def _cd_today(today=None):
    return cd_today() if today is None else pd.Timestamp(today).date()


def isFull(row, today=None):
    recorded = recorded_date(row.get("日期"))
    full = recorded is not None and (_cd_today(today) - recorded).days >= HOTEL_CD_DAYS
    row["是否满月"] = "是" if full else "否"
    return full


def _cd_dynamic_rules(index, today=None):
    account, sheet = accounts[index], df[index]
    tier_words = ["金卡"] if account.level == "铂金" else ["铂金", "2000", "12倍"]
    rules = [(word, f"等级限制：{word}") for word in tier_words]
    today = _cd_today(today)
    for record in hotel_records(sheet).values():
        reason = record.block_reason(today)
        if reason:
            rules.append((record.hotel, reason))
    return rules


''' + script[tail:])


def find_listener_loop(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.While):
            continue
        if not any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == "GetListenMessage" for call in ast.walk(node)
        ):
            continue
        return node
    raise ValueError("找不到微信监听循环")


def enable_live_trigger_templates(script):
    if "_live_triggers.refresh(listen_msg_list)" in script:
        return script
    loop = find_listener_loop(ast.parse(script))
    body = loop.body[0]
    if body.lineno == loop.lineno:
        raise ValueError("请将微信监听循环的第一条语句另起一行")
    tokens = script.splitlines(keepends=True)
    start = loop.lineno - 1
    prefix = tokens[start][:loop.col_offset]
    body_prefix = tokens[body.lineno - 1][:body.col_offset]
    tokens.insert(body.lineno - 1, body_prefix + "listen_msg_list = _live_triggers.refresh(listen_msg_list)\n")
    tokens[start:start] = [
        prefix + "from wx_manager.runtime import LiveTriggerWords\n",
        prefix + "_live_triggers = LiveTriggerWords()\n",
    ]
    return "".join(tokens)


def install_listener(cell):
    script = source(cell)
    if "with listener_session():" in script:
        replace_source(cell, enable_live_trigger_templates(script))
        return
    reload_line = "\nreload_wx_manager_config()\n"
    if reload_line not in script:
        start = "# CD 每次收到候选消息"
        if start not in script:
            raise ValueError("请先恢复已修复的监听单元格，再接入管理台")
        script = script.replace(start, "reload_wx_manager_config()\nupdateDF()\n\n" + start, 1)
    start = script.index(reload_line) + 1
    wrapped = script[:start] + "from wx_manager.notebook_runner import listener_session\n\n\n" \
        + "with listener_session():\n" + indent(script[start:], "    ")
    replace_source(cell, enable_live_trigger_templates(wrapped))


def update_notification_cell(script):
    draft_error = 'raise RuntimeError("输入框有草稿，请人工核对并清空")'
    writer = "\ndef _wx_write_and_send(chat, text):"
    old_log = '    except Exception:\n        print(f"【发送失败】{who}；本条不重发，监听继续")'
    if all(marker in script for marker in ("def safe_send_text(", writer, draft_error, old_log)):
        script = script.replace(writer, "\nclass _WxDraftPresent(RuntimeError):\n    pass\n\n" + writer, 1)
        script = script.replace(draft_error, "raise _WxDraftPresent()", 1)
        script = script.replace(
            old_log,
            '    except _WxDraftPresent:\n'
            '        print(f"【发送跳过】{who}：输入框有草稿，本条未发送", flush=True)\n'
            '        return False\n'
            '    except Exception:\n        print(f"【发送失败】{who}；本条不重发")',
            1,
        )
    if "def safe_send_text(" in script:
        script = script.replace(
            writer + "\n    chat._show()",
            writer + '\n    # 微信输入控件可能丢弃制表符，先改为空格再输入和校验。'
            '\n    text = text.replace("\\t", " ")\n    chat._show()',
            1,
        )
    if "def func(" in script:
        old_close = """    elif(order[7] in content): #关闭
        #mes = content.split(" ")
        msg = '已关闭！'
        #listen_msg_list = [x for x in listen_msg_list if x not in mes[1:]]
        #msg = msg #+ str(listen_msg_list)
        safe_send_text(wx, msg = msg,who=assistant)
        sys.exit()
"""
        new_close = """    elif(order[7] in content): #关闭
        try:
            safe_send_text(wx, msg="已关闭！", who=assistant)
        finally:
            print("【关闭】收到助手指令，停止监听。", flush=True)
            sys.exit()
"""
        script = script.replace(old_close, new_close, 1)
    return script


def prepare(notebook):
    notebook = Path(notebook).resolve()
    original = notebook.read_bytes()
    nb = json.loads(original)
    config_before = import_notebook(notebook)
    for marker, installer in [
        ("class Account:", lambda cell: install_config(cell, notebook)),
        ("def updateDF()", install_sheet_access),
        ("def select_reply_accounts(", install_cd_policy),
        ("wx.GetListenMessage()", install_listener),
    ]:
        cells = [cell for cell in nb["cells"] if cell["cell_type"] == "code" and marker in source(cell)]
        if len(cells) != 1:
            raise ValueError(f"无法定位已修复的 notebook 单元格 {marker!r}")
        installer(cells[0])
    intro = nb["cells"][0]
    if intro["cell_type"] == "markdown":
        content = source(intro).replace("Excel 默认位于桌面，可修改 DATA_DIR。", "记录表路径在管理台的「账户管理」中设置。")
        content = content.replace("\n双击项目中的「启动微信监听管理.bat」编辑账户、词条或查询酒店 CD。保存后停止旧监听并重新运行监听单元格，脚本会读取最新配置。\n", "")
        old_launch = "双击项目中的「启动微信监听管理.bat」可同时启动管理台和微信监听。"
        old_settings = "普通触发词模板可以在运行中切换。账户、公共屏蔽词和监听对象保存后需重启监听。"
        content = content.replace(old_launch + old_settings, "")
        content = content.replace(old_launch + "保存配置后重新启动监听即可生效。", "")
        launch_hint = "双击「启动微信监听管理.bat」打开管理台，保存设置后点击「开始监听」。"
        listen_hint = "普通触发词模板可以在运行中切换。点击「停止监听」后可以继续使用管理台。"
        if launch_hint not in content:
            content = f"{content.rstrip()}\n\n{launch_hint}{listen_hint}\n"
        intro["source"] = content.splitlines(keepends=True)
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            original_cell = source(cell)
            updated = update_notification_cell(original_cell)
            if updated != original_cell:
                replace_source(cell, updated)
            else:
                ast.parse(original_cell)
    return original, (json.dumps(nb, ensure_ascii=False, indent=1) + "\n").encode(), config_before


def apply_prepared(notebook, prepared_path, expected_hash):
    notebook, prepared_path = Path(notebook), Path(prepared_path)
    original = notebook.read_bytes()
    if hashlib.sha256(original).hexdigest() != expected_hash:
        raise ValueError("桌面 notebook 自准备后已变更，请重新读取并合并")
    replacement = prepared_path.read_bytes()
    if original == replacement:
        print("桌面 notebook 已接入管理台")
        return
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = DEFAULT_CONFIG.parent / "backups" / f"wx_before_manager_{stamp}.ipynb"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(original)
    descriptor, temporary = tempfile.mkstemp(prefix=".wx-admin-", suffix=".tmp", dir=notebook.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(replacement)
        if notebook.read_bytes() != original:
            raise ValueError("桌面 notebook 在写入前已变更，已保留当前文件")
        os.replace(temporary, notebook)
    finally:
        Path(temporary).unlink(missing_ok=True)
    if notebook.read_bytes() != replacement:
        raise OSError("桌面 notebook 写入后核验失败")
    print(f"已接入并核验 {notebook}\n修改前备份 {backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--notebook", type=Path, default=DEFAULT_NOTEBOOK)
    parser.add_argument("--apply", metavar="SHA256", help="将已准备的副本写回与摘要匹配的原文件")
    args = parser.parse_args()
    if args.apply:
        apply_prepared(args.notebook, PREPARED_NOTEBOOK, args.apply)
        return
    original, replacement, config_before = prepare(args.notebook)
    PREPARED_NOTEBOOK.parent.mkdir(parents=True, exist_ok=True)
    PREPARED_NOTEBOOK.write_bytes(replacement)
    print(f"已准备 {PREPARED_NOTEBOOK}")
    print(f"配置核对 {len(config_before['accounts'])} 个账户，{len(config_before['listen_msg_list'])} 条普通触发词")
    print(f"原文件 SHA256 {hashlib.sha256(original).hexdigest()}")


if __name__ == "__main__":
    main()
