import ast
import copy
import datetime as dt
import json
import os
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from .cooldown import HOTEL_CD_DAYS, load_stay_sheet


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "data" / "wx_manager" / "config.json"
DEFAULT_NOTEBOOK = Path.home() / "Desktop" / "wx.ipynb"


class ConfigConflict(ValueError):
    pass


def words(value):
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("词条需要使用字符串列表，每行一个")
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def _trigger_templates(config, previous):
    templates = config["trigger_templates"]
    active = config["active_trigger_template_id"]
    if templates is None:
        if previous and previous.get("trigger_templates"):
            templates = copy.deepcopy(previous["trigger_templates"])
            active = previous["active_trigger_template_id"]
            if config["listen_msg_list"] is not None:
                next(item for item in templates if item["id"] == active)["words"] = config["listen_msg_list"]
        else:
            active = "default"
            templates = [{"id": active, "name": "默认模板", "words": config["listen_msg_list"] or []}]
    if not isinstance(templates, list) or not templates:
        raise ValueError("至少保留一个普通触发词模板")
    normalized, ids, names = [], set(), set()
    for item in templates:
        if not isinstance(item, dict):
            raise ValueError("普通触发词模板格式无效")
        key, name = item.get("id"), item.get("name")
        if not isinstance(key, str) or not key or key in ids:
            raise ValueError("模板标识无效或重复")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 48:
            raise ValueError("模板名称须填写 1 至 48 个字符")
        name = name.strip()
        if name.casefold() in names:
            raise ValueError(f"模板名称重复：{name}")
        ids.add(key)
        names.add(name.casefold())
        normalized.append({"id": key, "name": name, "words": words(item.get("words", []))})
    if not isinstance(active, str) or active not in ids:
        raise ValueError("当前生效的普通触发词模板不存在")
    config["trigger_templates"] = normalized
    config["active_trigger_template_id"] = active
    config["listen_msg_list"] = next(item["words"][:] for item in normalized if item["id"] == active)


def _literal(node, names):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_literal(item, names) for item in node.elts]
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal(node.left, names) + _literal(node.right, names)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path" and len(node.args) == 1:
        return str(Path(_literal(node.args[0], names)))
    raise ValueError("配置包含无法静态导入的表达式，请保留列表和 Account(...) 配置形式")


def import_notebook(path):
    """只解析配置字面量，不执行 notebook、登录微信或发送消息。"""
    path = Path(path).resolve()
    nb = json.loads(path.read_text(encoding="utf-8"))
    source = next(("".join(c.get("source", [])) for c in nb["cells"]
                   if c["cell_type"] == "code" and "class Account:" in "".join(c.get("source", []))), None)
    if source is None:
        raise ValueError("未找到原始账号配置单元格")
    names = {}
    accounts = []
    tasks = {}
    wanted = {"DATA_DIR", "normal_block", "assistant", "listen_list", "listen_members", "listen_msg_list"}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            key = node.targets[0].id
            if key in wanted:
                names[key] = _literal(node.value, names)
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not (isinstance(call.func, ast.Attribute) and call.func.attr == "append"
                and isinstance(call.func.value, ast.Name) and call.func.value.id in {"accounts", "accdata"}):
            continue
        if len(call.args) != 1 or not isinstance(call.args[0], ast.Call):
            raise ValueError("Account 配置格式无法导入")
        account_call = call.args[0]
        if not isinstance(account_call.func, ast.Name) or account_call.func.id != "Account":
            raise ValueError("只支持 Account(...) 账号定义")
        entry = {arg.arg: _literal(arg.value, names) for arg in account_call.keywords}
        name = entry["name"]
        if call.func.value.id == "accdata":
            tasks.setdefault(name, []).extend(entry.get("block", []))
            continue
        inherits = any(isinstance(n, ast.Name) and n.id == "normal_block"
                       for arg in account_call.keywords if arg.arg == "block" for n in ast.walk(arg.value))
        common = names.get("normal_block", []) if inherits else []
        accounts.append({
            "id": uuid.uuid5(uuid.NAMESPACE_URL, "wx-account:" + name).hex,
            "name": name, "level": entry.get("level", "铂金"), "enabled": True,
            "workbook": str(Path(names.get("DATA_DIR", path.parent)) / (name + ".xlsx")),
            "inherit_common_block": inherits,
            "block": [term for term in entry.get("block", []) if term not in common],
            "task_keywords": [], "card": entry.get("card", ""), "phone": entry.get("phone", ""),
            "token": entry.get("token", ""),
        })
    for account in accounts:
        account["task_keywords"] = words(tasks.get(account["name"], []))
    missing = set(tasks) - {account["name"] for account in accounts}
    if missing:
        raise ValueError(f"任务词配置含未定义的账号，请先补齐账号：{'、'.join(sorted(missing))}")
    config = {
        "schema_version": 1, "revision": 1, "source_notebook": str(path),
        "data_dir": str(names.get("DATA_DIR", path.parent)), "cd_days": HOTEL_CD_DAYS,
        "assistant": names.get("assistant", "lei"), "accounts": accounts,
        "listen_msg_list": names.get("listen_msg_list", []),
        "normal_block": names.get("normal_block", []),
        "listen_list": names.get("listen_list", []), "listen_members": names.get("listen_members", []),
    }
    return validate_config(config)


def validate_config(payload, previous=None):
    if not isinstance(payload, dict):
        raise ValueError("配置格式错误")
    config = {key: copy.deepcopy(payload.get(key)) for key in (
        "revision", "source_notebook", "data_dir", "assistant", "accounts",
        "listen_msg_list", "normal_block", "listen_list", "listen_members",
        "trigger_templates", "active_trigger_template_id",
    )}
    if not isinstance(config.get("revision"), int) or isinstance(config["revision"], bool):
        raise ValueError("缺少有效配置版本，请刷新页面")
    config["schema_version"] = 1
    config["cd_days"] = HOTEL_CD_DAYS
    config["assistant"] = str(config.get("assistant") or "").strip()
    if not config["assistant"]:
        raise ValueError("请填写收发助手的完整名称")
    _trigger_templates(config, previous)
    for key in ("normal_block", "listen_list", "listen_members"):
        config[key] = words(config.get(key) or [])
    for key in ("data_dir", "source_notebook"):
        if previous:
            config[key] = previous[key]
        config[key] = str(Path(config[key]).resolve())
    accounts = config.get("accounts")
    if not isinstance(accounts, list):
        raise ValueError("账户列表格式错误")
    old = {a["id"]: a for a in (previous or {}).get("accounts", [])}
    names, ids = set(), set()
    for index, account in enumerate(accounts):
        if not isinstance(account, dict):
            raise ValueError("账户格式错误")
        name = str(account.get("name") or "").strip()
        account_id = account.get("id")
        if not name or any(ord(c) < 32 or c in '\\/:*?"<>|' for c in name):
            raise ValueError("账户名称不能为空，也不能包含文件名特殊字符")
        if name.casefold() in names:
            raise ValueError(f"账户名称重复：{name}")
        if not isinstance(account_id, str) or not account_id or account_id in ids:
            raise ValueError("账户标识无效或重复")
        names.add(name.casefold())
        ids.add(account_id)
        account["name"] = name
        if account.get("level") not in {"铂金", "金卡"}:
            raise ValueError(f"{name} 的等级必须为铂金或金卡")
        for key in ("enabled", "inherit_common_block"):
            if not isinstance(account.get(key), bool):
                raise ValueError(f"{name} 的启用或屏蔽设置无效")
        file = Path(str(account.get("workbook") or Path(config["data_dir"]) / (name + ".xlsx")))
        if not file.is_absolute() or file.suffix.lower() != ".xlsx":
            raise ValueError(f"{name} 的记录文件需要是完整的 .xlsx 路径")
        account["workbook"] = str(file.resolve())
        account["block"] = words(account.get("block", []))
        account["task_keywords"] = words(account.get("task_keywords", []))
        for key in ("card", "phone", "token"):
            account[key] = str(account.get(key, old.get(account_id, {}).get(key, "")))
        accounts[index] = {key: account[key] for key in (
            "id", "name", "level", "enabled", "workbook", "inherit_common_block",
            "block", "task_keywords", "card", "phone", "token",
        )}
    return config


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ConfigStore:
    def __init__(self, path=DEFAULT_CONFIG):
        self.path = Path(path).resolve()
        self._lock = threading.RLock()

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.path.with_suffix(".lock"), "a+b") as file:
            file.seek(0, os.SEEK_END)
            if file.tell() == 0:
                file.write(b"0")
                file.flush()
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                file.seek(0)
                if os.name == "nt":
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(file.fileno(), fcntl.LOCK_UN)

    def bootstrap(self, notebook=DEFAULT_NOTEBOOK):
        with self.locked():
            if not self.path.exists():
                _atomic_json(self.path, import_notebook(notebook))
        return self.read()

    def read(self):
        return validate_config(json.loads(self.path.read_text(encoding="utf-8")))

    def public(self, config=None):
        config = copy.deepcopy(config or self.read())
        for account in config["accounts"]:
            account.pop("token", None)
            account["workbook_exists"] = Path(account["workbook"]).is_file()
        return config

    def save(self, payload, create_workbooks=()):
        with self.locked():
            previous = self.read()
            if payload.get("revision") != previous["revision"]:
                raise ConfigConflict("配置已被其他窗口或脚本修改，请刷新后重新编辑")
            config = validate_config(payload, previous)
            old = {a["id"]: a for a in previous["accounts"]}
            creations = set(create_workbooks)
            allowed = {a["id"] for a in config["accounts"]} - old.keys()
            if not creations <= allowed:
                raise ValueError("只可为新账户创建空记录表，已有账户请核对文件路径")
            for account in config["accounts"]:
                prior = old.get(account["id"])
                file = Path(account["workbook"])
                checked = prior is None or prior["workbook"] != str(file) or (account["enabled"] and not prior["enabled"])
                if account["id"] in creations and not file.is_file():
                    if not file.parent.is_dir() or file.exists():
                        raise ValueError(f"{account['name']} 的记录表路径无法创建")
                    continue
                if checked and account["enabled"]:
                    try:
                        load_stay_sheet(file)
                    except (ValueError, OSError) as exc:
                        raise ValueError(f"{account['name']} 的记录表无法读取：{exc}") from exc
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            _atomic_json(self.path.parent / "backups" / f"config_{stamp}.json", previous)
            for account in config["accounts"]:
                if account["id"] in creations:
                    self._create_workbook(account["workbook"])
            config["revision"] = previous["revision"] + 1
            _atomic_json(self.path, config)
            return config

    @staticmethod
    def _create_workbook(path):
        from openpyxl import Workbook
        path = Path(path)
        if path.exists():
            return
        if not path.parent.is_dir():
            raise ValueError("记录文件的文件夹不存在")
        descriptor, temporary = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
        os.close(descriptor)
        try:
            workbook = Workbook()
            workbook.active.append(["日期", "酒店名", "积分券"])
            workbook.save(temporary)
            workbook.close()
            try:
                # Windows rename fails if the target exists. POSIX rename would replace it.
                if os.name == "nt":
                    os.rename(temporary, path)
                else:
                    os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            Path(temporary).unlink(missing_ok=True)
