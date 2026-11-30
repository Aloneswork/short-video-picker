"""Bounded preview cache and a tokenized loopback-only HTTP server."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from urllib.parse import quote, unquote, urlparse

from app_logging import PREVIEW_CACHE_DIR


PREVIEW_CACHE_SCHEME = "preview-cache"
PREVIEW_MAX_BYTES = 128 * 1024 * 1024
PREVIEW_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PREVIEW_STALE_TMP_SECONDS = 60 * 60
_PREVIEW_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
}


def cache_preview(data: bytes, suffix: str = ".jpg") -> str:
    PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    clean_suffix = suffix.lower() if suffix.lower() in _PREVIEW_MIME_TYPES else ".jpg"
    name = f"{hashlib.sha256(data).hexdigest()}{clean_suffix}"
    target = PREVIEW_CACHE_DIR / name
    if not target.exists():
        temporary = ""
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{name}.", suffix=".tmp", dir=PREVIEW_CACHE_DIR, delete=False
            ) as handle:
                temporary = handle.name
                handle.write(data)
            os.replace(temporary, target)
            temporary = ""
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
    try:
        os.utime(target, None)
    except OSError:
        pass
    return f"{PREVIEW_CACHE_SCHEME}://{name}"


def prune_preview_cache() -> None:
    PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    entries: list[tuple[float, int, Path]] = []
    try:
        candidates = list(PREVIEW_CACHE_DIR.iterdir())
    except OSError:
        return
    for path in candidates:
        try:
            if not path.is_file():
                continue
            stat = path.stat()
            if path.name.startswith("."):
                if path.name.endswith(".tmp") and now - stat.st_mtime > PREVIEW_STALE_TMP_SECONDS:
                    path.unlink(missing_ok=True)
                continue
            if now - stat.st_mtime > PREVIEW_MAX_AGE_SECONDS:
                path.unlink(missing_ok=True)
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    total = 0
    for _mtime, size, path in entries:
        total += size
        if total > PREVIEW_MAX_BYTES:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue


_REAL_THREADING_HTTP_SERVER = ThreadingHTTPServer


class _PreviewHTTPServer(ThreadingHTTPServer):
    # Python's TCPServer defaults to request_queue_size=5, which overflows
    # immediately when a WebView renders dozens of thumbnail cards at once and
    # causes ECONNRESET / broken thumbnails on loopback.
    request_queue_size = 256
    daemon_threads = True
    allow_reuse_address = True


class PreviewServer:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(24)
        cache_root = PREVIEW_CACHE_DIR.resolve()
        token = self.token

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 10

            def _send_not_found(self) -> None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
                parsed = urlparse(self.path)
                parts = parsed.path.strip("/").split("/")
                if len(parts) != 2 or not secrets.compare_digest(parts[0], token):
                    self._send_not_found()
                    return
                name = unquote(parts[1])
                if Path(name).name != name:
                    self._send_not_found()
                    return
                target = (cache_root / name).resolve()
                if target.parent != cache_root or not target.is_file():
                    self._send_not_found()
                    return
                try:
                    data = target.read_bytes()
                except OSError:
                    self._send_not_found()
                    return
                content_type = (
                    _PREVIEW_MIME_TYPES.get(target.suffix.lower())
                    or mimetypes.guess_type(name)[0]
                    or "image/jpeg"
                )
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server_cls = _PreviewHTTPServer if ThreadingHTTPServer is _REAL_THREADING_HTTP_SERVER else ThreadingHTTPServer
        self._server = server_cls(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="preview-cache")

    def start(self) -> None:
        prune_preview_cache()
        self._thread.start()

    def resolve(self, value: str) -> str:
        prefix = f"{PREVIEW_CACHE_SCHEME}://"
        if not value.startswith(prefix):
            return value
        name = value[len(prefix):]
        if Path(name).name != name:
            return ""
        host, port = self._server.server_address
        return f"http://{host}:{port}/{self.token}/{quote(name)}"

    def close(self) -> None:
        if not self._thread.is_alive():
            self._server.server_close()
            return
        self._server.shutdown()
        self._server.server_close()
