import os
import time
from pathlib import Path

from .config import ConfigStore, DEFAULT_NOTEBOOK
from .notebook_runner import CONFIG_ENV


def _runtime_store():
    config_path = os.environ.get(CONFIG_ENV)
    return ConfigStore(config_path) if config_path else ConfigStore()


class LiveTriggerWords:
    """只重载普通触发词。其他设置保存不覆盖微信指令的临时词条调整。"""

    def __init__(self, store=None):
        self.store = store or _runtime_store()
        self.next_check = 0
        self.stamp = None
        self.active_words = None
        self.last_error = None

    def refresh(self, current):
        now = time.monotonic()
        if now < self.next_check:
            return current
        self.next_check = now + 1
        try:
            stat = self.store.path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if stamp == self.stamp:
                return current
            config = self.store.read()
        except (OSError, ValueError) as exc:
            if self.last_error != str(exc):
                print(f"【触发词模板暂未更新】{exc}；继续使用当前词条")
                self.last_error = str(exc)
            return current
        self.last_error = None
        self.stamp = stamp
        active_id = config["active_trigger_template_id"]
        active_words = (active_id, tuple(config["listen_msg_list"]))
        if active_words == self.active_words:
            return current
        self.active_words = active_words
        name = next(item["name"] for item in config["trigger_templates"] if item["id"] == active_id)
        print(f"【普通触发词】已加载模板「{name}」共 {len(active_words[1])} 条")
        return list(active_words[1])


def load_notebook_config(account_type, notebook=DEFAULT_NOTEBOOK):
    """将管理台配置转换成监听单元格一直使用的 Account 对象。"""
    config = _runtime_store().bootstrap(notebook)
    account_type._id = 0
    account_type._file_list = []
    accounts, task_accounts = [], []
    for entry in config["accounts"]:
        if not entry["enabled"]:
            continue
        block = config["normal_block"] if entry["inherit_common_block"] else []
        account = account_type(
            name=entry["name"], card=entry["card"], phone=entry["phone"],
            level=entry["level"], block=list(dict.fromkeys([*block, *entry["block"]])), token=entry["token"],
        )
        account.workbook = Path(entry["workbook"])
        accounts.append(account)
    for entry in config["accounts"]:
        if entry["enabled"] and entry["task_keywords"]:
            task_accounts.append(account_type(name=entry["name"], card="", phone="", level=entry["level"],
                                              block=entry["task_keywords"], token=""))
    return config, accounts, task_accounts
