# SPDX-License-Identifier: GPL-3.0-or-later
"""实时预览服务：标准库 HTTP + SSE，不引入第三方依赖。

路由：
    GET  /              预览页
    GET  /scene.svg     当前版本的 SVG
    GET  /state         版本、stale、提示
    GET  /events        SSE：每次版本变化推一条
    POST /ops           应用一条增量 op
    POST /export        走完整管线导出并校验
"""

from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..spec import SpecError
from .ops import OpError
from .session import LiveSession

PAGE_PATH = Path(__file__).with_name("page.html")


class LiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OSDA-Live/0.1"

    # ---------------- 基础响应 ----------------

    def _send(self, status: int, body: bytes, content_type: str,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args: Any) -> None:
        import os

        if os.environ.get("OSDA_LIVE_DEBUG"):
            super().log_message(fmt, *args)

    @property
    def session(self) -> LiveSession:
        return self.server.session  # type: ignore[attr-defined]

    # ---------------- GET ----------------

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._send(200, PAGE_PATH.read_bytes(),
                           "text/html; charset=utf-8")
            elif path == "/scene.svg":
                rev, data, report = self.session.svg()
                ok = "1" if report.get("ok") else "0"
                self._send(200, data, "image/svg+xml; charset=utf-8",
                           {"X-OSDA-Rev": str(rev), "X-OSDA-Ok": ok})
            elif path == "/state":
                self._json(200, self.session.state())
            elif path == "/events":
                self._stream()
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._json(404, {"ok": False, "error": f"未知路径: {path}"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._json(500, {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"})

    def _stream(self) -> None:
        inbox: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=64)

        def push(event: dict[str, Any]) -> None:
            try:
                inbox.put_nowait(event)
            except queue.Full:
                try:
                    inbox.get_nowait()
                except queue.Empty:
                    pass
                inbox.put_nowait(event)

        unsubscribe = self.session.subscribe(push)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 500\n\n")
            self._sse({"rev": self.session.rev, "changed": ["*"],
                       "stale": self.session.stale,
                       "notes": self.session.notes, "ok": True})
            while True:
                try:
                    event = inbox.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self._sse(event)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            unsubscribe()

    def _sse(self, event: dict[str, Any]) -> None:
        data = json.dumps(event, ensure_ascii=False)
        self.wfile.write(f"event: revision\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    # ---------------- POST ----------------

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/ops":
                self._post_ops()
            elif path == "/export":
                self._post_export()
            else:
                self._json(404, {"ok": False, "error": f"未知路径: {path}"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OpError, SpecError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._json(500, {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"})

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise OpError("请求体为空")
        if length > 8 * 1024 * 1024:
            raise OpError("请求体超过 8 MB")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OpError(f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise OpError("请求体必须是 JSON 对象")
        return payload

    def _post_ops(self) -> None:
        event = self.session.apply(self._body())
        self._json(200, event)

    def _post_export(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        raw = query.get("formats", [""])[0]
        formats = tuple(f.strip() for f in raw.split(",") if f.strip()) or None
        outdir = self.server.outdir  # type: ignore[attr-defined]
        summary = self.session.export(outdir=outdir, formats=formats)
        self._json(200, summary)


class LiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], session: LiveSession,
                 outdir: str | Path | None = None) -> None:
        self.session = session
        self.outdir = Path(outdir) if outdir else session.outdir
        super().__init__(address, LiveHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        return f"http://{shown}:{port}/"


def create_server(session: LiveSession, host: str = "127.0.0.1",
                  port: int = 8765,
                  outdir: str | Path | None = None) -> LiveHTTPServer:
    return LiveHTTPServer((host, port), session, outdir=outdir)


def start_background(session: LiveSession, host: str = "127.0.0.1",
                     port: int = 0,
                     outdir: str | Path | None = None) -> tuple[LiveHTTPServer, threading.Thread]:
    """测试用：后台线程启动，返回 server 与线程。"""
    httpd = create_server(session, host, port, outdir)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05},
                              name="osda-live-http", daemon=True)
    thread.start()
    return httpd, thread
