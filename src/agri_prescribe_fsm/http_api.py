"""Standard-library ThreadingHTTPServer exposing streaming prescription API endpoints."""

from __future__ import annotations

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from agri_prescribe_fsm.coordinator import PrescriptionPipelineCoordinator
from agri_prescribe_fsm.farmland_wal_store import (
    ChemicalPolicy,
    NoSprayZone,
    OptimisticLockError,
    SessionNotFoundError,
    WalStoreError,
)
from agri_prescribe_fsm.tractor_stream_intake import (
    BufferQuotaExceededError,
    SessionClosedError,
)

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service and WAL store health check"},
    {"method": "GET", "path": "/routes", "description": "List all registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/v1/fences", "description": "List geofence map versions"},
    {"method": "POST", "path": "/api/v1/fences", "description": "Publish or rollback geofence map version"},
    {"method": "GET", "path": "/api/v1/sessions", "description": "List active and historical tractor sessions"},
    {"method": "POST", "path": "/api/v1/sessions", "description": "Open a new tractor streaming session"},
    {"method": "GET", "path": "/api/v1/sessions/<session_id>", "description": "Inspect session checkpoint and FSM state"},
    {"method": "POST", "path": "/api/v1/sessions/<session_id>/chunks", "description": "Feed prescription stream bytes or UTF-8 text"},
    {"method": "POST", "path": "/api/v1/sessions/<session_id>/rebind", "description": "Rebind stale session to active fence version"},
    {"method": "GET", "path": "/api/v1/routes/committed", "description": "Query approved committed field spray routes"},
    {"method": "GET", "path": "/api/v1/quarantine", "description": "Query quarantined out-of-bounds or malformed frames"},
]


class AgriPrescriptionHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared PrescriptionPipelineCoordinator."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        coordinator: PrescriptionPipelineCoordinator,
        max_body_bytes: int = 262144,
    ) -> None:
        self.coordinator = coordinator
        self.max_body_bytes = max_body_bytes
        super().__init__(server_address, AgriPrescriptionRequestHandler)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.coordinator.close()


class AgriPrescriptionRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler for agricultural streaming prescription management."""

    server: AgriPrescriptionHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        coord = self.server.coordinator

        try:
            if path == "/healthz":
                active = coord.wal.get_active_fence()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "agri_prescribe_fsm",
                        "active_fence_version": active.version,
                        "journal_mode": coord.wal.journal_mode(),
                    },
                )
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTE_MANIFEST})
                return

            if path == "/api/v1/fences":
                versions = [f.to_dict() for f in coord.wal.list_fence_versions()]
                active = coord.wal.get_active_fence()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "active_version": active.version,
                        "versions": versions,
                    },
                )
                return

            if path == "/api/v1/sessions":
                sessions = [s.to_dict() for s in coord.wal.list_sessions()]
                self._send_json(HTTPStatus.OK, {"ok": True, "sessions": sessions})
                return

            if path.startswith("/api/v1/sessions/"):
                parts = path.split("/")
                if len(parts) == 5:
                    sid = parts[4]
                    state = coord.session_state(sid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "session": state})
                    return

            if path == "/api/v1/routes/committed":
                sid_filter = query.get("session_id", [None])[0]
                routes = [
                    r.to_dict()
                    for r in coord.list_committed_routes(session_id=sid_filter)
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "count": len(routes), "routes": routes},
                )
                return

            if path == "/api/v1/quarantine":
                sid_filter = query.get("session_id", [None])[0]
                records = [
                    q.to_dict()
                    for q in coord.quarantine.list_records(session_id=sid_filter)
                ]
                summary = coord.quarantine.summarize(session_id=sid_filter).to_dict()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "summary": summary, "records": records},
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})
        except SessionNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        coord = self.server.coordinator

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        try:
            if path == "/api/v1/fences":
                self._handle_fence_mutation(body)
                return

            if path == "/api/v1/sessions":
                tractor_id = str(body.get("tractor_id", "")).strip()
                if not tractor_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "Field 'tractor_id' is required"},
                    )
                    return
                req_sid = body.get("session_id")
                snap = coord.open_session(
                    tractor_id=tractor_id,
                    session_id=str(req_sid) if req_sid else None,
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "session": snap.to_dict()})
                return

            parts = path.split("/")
            if len(parts) == 6 and parts[:4] == ["", "api", "v1", "sessions"]:
                sid = parts[4]
                action = parts[5]
                if action == "chunks":
                    self._handle_feed_chunk(sid, body)
                    return
                if action == "rebind":
                    snap = coord.rebind_session(sid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "session": snap.to_dict()})
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})
        except SessionNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except OptimisticLockError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": str(exc),
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        except BufferQuotaExceededError as exc:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"ok": False, "error": str(exc), "scope": exc.scope},
            )
        except SessionClosedError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
        except (ValueError, KeyError, WalStoreError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def _handle_fence_mutation(self, body: dict[str, Any]) -> None:
        coord = self.server.coordinator
        action = str(body.get("action", "publish")).lower()
        expected_version = int(body["expected_version"])
        published_by = str(body.get("published_by", "api-client"))
        reason = str(body.get("reason", "geofence update"))

        if action == "rollback":
            target_version = int(body["target_version"])
            res = coord.rollback_fence_version(
                target_version=target_version,
                published_by=published_by,
                reason=reason,
                expected_version=expected_version,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, **res.to_dict()})
            return

        active = coord.wal.get_active_fence()
        raw_zones = body.get("zones")
        zones = (
            tuple(NoSprayZone.from_dict(z) for z in raw_zones)
            if raw_zones is not None
            else active.zones
        )
        raw_chems = body.get("chemicals")
        if raw_chems is not None:
            chemicals = {
                str(k).upper(): ChemicalPolicy.from_dict(v)
                for k, v in raw_chems.items()
            }
        else:
            chemicals = active.chemicals

        res = coord.publish_fence_update(
            zones=zones,
            chemicals=chemicals,
            published_by=published_by,
            reason=reason,
            expected_version=expected_version,
        )
        self._send_json(HTTPStatus.CREATED, {"ok": True, **res.to_dict()})

    def _handle_feed_chunk(self, session_id: str, body: dict[str, Any]) -> None:
        coord = self.server.coordinator
        eof = bool(body.get("eof", False))
        if "chunk_b64" in body:
            raw = base64.b64decode(str(body["chunk_b64"]).encode("ascii"))
        elif "text" in body:
            raw = str(body["text"]).encode("utf-8")
        else:
            raw = b""
        result = coord.feed_chunk(session_id, raw, eof=eof)
        self._send_json(HTTPStatus.OK, {"ok": True, "result": result.to_dict()})

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > self.server.max_body_bytes:
            raise ValueError(f"Request body exceeds limit ({self.server.max_body_bytes} bytes)")
        if length == 0:
            return {}
        data = self.rfile.read(length)
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def create_http_server(
    host: str, port: int, data_dir: str | Path
) -> AgriPrescriptionHTTPServer:
    coordinator = PrescriptionPipelineCoordinator(data_dir)
    return AgriPrescriptionHTTPServer((host, port), coordinator)


def serve_http(host: str, port: int, data_dir: str | Path) -> None:
    server = create_http_server(host, port, data_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
