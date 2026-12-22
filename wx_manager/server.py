import secrets
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request

from .config import ConfigConflict, ConfigStore, DEFAULT_NOTEBOOK
from .cooldown import search_cooldowns
from .install_notebook import LINK_MARKER
from .listener_control import ListenerControl


WEB_ASSET_VERSION = "20261125.2"
WEB_ASSET_TYPES = {
    "/static/manager.js": "application/javascript; charset=utf-8",
    "/static/manager.css": "text/css; charset=utf-8",
}


def create_app(store=None, notebook=DEFAULT_NOTEBOOK):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=256 * 1024, TRUSTED_HOSTS=["127.0.0.1", "localhost"])
    app.json.ensure_ascii = False
    store = store or ConfigStore()
    initial = store.bootstrap(notebook)
    listener = ListenerControl(Path(initial["source_notebook"]), store.path)
    app.extensions["wx_listener"] = listener
    save_token = secrets.token_urlsafe(24)

    def require_token():
        supplied = request.headers.get("X-WX-Manager-Token", "")
        if not secrets.compare_digest(supplied, save_token):
            abort(403)

    @app.after_request
    def local_headers(response):
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path == "/" or request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if request.path in WEB_ASSET_TYPES and response.status_code in (200, 206):
            # Windows 的文件类型关联可能给 .js 返回 text/plain，导致 nosniff 阻止执行。
            response.headers["Content-Type"] = WEB_ASSET_TYPES[request.path]
        return response

    @app.get("/")
    def index():
        return render_template("index.html", save_token=save_token, asset_version=WEB_ASSET_VERSION)

    @app.get("/health")
    def health():
        return jsonify(service="wx-manager")

    @app.get("/api/listener")
    def listener_status():
        return jsonify(listener.status())

    @app.post("/api/listener/<action>")
    def control_listener(action):
        require_token()
        if action == "start":
            return jsonify(listener.start())
        if action == "stop":
            return jsonify(listener.stop())
        return jsonify(error="未知的监听操作"), 404

    @app.get("/api/config")
    def get_config():
        config = store.public()
        path = Path(config["source_notebook"])
        try:
            config["notebook_linked"] = LINK_MARKER in path.read_text(encoding="utf-8")
        except OSError:
            config["notebook_linked"] = False
        return jsonify(config)

    @app.put("/api/config")
    def save_config():
        require_token()
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("config"), dict):
            return jsonify(error="配置格式错误"), 400
        create = payload.get("create_workbooks", [])
        if not isinstance(create, list) or any(not isinstance(account_id, str) for account_id in create):
            return jsonify(error="记录表设置无效"), 400
        updated = store.save(payload["config"], create)
        return jsonify(store.public(updated))

    @app.get("/api/cd")
    def find_cd():
        query = request.args.get("q", "")
        if len(query) > 180:
            return jsonify(error="酒店搜索最多支持 180 个字符"), 400
        return jsonify(search_cooldowns(store.read(), query, request.args.get("account", "")))

    @app.errorhandler(ConfigConflict)
    def conflict(error):
        return jsonify(error=str(error)), 409

    @app.errorhandler(ValueError)
    def invalid(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(OSError)
    def file_error(error):
        return jsonify(error=f"本地文件操作失败：{error}"), 500

    @app.errorhandler(403)
    def refresh_required(_):
        return jsonify(error="管理台会话已失效，请刷新页面后重试"), 403

    return app
