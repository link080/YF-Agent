"""运行 python hotel_price_app.py，打开 http://127.0.0.1:8081。"""
import argparse
import os
from pathlib import Path
from dotenv import load_dotenv


def main():
    load_dotenv(Path(__file__).resolve().parent / ".env")
    browsers = Path(__file__).resolve().parent / ".hotel-browsers"
    if browsers.exists():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    parser = argparse.ArgumentParser(description="独立酒店实时查价页")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    from hotel_price.server import create_app
    if args.open_browser:
        import threading
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{args.port}")).start()
    print(f"酒店实时查价：http://127.0.0.1:{args.port}")
    create_app().run(host="127.0.0.1", port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
