# 酒店 CD 与账号可用性：两种触发方式共用这一套判断。
import datetime
import pandas as pd

HOTEL_CD_DAYS = 30


def _cd_today(today=None):
    if today is None:
        return pd.Timestamp.now(tz="Asia/Shanghai").date()
    return pd.Timestamp(today).date()


def isFull(row, today=None):
    """沿用原规则：记录日期起满 30 个自然日可用，未来记录不算已满。"""
    recorded = pd.to_datetime(row.get("日期"), errors="coerce")
    full = not pd.isna(recorded) and (
        _cd_today(today) - recorded.date()
    ).days >= HOTEL_CD_DAYS
    row["是否满月"] = "是" if full else "否"
    return full


def _cd_dynamic_rules(index, today=None):
    """动态限制单独计算，不写进 acc.block，避免过期 CD 永久残留。"""
    account, sheet = accounts[index], df[index]
    missing = {"日期", "酒店名"} - set(sheet.columns)
    if missing:
        raise ValueError(f"{account.name} 的 Excel 缺少列：{sorted(missing)}")
    rules = []
    tier_words = ["金卡"] if account.level == "铂金" else ["铂金", "2000", "12倍"]
    rules.extend((word, f"等级限制：{word}") for word in tier_words)
    today = _cd_today(today)
    for _, row in sheet.iterrows():
        value = row["酒店名"]
        if pd.isna(value) or not str(value).strip():
            continue
        # 保持原表格约定：同一个单元格中的多个酒店以空白分隔。
        hotels = str(value).split()
        recorded = pd.to_datetime(row["日期"], errors="coerce")
        if pd.isna(recorded):
            reason = "日期无效，需人工核对"
        else:
            recorded = recorded.date()
            available_on = recorded + datetime.timedelta(days=HOTEL_CD_DAYS)
            if today >= available_on:
                continue
            reason = (
                f"酒店 CD 未满：记录 {recorded}，"
                f"{available_on} 起可用，还需 {(available_on - today).days} 天"
            )
        rules.extend((hotel, reason) for hotel in hotels)
    return rules


def getBlock(index, today=None):
    return list(dict.fromkeys(word for word, _ in _cd_dynamic_rules(index, today)))


def available_accounts(content, today=None, refresh=True):
    """统一过滤静态屏蔽、等级限制和酒店 CD；按姓名/当前列表顺序对应账号。"""
    if refresh:
        updateDF()
    if len(df) != len(accounts):
        raise ValueError("账号与 Excel 表数量不一致，跳过回复以免使用错误账号")
    available, blocked = [], []
    for index, account in enumerate(accounts):
        rules = [(word, f"屏蔽词：{word}") for word in account.block if word]
        rules += _cd_dynamic_rules(index, today)
        reasons = list(dict.fromkeys(
            f"{word}：{reason}" for word, reason in rules if word in content
        ))
        if reasons:
            blocked.append((account.name, reasons))
        else:
            available.append((index, account))
    return available, blocked


def _cd_account_text(entries):
    return "\n".join(f"{index}:\t{account.name}" for index, account in entries)


def _cd_task_names(content):
    return {
        account.name for account in accdata
        if any(word and word in content for word in account.block)
    }


def whichAccount(content):
    available, _ = available_accounts(content)
    return _cd_account_text(available)


def whichMan(content):
    wanted = _cd_task_names(content)
    if not wanted:
        return "任务："
    available, _ = available_accounts(content)
    return "任务：" + _cd_account_text(
        [(index, account) for index, account in available if account.name in wanted]
    )


def select_reply_accounts(content, today=None, refresh=True):
    """关键词分支和定向酒店分支都必须有通过 CD 检查的对应账号。"""
    keyword_hit = any(word and word in content for word in listen_msg_list)
    wanted = _cd_task_names(content)
    if not keyword_hit and not wanted:
        return {"should_reply": False, "use_acc": "", "man_acc": "任务：", "blocked": []}
    available, blocked = available_accounts(content, today=today, refresh=refresh)
    tasks = [(index, acc) for index, acc in available if acc.name in wanted]
    return {
        "should_reply": bool((keyword_hit and available) or tasks),
        "use_acc": _cd_account_text(available) if keyword_hit else "",
        "man_acc": "任务：" + _cd_account_text(tasks),
        "blocked": [(name, reasons) for name, reasons in blocked if keyword_hit or name in wanted],
    }
