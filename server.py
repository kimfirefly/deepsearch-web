#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
DeepSearch 网页版 · 本地服务端
------------------------------------------------
只做三件事：
  1) 托管 static/ 下的前端
  2) 代理 POST /api/search  -> https://api.deepseek.com/v1/tools/search
  3) 代理 POST /api/fetch   -> https://api.deepseek.com/v1/tools/fetch

密钥：**不复制、不落盘、不打印**。
  优先级：环境变量 DEEPSEEK_API_KEY
       -> %USERPROFILE%\.deepseek_key（单行文本，可选兜底）
       -> DSH 凭据库 $DSH_HOME/.credentials.yaml 的 refs.DEEPSEEK_API_KEY
          （需显式加 --allow-dsh-credentials 才会读，默认不读）
       -> %USERPROFILE%\.deepseek_key（单行文本，可选）

只用标准库，Python 3.9+ 即可，无需 pip install。

启动：
    python server.py            # 默认 127.0.0.1:8765
    python server.py --port 8888
"""

import argparse
import json
import os
import sys
import time
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_URL = "https://api.deepseek.com"
ENDPOINTS = {
    "search": BASE_URL + "/v1/tools/search",
    "fetch": BASE_URL + "/v1/tools/fetch",
}
STATIC_DIR = Path(__file__).resolve().parent / "static"
HTTP_TIMEOUT = 40

# 5 元 / 1000 次成功请求
PRICE_PER_REQUEST = 5.0 / 1000.0


# ---------------------------------------------------------------- 密钥读取
def _clean(v):
    if v is None:
        return None
    v = v.strip().strip('"').strip("'")
    return v or None


def _from_dsh_credentials():
    """从 DSH 凭据库里取 refs.DEEPSEEK_API_KEY，只读，不回显。"""
    home = os.environ.get("DSH_HOME")
    candidates = []
    if home:
        candidates.append(Path(home) / ".credentials.yaml")
    candidates.append(Path.home() / ".dsh" / ".credentials.yaml")
    for p in candidates:
        try:
            if not p.is_file():
                continue
            in_refs = False
            for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if raw.strip() == "refs:":
                    in_refs = True
                    continue
                if in_refs:
                    if raw and not raw.startswith((" ", "\t")):
                        break  # refs 段结束
                    line = raw.strip()
                    if line.startswith("DEEPSEEK_API_KEY:"):
                        return _clean(line.split(":", 1)[1])
        except OSError:
            continue
    return None


def load_api_key(allow_dsh=False):
    """找密钥的顺序：env -> ~/.deepseek_key -> DSH 凭据库（后者需显式开启）。

    DSH 凭据库默认不读：公开版不应该在陌生机器上悄悄去翻 ~/.dsh/.credentials.yaml。
    """
    key = _clean(os.environ.get("DEEPSEEK_API_KEY"))
    if key:
        return key, "env:DEEPSEEK_API_KEY"
    f = Path.home() / ".deepseek_key"
    if f.is_file():
        key = _clean(f.read_text(encoding="utf-8", errors="replace").splitlines()[0] if f.stat().st_size else "")
        if key:
            return key, "~/.deepseek_key"
    if allow_dsh:
        key = _from_dsh_credentials()
        if key:
            return key, "dsh-credentials"
    return None, None


def mask(key):
    if not key:
        return "(none)"
    return key[:4] + "…" + ("%d chars" % len(key))


# 密钥在 main() 里按命令行开关解析（默认不读 DSH 凭据库）
API_KEY, KEY_SOURCE = None, None


# ---------------------------------------------------------------- 极简缓存
class TTLCache:
    """同样的 query 在 TTL 内直接复用上次结果，前端据此显示「缓存命中」。"""

    def __init__(self, ttl=600, max_items=300):
        self.ttl = ttl
        self.max_items = max_items
        self._d = {}
        self._lock = threading.Lock()

    def get(self, k):
        now = time.time()
        with self._lock:
            item = self._d.get(k)
            if not item:
                return None
            exp, payload = item
            if exp < now:
                self._d.pop(k, None)
                return None
            return payload

    def put(self, k, payload):
        with self._lock:
            if len(self._d) >= self.max_items:
                # 先清过期的，再不行就丢最早插入的一个
                now = time.time()
                for kk in [x for x, v in self._d.items() if v[0] < now]:
                    self._d.pop(kk, None)
                if len(self._d) >= self.max_items:
                    self._d.pop(next(iter(self._d)), None)
            self._d[k] = (time.time() + self.ttl, payload)


CACHE = TTLCache()

ERROR_HINTS = {
    400: "请求不合法（query 1~128 字符、count 1~50）",
    401: "API Key 缺失或无效",
    402: "账号余额不足，先充值",
    403: "该抓取请求被安全策略拒绝",
    404: "抓不到可用网页正文（站点拦截 / 无正文可提取）",
    408: "读取请求体超时，可重试",
    413: "请求体过大",
    429: "超过 QPS 限制（Search 100/s、Fetch 25/s），稍后重试",
    500: "服务端内部错误，可重试",
    504: "下游请求超时，可重试",
}


def call_api(kind, payload):
    """返回 (http_status, body_dict, error_message)"""
    req = urllib.request.Request(
        ENDPOINTS[kind],
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw or "{}"), None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw[:2000]}
        msg = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
        msg = msg or ERROR_HINTS.get(e.code) or ("HTTP %s" % e.code)
        return e.code, body, msg
    except urllib.error.URLError as e:
        return 0, {}, "网络不可达：%s" % getattr(e, "reason", e)
    except Exception as e:  # noqa: BLE001
        return 0, {}, "本地调用异常：%s" % e


# ---------------------------------------------------------------- HTTP 服务
class Handler(BaseHTTPRequestHandler):
    server_version = "DeepSearchLocal/1.0"
    protocol_version = "HTTP/1.1"

    # 默认日志会打完整路径（含 query），这里只记方法与状态，不记查询内容
    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------- 工具 ----------
    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: Path):
        if not path.is_file():
            self._send_json({"ok": False, "error": "未找到资源"}, 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(path.suffix.lower(), "application/octet-stream")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    # ---------- 路由 ----------
    def do_GET(self):  # noqa: N802
        p = self.path.split("?")[0]
        if p == "/api/health":
            self._send_json({
                "ok": True,
                "hasKey": bool(API_KEY),
                "keySource": KEY_SOURCE,
                "keyMasked": mask(API_KEY),
                "pricePerRequest": PRICE_PER_REQUEST,
            })
            return
        if p in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html")
            return
        rel = p.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() in target.parents or target.parent == STATIC_DIR.resolve():
            self._send_file(target)
        else:
            self._send_json({"ok": False, "error": "非法路径"}, 403)

    def do_POST(self):  # noqa: N802
        p = self.path.split("?")[0]
        if p not in ("/api/search", "/api/fetch"):
            self._send_json({"ok": False, "error": "未知接口"}, 404)
            return
        if not API_KEY:
            self._send_json({"ok": False, "error":
                             "没有找到 DeepSeek API Key。请设环境变量 DEEPSEEK_API_KEY，"
                             "或写一行到 %USERPROFILE%\\.deepseek_key，再重启本服务。"
                             "（用 DSH 凭据库的话，请加 --allow-dsh-credentials 启动。）"}, 500)
            return
        try:
            payload = self._read_json()
        except Exception as e:  # noqa: BLE001
            self._send_json({"ok": False, "error": "请求体不是合法 JSON：%s" % e}, 400)
            return

        kind = "search" if p == "/api/search" else "fetch"
        t0 = time.time()

        if kind == "search":
            query = (payload.get("query") or "").strip()
            if not query:
                self._send_json({"ok": False, "error": "query 不能为空"}, 400)
                return
            try:
                count = int(payload.get("count") or 10)
            except Exception:  # noqa: BLE001
                count = 10
            count = max(1, min(50, count))
            body = {
                "query": query[:128],
                "count": count,
                "need_content": bool(payload.get("need_content")),
            }
            if payload.get("ori_question"):
                body["ori_question"] = str(payload["ori_question"])[:128]
            if payload.get("localization"):
                body["localization"] = str(payload["localization"])

            ckey = ("s", body["query"], body["count"], body["need_content"],
                    body.get("ori_question", ""), body.get("localization", ""))
        else:
            url = (payload.get("url") or "").strip()
            if not url:
                self._send_json({"ok": False, "error": "url 不能为空"}, 400)
                return
            body = {"url": url}
            ckey = ("f", url)

        hit = CACHE.get(ckey)
        if hit is not None:
            self._send_json({
                "ok": True,
                "cached": True,
                "latencyMs": int((time.time() - t0) * 1000),
                "data": hit,
                "pricePerRequest": PRICE_PER_REQUEST,
            })
            return

        status, data, err = call_api(kind, body)
        latency = int((time.time() - t0) * 1000)

        ok = status == 200
        # 「只有返回 200 且产生结果才计费」——按官方口径判断
        billable = False
        if ok:
            if kind == "search":
                billable = bool(data.get("results"))
            else:
                billable = bool(data.get("content"))

        if ok:
            CACHE.put(ckey, data)

        self._send_json({
            "ok": ok,
            "cached": False,
            "billable": billable,
            "latencyMs": latency,
            "status": status,
            "error": err if not ok else None,
            "data": data if ok else None,
            "pricePerRequest": PRICE_PER_REQUEST,
        }, 200 if ok else (status or 502))


def main():
    global API_KEY, KEY_SOURCE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--allow-dsh-credentials", action="store_true",
                    help="允许从 DSH 凭据库读取 DEEPSEEK_API_KEY（默认不读）")
    args = ap.parse_args()
    API_KEY, KEY_SOURCE = load_api_key(allow_dsh=args.allow_dsh_credentials)

    print("=" * 62)
    print(" DeepSearch 网页版 · 本地服务")
    print("=" * 62)
    print(" 密钥来源 : %s   %s" % (KEY_SOURCE or "未找到", mask(API_KEY)))
    if not API_KEY:
        print(" ⚠ 没有密钥，页面能开但搜索会报错。设置方法见 README。")
    print(" 地址     : http://%s:%d" % (args.host, args.port))
    print(" 计费口径 : 成功请求 5 元/千次（count 拉满 50 不额外计费）")
    print(" Ctrl+C 停止")
    print("=" * 62)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
