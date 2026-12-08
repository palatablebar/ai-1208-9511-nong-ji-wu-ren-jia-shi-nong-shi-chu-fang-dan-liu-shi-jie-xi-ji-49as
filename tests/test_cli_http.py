"""End-to-end tests for CLI subcommands, arbitrary-split equivalence, and live HTTP API."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from agri_prescribe_fsm.cli import main as cli_main
from agri_prescribe_fsm.coordinator import verify_chunk_split_equivalence
from agri_prescribe_fsm.http_api import create_http_server


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_cli_http_")
        self.server = create_http_server("127.0.0.1", 0, Path(self._tmp.name) / "srv")
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmp.cleanup()

    def test_arbitrary_split_equivalence_end_to_end_pipeline(self) -> None:
        payload = (
            b"\xef\xbb\xbf"
            + '/* 跨块多行 /* 嵌套 */ 注释 */\n'
            '#PLOT id="P-EQ" name="东湾稻田🌾-e\u0301" area_mu=1_200.5 origin=(116.3205,39.9102);\n'
            '#NOTE channel="wind" text="2.3m/s";\n'
            '@ENTER gate=(116.3205, 39.9102) heading=90.0;\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=34.5, idemp="eq-s1") '
            '[poly:(116.3205,39.9105),(116.3230,39.9105),(116.3230,39.9120),(116.3205,39.9120)];\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=34.5, idemp="eq-wz") '
            '[poly:(116.3262,39.9105),(116.3282,39.9105),(116.3282,39.9120),(116.3262,39.9120)];\n'
            '@RETURN dock=(116.3200, 39.9100) tank_flush=true;\n'.encode("utf-8")
        )
        report = verify_chunk_split_equivalence(payload, seed=2026)
        self.assertTrue(report["equivalent"], msg=str(report))
        self.assertEqual(report["early_emitted_count"], 2)
        self.assertEqual(report["committed_action_count"], 3)
        self.assertEqual(report["quarantined_count"], 1)

    def test_cli_demo_exits_zero_with_valid_json(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = cli_main(["demo", "--data-dir", str(Path(self._tmp.name) / "demo")])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertGreaterEqual(parsed["early_emitted"], 2)
        self.assertGreaterEqual(parsed["quarantined_faults"], 2)
        self.assertTrue(parsed["split_equivalence"]["equivalent"])

    def test_cli_bench_completes_fast_with_bounded_memory(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = cli_main(
                ["bench", "--items", "120", "--data-dir", str(Path(self._tmp.name) / "bench")]
            )
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["committed_actions"], 120)
        self.assertLess(parsed["elapsed_ms"], 5000.0)
        self.assertGreater(parsed["peak_memory_kb"], 0.0)

    def test_cli_fuzz_passes_all_invariants(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = cli_main(
                [
                    "fuzz",
                    "--seed",
                    "19",
                    "--iterations",
                    "12",
                    "--data-dir",
                    str(Path(self._tmp.name) / "fuzz"),
                ]
            )
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["equivalence_failures"], 0)
        self.assertTrue(all(parsed["invariants"].values()))

    def test_http_healthz_routes_and_session_chunk_streaming(self) -> None:
        st_h, body_h = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(st_h, 200)
        self.assertTrue(body_h["ok"])
        self.assertEqual(body_h["journal_mode"], "wal")

        st_r, body_r = _http_json(f"{self.base_url}/routes")
        self.assertEqual(st_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/v1/fences", paths)
        self.assertIn("/api/v1/sessions", paths)

        st_s, body_s = _http_json(
            f"{self.base_url}/api/v1/sessions",
            method="POST",
            payload={"tractor_id": "TR-HTTP-01", "session_id": "http-s1"},
        )
        self.assertEqual(st_s, 201)
        self.assertEqual(body_s["session"]["bound_fence_version"], 1)

        # Feed BOM + split Chinese plot name across two HTTP chunk calls
        raw_full = (
            b"\xef\xbb\xbf"
            + '#PLOT id="P-H1" name="东湾示范田🌾" area_mu=30.0;\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=32.0, idemp="h-seg-1") '
            '[poly:(116.3205,39.9105),(116.3228,39.9105),(116.3228,39.9120),(116.3205,39.9120)];\n'.encode("utf-8")
        )
        split_at = 22  # intentionally splits inside UTF-8 Chinese plot name
        st_c1, c1 = _http_json(
            f"{self.base_url}/api/v1/sessions/http-s1/chunks",
            method="POST",
            payload={
                "chunk_b64": base64.b64encode(raw_full[:split_at]).decode("ascii"),
                "eof": False,
            },
        )
        self.assertEqual(st_c1, 200)
        self.assertEqual(c1["result"]["early_emitted"], [])

        st_c2, c2 = _http_json(
            f"{self.base_url}/api/v1/sessions/http-s1/chunks",
            method="POST",
            payload={
                "chunk_b64": base64.b64encode(raw_full[split_at:]).decode("ascii"),
                "eof": True,
            },
        )
        self.assertEqual(st_c2, 200)
        self.assertEqual(len(c2["result"]["early_emitted"]), 1)
        self.assertEqual(
            c2["result"]["early_emitted"][0]["payload"]["fields"]["name"], "东湾示范田🌾"
        )
        self.assertEqual(len(c2["result"]["committed_actions"]), 2)

    def test_http_fence_optimistic_lock_and_stale_session_invalidation(self) -> None:
        _http_json(
            f"{self.base_url}/api/v1/sessions",
            method="POST",
            payload={"tractor_id": "TR-HTTP-02", "session_id": "http-stale"},
        )
        _http_json(
            f"{self.base_url}/api/v1/sessions/http-stale/chunks",
            method="POST",
            payload={
                "text": '#PLOT id="P-H2" name="西田";\n@ENTER gate=(116.32,39.91);\n@SPRAY(chem="AZX-250", rate_ml_mu=30.0) [poly:(116.321,39.911),'
            },
        )

        # Publish v2 with correct expected_version=1
        st_up, up = _http_json(
            f"{self.base_url}/api/v1/fences",
            method="POST",
            payload={
                "action": "publish",
                "expected_version": 1,
                "published_by": "dispatcher",
                "reason": "emergency water zone refresh",
            },
        )
        self.assertEqual(st_up, 201)
        self.assertEqual(up["fence"]["version"], 2)
        self.assertIn("http-stale", up["invalidated_sessions"])
        self.assertGreaterEqual(len(up["invalidated_quarantines"]), 1)

        # Stale expected_version=1 must return 409 Conflict
        st_conflict, conflict = _http_json(
            f"{self.base_url}/api/v1/fences",
            method="POST",
            payload={
                "action": "publish",
                "expected_version": 1,
                "published_by": "late-client",
                "reason": "stale write",
            },
        )
        self.assertEqual(st_conflict, 409)
        self.assertFalse(conflict["ok"])

        # Rebind session to v2 and confirm active
        st_rb, rb = _http_json(
            f"{self.base_url}/api/v1/sessions/http-stale/rebind",
            method="POST",
            payload={},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(rb["session"]["bound_fence_version"], 2)
        self.assertFalse(rb["session"]["is_stale"])

    def test_http_quarantine_and_committed_route_queries(self) -> None:
        _http_json(
            f"{self.base_url}/api/v1/sessions",
            method="POST",
            payload={"tractor_id": "TR-HTTP-03", "session_id": "http-q"},
        )
        _http_json(
            f"{self.base_url}/api/v1/sessions/http-q/chunks",
            method="POST",
            payload={
                "text": (
                    '#PLOT id="P-H3" name="河边田";\n'
                    '@ENTER gate=(116.3205,39.9102);\n'
                    '@SPRAY(chem="AZX-250", rate_ml_mu=30.0, idemp="q-ok") '
                    '[poly:(116.3205,39.9105),(116.3225,39.9105),(116.3225,39.9120),(116.3205,39.9120)];\n'
                    '@SPRAY(chem="PRQ-999", rate_ml_mu=10.0, idemp="q-bad") '
                    '[poly:(116.3205,39.9105),(116.3225,39.9105),(116.3225,39.9120),(116.3205,39.9120)];\n'
                ),
                "eof": True,
            },
        )

        st_rt, rt = _http_json(f"{self.base_url}/api/v1/routes/committed?session_id=http-q")
        self.assertEqual(st_rt, 200)
        self.assertEqual(rt["count"], 2)

        st_qr, qr = _http_json(f"{self.base_url}/api/v1/quarantine?session_id=http-q")
        self.assertEqual(st_qr, 200)
        self.assertEqual(qr["summary"]["total_quarantined"], 1)
        self.assertEqual(qr["records"][0]["fault_code"], "ILLEGAL_CHEMICAL_CODE")


if __name__ == "__main__":
    unittest.main()
