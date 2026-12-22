"""
管理后台数据访问层
操作 conversation_status / alerts / admin_actions 表
复用主 chat_history.db，保证与主进程共享同一份数据
"""
import sqlite3
import json
import time
from datetime import datetime
from typing import Optional
from loguru import logger


class AdminDB:
    def __init__(self, db_path: str = "data/chat_history.db"):
        self.db_path = db_path

    def _conn(self):
        return sqlite3.connect(self.db_path)

    # ── 对话状态 ──────────────────────────────────────

    def upsert_conversation(
        self,
        chat_id: str,
        user_id: Optional[str] = None,
        user_name: Optional[str] = None,
        item_id: Optional[str] = None,
        intent: Optional[str] = None,
        confidence: Optional[float] = None,
        booking_status: Optional[str] = None,
        key_info: Optional[dict] = None,
        bargain_count: Optional[int] = None,
        needs_human: Optional[bool] = None,
        alert_type: Optional[str] = None,
        alert_reason: Optional[str] = None,
        is_manual: Optional[bool] = None,
        summary: Optional[str] = None,
    ):
        """更新或插入对话状态。None 字段不更新。"""
        fields = {
            "user_id": user_id,
            "user_name": user_name,
            "item_id": item_id,
            "intent": intent,
            "confidence": confidence,
            "booking_status": booking_status,
            "key_info": json.dumps(key_info, ensure_ascii=False) if key_info is not None else None,
            "bargain_count": bargain_count,
            "needs_human": 1 if needs_human else (0 if needs_human is False else None),
            "alert_type": alert_type,
            "alert_reason": alert_reason,
            "is_manual": 1 if is_manual else (0 if is_manual is False else None),
            "summary": summary,
            "last_active": time.time(),
            "updated_at": datetime.now().isoformat(),
        }
        # 过滤 None
        sets = {k: v for k, v in fields.items() if v is not None}
        if not sets:
            return

        cols = list(sets.keys())
        placeholders = ", ".join([f"{c} = ?" for c in cols])
        values = [sets[c] for c in cols]

        conn = self._conn()
        try:
            cursor = conn.cursor()
            # 先 upsert 保证行存在
            cursor.execute(
                "INSERT OR IGNORE INTO conversation_status (chat_id, last_active, created_at) "
                "VALUES (?, ?, ?)",
                (chat_id, time.time(), datetime.now().isoformat()),
            )
            cursor.execute(
                f"UPDATE conversation_status SET {placeholders} WHERE chat_id = ?",
                (*values, chat_id),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"upsert_conversation 失败: {e}")
            conn.rollback()
        finally:
            conn.close()

    def get_conversation(self, chat_id: str) -> Optional[dict]:
        conn = self._conn()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM conversation_status WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_conversations(self, only_needs_human: bool = False) -> list:
        conn = self._conn()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if only_needs_human:
                rows = cursor.execute(
                    "SELECT * FROM conversation_status WHERE needs_human = 1 "
                    "ORDER BY last_active DESC"
                ).fetchall()
            else:
                rows = cursor.execute(
                    "SELECT * FROM conversation_status ORDER BY last_active DESC LIMIT 200"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def clear_alert(self, chat_id: str):
        """客服处理后清除待人工标记"""
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE conversation_status SET needs_human = 0, alert_type = NULL, "
                "alert_reason = NULL, updated_at = ? WHERE chat_id = ?",
                (datetime.now().isoformat(), chat_id),
            )
            conn.commit()
        finally:
            conn.close()

    # ── 告警记录 ──────────────────────────────────────

    def add_alert(self, chat_id: str, alert_type: str, reason: str, detail: str = ""):
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO alerts (chat_id, alert_type, reason, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, alert_type, reason, detail, datetime.now().isoformat()),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"add_alert 失败: {e}")
        finally:
            conn.close()

    def list_alerts(self, chat_id: Optional[str] = None, unresolved_only: bool = False) -> list:
        conn = self._conn()
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            sql = "SELECT * FROM alerts"
            clauses, params = [], []
            if chat_id:
                clauses.append("chat_id = ?")
                params.append(chat_id)
            if unresolved_only:
                clauses.append("resolved_at IS NULL")
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY created_at DESC LIMIT 100"
            rows = cursor.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def resolve_alert(self, alert_id: int, operator: str = "admin"):
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE alerts SET resolved_at = ?, resolved_by = ? WHERE id = ?",
                (datetime.now().isoformat(), operator, alert_id),
            )
            conn.commit()
        finally:
            conn.close()

    # ── 管理员操作审计 ─────────────────────────────────

    def log_action(self, chat_id: str, action: str, operator: str = "admin", detail: str = ""):
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO admin_actions (chat_id, action, operator, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, action, operator, detail, datetime.now().isoformat()),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"log_action 失败: {e}")
        finally:
            conn.close()

    def delete_conversation(self, chat_id: str):
        """删除对话记录及其相关告警和操作日志"""
        conn = self._conn()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM quotes WHERE chat_id=?", (chat_id,))
            cursor.execute("DELETE FROM reply_feedback WHERE chat_id=?", (chat_id,))
            cursor.execute("DELETE FROM reply_traces WHERE chat_id=?", (chat_id,))
            cursor.execute("DELETE FROM conversation_status WHERE chat_id = ?", (chat_id,))
            cursor.execute("DELETE FROM alerts WHERE chat_id = ?", (chat_id,))
            cursor.execute("DELETE FROM admin_actions WHERE chat_id = ?", (chat_id,))
            conn.commit()
            logger.info(f"已删除会话记录: {chat_id}")
        except Exception as e:
            logger.error(f"删除会话失败: {e}")
            conn.rollback()
        finally:
            conn.close()

    # ── 统计 ─────────────────────────────────────────

    def stats(self) -> dict:
        conn = self._conn()
        try:
            cursor = conn.cursor()
            total = cursor.execute(
                "SELECT COUNT(*) FROM conversation_status"
            ).fetchone()[0]
            needs_human = cursor.execute(
                "SELECT COUNT(*) FROM conversation_status WHERE needs_human = 1"
            ).fetchone()[0]
            manual = cursor.execute(
                "SELECT COUNT(*) FROM conversation_status WHERE is_manual = 1"
            ).fetchone()[0]
            unresolved_alerts = cursor.execute(
                "SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL"
            ).fetchone()[0]
            return {
                "total_conversations": total,
                "needs_human": needs_human,
                "manual_mode": manual,
                "unresolved_alerts": unresolved_alerts,
            }
        finally:
            conn.close()
