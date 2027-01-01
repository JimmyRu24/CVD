"""Expose one proxied resource to FFprobe, with seek support and no redirect forwarding."""

import importlib
import re
import secrets
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer
from threading import Thread
from typing import Any

from cvd.media import ffmpeg
from cvd.media.diagnostics import classify
from cvd.media.models import DownloadError, Failure, Reason


def enrich(session: Any, info: dict[str, Any], fmt: dict[str, Any]) -> None:
    request = importlib.import_module("yt_dlp.networking").Request
    path = "/" + secrets.token_hex(24)
    failures: list[Failure] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            offset = self.headers.get("Range", "")
            if self.path != path or (offset and not re.fullmatch(r"bytes=\d+-\d*", offset)):
                self.send_error(400)
                return
            headers = {**fmt.get("http_headers", {}), "Accept-Encoding": "identity"}
            if offset:
                headers["Range"] = offset
            try:
                reply = session.urlopen(request(fmt["url"], headers=headers))
            except Exception as exc:
                failures.append(classify(exc, Reason.STREAM))
                self.send_error(502)
                return
            try:
                if reply.status not in (200, 206):
                    self.send_error(502)
                    return
                self.send_response(reply.status)
                for key in ("Content-Range", "Content-Length", "Accept-Ranges", "Content-Type"):
                    value = reply.headers.get(key)
                    if value and value.isprintable():
                        self.send_header(key, value)
                self.end_headers()
                while True:
                    try:
                        data = reply.read(32768)
                    except Exception as exc:
                        failures.append(classify(exc, Reason.STREAM))
                        break
                    if not data:
                        break
                    self.wfile.write(data)
            except OSError:
                # The probe can close a range early to seek to another offset.
                pass
            finally:
                with suppress(Exception):
                    reply.close()

    class Loopback(HTTPServer):
        def server_bind(self) -> None:
            # Avoid the reverse DNS lookup in HTTPServer.server_bind.
            TCPServer.server_bind(self)
            self.server_name = "127.0.0.1"
            self.server_port = self.server_address[1]

    with Loopback(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            ffmpeg.enrich(info, fmt, probe_url=f"http://127.0.0.1:{server.server_port}{path}")
        except DownloadError as exc:
            if failures:
                detail = failures[0]
                raise DownloadError(detail.reason, detail=detail) from exc
            raise
        finally:
            server.shutdown()
            thread.join()
