"""
网页与终端多轮对话测试
使用与客服相同的单轮图与 SQLite 快照
"""

import os
import sys
import io
import asyncio
import logging
import re
import tempfile
import threading
import webbrowser
from collections import deque
from datetime import datetime
from uuid import uuid4
from pathlib import Path
from dotenv import load_dotenv
from loguru import logger

from xianyu_graph import xianyu_graph
from admin.escalation import detect_user_request
from customer import checkpoints as cp
from customer.runtime import Inbox, Sessions, Incoming, image_input, record_batch
from customer import booking, screenshots, local_qwen
from context_manager import ChatContextManager


def setup_logger(level: str = "DEBUG"):
    """配置日志输出"""
    logger.remove()
    logger.add(
        sys.stderr,
        level=level,
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | <level>{message}</level>",
    )


def load_config():
    """加载环境变量配置"""
    if os.path.exists(".env"):
        load_dotenv()
        logger.info("已加载 .env 配置")

    if not local_qwen.enabled() and not os.getenv("API_KEY"):
        logger.warning("未配置 API_KEY，仍可使用看板的本地截图预览")


def print_banner():
    """打印欢迎信息"""
    print("=" * 60)
    print("  闲鱼智能客服 Agent - 终端对话测试 (LangGraph 持久化)")
    print("=" * 60)
    print("测试模式不连接闲鱼。对话可能调用在线模型和真实查价。")
    print("双击桌面的模拟测试快捷方式，可在浏览器直接聊天。")
    print("终端可拖入文件，或输入 /paste 加空格和文字发送剪贴板截图。")
    print("终端直接按 Ctrl+V 只能输入文本。/reset 重置对话 | /quit 退出")
    print("-" * 60)


def split_input(line):
    raw = line.removeprefix("/image ").strip()
    match = re.fullmatch(r"""["']?(.+?\.(?:png|jpe?g|webp))(?:["']\s*|\s+|$)(.*)""", raw, re.I)
    if match:
        return Path(match[1]), match[2] or ""
    return None, line


def read_screenshot(path):
    if isinstance(path, bytes):
        return screenshots.read_image(path)
    with Path(path).open("rb") as file:
        return screenshots.read_image(file.read(screenshots.MAX_BYTES + 1))


def clipboard_image():
    """Read only on an explicit /paste request. Ignore clipboard text and file lists."""
    from PIL import Image, ImageGrab

    image = ImageGrab.grabclipboard()
    if not isinstance(image, Image.Image):
        raise ValueError("剪贴板中没有截图，请重新截图或拖入图片文件。")
    with image, io.BytesIO() as buf:
        if image.width * image.height > 16_000_000:
            raise ValueError("截图过大，请裁剪后再试。")
        image.save(buf, format="PNG")
        if buf.tell() > screenshots.MAX_BYTES:
            raise ValueError("截图超过 8 MiB，请裁剪后再试。")
        return buf.getvalue()


def submit(inbox, msg, text, image):
    inbox.push(Incoming(
        msg.chat, msg.sender, msg.name, msg.item, text, image, None,
        detect_user_request(text) or booking.cancelled(text),
    ))
    if image is not None:
        print("\n[已接收图片] 正在等待合并消息…")


async def run_chat(folder, open_browser=False):
    """异步对话主循环"""
    setup_logger("INFO")
    load_config()
    if local_qwen.enabled():
        logger.info("正在加载本地 Qwen。模型推理不使用云端，查价仍可能联网。")
        await local_qwen.preload()

    db_path = os.path.join(folder, "test_chat_history.db")
    os.environ["HOTEL_RESULT_DIR"] = folder
    context_manager = ChatContextManager(max_history=100, db_path=db_path)

    chat_id = "test_chat_001"
    user_id = "test_user_001"
    item_id = "test_item_001"
    sessions = Sessions(db_path)
    msg = Incoming(chat_id, user_id, "测试客户", item_id, "", None, None)
    from admin.server import create_app
    from werkzeug.serving import make_server

    if "--cli" in sys.argv:
        await conversation(make_inbox(context_manager, sessions, msg), sessions, msg)
        return
    simulation = BrowserChat(context_manager, sessions)
    admin_app = create_app(live=None, db_path=db_path, simulation=simulation)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    port = int(os.getenv("CHAT_TEST_PORT", "8083"))
    server = make_server("127.0.0.1", port, admin_app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/simulation"
    print(f"模拟聊天 {url}\n请在网页里聊天。关闭本窗口即可停止测试服务。")
    if open_browser:
        webbrowser.open(url)
    try:
        await asyncio.Event().wait()
    finally:
        server.shutdown()
        server.server_close()
        await simulation.stop()


class BrowserChat:
    """Keep browser events on the Inbox loop. Images never enter the event history."""

    def __init__(self, history, sessions):
        self.history = history
        self.sessions = sessions
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self._new_chat()

    def _new_chat(self):
        self.chat = "test_" + uuid4().hex[:12]
        self.msg = Incoming(self.chat, "test_user_001", "模拟买家", "test_item_001", "", None, None)
        self.events = deque(maxlen=200)
        self.sequence = 0
        self.details = {}
        self.phase = ""
        self.inbox = make_inbox(self.history, self.sessions, self.msg, self)

    def append(self, role, text, image=False):
        self.sequence += 1
        self.events.append(dict(id=self.sequence, role=role, text=text, image=image,
                                time=datetime.now().strftime("%H:%M")))

    def snapshot(self):
        busy = bool(self.inbox.queues)
        settings = self.inbox.settings
        return dict(chat=self.chat, messages=list(self.events), details=dict(self.details),
                    window=settings.wait(False), image_window=settings.wait(True),
                    max_seconds=settings.max_seconds, max_messages=settings.max_messages,
                    phase=(self.phase or "合并消息中") if busy and not self.details.get("handoff") else "")

    async def stop(self):
        tasks = list(self.inbox.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _dispatch(self, action, **kwargs):
        async with self.lock:
            return await self._handle(action, **kwargs)

    async def _handle(self, action, text="", image=None, chat=None):
        if action in ("takeover", "release"):
            manual = action == "takeover"
            self.sessions.manual(chat, manual)
            if chat == self.chat:
                self.phase = ""
                if manual:
                    self.details.update(stage="manual", handoff="客服主动接管", source="silent")
                else:
                    self.details = {}
            return
        if chat and chat != self.chat:
            raise ValueError("会话已更新，请刷新页面后重试。")
        if action == "new":
            await self.stop()
            self._new_chat()
        elif action == "send":
            submit(self.inbox, self.msg, text, image)
            self.append("user", text, image is not None)
        return self.snapshot()

    def dispatch(self, action, **kwargs):
        """Only called from Werkzeug request threads."""
        future = asyncio.run_coroutine_threadsafe(self._dispatch(action, **kwargs), self.loop)
        try:
            return future.result(timeout=5)
        except TimeoutError:
            future.cancel()
            raise ValueError("测试服务忙，请刷新页面查看消息是否送达。") from None

    def __call__(self, text, image, **kwargs):
        return self.dispatch("send", text=text, image=image, **kwargs)


def make_inbox(context_manager, sessions, msg, browser=None):
    chat_id, item_id = msg.chat, msg.item
    slots = asyncio.Semaphore(1)

    async def process(batch, trace):
        with cp.step("加载会话") as detail:
            manual = sessions.manual(chat_id)
            revision, floor, saved = sessions.begin(batch[-1])
            context = context_manager.get_context_by_chat(chat_id, after_id=floor)
            record_batch(context_manager, batch)
            trace.data["before"] = cp.fields(saved.get("screenshot") or saved.get("key_info"))
            detail["历史条数"] = len(context)
        if manual:
            trace.outcome = "人工处理中"
            return

        async def generate(text):
            if browser:
                browser.phase = "正在识别截图" if any(m.image is not None for m in batch) else "正在输入"
            image = await image_input(batch, text, read_screenshot, slots)
            payload = dict(
                saved, **image, user_msg=text, message_count=len(batch), item_desc="", context=context,
                formatted_context="\n".join(
                    f"{m['role']}: {m['content']}" for m in context if m["role"] in ("user", "assistant")
                ),
            )
            if browser:
                browser.phase = "正在输入"
                if image["has_image"]:
                    browser.details["ocr"] = image["image_fields"]
            elif image["has_image"]:
                print("[图片识别] " + (booking.describe(image["image_fields"]) or "未识别出订房条件"))
            if (
                not image["has_image"] and not saved.get("screenshot")
                and not (saved.get("key_info") or {}).get("hotel_name")
                and re.match(r"^(?:请问|帮我查下)?(?:这家|这个酒店|这间酒店|图中|图上|截图里)", text)
                and not booking.guard(payload)
            ):
                with cp.step("流程判断", 结果="缺少截图或酒店全名") as detail:
                    result = booking.reset("collecting", response="我还没收到这家酒店的截图或全名，请发一下。")
            else:
                async def notify_wait(_):
                    if browser:
                        browser.phase = "正在查价"

                try:
                    result = await asyncio.wait_for(xianyu_graph.ainvoke(
                        payload, config={"configurable": {"notify_wait": notify_wait}}
                    ), timeout=120)
                except Exception as exc:
                    logger.error("模拟客服处理失败 {}", type(exc).__name__)
                    result = booking.handoff(saved, "tool_failure", "客服处理异常或超时")
            return result

        result = await inbox.resolve(
            batch, context_manager, trace, generate, lambda: sessions.valid(chat_id, revision)
        )
        if not result:
            return
        if not sessions.commit(chat_id, revision, result):
            return
        handoff = result.get("handoff")
        bot_reply = "-" if handoff else result.get("response", "-")
        if browser:
            browser.details.update(
                fields=result.get("screenshot") or result.get("key_info") or {},
                stage=result.get("booking_status"), intent=result.get("intent"),
                source="silent" if handoff else result.get("reply_source"),
                handoff=handoff[1] if handoff else None, task=result.get("reply_task"), batch=len(batch),
            )
        if bot_reply != "-":
            if not browser and result.get("reply_task"):
                print("[回复措辞] " + {"local":"本地 Qwen", "model":"模型生成", "direct":"直接回复"}.get(result.get("reply_source"), "备用文案"))
            with cp.step("记录模拟回复"):
                cp.sent(context_manager.add_message_by_chat(chat_id, "seller", item_id, "assistant", bot_reply))
            if browser:
                browser.append("assistant", bot_reply)
            else:
                print(f"\n客服: {bot_reply}")

    async def respond(batch):
        start = asyncio.get_running_loop().time()
        was_manual = browser and browser.details.get("handoff")
        try:
            with cp.turn(sessions, batch, "模拟") as trace, booking.quote_scope():
                await process(batch, trace)
        except Exception:
            if browser:
                browser.append("notice", "这一轮处理失败，请检查模型配置或稍后再试。")
            raise
        finally:
            if browser and not (was_manual and browser.details.get("handoff")):
                browser.phase = ""
                browser.details["elapsed"] = round(asyncio.get_running_loop().time() - start, 2)

    inbox = Inbox(respond)
    return inbox


async def conversation(inbox, sessions, msg):
    print_banner()
    loop = asyncio.get_running_loop()
    settings = inbox.settings
    print(f"文字后等 {settings.wait(False):g} 秒，图片后等 {settings.wait(True):g} 秒，"
          f"每批最多 {settings.max_seconds:g} 秒或 {settings.max_messages} 条。图片路径后可加空格和文字。")
    while True:
        try:
            line = await loop.run_in_executor(None, lambda: input("你: ").strip())
        except (EOFError, KeyboardInterrupt):
            line = "/quit"
        if not line:
            continue
        if line.lower() in ("/quit", "/exit", "/reset"):
            await asyncio.gather(*inbox.tasks)
            if line.lower() != "/reset":
                break
            sessions.manual(msg.chat, False)
            print("[系统] 已清空当前业务上下文")
            continue
        if line == "/paste" or line.startswith("/paste "):
            try:
                image = await asyncio.to_thread(clipboard_image)
            except (ValueError, OSError) as exc:
                print(f"未发送。{exc}")
                continue
            submit(inbox, msg, line[6:].strip(), image)
            continue
        path, text = split_input(line)
        if path is not None and not path.is_file():
            print("找不到截图，请拖入本机的 PNG、JPEG 或 WebP 文件。")
            continue
        submit(inbox, msg, text, str(path) if path is not None else None)


def main():
    with tempfile.TemporaryDirectory(prefix="yellowfish-chat-") as folder:
        asyncio.run(run_chat(folder, open_browser="--open-browser" in sys.argv))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("模拟测试已结束。")
