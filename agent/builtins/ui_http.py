# -*- coding: utf-8 -*-
"""内置界面插件：本地 HTTP + 终端风格前端（AGENT // TUI）。

界面只依赖内核的两个公开面，不碰任何内部实现：

    Kernel.run_turn(text, history, max_steps)  → TurnResult（含 events / stopped_by）
    registry.summary() / registry.specs        → 插件与工具清单

HTTP 契约（前端 app.js 就是照这个写的）：

    GET  /                终端风格单页
    GET  /style.css       样式
    GET  /app.js          前端逻辑
    GET  /api/health      {"ok": true}
    GET  /api/plugins     registry.summary()
    GET  /api/tools       {tools: [...], workspace, max_steps}
    POST /api/chat        {message, history?, max_steps?} → TurnResult.as_dict()
    GET  <插件页面>        registry.pages 里注册的路径（由插件提供 content_type 与 body）

想换成 Tkinter / Gradio，只要再写一个 UIPlugin 子类，内核一行都不用改。
"""

from __future__ import annotations

import json
import os
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional, Type
from urllib.parse import quote, urlparse

from ..contracts import UIPlugin
from ..kernel import Kernel
from ..registry import Page, Request, ui

__all__ = ["HttpUI", "build_server", "WEB_ROOT"]

WEB_ROOT = Path(__file__).resolve().parent / "webui"
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}
_MAX_BODY = 2_000_000

# 本分支为去水印 GUI 版：水印默认关闭，设置 AGENT_WATERMARK=on 可重新打开
_WM_LINES = ("AGRI-AGENT", "AGPL-3.0 · © 2026 GrayOcean0133")
_WM_CACHE: Optional[bytes] = None


def _watermark_overlay() -> bytes:
    """斜向平铺的文字水印；纯 CSS/SVG，不挡鼠标，不改插件页面本身。"""
    global _WM_CACHE
    if _WM_CACHE is None:
        tiles = "".join(
            f"<text x='180' y='{78 + i * 26}' transform='rotate(-30 180 {78 + i * 26})'"
            f" text-anchor='middle' font-family='ui-monospace,SFMono-Regular,monospace'"
            f" font-size='{17 if i == 0 else 11}' font-weight='{700 if i == 0 else 400}'"
            f" fill='rgb(150,255,205)'>{text}</text>"
            for i, text in enumerate(_WM_LINES)
        )
        svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' width='360' height='200'>" + tiles + "</svg>"
        )
        _WM_CACHE = (
            "<style>#agri-watermark{position:fixed;inset:0;z-index:2147483000;pointer-events:none;"
            "opacity:.07;background-repeat:repeat;background-size:360px 200px}"
            "@media print{#agri-watermark{opacity:.12}}</style>"
            f"<div id='agri-watermark' aria-hidden='true' style=\"background-image:url(&quot;data:image/svg+xml;utf8,"
            f"{quote(svg, safe='')}&quot;)\"></div>"
        ).encode("utf-8")
    return _WM_CACHE


def _stamped(body: bytes, content_type: str) -> bytes:
    """HTML 才盖水印，其他静态资源原样返回。"""
    if (
        not content_type.startswith("text/html")
        or os.environ.get("AGENT_WATERMARK", "").lower() not in {"on", "1", "true", "yes"}
    ):
        return body
    try:
        html = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    overlay = _watermark_overlay().decode("utf-8")
    cut = html.rfind("</body>")
    return (html[:cut] + overlay + html[cut:] if cut >= 0 else html + overlay).encode("utf-8")


def _make_handler(kernel: Kernel, max_steps: int) -> Type[BaseHTTPRequestHandler]:
    """把内核注入 handler：界面插件与内核之间只靠这个构造函数相连。"""

    reg = kernel.registry

    class Handler(BaseHTTPRequestHandler):
        server_version = "agent-ui/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # 静音默认访问日志
            pass

        # -- 输出工具 ------------------------------------------------------
        def _json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _bytes(self, body: bytes, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _file(self, name: str, content_type: str) -> None:
            try:
                data = _stamped((WEB_ROOT / name).read_bytes(), content_type)
            except OSError:
                self.send_error(404, "UI file missing")
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        # -- 路由 ----------------------------------------------------------
        def _dispatch_page(self, page: Page, method: str, parsed: Any, body: bytes) -> None:
            """命中插件页面就交给它处理；方法没声明返回 405。"""
            if method not in page.methods:
                self._json({"error": f"{method} 不支持，已声明 {list(page.methods)}"}, 405)
                return
            request = Request(method=method, path=parsed.path, query=parsed.query, body=body)
            try:
                content_type, payload = page.handler(request)
            except Exception as exc:  # 插件页面出错不能把界面拖死
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
                return
            self._bytes(_stamped(payload, content_type), content_type)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            plugin_page = reg.page(path)
            if plugin_page is not None:
                self._dispatch_page(plugin_page, "GET", parsed, b"")
            elif path in _STATIC:
                name, content_type = _STATIC[path]
                self._file(name, content_type)
            elif path == "/api/health":
                self._json({"ok": True})
            elif path == "/api/plugins":
                self._json(reg.summary())
            elif path == "/api/tools":
                self._json({
                    "tools": [spec.payload() for spec in reg.specs.values()],
                    "workspace": str(Path.cwd().resolve()),
                    "max_steps": max_steps,
                })
            else:
                self.send_error(404, "not found")

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/chat":
                plugin_page = reg.page(parsed.path)
                if plugin_page is not None:
                    self._dispatch_page(plugin_page, "POST", parsed, self._read_body())
                    return
                self.send_error(404, "not found")
                return

            payload = self._read_json()
            if payload is None:
                return

            message = str(payload.get("message", "")).strip()
            if not message:
                self._json({"error": "empty message"}, 400)
                return

            try:
                steps = int(payload.get("max_steps", max_steps))
            except (TypeError, ValueError):
                steps = max_steps
            steps = max(1, min(steps, 20))

            try:
                result = kernel.run_turn(message, payload.get("history"), max_steps=steps)
                self._json(result.as_dict())
            except Exception as exc:  # 内核之外的问题也要让界面看到
                self._json({
                    "events": [{"kind": "error", "message": f"{type(exc).__name__}: {exc}"}],
                    "history": [],
                    "steps": 0,
                    "final": "",
                    "stopped_by": "error",
                })

        # -- 输入 ----------------------------------------------------------
        def _read_body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return b""
            if length <= 0 or length > _MAX_BODY:
                return b""
            return self.rfile.read(length)

        def _read_json(self) -> Optional[dict]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._json({"error": "invalid content length"}, 400)
                return None
            if length <= 0:
                self._json({"error": "empty body"}, 400)
                return None
            if length > _MAX_BODY:
                self._json({"error": "body too large"}, 413)
                return None

            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json({"error": "invalid JSON"}, 400)
                return None
            if not isinstance(payload, dict):
                self._json({"error": "invalid payload"}, 400)
                return None
            return payload

    return Handler


def build_server(
    kernel: Kernel,
    host: str = "127.0.0.1",
    port: int = 8765,
    max_steps: int = 6,
    *,
    retries: int = 0,
) -> ThreadingHTTPServer:
    """只绑定不服务，方便测试（port=0 交给系统分配）。"""
    handler = _make_handler(kernel, max_steps)
    last_error: Optional[OSError] = None
    for candidate in range(port, port + retries + 1):
        try:
            return ThreadingHTTPServer((host, candidate), handler)
        except OSError as exc:
            last_error = exc
    raise SystemExit(f"端口 {port}~{port + retries} 都被占用：{last_error}")


@ui("http")
class HttpUI(UIPlugin):
    """终端风格本地界面：单页 + /api/chat + /api/tools + /api/plugins。"""

    name = "http"

    def mount(
        self,
        *,
        kernel: Optional[Kernel] = None,
        host: str = "127.0.0.1",
        port: Optional[int] = None,
        max_steps: int = 6,
        open_browser: bool = True,
    ) -> None:
        kernel = kernel or Kernel(max_steps=max_steps)
        port = port if port is not None else int(os.environ.get("AGENT_UI_PORT", "8765"))

        server = build_server(kernel, host=host, port=port, max_steps=max_steps, retries=9)
        url = f"http://{host}:{server.server_address[1]}/"

        print("=" * 64)
        print("agent · terminal UI")
        print(f"  URL       : {url}")
        print(f"  workspace : {Path.cwd().resolve()}")
        print(f"  provider  : {kernel.registry.provider.name}")
        print(f"  tools     : {', '.join(kernel.registry.tool_names()) or '-'}")
        print(f"  middleware: {', '.join(m.name for m in kernel.registry.middlewares) or '-'}")
        print(f"  max steps : {max_steps}")
        print("  停止      : Ctrl-C")
        print("=" * 64)

        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nbye.")
        finally:
            server.server_close()
