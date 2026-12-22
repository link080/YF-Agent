#!/usr/bin/env python3
"""
闲鱼客服后台启动器
默认打开配置页面。--live 在已有配置时直接运行正式客服。
"""
import os
import sys
import time
import json
import threading
import socket
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import unquote_plus
from dotenv import load_dotenv, set_key
from jinja2 import Environment, FileSystemLoader
from customer.merge_settings import FIELDS, MergeSettings
from customer import local_qwen

# ── 配置页面 HTML（动态注入当前值） ─────────────────────

def _build_config_html() -> str:
    """构造配置页面，预填 .env 中的当前值"""
    load_dotenv()
    templates = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "admin", "templates")),
                            autoescape=True)
    merge_form = templates.get_template("merge_fields.html").render(
        merge_fields=FIELDS, merge_values=MergeSettings.from_env().values()
    )
    vals = {
        "API_KEY": os.getenv("API_KEY", ""),
        "COOKIES_STR": os.getenv("COOKIES_STR", ""),
        "MODEL_NAME": os.getenv("MODEL_NAME", "qwen-max"),
        "MODEL_BASE_URL": os.getenv("MODEL_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    }
    # 屏蔽敏感信息（只显示末尾）
    api_key_display = vals["API_KEY"]
    if len(api_key_display) > 8:
        api_key_display = api_key_display[:4] + "****" + api_key_display[-4:]

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>闲鱼客服后台 - 配置</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family: -apple-system, "Microsoft YaHei", sans-serif; background: #f0f2f5; display: flex; min-height: 100vh; align-items: center; justify-content: center; padding: 20px; }}
.card {{ background: #fff; border-radius: 12px; padding: 28px; width: min(100%,620px); box-shadow: 0 4px 24px rgba(0,0,0,.08); }}
fieldset {{ border:0; border-top:1px solid #d9dfe6; margin-top:20px; min-width:0; }}
legend {{ padding-right:10px; font-weight:600; }}
.merge-fields {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr)); gap:0 14px; }}
.merge-fields input {{ margin-top:5px; }}
.merge-help {{ font-size:13px; line-height:1.6; color:#555e6d; margin-top:6px; }}
h2 {{ font-size: 22px; margin-bottom: 2px; }}
.sub {{ color: #888; font-size: 13px; margin-bottom: 20px; }}
label {{ display: block; font-size: 13px; font-weight: 600; margin-top: 16px; margin-bottom: 4px; color: #333; }}
input, textarea {{ width: 100%; padding: 10px 14px; border: 1px solid #d9d9d9; border-radius: 6px; font-size: 14px; transition: border .2s; background: #fafafa; }}
input:focus, textarea:focus {{ outline: none; border-color: #4096ff; box-shadow: 0 0 0 2px rgba(64,150,255,.15); background: #fff; }}
textarea {{ min-height: 72px; font-family: "Consolas", monospace; font-size: 12px; resize: vertical; }}
.hint {{ font-size: 12px; color: #999; margin-top: 4px; }}
.actions {{ display: flex; gap: 10px; margin-top: 24px; }}
.btn {{ flex: 1; padding: 12px; color: #fff; border: none; border-radius: 6px; font-size: 15px; cursor: pointer; text-align: center; }}
.btn-primary {{ background: #4096ff; }}
.btn-primary:hover {{ background: #1677ff; }}
.btn-skip {{ background: #e8e8e8; color: #555; }}
.btn-skip:hover {{ background: #d9d9d9; }}
.msg {{ margin-top: 14px; padding: 12px; border-radius: 6px; display: none; text-align: center; font-size: 14px; }}
.msg.ok {{ background: #f6ffed; color: #389e0d; border: 1px solid #b7eb8f; }}
.msg.err {{ background: #fff2f0; color: #cf1322; border: 1px solid #ffa39e; }}
.spinner {{ display: inline-block; width: 14px; height: 14px; border: 2px solid #4096ff; border-top-color: transparent; border-radius: 50%; animation: spin .8s linear infinite; margin-right: 8px; vertical-align: middle; }}
@keyframes spin {{ to {{ transform: rotate(360deg); }} }}
</style>
</head>
<body>
<div class="card" id="app">
  <h2>🐟 闲鱼客服后台</h2>
  <div class="sub">配置参数，修改后点击"保存并启动"</div>
  <form id="configForm">
    <label>API_KEY {"（本地 Qwen 模式无需填写）" if local_qwen.enabled() else "*"}</label>
    <input name="API_KEY" {"" if local_qwen.enabled() else "required"} value="{vals['API_KEY']}" placeholder="sk-... 模型平台密钥">
    <div class="hint">当前: {api_key_display}</div>

    <label>COOKIES_STR <span style="color:#e74c3c">*</span></label>
    <textarea name="COOKIES_STR" required placeholder="unb=xxx; _m_h5_tk=xxx; cookie2=xxx; ...">{vals['COOKIES_STR']}</textarea>
    <div class="hint">留空则使用已有配置 | F12 → Network → 复制 Cookie 字符串</div>

    <label>MODEL_NAME</label>
    <input name="MODEL_NAME" value="{vals['MODEL_NAME']}" placeholder="qwen-max / glm-4 / deepseek-chat">
    <div class="hint">LLM 模型名称</div>

    <label>MODEL_BASE_URL</label>
    <input name="MODEL_BASE_URL" value="{vals['MODEL_BASE_URL']}" placeholder="API 接口地址">
    <div class="hint">兼容 OpenAI 格式的接口地址</div>

    <fieldset>
      <legend>消息合并设置</legend>
      {merge_form}
    </fieldset>
    <div class="actions">
      <button class="btn btn-primary" type="submit">💾 保存并启动</button>
      <button class="btn btn-skip" type="button" id="skipBtn">⏩ 跳过，直接启动</button>
    </div>
  </form>
  <div class="msg" id="statusMsg"></div>
</div>
<script>
document.getElementById("configForm").onsubmit = async function(e) {{
  e.preventDefault();
  const btns = this.querySelectorAll(".btn");
  const msg = document.getElementById("statusMsg");
  btns.forEach(b => b.disabled = true);
  document.querySelector(".btn-primary").textContent = "⏳ 正在保存...";
  msg.className = "msg"; msg.style.display = "none";

  const formData = new FormData(this);
  try {{
    const r = await fetch("/save", {{ method: "POST", body: new URLSearchParams(formData) }});
    if (r.ok) {{
      msg.className = "msg ok"; msg.style.display = "block";
      msg.innerHTML = '<span class="spinner"></span> ✅ 配置已保存，正在启动...';
      setTimeout(() => window.location.href = "/done", 1000);
    }} else {{
      const text = await r.text();
      throw new Error(text || "保存失败");
    }}
  }} catch(e) {{
    msg.className = "msg err"; msg.style.display = "block";
    msg.textContent = "❌ " + e.message;
    btns.forEach(b => b.disabled = false);
    document.querySelector(".btn-primary").textContent = "💾 保存并启动";
  }}
}};
document.getElementById("skipBtn").onclick = () => window.location.href = "/skip";
</script>
</body></html>"""


# ── HTTP 配置服务器 ──────────────────────────────────────

_config_done = threading.Event()


class ConfigHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            html = _build_config_html()
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
        elif self.path in ("/done", "/skip"):
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<html><body><p style='font-size:18px;text-align:center;margin-top:100px;'>启动中...</p></body></html>".encode("utf-8"))
            _config_done.set()
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path != "/save":
            self.send_response(404)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length).decode("utf-8")
            params = {}
            for pair in raw.split("&"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    params[k] = unquote_plus(v)

            for key in ("API_KEY", "COOKIES_STR"):
                if key == "API_KEY" and local_qwen.enabled():
                    continue
                if not params.get(key):
                    self.send_response(400)
                    self.send_header("Content-type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(f"缺少必填项: {key}".encode("utf-8"))
                    return

            if any(key in params for key, *_ in FIELDS):
                try:
                    settings = MergeSettings.parse(params)
                except ValueError as exc:
                    self.send_response(400)
                    self.send_header("Content-type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(str(exc).encode("utf-8"))
                    return
                settings.save()

            for key in ("API_KEY", "COOKIES_STR", "MODEL_NAME", "MODEL_BASE_URL"):
                val = params.get(key, "").strip()
                if val:
                    os.environ[key] = val
                    set_key(".env", key, val)

            self.send_response(200)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")
        except Exception as e:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(str(e).encode("utf-8"))

    def log_message(self, format, *args):
        pass


# ── 主流程 ────────────────────────────────────────────────

def configured():
    api_key = os.getenv("API_KEY", "").strip()
    cookies = os.getenv("COOKIES_STR", "").split("; ")
    return bool((local_qwen.enabled() or api_key and api_key != "默认使用通义千问,apikey通过百炼模型平台获取")
                and any(c.startswith("unb=") and c[4:].strip() for c in cookies))


def main(direct=False):
    print("=" * 50)
    print("  🐟 闲鱼智能客服后台  v1.0")
    print("=" * 50)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(script_dir)
    load_dotenv()

    if not direct or not configured():
        with HTTPServer(("127.0.0.1", 5001), ConfigHandler) as server:
            url = "http://127.0.0.1:5001"
            print(f"  请检查并保存配置 {url}")
            webbrowser.open(url)
            while not _config_done.is_set():
                server.handle_request()
        if not configured():
            raise ValueError("请配置 API_KEY 和含 unb 字段的闲鱼 Cookie。")

    print("  正在启动正式客服，将连接闲鱼并自动回复真实客户。")
    _start_main()


def _start_main():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    port = int(os.getenv("ADMIN_PORT", "8080"))
    url = f"http://127.0.0.1:{port}/dashboard"
    # 在加载模型期间保留端口，避免连续双击启动两份客服。
    with socket.socket() as guard:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            guard.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"端口 {port} 已占用，请检查已有客服进程。本次未连接闲鱼。") from exc
        from main import XianyuLive
        if local_qwen.enabled():
            local_qwen.engine()

    cookies_str = os.getenv("COOKIES_STR", "")
    live = XianyuLive(cookies_str)

    def _open_admin():
        time.sleep(3)
        try:
            print(f"  📂 管理后台: {url}")
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_open_admin, daemon=True).start()

    import asyncio
    asyncio.run(live.main())


if __name__ == "__main__":
    try:
        main(direct=sys.argv[1:] == ["--live"])
    except KeyboardInterrupt:
        print("\n\n  已停止")
    except Exception as e:
        print(f"\n  ❌ 启动失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
