"""
Flask 管理后台服务
作为后台线程运行在 main.py 同进程中，共享 EventBus 与 SQLite
"""

import os
import json
import time
import uuid
from datetime import datetime

from flask import Flask, request, jsonify, render_template, Response, redirect

from .event_bus import event_bus
from .db_admin import AdminDB
from .escalation import ALERT_LABELS


def create_app(live=None, db_path: str = "data/chat_history.db", *, simulation=None) -> Flask:
    """
    创建 Flask 应用
    Args:
        live: XianyuLive 实例，用于人工接管/释放操作（测试时可传 None）
        db_path: SQLite 路径
    """
    template_dir = os.path.join(os.path.dirname(__file__), "templates")
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    app = Flask(
        __name__,
        template_folder=template_dir,
        static_folder=static_dir,
    )
    admin_db = AdminDB(db_path=db_path)
    from customer.runtime import Sessions
    from customer.merge_settings import FIELDS, MergeSettings
    from context_manager import ChatContextManager

    ChatContextManager(db_path=db_path)
    sessions = Sessions(db_path)
    app.config["CHAT_SIMULATION"] = simulation is not None and live is None
    if app.config["CHAT_SIMULATION"]:
        @app.before_request
        def local_simulation():
            if (request.path.startswith("/api/simulation/") or request.endpoint in ("api_takeover", "api_release")) and (
                request.remote_addr not in ("127.0.0.1", "::1")
                or (request.method == "POST" and request.headers.get("X-Chat-Simulation") != "1")
            ):
                return jsonify(error="仅限本机模拟聊天"), 403

        @app.get("/simulation")
        def simulation_page():
            return render_template("simulation.html")

        @app.get("/api/simulation/state")
        @app.post("/api/simulation/new")
        def simulation_state():
            try:
                if request.method == "POST":
                    if not request.form.get("chat"):
                        return jsonify(error="缺少会话编号"), 400
                    state = simulation.dispatch("new", chat=request.form["chat"])
                else:
                    state = simulation.dispatch("state")
            except ValueError as exc:
                return jsonify(error=str(exc)), 409
            return jsonify(state), 200, {"Cache-Control": "no-store"}

        @app.post("/api/simulation/message")
        def simulate_message():
            from customer.screenshots import MAX_BYTES

            if not request.content_length or request.content_length > MAX_BYTES + 32768:
                return jsonify(error="消息为空或过大"), 413
            text = request.form.get("text", "").strip()
            file = request.files.get("image")
            image = None
            if file is not None:
                if file.mimetype not in ("image/png", "image/jpeg", "image/webp"):
                    return jsonify(error="请选择 PNG、JPG 或 WebP 截图"), 415
                image = file.read(MAX_BYTES + 1)
                if not image or len(image) > MAX_BYTES:
                    return jsonify(error="截图为空或超过 8 MiB"), 413
            if (not image and not text) or len(text) > 2000:
                return jsonify(error="请输入文字或选择截图，文字限 2000 字"), 400
            try:
                chat = request.form.get("chat")
                state = simulation(text, image, **({"chat": chat} if chat else {}))
            except ValueError as exc:
                return jsonify(error=str(exc)), 409
            return jsonify(accepted=True, has_image=image is not None,
                           state=state if isinstance(state, dict) else None), 202

    # 闲鱼聊天页 URL 模板，可通过环境变量配置
    chat_url_tpl = os.getenv(
        "XIANYU_CHAT_URL_TEMPLATE",
        "https://www.goofish.com/im?toUserId={user_id}&itemId={item_id}",
    )

    def build_chat_url(user_id: str, item_id: str) -> str:
        if app.config["CHAT_SIMULATION"]:
            return "/simulation"
        try:
            return chat_url_tpl.format(user_id=user_id, item_id=item_id)
        except Exception:
            return f"https://www.goofish.com/im?toUserId={user_id}&itemId={item_id}"

    def row_to_dict(row: dict) -> dict:
        """把 DB 行转成前端友好的 dict"""
        key_info = {}
        if row.get("key_info"):
            try:
                key_info = json.loads(row["key_info"])
            except Exception:
                key_info = {}
        state = json.loads(row.get("runtime") or "{}")
        return {
            "screenshot": state.get("screenshot"),
            "quote": state.get("quote"),
            "choices": state.get("choices", []),
            "chat_id": row.get("chat_id"),
            "user_id": row.get("user_id"),
            "user_name": row.get("user_name"),
            "item_id": row.get("item_id"),
            "intent": row.get("intent"),
            "confidence": row.get("confidence"),
            "booking_status": row.get("booking_status") or "active",
            "key_info": key_info,
            "bargain_count": row.get("bargain_count", 0),
            "needs_human": bool(row.get("needs_human")),
            "alert_type": row.get("alert_type"),
            "alert_reason": row.get("alert_reason"),
            "alert_label": ALERT_LABELS.get(row.get("alert_type") or "", ""),
            "is_manual": bool(row.get("is_manual")),
            "summary": row.get("summary"),
            "chat_url": build_chat_url(row.get("user_id") or "", row.get("item_id") or ""),
            "last_active": row.get("last_active"),
            "last_active_str": (
                datetime.fromtimestamp(row["last_active"]).strftime("%H:%M:%S")
                if row.get("last_active")
                else "-"
            ),
        }

    # ── 页面路由 ──────────────────────────────────────

    @app.route("/")
    def index():
        return redirect("/simulation" if app.config["CHAT_SIMULATION"] else "/dashboard")

    @app.route("/dashboard")
    def dashboard():
        owner = simulation if app.config["CHAT_SIMULATION"] else live
        current = getattr(getattr(owner, "inbox", None), "settings", None)
        if not isinstance(current, MergeSettings):
            current = MergeSettings.from_env()
        return render_template("dashboard.html", merge_fields=FIELDS, merge_values=current.values())

    @app.post("/api/settings/merge")
    def save_merge_settings():
        if request.remote_addr not in ("127.0.0.1", "::1") or request.headers.get("X-Chat-Settings") != "1":
            return jsonify(error="仅限本机管理看板修改设置。"), 403
        try:
            settings = MergeSettings.parse(request.form)
            settings.save()
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except OSError:
            return jsonify(error="无法写入项目 .env，请检查文件权限后重试。"), 500
        owner = simulation if app.config["CHAT_SIMULATION"] else live
        if getattr(owner, "inbox", None) is not None:
            owner.inbox.settings = settings
        return jsonify(settings=settings.values())

    @app.route("/conv/<chat_id>")
    def conversation(chat_id):
        return render_template("conversation.html", chat_id=chat_id)

    @app.get("/traces")
    def trace_page():
        return render_template("traces.html")

    @app.get("/api/traces")
    def traces():
        """Read diagnostics and the original messages without copying them into trace storage."""
        chat = request.args.get("chat", "")
        before = request.args.get("before", type=int)
        clauses, args = [], []
        if chat:
            clauses.append("t.chat_id=?")
            args.append(chat)
        if before is not None:
            if not 0 < before < 2**63:
                return jsonify(error="轮次编号无效"), 400
            clauses.append("t.id<?")
            args.append(before)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with sessions.db() as db:
            rows = db.execute(
                """SELECT t.*,m.content AS reply,f.rating,f.correction FROM reply_traces t
                   LEFT JOIN messages m ON m.id=t.reply_id AND m.chat_id=t.chat_id AND m.role='assistant'
                   LEFT JOIN reply_feedback f ON f.message_id=m.id AND f.chat_id=t.chat_id"""
                + where + " ORDER BY t.id DESC LIMIT 51", args
            ).fetchall()
            turns = []
            for row in rows[:50]:
                ids = json.loads(row["inputs"])
                messages = db.execute(
                    "SELECT content FROM messages WHERE chat_id=? AND role='user' AND id IN ("
                    + ",".join("?" for _ in ids) + ") ORDER BY id",
                    (row["chat_id"], *ids),
                ).fetchall() if ids else []
                turns.append({
                    **json.loads(row["payload"]),
                    **{k: row[k] for k in ("id", "chat_id", "started", "reply_id", "reply", "rating",
                                          "correction", "issue_node", "issue_note")},
                    "messages": [m["content"] for m in messages],
                })
        return jsonify(turns=turns, more=len(rows) > 50), 200, {"Cache-Control": "no-store"}

    @app.post("/api/traces/<int:trace_id>/issue")
    def trace_issue(trace_id):
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("node"), str):
            return jsonify(error="请选择本轮节点。"), 400
        note = data.get("note", "")
        if not isinstance(note, str) or len(note) > 500:
            return jsonify(error="备注限 500 字。"), 400
        node = data["node"]
        with sessions.db() as db:
            row = db.execute("SELECT payload FROM reply_traces WHERE id=?", (trace_id,)).fetchone()
            if not row:
                return jsonify(error="该轮记录已删除。"), 404
            if node and node not in {s["name"] for s in json.loads(row[0])["steps"]}:
                return jsonify(error="请选择实际经过的节点。"), 400
            db.execute("UPDATE reply_traces SET issue_node=?, issue_note=? WHERE id=?",
                       (node or None, note.strip() if node else None, trace_id))
        return jsonify(ok=True)

    # ── JSON API ─────────────────────────────────────

    @app.post("/api/screenshot/preview")
    def preview():
        from customer.screenshots import MAX_BYTES, read_image

        if request.remote_addr not in ("127.0.0.1", "::1"):
            return jsonify(error="仅支持本机预览"), 403
        if request.mimetype not in ("image/jpeg", "image/png", "image/webp"):
            return jsonify(error="请选择 JPG、PNG 或 WebP 截图"), 415
        if not request.content_length or request.content_length > MAX_BYTES:
            return jsonify(error="图片不能为空或超过 8 MB"), 413
        try:
            fields = read_image(request.get_data(cache=False))
        except Exception:
            return jsonify(error="请检查图片清晰度和 OCR 依赖"), 422
        return jsonify(fields=fields)

    @app.route("/api/conversations")
    def api_conversations():
        rows = admin_db.list_conversations()
        return jsonify({"conversations": [row_to_dict(r) for r in rows]})

    @app.route("/api/conversations/<chat_id>")
    def api_conversation_detail(chat_id):
        conv = admin_db.get_conversation(chat_id)
        if not conv:
            return jsonify({"error": "未找到会话"}), 404
        detail = row_to_dict(conv)
        with sessions.db() as db:
            detail["quotes"] = [
                dict(r) | {"payload": json.loads(r["payload"])}
                for r in db.execute(
                    "SELECT payload,status,expires FROM quotes WHERE chat_id=? ORDER BY created DESC LIMIT 10",
                    (chat_id,),
                )
            ]
        return jsonify({"conversation": detail})

    @app.post("/api/conversations/<chat_id>/feedback/<int:mid>")
    def feedback(chat_id, mid):
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("rating") not in ("good", "bad", "corrected"):
            return jsonify(error="评价无效"), 400
        correction = data.get("correction", "")
        if (
            not isinstance(correction, str)
            or len(correction) > 1000
            or (data["rating"] == "corrected" and not correction.strip())
        ):
            return jsonify(error="修正文本无效"), 400
        with sessions.db() as db:
            if not db.execute(
                "SELECT 1 FROM messages WHERE id=? AND chat_id=? AND role='assistant'", (mid, chat_id)
            ).fetchone():
                return jsonify(error="回复不存在"), 404
            db.execute(
                "INSERT OR REPLACE INTO reply_feedback VALUES (?,?,?,?,?)",
                (mid, chat_id, data["rating"], correction.strip(), time.time()),
            )
        return jsonify(ok=True)

    @app.route("/api/conversations/<chat_id>/history")
    def api_conversation_history(chat_id):
        """从主 messages 表读取全量对话历史"""
        import sqlite3

        conn = sqlite3.connect(db_path)
        try:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT m.id,m.role,m.content,m.timestamp,f.rating,f.correction FROM messages m "
                "LEFT JOIN reply_feedback f ON f.message_id=m.id WHERE m.chat_id=? ORDER BY m.id",
                (chat_id,),
            ).fetchall()
            history = [dict(r) for r in rows]
        finally:
            conn.close()
        return jsonify({"history": history})

    @app.route("/api/conversations/<chat_id>/summary", methods=["POST"])
    def api_conversation_summary(chat_id):
        """用 LLM 生成对话概括，缓存到 DB"""
        import sqlite3

        # 读取历史
        conn = sqlite3.connect(db_path)
        try:
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT role,content FROM (SELECT role,content,id FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT 100) ORDER BY id",
                (chat_id,),
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return jsonify({"error": "无对话记录"}), 400

        history_text = "\n".join(f"{'客户' if r[0] == 'user' else '客服'}: {r[1]}" for r in rows)

        # 读取当前状态用于概括
        conv = admin_db.get_conversation(chat_id) or {}
        key_info = {}
        if conv.get("key_info"):
            try:
                key_info = json.loads(conv["key_info"])
            except Exception:
                pass
        booking_status = conv.get("booking_status", "active")

        prompt = f"""请根据以下客服对话记录生成简明概括，便于介入的客服快速了解情况。

【预订状态】{booking_status}
【已知关键信息】{json.dumps(key_info, ensure_ascii=False) if key_info else "无"}

【对话记录】
{history_text}

要求：
1. 用 3-5 句话概括客户需求、已确认信息、当前进展
2. 指出下一步需要客服做什么
3. 不要罗列每句话，提炼关键信息
4. 不要加任何标题或 markdown 格式，纯文本输出"""

        try:
            from langchain_openai import ChatOpenAI
            from langchain_core.messages import HumanMessage

            model = ChatOpenAI(
                model=os.getenv("MODEL_NAME", "qwen-max"),
                openai_api_base=os.getenv(
                    "MODEL_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
                ),
                openai_api_key=os.getenv("API_KEY"),
                temperature=0.2,
                max_tokens=300,
            )
            resp = model.invoke([HumanMessage(content=prompt)])
            summary = (resp.content or "").strip()
            admin_db.upsert_conversation(chat_id, summary=summary)
            event_bus.publish({"type": "summary_updated", "chat_id": chat_id, "ts": time.time()})
            return jsonify({"summary": summary})
        except Exception as e:
            return jsonify({"error": f"生成失败: {e}"}), 500

    @app.route("/api/alerts")
    def api_alerts():
        chat_id = request.args.get("chat_id")
        unresolved = request.args.get("unresolved") == "1"
        return jsonify({"alerts": admin_db.list_alerts(chat_id, unresolved)})

    @app.route("/api/stats")
    def api_stats():
        stats = admin_db.stats()
        stats["active_queues"] = len(live.inbox.queues) if hasattr(live, "inbox") else 0
        stats["idle_minutes"] = sessions.idle / 60
        with sessions.db() as db:
            stats["quotes_today"] = db.execute(
                "SELECT count(*) FROM quotes WHERE date(created,'unixepoch','localtime')=date('now','localtime')"
            ).fetchone()[0]
            stats["pending"] = db.execute(
                "SELECT count(*) FROM conversation_status WHERE booking_status='pending_manual'"
            ).fetchone()[0]
            stats["feedback"] = db.execute("SELECT count(*) FROM reply_feedback").fetchone()[0]
        return jsonify(stats)

    # ── 操作接口 ─────────────────────────────────────

    @app.route("/api/conversations/<chat_id>/takeover", methods=["POST"])
    def api_takeover(chat_id):
        if app.config["CHAT_SIMULATION"]:
            simulation.dispatch("takeover", chat=chat_id)
        elif live is None:
            return jsonify({"error": "后台未连接到主进程"}), 500
        else:
            live.enter_manual_mode(chat_id)
        admin_db.log_action(chat_id, "takeover", detail="客服接管")
        event_bus.publish(
            {"type": "manual_change", "chat_id": chat_id, "is_manual": True, "ts": time.time()}
        )
        return jsonify({"ok": True, "mode": "manual"})

    @app.route("/api/conversations/<chat_id>/release", methods=["POST"])
    def api_release(chat_id):
        if app.config["CHAT_SIMULATION"]:
            simulation.dispatch("release", chat=chat_id)
        elif live is None:
            return jsonify({"error": "后台未连接到主进程"}), 500
        else:
            live.exit_manual_mode(chat_id)
        admin_db.log_action(chat_id, "release", detail="客服释放")
        event_bus.publish(
            {"type": "manual_change", "chat_id": chat_id, "is_manual": False, "ts": time.time()}
        )
        return jsonify({"ok": True, "mode": "auto"})

    @app.route("/api/alerts/<int:alert_id>/resolve", methods=["POST"])
    def api_resolve_alert(alert_id):
        operator = (request.get_json(silent=True) or {}).get("operator", "admin")
        admin_db.resolve_alert(alert_id, operator)
        return jsonify({"ok": True})

    @app.route("/api/conversations/<chat_id>/clear-alert", methods=["POST"])
    def api_clear_alert(chat_id):
        admin_db.clear_alert(chat_id)
        admin_db.log_action(chat_id, "clear_alert", detail="清除告警标记")
        event_bus.publish({"type": "alert_cleared", "chat_id": chat_id, "ts": time.time()})
        return jsonify({"ok": True})

    @app.route("/api/conversations/<chat_id>", methods=["DELETE"])
    def api_delete_conversation(chat_id):
        """删除对话记录"""
        admin_db.delete_conversation(chat_id)
        admin_db.log_action(chat_id, "delete", detail="管理员删除对话记录")
        event_bus.publish({"type": "conversation_deleted", "chat_id": chat_id, "ts": time.time()})
        return jsonify({"ok": True})

    # ── SSE 实时推送 ─────────────────────────────────

    @app.route("/sse")
    def sse():
        client_id = str(uuid.uuid4())
        q = event_bus.subscribe(client_id)

        def stream():
            try:
                # 先发一个心跳
                yield "event: ping\ndata: {}\n\n"
                while True:
                    try:
                        event = q.get(timeout=15)
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    except Exception:
                        # queue.Empty -> 发心跳保活
                        yield "event: ping\ndata: {}\n\n"
            finally:
                event_bus.unsubscribe(client_id)

        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/health")
    def health():
        return jsonify({"status": "ok", "live_connected": live is not None})

    return app


def run_admin(app: Flask, host: str = "0.0.0.0", port: int = 8080):
    """在后台线程中运行 Flask（werkzeug dev server）"""
    # 关闭 reloader 避免子进程
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)
