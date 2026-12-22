"""
线程安全的事件总线
WebSocket 异步线程发布 -> Flask SSE 线程订阅
"""
import queue
import threading
from collections import defaultdict
from loguru import logger


class EventBus:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[queue.Queue]] = defaultdict(list)

    def publish(self, event: dict):
        """从任意线程调用，推送给所有订阅者。慢客户端丢消息。"""
        with self._lock:
            subs = [q for qlist in self._subscribers.values() for q in qlist]
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                logger.debug("SSE 订阅者队列已满，丢弃事件")

    def subscribe(self, client_id: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers[client_id].append(q)
        return q

    def unsubscribe(self, client_id: str):
        with self._lock:
            self._subscribers.pop(client_id, None)


# 全局单例
event_bus = EventBus()
