import argparse
import json
import threading
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from werkzeug.serving import WSGIRequestHandler, make_server

from .config import ConfigStore, DEFAULT_CONFIG, DEFAULT_NOTEBOOK
from .server import create_app


class ManagerRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        if self.command == "GET" and self.path == "/api/listener" and str(code) == "200":
            return
        super().log_request(code, size)


def already_running(url):
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=1) as response:
            state = json.load(response)
            return isinstance(state, dict) and state.get("service") == "wx-manager"
    except (OSError, ValueError, urllib.error.URLError):
        return False


def open_manager_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"请在浏览器打开 {url}", flush=True)


def use_existing_manager(url, args):
    if args.open_browser:
        open_manager_browser(url)
    if args.listen:
        print("管理台已在运行，请在网页上点击「开始监听」。", flush=True)


def main():
    parser = argparse.ArgumentParser(description="本地微信监听管理台")
    parser.add_argument("--port", type=int, default=8082)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--listen", action="store_true", help="启动管理台的同时运行微信监听")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="使用其他配置文件")
    parser.add_argument("--notebook", type=Path, default=DEFAULT_NOTEBOOK, help="首次导入的 wx.ipynb")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    if (args.open_browser or args.listen) and already_running(url):
        use_existing_manager(url, args)
        return
    try:
        app = create_app(ConfigStore(args.config), args.notebook)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"管理台启动失败：{exc}\n")
    try:
        server = make_server("127.0.0.1", args.port, app, threaded=True, request_handler=ManagerRequestHandler)
    except SystemExit:
        # 快速双击时，另一进程可能在探测 /health 后抢先监听端口。
        if (args.open_browser or args.listen) and already_running(url):
            use_existing_manager(url, args)
            return
        raise
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"微信监听管理台 {url}（Ctrl+C 退出）", flush=True)
    listener = app.extensions["wx_listener"]
    # 微信的自动化控件仍在主线程运行，网页可在等待和监听期间响应。
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        if args.open_browser:
            threading.Thread(target=open_manager_browser, args=(url,), daemon=True).start()
        if args.listen:
            listener.start()
        while server_thread.is_alive():
            listener.run_next()
    except KeyboardInterrupt:
        pass
    finally:
        if server_thread.is_alive():
            server.shutdown()
            server_thread.join()
        server.server_close()


if __name__ == "__main__":
    main()
