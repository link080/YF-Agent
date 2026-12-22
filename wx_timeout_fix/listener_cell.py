# 替换“开始监听”整个单元格；先执行配置、函数定义和 cd_policy_cell.py。
import math
import re
import time
import traceback
from wxauto import WeChat


def send_number(chat, number):
    number = str(number)
    if not re.fullmatch(r"[0-9]+", number):
        raise ValueError("这里只接受数字回复")
    return safe_send_text(wx, msg=number, who=chat.who)


def notify(text):
    return safe_send_text(wx, msg=text, who=assistant)


# 保留 func() 所使用的 sleep() 和 flag，冷却期间仍处理助手指令。
flag = [True]
cooldown_until = 0.0


def sleep(duration):
    global cooldown_until
    duration = float(duration)
    if duration < 0 or not math.isfinite(duration):
        raise ValueError("冷却时长必须是有限的非负数")
    flag[0] = False
    cooldown_until = time.monotonic() + duration


def update_cooldown():
    if not flag[0] and time.monotonic() >= cooldown_until:
        flag[0] = True
        # 微信操作全部在主线程顺序执行。
        notify("睡 眠结束")


def add_listener(client, who):
    """单个窗口未就绪时保留失败信息，由主循环稍后重试。"""
    try:
        if who in client.listen:
            return True
        client.AddListenChat(who=who)
        if who not in client.listen:
            raise RuntimeError("窗口注册后未出现在监听列表中")
        return True
    except Exception:
        client.listen.pop(who, None)
        print(f"【监听注册失败】{who}，30 秒后重试")
        traceback.print_exc()
        return False


def retry_listeners():
    global next_listener_retry
    if not pending_listeners or time.monotonic() < next_listener_retry:
        return
    for who in pending_listeners[:]:
        if add_listener(wx, who):
            pending_listeners.remove(who)
            print(f"【监听恢复】{who}")
    next_listener_retry = time.monotonic() + 30


# CD 每次收到候选消息时重新读取计算，不把 CD 酒店追加到静态 block。
for index, acc in enumerate(accounts):
    print(f"{acc.name}: 静态屏蔽 {acc.block}，当前动态限制 {getBlock(index)}")
block_msg_list = getblock_msg_list()
print(f"屏蔽交集：{block_msg_list}")

if globals().get("WX_SEND_VERSION") != "2026.11.21.1" or not callable(globals().get("select_reply_accounts")):
    raise RuntimeError("请先从头执行文本发送和 CD 规则单元格，再启动监听")

wx = WeChat()
wx.listen = {}
print(f"微信已登录；文本发送版本 {WX_SEND_VERSION}")
# 先注册助手窗口，再发送每日通知，所有通知共用同一控件路径。
pending_listeners = []
for who in dict.fromkeys([assistant] + listen_list):
    if not add_listener(wx, who):
        pending_listeners.append(who)
next_listener_retry = time.monotonic() + 30
if pending_listeners:
    print(f"【待恢复监听】{pending_listeners}")
try:
    daily(wx)
except Exception:
    print("【每日通知失败】继续初始化监听")
    traceback.print_exc()

while True:
    retry_listeners()
    update_cooldown()
    try:
        msgs = wx.GetListenMessage()
    except Exception:
        print("【读取失败】稍后继续读取")
        traceback.print_exc()
        time.sleep(1)
        continue

    for chat, one_msgs in msgs.items():
        who = chat.who
        for msg in one_msgs:
            try:
                content, sender = msg.content, msg.sender
                print(f"【群聊：{who}】【发送者：{sender}】【消息：{content}】")
                if len(content) > 8 and flag[0] and sender in listen_members:
                    decision = select_reply_accounts(content)
                    for name, reasons in decision["blocked"]:
                        print(f"【跳过账号】{name}：{'；'.join(reasons)}")
                    if not decision["should_reply"]:
                        continue
                    use_acc, man_acc = decision["use_acc"], decision["man_acc"]

                    if "扣" in content:
                        match = re.search(r"扣\s*([0-9]+)", content)
                        if not match:
                            continue
                        number = match.group(1)
                    else:
                        number = "1"
                    if not send_number(chat, number):
                        # 失败不启动冷却，也不发成功通知。
                        continue
                    print(f"！！！已执行回复回车：{number}")
                    sleep(5 * 60)

                    details = []
                    if use_acc:
                        details.append(use_acc)
                    if man_acc != "任务：":
                        details.append(man_acc)
                    notify(f"{sender} 在 {who} : {content}。\n" + "\n".join(details))
                elif who == assistant and sender == "Self":
                    func(wx, content, time.time())
            except Exception:
                print(f"【处理失败】群聊 {who}；本条不重发，继续监听")
                traceback.print_exc()
    time.sleep(0.1)
