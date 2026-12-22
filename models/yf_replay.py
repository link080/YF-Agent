"""Exercise the actual BGE + Qwen LangGraph with synthetic messages and isolated quote tools."""

import asyncio
import json
import os
import time
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from customer.qwen_tasks import ANSWERS, RUN
from models.yf_data import norm


async def main():
    os.environ.update(
        CHAT_LOCAL_QWEN="1", CHAT_LLM_REPLIES="1", HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1"
    )
    from math import ceil
    from statistics import median

    import xianyu_graph as graph
    from customer import booking, local_qwen
    from customer.runtime import snapshot

    h = "厦门海景酒店"
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    end = (date.today() + timedelta(days=3)).isoformat()
    info = {"hotel_name": h, "check_in": tomorrow, "check_out": end, "room_type": "大床房"}

    def fake_quote(name, start, stop, hid):
        rooms = [{"房型名": "大床房", "价格": "¥389"}]
        return {
            "酒店ID": hid,
            "入住日期": start,
            "离店日期": stop,
            "房型": rooms,
            "逐晚房型": {day: rooms for day in (tomorrow, (date.today() + timedelta(days=2)).isoformat())},
        }

    times = []
    records = []
    folder = Path(os.getenv("CHAT_QWEN_RUN") or RUN)
    seen = {
        norm(json.loads(line)["payload"].get("本轮", ""))
        for line in (folder / "train.jsonl").read_text("utf8").splitlines()
    }

    async def send(text, previous=None, **extra):
        if text and norm(text) in seen:
            raise ValueError(f"Training text in replay: {text}")
        state = dict(snapshot(previous or {}), user_msg=text, **extra)
        begin = time.perf_counter()
        result = await graph.xianyu_graph.ainvoke(state)
        times.append(round(1000 * (time.perf_counter() - begin)))
        row = {
            "text": text,
            "ms": times[-1],
            "reply": result.get("response"),
            "source": result.get("reply_source"),
            "status": result.get("booking_status"),
            "intent": result.get("intent"),
            "info": result.get("key_info"),
        }
        records.append(row)
        print(row)
        return result

    await local_qwen.preload()
    await asyncio.to_thread(graph._predict, "房价多少")
    tasks = {}
    with (
        patch.object(graph, "ChatOpenAI", side_effect=AssertionError("Network model disabled")) as cloud,
        patch.object(booking, "_candidates", return_value=[{"酒店名": h, "酒店ID": "test"}]),
        patch.object(booking, "_query", side_effect=fake_quote),
    ):
        for topic, text in [
            ("议价", "能给我便宜点吗"),
            ("停车", "酒店有停车场吗"),
            ("早餐", "这个房型有早餐吗"),
            ("发票", "能开电子发票吗"),
            ("退改", "订单能免费取消吗"),
        ]:
            r = await send(text)
            tasks[topic] = r.get("response") in ANSWERS[topic]
        r = await send("我想订个大床房哈")
        tasks["预订补问"] = (
            r.get("booking_status") == "collecting"
            and "酒店" in r["response"]
            and "入住" in r["response"]
            and "收集" not in r["response"]
        )
        r = await send(
            h + "明晚住两晚", r, formatted_context="user: 我想订个大床房哈\nassistant: " + r["response"]
        )
        tasks["跨轮查价"] = r.get("booking_status") == "quoted" and r["key_info"] == info
        r = await send(h + "明晚住两晚大床房多少钱")
        tasks["单轮查价"] = (
            r.get("booking_status") == "quoted" and "778" in r["response"] and r["key_info"] == info
        )
        s = await send("好的", r)
        tasks["最终核对"] = s.get("booking_status") == "awaiting_final" and "确认下单" in s["response"]
        t = await send("确认下单", s)
        tasks["人工下单"] = t.get("booking_status") == "pending_manual" and t.get("response") == "-"
        r = await send("改成双床房", r)
        tasks["换房失效"] = not r.get("quote") and r.get("booking_status") == "choose_room"
        r = await send("", has_image=True, image_fields=info)
        tasks["截图核对"] = r.get("booking_status") == "review_image" and h in r["response"]
        r = await send("先不订了", r)
        tasks["取消"] = r.get("booking_status") == "cancelled"
        r = await send("能不能直接转人工客服呀")
        tasks["主动接管"] = r.get("booking_status") == "manual" and r.get("response") == "-"
        r = await send("不要查价了，我先考虑下", key_info=info)
        tasks["否定查价"] = not r.get("quote") and "元" not in r["response"]
        r = await send("酒店支持停车吗，顺便帮我查价", message_count=2)
        tasks["咨询与补问"] = "停车" in r["response"] and "入住" in r["response"]
        cloud.assert_not_called()
    summary = {
        "tasks": tasks,
        "completed": sum(tasks.values()),
        "total": len(tasks),
        "p50_ms": median(times),
        "p95_ms": sorted(times)[ceil(0.95 * len(times)) - 1],
        "accepted": sum(r["source"] == "local" for r in records),
        "fallback": sum(r["source"] == "fallback" for r in records),
    }
    print(summary)
    (folder / "replay.json").write_text(
        json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2), encoding="utf8"
    )
    if not all(tasks.values()):
        raise SystemExit("Review failed scenarios in replay.json")


if __name__ == "__main__":
    asyncio.run(main())
