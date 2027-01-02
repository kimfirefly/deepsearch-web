#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DeepSearch 网页版 · 本地服务端
------------------------------------------------
只做三件事：
  1) 托管 static/ 下的前端
  2) 代理 POST /api/search  -> https://api.deepseek.com/v1/tools/search
  3) 代理 POST /api/fetch   -> https://api.deepseek.com/v1/tools/fetch

密钥：不复制、不主动落盘、不打印完整内容。
  优先级：环境变量 DEEPSEEK_API_KEY
       -> 用户目录下 .deepseek_key（单行文本，可选兜底）
       -> DSH 凭据库 .credentials.yaml 的 refs.DEEPSEEK_API_KEY
          （需显式加 --allow-dsh-credentials 才会读，默认不读）

只用标准库，Python 3.9+ 即可，无需 pip install。

启动：
    python server.py            # 默认 127.0.0.1:8765
    python server.py --port 8888
    python server.py --upstream-base http://127.0.0.1:9000
"""

import argparse
import http.client
import json
import os
import socket
import sys
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_UPSTREAM = "https://api.deepseek.com"
BASE_URL = DEFAULT_UPSTREAM
ENDPOINTS = {
    "search": BASE_URL + "/v1/tools/search",
    "fetch": BASE_URL + "/v1/tools/fetch",
}
STATIC_DIR = Path(__file__).resolve().parent / "static"
HTTP_TIMEOUT = 40

# 5 元 / 1000 次成功请求
PRICE_PER_REQUEST = 5.0 / 1000.0


def resolve_upstream_base(cli_value=None, env=None):
    env = os.environ if env is None else env
    raw = cli_value or env.get("DEEPSEARCH_UPSTREAM") or DEFAULT_UPSTREAM
    return raw.strip().rstrip("/") or DEFAULT_UPSTREAM


# ---------------------------------------------------------------- 密钥读取
def _clean(v):
    if v is None:
        return None
    v = v.strip().strip('"').strip("'")
    return v or None


def _from_dsh_credentials(dsh_home=None, user_home=None):
    """从 DSH 凭据库里取 refs.DEEPSEEK_API_KEY，只读，不回显。"""
    candidates = []
    if dsh_home:
        candidates.append(Path(dsh_home) / ".credentials.yaml")
    base_home = Path(user_home) if user_home is not None else Path.home()
    candidates.append(base_home / ".dsh" / ".credentials.yaml")
    seen = set()
    for p in candidates:
        if p in seen:
            continue
        seen.add(p)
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


def resolve_api_key(env=None, user_home=None, allow_dsh=False, dsh_home=None):
    """纯函数式密钥解析：env -> 用户目录 .deepseek_key -> DSH 凭据库（显式开启）。"""
    env = os.environ if env is None else env
    user_home = Path(user_home) if user_home is not None else (
        Path(env["USERPROFILE"]) if env.get("USERPROFILE") else Path.home()
    )
    key = _clean(env.get("DEEPSEEK_API_KEY"))
    if key:
        return key, "env:DEEPSEEK_API_KEY"
    f = user_home / ".deepseek_key"
    try:
        if f.is_file():
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            key = _clean(lines[0] if lines else "")
            if key:
                return key, "~/.deepseek_key"
    except OSError:
        pass
    if allow_dsh:
        key = _from_dsh_credentials(dsh_home=dsh_home, user_home=user_home)
        if key:
            return key, "dsh-credentials"
    return None, None


def load_api_key(allow_dsh=False):
    return resolve_api_key(allow_dsh=allow_dsh)


def mask(key):
    if not key:
        return "(none)"
    return key[:4] + "…" + ("%d chars" % len(key))


def redact(text, key):
    if text is None:
        return text
    s = str(text)
    if key:
        s = s.replace(key, "[REDACTED]")
    return s


# 密钥在 main() 里按命令行开关解析（默认不读 DSH 凭据库）
API_KEY, KEY_SOURCE = None, None
UPSTREAM_BASE = DEFAULT_UPSTREAM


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


def call_api(kind, payload, api_key=None, upstream_base=None, timeout=None):
    """返回 (http_status, body_dict, error_message)。任何错误信息都先脱敏。"""
    key = API_KEY if api_key is None else api_key
    base = (upstream_base or UPSTREAM_BASE or DEFAULT_UPSTREAM).rstrip("/")
    to = HTTP_TIMEOUT if timeout is None else timeout
    url = base + "/v1/tools/" + kind
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + (key or ""),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=to) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw or "{}")
            except ValueError:
                return 502, {}, redact("上游返回非 JSON 响应", key)
            if not isinstance(parsed, dict):
                return 502, {}, redact("上游返回的 JSON 不是对象", key)
            return resp.status, parsed, None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        msg = None
        try:
            body = json.loads(raw)
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    msg = err.get("message")
                msg = msg or body.get("message")
        except ValueError:
            pass
        msg = redact(msg, key) or ERROR_HINTS.get(e.code) or ("HTTP %s" % e.code)
        return e.code, {}, msg
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return 504, {}, "上游请求超时，请稍后重试"
        return 502, {}, redact("上游连接失败：%s" % reason, key)
    except (socket.timeout, TimeoutError):
        return 504, {}, "上游请求超时，请稍后重试"
    except (http.client.HTTPException, ConnectionError, OSError) as e:
        return 502, {}, redact("上游通信异常：%s" % e, key)
    except Exception as e:  # noqa: BLE001
        return 502, {}, redact("本地调用异常：%s" % e, key)


# ---------------------------------------------------------------- HTTP 服务
class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, api_key=None, key_source=None,
                 upstream_base=None, http_timeout=HTTP_TIMEOUT, static_dir=None):
        super().__init__(server_address, Handler)
        self.api_key = api_key
        self.key_source = key_source
        self.upstream_base = (upstream_base or DEFAULT_UPSTREAM).rstrip("/")
        self.http_timeout = http_timeout
        self.static_dir = Path(static_dir or STATIC_DIR).resolve()


class Handler(BaseHTTPRequestHandler):
    server_version = "DeepSearchLocal/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        # 只记方法与状态，不记查询内容；再兜底脱敏一次密钥
        msg = redact(fmt % args, getattr(self.server, "api_key", None))
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), msg))

    # ---------- 工具 ----------
    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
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
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length 不是整数")
        if n < 0 or n > 1024 * 1024:
            raise ValueError("Content-Length 不合法")
        if n == 0:
            raise ValueError("请求体为空")
        raw = self.rfile.read(n)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("请求体 JSON 必须是对象")
        return payload

    # ---------- 路由 ----------
    def do_GET(self):  # noqa: N802
        p = self.path.split("?", 1)[0]
        if p == "/api/health":
            key = self.server.api_key
            self._send_json({
                "ok": True,
                "hasKey": bool(key),
                "keySource": self.server.key_source,
                "keyMasked": mask(key),
                "pricePerRequest": PRICE_PER_REQUEST,
            })
            return
        if p.startswith("/api/"):
            self._send_json({"ok": False, "error": "未知接口"}, 404)
            return
        if "\x00" in p:
            self._send_json({"ok": False, "error": "非法路径"}, 403)
            return
        if p in ("/", "/index.html"):
            self._send_file(self.server.static_dir / "index.html")
            return
        rel = urllib.parse.unquote(p).lstrip("/\\")
        if "\x00" in rel:
            self._send_json({"ok": False, "error": "非法路径"}, 403)
            return
        root = self.server.static_dir
        try:
            target = (root / rel).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            self._send_json({"ok": False, "error": "非法路径"}, 403)
            return
        self._send_file(target)

    def do_POST(self):  # noqa: N802
        p = self.path.split("?", 1)[0]
        if p not in ("/api/search", "/api/fetch"):
            self._send_json({"ok": False, "error": "未知接口"}, 404)
            return
        if not self.server.api_key:
            self._send_json({"ok": False, "error":
                             "没有找到 DeepSeek API Key。请设环境变量 DEEPSEEK_API_KEY，"
                             "或写一行到 %USERPROFILE%\\.deepseek_key，再重启本服务。"
                             "（用 DSH 凭据库的话，请加 --allow-dsh-credentials 启动。）"}, 500)
            return
        try:
            payload = self._read_json()
        except Exception as e:  # noqa: BLE001
            self._send_json({"ok": False, "error": redact("请求体不是合法 JSON 对象：%s" % e, self.server.api_key)}, 400)
            return

        kind = "search" if p == "/api/search" else "fetch"
        t0 = time.time()

        if kind == "search":
            query = str(payload.get("query") or "").strip()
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
            url = str(payload.get("url") or "").strip()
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

        status, data, err = call_api(
            kind, body,
            api_key=self.server.api_key,
            upstream_base=self.server.upstream_base,
            timeout=self.server.http_timeout,
        )
        latency = int((time.time() - t0) * 1000)

        ok = status == 200
        billable = False
        if ok:
            if kind == "search":
                billable = bool(data.get("results"))
            else:
                billable = bool(data.get("content"))

        if ok:
            CACHE.put(ckey, data)

        out_status = 200 if ok else (status if status and 400 <= status <= 599 else 502)
        self._send_json({
            "ok": ok,
            "cached": False,
            "billable": billable,
            "latencyMs": latency,
            "status": out_status if not ok else status,
            "error": redact(err, self.server.api_key) if not ok else None,
            "data": data if ok else None,
            "pricePerRequest": PRICE_PER_REQUEST,
        }, out_status)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--upstream-base", default=None,
                    help="覆盖上游 API base URL（默认 https://api.deepseek.com，也可用 DEEPSEARCH_UPSTREAM）")
    ap.add_argument("--allow-dsh-credentials", action="store_true",
                    help="允许从 DSH 凭据库读取 DEEPSEEK_API_KEY（默认不读）")
    args = ap.parse_args()
    key, source = resolve_api_key(allow_dsh=args.allow_dsh_credentials)
    upstream = resolve_upstream_base(args.upstream_base)

    print("=" * 62)
    print(" DeepSearch 网页版 · 本地服务")
    print("=" * 62)
    print(" 密钥来源 : %s   %s" % (source or "未找到", mask(key)))
    if not key:
        print(" 提示：没有密钥，页面能开但搜索会报错。设置方法见 README。")
    print(" 地址     : http://%s:%d" % (args.host, args.port))
    print(" 上游     : %s" % upstream)
    print(" 计费口径 : 成功请求 5 元/千次（count 拉满 50 不额外计费）")
    print(" Ctrl+C 停止")
    print("=" * 62)

    srv = Server((args.host, args.port), api_key=key, key_source=source, upstream_base=upstream)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
