"""Command-line interface providing demo, bench, fuzz, and serve subcommands."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import time
import tracemalloc
from typing import Any

from agri_prescribe_fsm.coordinator import (
    PrescriptionPipelineCoordinator,
    verify_chunk_split_equivalence,
)
from agri_prescribe_fsm.farmland_wal_store import (
    NoSprayZone,
    OptimisticLockError,
    ZoneCategory,
)
from agri_prescribe_fsm.http_api import serve_http


def _default_data_dir() -> Path:
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(tempfile.gettempdir()) / "agri_prescribe_fsm"


def _build_demo_payload() -> bytes:
    script = (
        '/* 东湾早稻变量施药处方单 /* 嵌套备注: 低空防飘移 */ */\n'
        '#PLOT id="P-301" name="东湾稻田🌾-3号" area_mu=42.5 crop="早稻" '
        'origin=(116.3205, 39.9102);\n'
        '#NOTE channel="weather" text="东南风 2.1m/s 适宜变量施药";\n'
        '@ENTER gate=(116.3205, 39.9102) heading=90.0 speed_mps=4.5;\n'
        '// 合法喷洒航段 1\n'
        '@SPRAY(chem="AZX-250", rate_ml_mu=36.0, nozzle="FLAT-02", swath_m=6.0, idemp="seg-01") '
        '[poly:(116.3205,39.9105),(116.3235,39.9105),(116.3235,39.9125),(116.3205,39.9125)];\n'
        '// 重发幂等航段 seg-01（应命中幂等去重，且属于真实喷洒进展）\n'
        '@SPRAY(chem="AZX-250", rate_ml_mu=36.0, nozzle="FLAT-02", swath_m=6.0, idemp="seg-01") '
        '[poly:(116.3205,39.9105),(116.3235,39.9105),(116.3235,39.9125),(116.3205,39.9125)];\n'
        '// 越界进入东湾饮用水源涵养区 WZ-01（应被阻断并隔离，记第 1 次高危告警）\n'
        '@SPRAY(chem="AZX-250", rate_ml_mu=32.0, nozzle="FLAT-02", swath_m=6.0, idemp="seg-bad-wz") '
        '[poly:(116.3255,39.9105),(116.3275,39.9105),(116.3275,39.9120),(116.3255,39.9120)];\n'
        '// 合规地头掉头：不产生喷洒进展，也不会清掉高危告警\n'
        '@UTURN pivot=(116.3235, 39.9125) radius_m=4.2 next_heading=270.0;\n'
        '// 禁用药剂 PRQ-999（第 2 次高危告警，触发下一条喷洒令暂扣门控）\n'
        '@SPRAY(chem="PRQ-999", rate_ml_mu=15.0, nozzle="FLAT-02", swath_m=6.0, idemp="seg-banned") '
        '[poly:(116.3210,39.9108),(116.3230,39.9108),(116.3230,39.9120),(116.3210,39.9120)];\n'
        '// 两次高危告警间仅有合规掉头：本条合规喷洒令仍须暂扣待复核\n'
        '@SPRAY(chem="AZX-250", rate_ml_mu=30.0, nozzle="FLAT-02", swath_m=6.0, idemp="seg-held") '
        '[poly:(116.3205,39.9108),(116.3225,39.9108),(116.3225,39.9120),(116.3205,39.9120)];\n'
        '@RETURN dock=(116.3200, 39.9100) tank_flush=true;\n'
    )
    return b"\xef\xbb\xbf" + script.encode("utf-8")


def run_demo(data_dir: Path | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="agri_demo_") as tmp_dir:
        work_dir = data_dir or Path(tmp_dir)
        coord = PrescriptionPipelineCoordinator(work_dir)
        try:
            payload = _build_demo_payload()
            snap = coord.open_session(tractor_id="TR-DEMO-01")
            early_total = 0
            committed_total = 0
            dedup_total = 0
            quarantined_total = 0

            # Stream in 7-byte irregular chunks to exercise cross-chunk UTF-8 and coordinates
            step = 7
            for offset in range(0, len(payload), step):
                chunk = payload[offset : offset + step]
                is_last = offset + step >= len(payload)
                res = coord.feed_chunk(snap.session_id, chunk, eof=is_last)
                early_total += len(res.early_emitted)
                committed_total += len(res.committed_actions)
                dedup_total += sum(1 for d in res.committed_actions if d.deduplicated)
                quarantined_total += len(res.quarantined)

            # Demonstrate live geofence upgrade invalidating an uncommitted partial spray route
            snap_v1 = coord.open_session(tractor_id="TR-DEMO-02")
            coord.feed_chunk(
                snap_v1.session_id,
                (
                    '#PLOT id="P-302" name="西河麦田" area_mu=18.0;\n'
                    '@ENTER gate=(116.3205,39.9102);\n'
                    '@SPRAY(chem="AZX-250", rate_ml_mu=30.0) [poly:(116.3210,39.9105),'
                ).encode("utf-8"),
                eof=False,
            )
            cur_fence = coord.wal.get_active_fence()
            extra_zone = NoSprayZone(
                zone_id="VL-03",
                name="西河村临时居民保护区",
                category=ZoneCategory.VILLAGE,
                polygon=(
                    (116.3310, 39.9110),
                    (116.3335, 39.9110),
                    (116.3335, 39.9130),
                    (116.3310, 39.9130),
                ),
                buffer_m=25.0,
                priority=98,
            )
            update_res = coord.publish_fence_update(
                zones=(*cur_fence.zones, extra_zone),
                chemicals=cur_fence.chemicals,
                published_by="dispatch-center",
                reason="add temporary village spray exclusion zone",
                expected_version=cur_fence.version,
            )

            eq_check = verify_chunk_split_equivalence(payload, seed=42)
            return {
                "ok": eq_check["equivalent"] and len(update_res.invalidated_quarantines) >= 1,
                "active_fence_version": update_res.fence.version,
                "session_id": snap.session_id,
                "early_emitted": early_total,
                "committed_actions": committed_total,
                "idempotent_replays": dedup_total,
                "quarantined_faults": quarantined_total,
                "stale_sessions_invalidated": list(update_res.invalidated_sessions),
                "stale_partials_quarantined": len(update_res.invalidated_quarantines),
                "split_equivalence": eq_check,
            }
        finally:
            coord.close()


def run_bench(items: int = 600, data_dir: Path | None = None) -> dict[str, Any]:
    count = max(10, int(items))
    with tempfile.TemporaryDirectory(prefix="agri_bench_") as tmp_dir:
        work_dir = data_dir or Path(tmp_dir)
        coord = PrescriptionPipelineCoordinator(work_dir)
        try:
            snap = coord.open_session(tractor_id="TR-BENCH-01")
            header = (
                '#PLOT id="P-BENCH" name="高标准农田基准区🌾" area_mu=120.0;\n'
                '@ENTER gate=(116.3205, 39.9102) heading=90.0;\n'
            ).encode("utf-8")

            directives: list[bytes] = []
            for idx in range(count):
                dx = (idx % 10) * 0.00025
                dy = ((idx // 10) % 10) * 0.00018
                lon0 = 116.3202 + dx
                lat0 = 39.9102 + dy
                lon1 = lon0 + 0.00020
                lat1 = lat0 + 0.00015
                line = (
                    f'@SPRAY(chem="AZX-250", rate_ml_mu={28.0 + (idx % 12):.1f}, '
                    f'swath_m=6.0, idemp="b-{idx}") '
                    f'[poly:({lon0:.6f},{lat0:.6f}),({lon1:.6f},{lat0:.6f}),'
                    f'({lon1:.6f},{lat1:.6f}),({lon0:.6f},{lat1:.6f})];\n'
                ).encode("utf-8")
                directives.append(line)

            tracemalloc.start()
            t0 = time.perf_counter()
            coord.feed_chunk(snap.session_id, header, eof=False)
            latencies_ms: list[float] = []
            total_bytes = len(header)
            committed = 0
            quarantined = 0

            for idx, item_bytes in enumerate(directives):
                total_bytes += len(item_bytes)
                is_last = idx == len(directives) - 1
                s_t = time.perf_counter()
                res = coord.feed_chunk(snap.session_id, item_bytes, eof=is_last)
                latencies_ms.append((time.perf_counter() - s_t) * 1000.0)
                committed += len(res.committed_actions)
                quarantined += len(res.quarantined)

            elapsed_s = max(1e-6, time.perf_counter() - t0)
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            latencies_ms.sort()
            p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
            p95_ms = latencies_ms[p95_idx] if latencies_ms else 0.0

            return {
                "ok": committed == count and quarantined == 0,
                "items": count,
                "total_bytes": total_bytes,
                "committed_actions": committed,
                "quarantined_faults": quarantined,
                "elapsed_ms": round(elapsed_s * 1000.0, 2),
                "p95_ms": round(p95_ms, 4),
                "directives_per_sec": round(count / elapsed_s, 1),
                "throughput_kb_sec": round((total_bytes / 1024.0) / elapsed_s, 1),
                "peak_memory_kb": round(peak_bytes / 1024.0, 2),
            }
        finally:
            coord.close()


def run_fuzz(
    seed: int = 42, iterations: int = 40, data_dir: Path | None = None
) -> dict[str, Any]:
    rng = random.Random(seed)
    iters = max(4, int(iterations))
    eq_failures = 0
    quarantine_total = 0
    encoding_recoveries = 0
    invariants: dict[str, bool] = {}

    # 1. Randomized arbitrary-split equivalence checks across valid + adversarial streams
    for idx in range(iters):
        has_bom = (idx % 2 == 0)
        has_gb = (idx % 5 == 0)
        has_trunc = (idx % 4 == 0)
        has_breach = (idx % 3 == 0)
        has_illegal_fsm = (idx % 6 == 0)

        parts: list[bytes] = []
        if has_bom:
            parts.append(b"\xef\xbb\xbf")
        plot_title = f"东湾稻田🌾-e\u0301-{idx}".encode("utf-8")
        if has_gb:
            plot_title = "东湾".encode("gb18030") + f"稻田-{idx}".encode("utf-8")
        parts.append(b'#PLOT id="PF-' + str(idx).encode("ascii") + b'" name="' + plot_title + b'" area_mu=32.5;\n')
        if has_illegal_fsm:
            parts.append(
                b'@SPRAY(chem="AZX-250", rate_ml_mu=25.0) '
                b'[poly:(116.3210,39.9105),(116.3225,39.9105),(116.3225,39.9118),(116.3210,39.9118)];\n'
            )
        parts.append(b"@ENTER gate=(116.3205, 39.9102) heading=90.0;\n")
        rate = 30.0 + (idx % 10)
        parts.append(
            f'@SPRAY(chem="AZX-250", rate_ml_mu={rate:.1f}) '
            f'[poly:(116.3208,39.9106),(116.3228,39.9106),(116.3228,39.9120),(116.3208,39.9120)];\n'.encode("utf-8")
        )
        if has_breach:
            parts.append(
                b'@SPRAY(chem="AZX-250", rate_ml_mu=30.0) '
                b'[poly:(116.3262,39.9105),(116.3282,39.9105),(116.3282,39.9122),(116.3262,39.9122)];\n'
            )
        if has_trunc:
            parts.append(b'@SPRAY(chem="AZX-250", rate_ml_mu=22.0) [poly:(116.3210,39.91')
        else:
            parts.append(b"@RETURN dock=(116.3200, 39.9100) tank_flush=true;\n")

        payload = b"".join(parts)
        eq = verify_chunk_split_equivalence(payload, seed=rng.randint(1, 100000))
        if not eq["equivalent"]:
            eq_failures += 1
        quarantine_total += int(eq["quarantined_count"])
        encoding_recoveries += int(eq["encoding_diagnostic_count"])

    invariants["arbitrary_split_equivalence"] = eq_failures == 0

    # 2. Adversarial nesting, bad UTF-8 bytes, and optimistic lock / stale invalidation checks
    with tempfile.TemporaryDirectory(prefix="agri_fuzz_") as tmp_dir:
        work_dir = data_dir or Path(tmp_dir)
        coord = PrescriptionPipelineCoordinator(work_dir)
        try:
            snap = coord.open_session(tractor_id="TR-FUZZ-ADV")
            adv_payload = (
                b'#PLOT id="P-ADV" name="bad\x80utf8";\n'
                b'@ENTER gate=(116.3205, 39.9102);\n'
                + b"(" * 20
                + b"bad_nested"
                + b")" * 20
                + b";\n"
                b'@SPRAY(chem="AZX-250", rate_ml_mu=32.0) '
                b'[poly:(116.3208,39.9106),(116.3228,39.9106),(116.3228,39.9120),(116.3208,39.9120)];\n'
            )
            res = coord.feed_chunk(snap.session_id, adv_payload, eof=True)
            invariants["resync_after_nesting_and_bad_utf8"] = (
                len(res.committed_actions) >= 2 and len(res.quarantined) >= 2
            )

            cur = coord.wal.get_active_fence()
            lock_rejected = False
            try:
                coord.publish_fence_update(
                    zones=cur.zones,
                    chemicals=cur.chemicals,
                    published_by="fuzz",
                    reason="stale expected version",
                    expected_version=cur.version + 99,
                )
            except OptimisticLockError:
                lock_rejected = True
            invariants["optimistic_lock_enforced"] = lock_rejected
        finally:
            coord.close()

    all_ok = all(invariants.values())
    return {
        "ok": all_ok,
        "seed": seed,
        "iterations": iters,
        "equivalence_failures": eq_failures,
        "quarantined_frames_observed": quarantine_total,
        "encoding_diagnostics_observed": encoding_recoveries,
        "invariants": invariants,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agri_prescribe_fsm",
        description="Autonomous agricultural sprayer Geo-Command streaming parser CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end spraying prescription demo")
    p_demo.add_argument("--data-dir", type=Path, default=None)

    p_bench = sub.add_parser("bench", help="Benchmark streaming throughput and peak memory")
    p_bench.add_argument("--items", type=int, default=600)
    p_bench.add_argument("--data-dir", type=Path, default=None)

    p_fuzz = sub.add_parser("fuzz", help="Run randomized split-equivalence and fault fuzzing")
    p_fuzz.add_argument("--seed", type=int, default=42)
    p_fuzz.add_argument("--iterations", type=int, default=40)
    p_fuzz.add_argument("--data-dir", type=Path, default=None)

    p_serve = sub.add_parser("serve", help="Start standard-library HTTP API server")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--data-dir", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        out = run_demo(args.data_dir)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 1
    if args.command == "bench":
        out = run_bench(items=args.items, data_dir=args.data_dir)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 1
    if args.command == "fuzz":
        out = run_fuzz(seed=args.seed, iterations=args.iterations, data_dir=args.data_dir)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["ok"] else 1
    if args.command == "serve":
        data_dir = args.data_dir or _default_data_dir()
        serve_http(host=args.host, port=args.port, data_dir=data_dir)
        return 0
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
