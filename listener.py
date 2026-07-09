#!/usr/bin/env python3
"""listener.py — 可选组件：一键切回的 HTTP 按钮后端。

GET /?t=<token>[&dry=1] → 校验 token → 执行 switchback 命令 → 返回结果页。
适用场景：通知里放一个链接，手机上点一下即完成切回。
Claude Code 与 listener 同机时直接用默认命令；跨机部署把 switchback_command
改成 ssh 调用（见 config.example.json）。

安全提示：建议只监听 127.0.0.1 并由反向代理（nginx/caddy）暴露 HTTPS；
token 用 `python3 -c "import secrets; print(secrets.token_urlsafe(24))"` 生成。
"""
import html
import json
import pathlib
import secrets
import subprocess
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

CFG = json.loads((pathlib.Path(__file__).parent / "config.json").read_text(encoding="utf-8"))
L = CFG.get("listener") or {}
HOST = L.get("host", "127.0.0.1")
PORT = int(L.get("port", 8020))
TOKEN_FILE = L.get("token_file")
if not TOKEN_FILE:
    sys.exit("config missing listener.token_file")
TOKEN = pathlib.Path(TOKEN_FILE).expanduser().read_text().strip()
DEFAULT_CMD = [sys.executable, str(pathlib.Path(__file__).parent / "switchback.py"), "--json"]
BASE_CMD = L.get("switchback_command") or DEFAULT_CMD

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>switchback</title><style>
body{{font-family:-apple-system,sans-serif;background:#111;color:#eee;display:flex;
min-height:100vh;align-items:center;justify-content:center;margin:0;padding:24px}}
.card{{max-width:420px;background:#1c1c1e;border-radius:16px;padding:28px;line-height:1.7}}
h1{{font-size:1.3em;margin:0 0 12px}} .sub{{color:#999;font-size:.85em;white-space:pre-wrap}}
</style></head><body><div class="card"><h1>{title}</h1><p>{body}</p>
<p class="sub">{detail}</p></div></body></html>"""


def run_switchback(dry: bool) -> dict:
    cmd = list(BASE_CMD) + (["--dry-run"] if dry else ["--execute"])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout.strip() or "{}")
    except subprocess.TimeoutExpired:
        return {"status": "error", "detail": "switchback command timed out (60s)"}
    except json.JSONDecodeError:
        return {"status": "error", "detail": (r.stdout + r.stderr)[:300]}
    except Exception as e:
        return {"status": "error", "detail": str(e)[:300]}


def render(res: dict) -> str:
    s = res.get("status")
    if s == "switched":
        recycled = res.get("user_texts_recycled") or []
        extra = ""
        if recycled:
            extra = "\n以下用户消息随回退尾巴一并清除，请重发：\n· " + "\n· ".join(
                html.escape(t) for t in recycled)
        return PAGE.format(title="✅ 已切回",
            body=f"已清除 {res.get('imposter_count', '?')} 条回退消息（{html.escape(', '.join(res.get('imposter_models', [])))}），会话正在恢复。",
            detail=f"锚点 line {res.get('anchor_line')}；原文件已备份。" + extra)
    if s == "clean":
        return PAGE.format(title="🫧 无需处理",
            body="当前会话中没有回退消息——可能已处理过，或回退发生在其他会话。未做任何修改。",
            detail="重复访问此链接是安全的（幂等）。")
    if s == "dirty":
        return PAGE.format(title="🔍 检查结果（dry-run，未执行）",
            body=f"发现 {res.get('imposter_count')} 条回退消息（{html.escape(', '.join(res.get('imposter_models', [])))}）。",
            detail=json.dumps({k: v for k, v in res.items() if k != 'user_texts_recycled'}, ensure_ascii=False))
    if s == "no_anchor":
        return PAGE.format(title="⚠️ 未找到主力模型锚点",
            body="当前会话中没有主力模型的回复，自动截断会清空整个会话，已拒绝执行。请手动检查。",
            detail=html.escape(res.get("detail", "")))
    return PAGE.format(title="❌ 执行失败", body="切回未执行成功，会话未受影响，可稍后重试。",
                       detail=html.escape(str(res.get("detail", ""))[:400]))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        t = (q.get("t") or [""])[0]
        if not secrets.compare_digest(t, TOKEN):
            self.send_response(403); self.end_headers()
            self.wfile.write(b"forbidden"); return
        page = render(run_switchback(dry=bool(q.get("dry")))).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, fmt, *a):
        print(fmt % a)


if __name__ == "__main__":
    print(f"switchback listener on {HOST}:{PORT}")
    HTTPServer((HOST, PORT), Handler).serve_forever()
