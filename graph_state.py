"""Single turn graph input, output and transient fields."""

from typing import TypedDict


class XianyuState(TypedDict, total=False):
    user_msg: str
    message_count: int
    extra_answer: str
    item_desc: str
    context: list[dict]
    formatted_context: str
    intent: str
    confidence: float | None
    raw_intent: str
    raw_confidence: float
    bargain_count: int
    response: str
    reply_task: str
    reply_source: str
    booking_status: str
    key_info: dict[str, str]
    choices: list[str]
    room_prices: dict
    rates_expire: float
    quote: dict | None
    quote_requested: bool
    screenshot: dict | None
    has_image: bool
    image_fields: dict
    handoff: tuple[str, str]
    next_step: str
