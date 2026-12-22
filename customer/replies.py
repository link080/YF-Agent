"""The model supplies wording. Only local, verified data fills the slots."""

import re
from collections import Counter
from dataclasses import dataclass

from customer import booking, checkpoints as cp, rates


_SLOT = re.compile(r"【[^【】\n]+】")
_UNSAFE = re.compile(
    r"[\d¥￥$元块折%{}<>【】\[\]#*]|[a-zA-Z]|"
    r"[零〇一二三四五六七八九十百千万两半]+\s*(?:天|晚|日|月|号|间|人|位|百|千|万)|"
    r"今天|明天|后天|今晚|明晚|周[一二三四五六日]|大床|双床|套房|含早|早餐|"
    r"支付|付款|下单|转账|退款|已订|订好|已预订|成功|锁房|留房|有房|无房|满房|保证|"
    r"已确认|已取消|已转|人工|加我|微信|银行卡|电话|验证码|截图确认|确认截图|"
    r"帮你订了|帮您订了|订好了|预订了|已为|无需核实|免单|免费|优惠|差价|定金|押金|"
    r"入住日期是|离店日期是|双人间|单人间|标间|宾馆|度假村|[\u4e00-\u9fff]{2,}大酒店"
)


@dataclass(frozen=True)
class Plan:
    goal: str
    slots: dict[str, str]
    options: tuple[str, ...] = ()

    layout: str = ""

    def instruction(self):
        if self.layout:
            return self.goal + "\n本轮只输出以下标记和标点，保留换行：\n" + self.layout
        return self.goal + "\n本轮必须各用一次的标记：" + ("、".join(self.slots) or "无")

    def render(self, text):
        if not isinstance(text, str):
            return cp.note(拒绝原因="返回格式错误")
        text = text.strip()
        if self.layout:
            if text.replace("\r\n", "\n") != self.layout:
                return cp.note(拒绝原因="报价格式不符")
            return rates.render(self.layout, self.slots)
        if not text or len(text) > 140 or Counter(_SLOT.findall(text)) != Counter(self.slots.keys()):
            return cp.note(拒绝原因="标记不完整或长度不符")
        plain = _SLOT.sub("", text)
        if _UNSAFE.search(plain) or not plain.strip(" ，。、？！?!") or not text.endswith(("?", "？")):
            return cp.note(拒绝原因="涉及受限内容或句式不符")
        if "【缺项】" in self.slots and re.search(r"对吗|对吧|是吗|没错吧|正确吗|确认|核对|是这样", plain):
            return cp.note(拒绝原因="缺项时重复核对")
        if re.search(r"【(入住|离店)】\s*\1|【报价】\s*元|【间数】\s*间|【人数】\s*人", text):
            return cp.note(拒绝原因="重复单位或标签")
        if "【入住】" in self.slots and "【离店】" in self.slots:
            if text.index("【入住】") > text.index("【离店】"):
                return cp.note(拒绝原因="日期顺序错误")
        if "【报价】" in self.slots and re.search(r"每晚|每间|一共|总价|合计|到手|实付|含税|起价", plain):
            return cp.note(拒绝原因="擅自解释价格")
        if "【报价】" not in self.slots and re.search(r"订单|预订|预定|订吗|订房吗|报价是", plain):
            return cp.note(拒绝原因="无报价时出现预订承诺")
        rendered = _SLOT.sub(lambda match: self.slots[match[0]], text)
        if self.options:
            rendered += "\n" + "\n".join(f"{i}. {v}" for i, v in enumerate(self.options, 1))
        return rendered


def plan_for(state):
    task = state.get("reply_task")
    info = state.get("screenshot") or state.get("key_info") or {}
    slots = {}
    if task == "quote" and booking.valid(state):
        template, slots = rates.layout(info, {info["room_type"]: state["quote"]})
        return Plan("房型已确定，直接报每晚均价和合计。", slots, layout=template)
    if task == "room_prices" and booking.valid_prices(state):
        template, slots = rates.layout(info, state["room_prices"])
        return Plan("房型未确定，逐行列出房价。", slots, layout=template)
    if task in ("review", "final", "clarify") or (task == "collect" and state.get("screenshot")):
        for key, label in booking.FIELDS.items():
            if not info.get(key):
                continue
            value = info[key]
            if key in ("check_in", "check_out"):
                value = label + value
            elif key in ("room_count", "guest_count"):
                value += "间" if key == "room_count" else "人"
            slots[f"【{label}】"] = value

    if task == "review":
        context = "刚收到订房截图" if state.get("has_image") else "客户刚补充或改了条件"
        if state.get("has_image") and state.get("user_msg"):
            context = "已合并本轮截图和文字条件"
        if state.get("intent") == "查询价格":
            context += "，客户在问价格，需要先核对条件再查价"
        return Plan(context + "。简短核对现在的条件，直接问对不对。不要要求回复指定词。", slots)
    if task == "clarify":
        return Plan("还不确定客户要改什么。简述原条件，问具体想改哪项。", slots)
    if task in ("unreadable", "collect"):
        if task == "unreadable":
            info = {}
        needed = [booking.FIELDS[k] for k in booking.REQUIRED if not info.get(k)]
        if not needed:
            return Plan("日期不符合要求，请客户重新核对【日期要求】。", {"【日期要求】": "入住和离店日期，住宿需为1到30晚"})
        slots["【缺项】"] = "、".join(needed)
        unclear = state.get("has_image") and not state.get("image_fields")
        return Plan(("图片没看清。" if unclear else "") + "只问【缺项】，可以简述已知条件，不要问已知信息对不对。", slots)
    if task == "choose" and state.get("choices"):
        label = "门店" if state["booking_status"] == "choose_hotel" else "房型"
        return Plan(f"请客户从下面的{label}中选一个，可回复序号。程序会附上列表。", {}, tuple(state["choices"]))
    if task == "expired":
        return Plan("上次价格已过期，问客户能否回复【重查】获取新价格。", {"【重查】": "“重新查价”"})
    if task == "final" and booking.valid(state):
        slots["【报价】"] = rates.summary(state["quote"])
        slots["【确认口令】"] = "“确认下单”"
        slots["【处理方式】"] = "由人工核实"
        return Plan("最后核对条件和报价，询问无误后能否回复【确认口令】，说明【处理方式】。", slots)
    return None
