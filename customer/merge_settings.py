"""Shared message batching options for the launcher, dashboard and Inbox."""

import math
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from dotenv import set_key

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
_LOCK = threading.Lock()
FIELDS = (
    ("CHAT_MERGE_SECONDS", "文字后等待", "秒", 0, 120),
    ("CHAT_IMAGE_MERGE_SECONDS", "图片后等待", "秒", 0, 120),
    ("CHAT_MERGE_MAX_SECONDS", "整批最长等待", "秒", 0, 120),
    ("CHAT_MERGE_MAX_MESSAGES", "每批最多接收", "条", 1, 100),
)


@dataclass(frozen=True)
class MergeSettings:
    text: float = 3
    image: float = 5
    max_seconds: float = 10
    max_messages: int = 8

    def values(self):
        return dict(zip((f[0] for f in FIELDS), (self.text, self.image, self.max_seconds, self.max_messages)))

    @classmethod
    def parse(cls, data):
        values = []
        for key, label, unit, low, high in FIELDS:
            try:
                raw = str(data[key]).strip()
                number = int(raw) if unit == "条" else float(raw)
                if not math.isfinite(number) or not low <= number <= high:
                    raise ValueError
            except (KeyError, ValueError, TypeError, OverflowError):
                suffix = "，请填写整数" if unit == "条" else ""
                raise ValueError(f"{label}应为 {low} 到 {high} {unit}{suffix}。") from None
            values.append(number)
        return cls(*values)

    @classmethod
    def from_env(cls):
        with _LOCK:
            data = {k: os.getenv(k, default) for k, default in cls().values().items()}
        try:
            return cls.parse(data)
        except ValueError as exc:
            from loguru import logger
            logger.warning("消息合并配置无效，使用默认设置。{}", exc)
            return cls()

    def wait(self, has_image):
        if not self.text or self.max_messages == 1:
            return 0
        return min(self.image if has_image else self.text, self.max_seconds)

    def save(self):
        # Stage all four keys before replacing .env, so a failed write leaves the original intact.
        values = {k: str(v) for k, v in self.values().items()}
        with _LOCK:
            with tempfile.NamedTemporaryFile(dir=ENV_FILE.parent, delete=False) as tmp:
                staged = Path(tmp.name)
            try:
                if ENV_FILE.exists():
                    staged.write_bytes(ENV_FILE.read_bytes())
                for key, value in values.items():
                    set_key(str(staged), key, value, quote_mode="never")
                os.replace(staged, ENV_FILE)
                os.environ.update(values)
            finally:
                staged.unlink(missing_ok=True)
