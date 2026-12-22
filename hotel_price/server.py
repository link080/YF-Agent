"""与闲鱼及管理后台解耦的 Flask 入口。"""
from flask import Flask, jsonify, render_template, request
from loguru import logger

from .service import query
from .jobs import QueryJobs


def create_app(job_manager=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
    app.json.ensure_ascii = False
    jobs = job_manager or QueryJobs()
    app.extensions["hotel_query_jobs"] = jobs

    @app.before_request
    def limit_json_size():
        if request.method == "POST" and request.path in ("/api/query", "/api/jobs") and (request.content_length or 0) > 16 * 1024:
            return jsonify(error="请求过大，请缩短消息后重试。"), 413

    @app.post("/api/screenshot/preview")
    def screenshot_preview():
        # 与自动客服共用本地 OCR 和字段提取，不保存图片，也不把截图里的价格当实时报价。
        if request.mimetype not in ("image/png", "image/jpeg", "image/webp"):
            return jsonify(error="请选择 PNG、JPG 或 WebP 截图"), 415
        data = request.get_data(cache=False)
        if not data or len(data) > 8 * 1024 * 1024:
            return jsonify(error="截图不能为空或超过 8 MB"), 413
        try:
            from customer.screenshots import read_image
            recognized = read_image(data)
        except ImportError:
            return jsonify(error="截图识别依赖未安装，请使用“启动酒店查价.bat”复用客服环境，或在 Python 3.10–3.12 环境安装 requirements-hotel.txt。"), 503
        except Exception as exc:
            logger.warning("酒店截图识别失败: {}", type(exc).__name__)
            return jsonify(error="截图识别失败，请使用清晰的 PNG、JPG 或 WebP 图片（不超过 1600 万像素）。"), 422
        fields = {key: value for key, value in recognized.items()
                  if key in ("hotel_name", "room_type", "check_in", "check_out") and isinstance(value, str)}
        return jsonify(fields=fields, reply=("已识别截图，请核对条件后提交查询。" if fields else
            "未识别到唯一的酒店、房型或日期，请使用更清晰的截图，或手动补充条件。")), 200, {"Cache-Control": "no-store"}

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.post("/api/query")
    def api_query():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="请提交 JSON 对象"), 400
        try:
            return jsonify(query(payload))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            logger.exception("独立酒店查价失败")
            return jsonify(error="查询暂时失败，请稍后重试；详细原因已记录在服务日志中。"), 500

    @app.get("/health")
    def health():
        return jsonify(status="ok", service="hotel-price")

    @app.post("/api/jobs")
    def submit_job():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="请提交 JSON 对象"), 400
        try:
            return jsonify(jobs.submit(payload)), 202
        except OverflowError as exc:
            return jsonify(error=str(exc)), 429

    @app.get("/api/jobs")
    def poll_jobs():
        ids = [key for key in request.args.get("ids", "").split(",") if key]
        if len(ids) > 50 or any(len(key) != 32 or any(c not in "0123456789abcdef" for c in key) for key in ids):
            return jsonify(error="每次最多获取 50 条有效任务状态"), 400
        return jsonify(jobs=jobs.snapshots(ids), workers=jobs.workers)

    @app.errorhandler(413)
    def too_large(error):
        return jsonify(error="请求过大，请缩短消息后重试。"), 413

    return app
