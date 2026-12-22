"""
告警判定逻辑
处理低置信度、用户请求、门店未匹配、工具异常和预订待核实等告警
"""
import re
from typing import Optional, Tuple

# 用户明确要求人工的关键词
_HUMAN_KEYWORDS = re.compile(r"转人工|找真人|人工客服|找客服|人工服务|转接客服")

# 告警类型常量
ALERT_LOW_CONFIDENCE = "low_confidence"
ALERT_USER_REQUEST = "user_request"
ALERT_TOOL_FAILURE = "tool_failure"
ALERT_BOOKING_DONE = "booking_done"

# 告警类型 -> 中文描述
ALERT_LABELS = {
    ALERT_LOW_CONFIDENCE: "意图置信度过低",
    ALERT_USER_REQUEST: "用户请求人工",
    ALERT_TOOL_FAILURE: "处理异常",
    "unknown_hotel": "门店未匹配",
    ALERT_BOOKING_DONE: "预订待人工核实",
}


def detect_user_request(user_msg: str) -> bool:
    """用户明确要求人工"""
    if not user_msg:
        return False
    return bool(_HUMAN_KEYWORDS.search(user_msg))


def detect_low_confidence(confidence: float, intent: str) -> bool:
    """意图置信度过低且 LLM 兜底仍不确定"""
    return confidence < 0.5 and intent == "常规咨询"


def detect_tool_failure(messages: list) -> bool:
    """连续 ≥2 次工具调用失败（ToolMessage 内容含 error/失败/异常）"""
    if not messages:
        return False
    consecutive_fail = 0
    # 从后往前扫连续的 ToolMessage
    for m in reversed(messages):
        mtype = getattr(m, "type", None)
        if mtype != "tool":
            break
        content = str(getattr(m, "content", "") or "")
        if any(k in content for k in ("error", "Error", "失败", "异常", "超时", "traceback")):
            consecutive_fail += 1
        else:
            break
    return consecutive_fail >= 2


def detect_booking_done(booking_status: str) -> bool:
    """预订完成或等待最终确认，需人工善后"""
    return booking_status == "pending_manual"


def detect_escalation(state: dict) -> Optional[Tuple[str, str]]:
    """
    综合判定是否需要人工介入。
    返回 (alert_type, reason) 或 None。
    优先级：用户请求 > 工具失败 > 置信度过低 > 预订完成
    """
    user_msg = state.get("user_msg", "")
    confidence = state.get("raw_confidence", state.get("confidence"))
    if confidence is None:
        confidence = 1.0
    intent = state.get("intent", "")
    booking_status = state.get("booking_status", "active")
    messages = state.get("messages", [])

    if detect_user_request(user_msg):
        return ALERT_USER_REQUEST, f"用户消息含人工请求关键词: {user_msg[:40]}"

    if detect_tool_failure(messages):
        return ALERT_TOOL_FAILURE, "连续工具调用失败 ≥2 次"

    if detect_low_confidence(confidence, intent):
        return ALERT_LOW_CONFIDENCE, f"意图置信度 {confidence:.2f} 过低且兜底不确定"

    if detect_booking_done(booking_status):
        return ALERT_BOOKING_DONE, f"预订状态 {booking_status}，需人工善后"

    return None
