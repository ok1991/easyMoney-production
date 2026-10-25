"""Standard-library HTTP server for the read-only public API.

Run from ``public-ledger/``:

    python -m public_ledger.serve --db state/ledger.sqlite

The server only answers GET and HEAD requests. Writes belong in a separate
importer or the daily job that owns the ledger.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .api import public_snapshot
from .db import Ledger, LedgerNotInitializedError
from .snapshot_api import snapshot_public_data


def _handler_factory(db_path: Path, static_root: Path, *, use_snapshot: bool = True):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PublicLedger/1.0"
        _READ_METHODS = {"GET": True, "HEAD": False}

        def handle_one_request(self) -> None:
            """Dispatch only read methods; answer every other token with 405."""
            try:
                self.raw_requestline = self.rfile.readline(65537)
                if len(self.raw_requestline) > 65536:
                    self.requestline = ""
                    self.request_version = ""
                    self.command = ""
                    self.send_error(HTTPStatus.REQUEST_URI_TOO_LONG)
                    return
                if not self.raw_requestline:
                    self.close_connection = True
                    return
                if not self.parse_request():
                    return

                include_body = self._READ_METHODS.get(self.command)
                if include_body is None:
                    self._method_not_allowed()
                else:
                    self._handle_get(include_body=include_body)
                self.wfile.flush()
            except TimeoutError as exc:
                self.log_error("Request timed out: %r", exc)
                self.close_connection = True

        def _handle_get(self, *, include_body: bool) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                self._json(HTTPStatus.OK, {"ok": True}, include_body=include_body)
                return
            if parsed.path == "/api/public":
                try:
                    params = parse_qs(parsed.query)
                    as_of = params.get("as_of", [None])[0]
                    fill_days = int(params.get("fill_days", ["365"])[0])
                    snapshot_path = static_root / "state" / "public-snapshots.jsonl"
                    payload = (
                        snapshot_public_data(snapshot_path, as_of=as_of, fill_days=fill_days)
                        if use_snapshot and snapshot_path.exists()
                        else public_snapshot(db_path, as_of=as_of, fill_days=fill_days)
                    )
                    self._json(HTTPStatus.OK, payload, include_body=include_body)
                except (FileNotFoundError, LedgerNotInitializedError):
                    self._json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "账本尚未初始化"},
                        include_body=include_body,
                    )
                except ValueError as exc:
                    self._json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                        include_body=include_body,
                    )
                except Exception:
                    self._json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "服务器内部错误"},
                        include_body=include_body,
                    )
                return
            if parsed.path == "/":
                index = static_root / "index.html"
                if index.is_file():
                    self._file(index, include_body=include_body)
                else:
                    self._json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "页面模板缺失，无法提供服务"},
                        include_body=include_body,
                    )
                return
            if parsed.path.startswith("/static/"):
                self._static(
                    parsed.path[len("/static/") :],
                    include_body=include_body,
                )
                return
            self._json(
                HTTPStatus.NOT_FOUND,
                {"error": "未找到资源"},
                include_body=include_body,
            )

        def _method_not_allowed(self) -> None:
            # The unread request body must not leak into a keep-alive request.
            self.close_connection = True
            self._json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "服务器为只读模式"},
                connection_close=True,
            )

        def _static(self, relative: str, *, include_body: bool) -> None:
            target = (static_root / "static" / unquote(relative)).resolve()
            root = (static_root / "static").resolve()
            if root not in target.parents or not target.is_file():
                self._json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "未找到资源"},
                    include_body=include_body,
                )
                return
            self._file(target, include_body=include_body)

        def _file(self, path: Path, *, include_body: bool) -> None:
            data = path.read_bytes()
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if include_body:
                self.wfile.write(data)

        def _json(
            self,
            status: HTTPStatus,
            payload: dict,
            *,
            include_body: bool = True,
            connection_close: bool = False,
        ) -> None:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            if connection_close:
                self.send_header("Connection", "close")
            self.end_headers()
            if include_body:
                self.wfile.write(data)

        def log_message(self, format: str, *args) -> None:
            # Keep the public service quiet; operational logs can wrap this server.
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the public ledger API")
    parser.add_argument("--db", default="state/ledger.sqlite", help="SQLite ledger path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--init", action="store_true", help="Create an empty ledger")
    parser.add_argument("--no-snapshot", action="store_true", help="Read SQLite instead of the daily snapshot file")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser().resolve()
    static_root = Path(__file__).resolve().parent.parent
    if args.init:
        with Ledger(db_path):
            pass
        print(f"initialized {db_path}")
        return

    server = ThreadingHTTPServer(
        (args.host, args.port), _handler_factory(db_path, static_root, use_snapshot=not args.no_snapshot)
    )
    print(f"serving http://{args.host}:{args.port} (db={db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
