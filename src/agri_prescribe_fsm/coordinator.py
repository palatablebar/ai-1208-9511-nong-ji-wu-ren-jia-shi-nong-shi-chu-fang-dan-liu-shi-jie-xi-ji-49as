"""End-to-end streaming orchestrator coordinating all eight prescription subsystems."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import random
import tempfile
import threading
from typing import Any, Iterable

from agri_prescribe_fsm.farmland_wal_store import (
    ChemicalPolicy,
    CommittedRouteRecord,
    FarmlandWalStore,
    FenceMapSnapshot,
    NoSprayZone,
    SessionNotFoundError,
)
from agri_prescribe_fsm.geo_directive_lexer import (
    IncrementalGeoDirectiveLexer,
    LexerConfig,
)
from agri_prescribe_fsm.nofly_zone_guard import GuardConfig, NoFlyZoneGuardService
from agri_prescribe_fsm.outofbounds_quarantine import (
    OutOfBoundsQuarantineService,
    QuarantineConfig,
    QuarantineDecision,
    RecoveryAction,
)
from agri_prescribe_fsm.route_emit_arbiter import (
    ArbiterConfig,
    EmitStage,
    RouteDecision,
    RouteEmitArbiterService,
)
from agri_prescribe_fsm.spray_mission_fsm import (
    DirectiveKind,
    FsmConfig,
    MissionFault,
    MissionState,
    SprayMissionStateMachine,
)
from agri_prescribe_fsm.tractor_stream_intake import (
    IntakeConfig,
    SessionBufferSnapshot,
    TractorStreamIntakeService,
)
from agri_prescribe_fsm.utf8_field_decoder import (
    DecoderConfig,
    EncodingDiagnostic,
    EncodingIssueKind,
    IncrementalUtf8FieldDecoder,
)


@dataclass
class _SessionPipeline:
    decoder: IncrementalUtf8FieldDecoder
    lexer: IncrementalGeoDirectiveLexer
    fsm: SprayMissionStateMachine
    decoded_chunks: list[str]


@dataclass(frozen=True)
class ChunkProcessResult:
    """Structured output returned after feeding one raw byte chunk into a session."""

    session_id: str
    tractor_id: str
    bound_fence_version: int
    active_fence_version: int
    is_stale: bool
    fsm_state: str
    current_plot_id: str
    accepted_bytes: int
    chars_decoded: int
    early_emitted: tuple[RouteDecision, ...]
    committed_actions: tuple[RouteDecision, ...]
    quarantined: tuple[dict[str, Any], ...]
    encoding_diagnostics: tuple[EncodingDiagnostic, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "bound_fence_version": self.bound_fence_version,
            "active_fence_version": self.active_fence_version,
            "is_stale": self.is_stale,
            "fsm_state": self.fsm_state,
            "current_plot_id": self.current_plot_id,
            "accepted_bytes": self.accepted_bytes,
            "chars_decoded": self.chars_decoded,
            "early_emitted": [d.to_dict() for d in self.early_emitted],
            "committed_actions": [d.to_dict() for d in self.committed_actions],
            "quarantined": list(self.quarantined),
            "encoding_diagnostics": [d.to_dict() for d in self.encoding_diagnostics],
        }


@dataclass(frozen=True)
class FenceUpdateResult:
    """Result of publishing or rolling back a no-spray geofence map version."""

    fence: FenceMapSnapshot
    invalidated_sessions: tuple[str, ...]
    invalidated_quarantines: tuple[QuarantineDecision, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fence": self.fence.to_dict(),
            "invalidated_sessions": list(self.invalidated_sessions),
            "invalidated_quarantines": [q.to_dict() for q in self.invalidated_quarantines],
        }


def _load_defaults() -> dict[str, Any]:
    cfg_path = Path(__file__).resolve().parents[2] / "config" / "defaults.json"
    if cfg_path.is_file():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


class PrescriptionPipelineCoordinator:
    """High-level coordinator wiring intake, decoding, lexing, FSM, guard, and WAL store."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        intake_config: IntakeConfig | None = None,
        decoder_config: DecoderConfig | None = None,
        lexer_config: LexerConfig | None = None,
        fsm_config: FsmConfig | None = None,
        guard_config: GuardConfig | None = None,
        quarantine_config: QuarantineConfig | None = None,
        arbiter_config: ArbiterConfig | None = None,
    ) -> None:
        defaults = _load_defaults()
        db_cfg = defaults.get("database", {})
        in_cfg = defaults.get("intake", {})
        dec_cfg = defaults.get("decoder", {})
        lex_cfg = defaults.get("lexer", {})
        fsm_cfg = defaults.get("fsm", {})
        grd_cfg = defaults.get("guard", {})

        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        db_name = str(db_cfg.get("filename", "farmland_prescriptions.sqlite3"))

        self.wal = FarmlandWalStore(
            self._data_dir / db_name,
            busy_timeout_ms=int(db_cfg.get("busy_timeout_ms", 5000)),
        )
        self.intake = TractorStreamIntakeService(
            self.wal,
            config=intake_config
            or IntakeConfig(
                max_session_buffer_bytes=int(in_cfg.get("max_session_buffer_bytes", 65536)),
                max_global_buffer_bytes=int(in_cfg.get("max_global_buffer_bytes", 1048576)),
                compact_threshold_bytes=int(in_cfg.get("compact_threshold_bytes", 4096)),
            ),
        )
        self._decoder_cfg = decoder_config or DecoderConfig(
            strip_leading_bom=bool(dec_cfg.get("strip_leading_bom", True)),
            enable_gb18030_fallback=bool(dec_cfg.get("enable_gb18030_fallback", True)),
        )
        self._lexer_cfg = lexer_config or LexerConfig(
            max_token_chars=int(lex_cfg.get("max_token_chars", 4096)),
            max_nesting_depth=int(lex_cfg.get("max_nesting_depth", 12)),
            max_comment_depth=int(lex_cfg.get("max_comment_depth", 8)),
        )
        self._fsm_cfg = fsm_config or FsmConfig(
            max_directive_tokens=int(fsm_cfg.get("max_directive_tokens", 512)),
            max_consecutive_uturns=int(fsm_cfg.get("max_consecutive_uturns", 3)),
            min_polygon_vertices=int(fsm_cfg.get("min_polygon_vertices", 3)),
        )
        self.guard = NoFlyZoneGuardService(
            config=guard_config
            or GuardConfig(
                default_buffer_m=float(grd_cfg.get("default_buffer_m", 15.0)),
                max_segment_total_ml=float(grd_cfg.get("max_segment_total_ml", 50000.0)),
            )
        )
        self.quarantine = OutOfBoundsQuarantineService(
            self.wal, config=quarantine_config or QuarantineConfig()
        )
        self.arbiter = RouteEmitArbiterService(
            self.wal,
            self.guard,
            self.quarantine,
            config=arbiter_config or ArbiterConfig(),
        )
        self._lock = threading.RLock()
        self._pipelines: dict[str, _SessionPipeline] = {}

    def close(self) -> None:
        self.wal.close()

    def open_session(
        self, tractor_id: str, session_id: str | None = None
    ) -> SessionBufferSnapshot:
        with self._lock:
            snap = self.intake.open_session(tractor_id=tractor_id, session_id=session_id)
            self._pipelines[snap.session_id] = _SessionPipeline(
                decoder=IncrementalUtf8FieldDecoder(self._decoder_cfg),
                lexer=IncrementalGeoDirectiveLexer(self._lexer_cfg),
                fsm=SprayMissionStateMachine(self._fsm_cfg),
                decoded_chunks=[],
            )
            return snap

    def feed_chunk(
        self,
        session_id: str,
        data: bytes,
        *,
        eof: bool = False,
    ) -> ChunkProcessResult:
        with self._lock:
            pipe = self._pipelines.get(session_id)
            if pipe is None:
                raise SessionNotFoundError(f"No active pipeline for session {session_id}")

            receipt = self.intake.push_bytes(session_id, data, eof=eof)
            drained = self.intake.drain_bytes(session_id)
            decoded = pipe.decoder.feed(drained, eof=eof)
            if decoded.text:
                pipe.decoded_chunks.append(decoded.text)
            self.intake.record_decoded_progress(session_id, decoded.end_char_offset)

            bound_ver = receipt.bound_fence_version
            tractor_id = receipt.tractor_id
            lex_batch = pipe.lexer.feed_chunk(decoded, eof=eof)
            fsm_step = pipe.fsm.feed_lex_batch(lex_batch)

            quarantined: list[dict[str, Any]] = []
            early_emitted: list[RouteDecision] = []
            committed_actions: list[RouteDecision] = []

            ordered_events = (
                fsm_step.stream_events
                if fsm_step.stream_events
                else (*fsm_step.faults, *fsm_step.directives)
            )
            timeline: list[tuple[int, int, int, Any]] = []
            seq = 0
            for diag in decoded.diagnostics:
                if diag.kind not in (
                    EncodingIssueKind.BOM_STRIPPED,
                    EncodingIssueKind.GB18030_FALLBACK,
                ):
                    timeline.append((diag.char_offset, 0, seq, diag))
                    seq += 1
            for event in ordered_events:
                timeline.append((event.char_end, 1, seq, event))
                seq += 1
            timeline.sort(key=lambda item: (item[0], item[1], item[2]))

            for _, _, _, item in timeline:
                if isinstance(item, EncodingDiagnostic):
                    q_dec = self.quarantine.quarantine_encoding_anomaly(
                        session_id=session_id,
                        tractor_id=tractor_id,
                        fence_version=bound_ver,
                        issue_kind=item.kind.value,
                        byte_offset=item.byte_offset,
                        char_offset=item.char_offset,
                        raw_hex=item.raw_hex,
                    )
                    quarantined.append(q_dec.to_dict())
                    continue

                if isinstance(item, MissionFault):
                    q_dec = self.quarantine.quarantine_mission_fault(
                        session_id=session_id,
                        tractor_id=tractor_id,
                        fence_version=bound_ver,
                        fault=item,
                    )
                    quarantined.append(q_dec.to_dict())
                    if q_dec.recovery_action == RecoveryAction.HALT_SESSION:
                        self.arbiter.mark_session_halted(session_id)
                    continue

                decision = self.arbiter.arbitrate_directive(
                    session_id=session_id,
                    tractor_id=tractor_id,
                    bound_fence_version=bound_ver,
                    directive=item,
                )
                if decision is None:
                    continue
                if decision.stage == EmitStage.EARLY_EMIT:
                    early_emitted.append(decision)
                elif decision.stage in (
                    EmitStage.BUFFERED_COMMIT,
                    EmitStage.IDEMPOTENT_REPLAY,
                ):
                    committed_actions.append(decision)
                elif decision.stage == EmitStage.QUARANTINED and decision.quarantine:
                    quarantined.append(decision.quarantine)
                    # A blocked spray never constitutes spraying progress: re-apply
                    # the FSM's no-progress uturn streak so the next @UTURN cannot
                    # bypass REPEATED_UTURN_CYCLE on the strength of a rejected spray.
                    if item.kind == DirectiveKind.SPRAY:
                        pipe.fsm.restore_uturn_streak(item.pre_spray_uturns)
                    if (
                        decision.quarantine.get("recovery_action")
                        == RecoveryAction.HALT_SESSION.value
                    ):
                        self.arbiter.mark_session_halted(session_id)

            if eof and self.arbiter.pending_action_count(session_id) > 0:
                staged = self.arbiter.flush_staged_actions(
                    session_id=session_id,
                    tractor_id=tractor_id,
                    bound_fence_version=bound_ver,
                )
                for decision, staged_directive in staged:
                    if decision.approved:
                        committed_actions.append(decision)
                    elif decision.quarantine:
                        quarantined.append(decision.quarantine)
                        if staged_directive.kind == DirectiveKind.SPRAY:
                            pipe.fsm.restore_uturn_streak(
                                staged_directive.pre_spray_uturns
                            )
                        if (
                            decision.quarantine.get("recovery_action")
                            == RecoveryAction.HALT_SESSION.value
                        ):
                            self.arbiter.mark_session_halted(session_id)

            snap = self.intake.snapshot_session(session_id)
            return ChunkProcessResult(
                session_id=session_id,
                tractor_id=tractor_id,
                bound_fence_version=snap.bound_fence_version,
                active_fence_version=snap.active_fence_version,
                is_stale=snap.is_stale,
                fsm_state=fsm_step.state.value,
                current_plot_id=fsm_step.current_plot_id,
                accepted_bytes=receipt.accepted_bytes,
                chars_decoded=decoded.end_char_offset,
                early_emitted=tuple(early_emitted),
                committed_actions=tuple(committed_actions),
                quarantined=tuple(quarantined),
                encoding_diagnostics=decoded.diagnostics,
            )

    def publish_fence_update(
        self,
        *,
        zones: Iterable[NoSprayZone],
        chemicals: dict[str, ChemicalPolicy],
        published_by: str,
        reason: str,
        expected_version: int,
    ) -> FenceUpdateResult:
        with self._lock:
            new_fence = self.wal.publish_fence_version(
                zones=zones,
                chemicals=chemicals,
                published_by=published_by,
                reason=reason,
                expected_version=expected_version,
            )
            return self._invalidate_after_fence_change(new_fence)

    def rollback_fence_version(
        self,
        *,
        target_version: int,
        published_by: str,
        reason: str,
        expected_version: int,
    ) -> FenceUpdateResult:
        with self._lock:
            new_fence = self.wal.rollback_fence_version(
                target_version=target_version,
                published_by=published_by,
                reason=reason,
                expected_version=expected_version,
            )
            return self._invalidate_after_fence_change(new_fence)

    def rebind_session(self, session_id: str) -> SessionBufferSnapshot:
        with self._lock:
            snap = self.intake.rebind_session(session_id)
            pipe = self._pipelines.get(session_id)
            if pipe is not None:
                pipe.decoder.reset()
                pipe.lexer.reset()
                pipe.fsm.reset()
                pipe.decoded_chunks.clear()
            # A fresh fence binding is an explicit operator recovery action: clear
            # the halt latch, high-risk alarm streak, and withholding gate.
            self.arbiter.reset_session_safety(session_id)
            self.quarantine.record_clean_frame(session_id)
            return snap

    def session_decoded_text(self, session_id: str) -> str:
        with self._lock:
            pipe = self._pipelines.get(session_id)
            if pipe is None:
                raise SessionNotFoundError(f"Unknown session {session_id}")
            return "".join(pipe.decoded_chunks)

    def session_state(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            snap = self.intake.snapshot_session(session_id)
            wal_rec = self.wal.get_session(session_id)
            pipe = self._pipelines.get(session_id)
            fsm_state = pipe.fsm.state.value if pipe else MissionState.IDLE.value
            plot_id = pipe.fsm.current_plot_id if pipe else ""
            return {
                "intake": snap.to_dict(),
                "wal": wal_rec.to_dict(),
                "fsm_state": fsm_state,
                "current_plot_id": plot_id,
                "arbiter_stats": self.arbiter.stats(session_id).to_dict(),
                "safety_state": self.arbiter.session_safety_state(session_id).to_dict(),
            }

    def list_committed_routes(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[CommittedRouteRecord]:
        return self.wal.list_committed_routes(session_id=session_id, limit=limit)

    def _invalidate_after_fence_change(
        self, new_fence: FenceMapSnapshot
    ) -> FenceUpdateResult:
        stale_ids = self.intake.sync_stale_sessions(new_fence.version)
        quarantines: list[QuarantineDecision] = []
        for sid in stale_ids:
            self.intake.evict_session_buffer(sid)
            pipe = self._pipelines.get(sid)
            partial = pipe.fsm.abort_partial_frame() if pipe is not None else None
            bound_ver = self.intake.bound_fence_version(sid)
            tractor_id = self.intake.tractor_id_for(sid)
            recs = self.arbiter.invalidate_session_pending(
                session_id=sid,
                tractor_id=tractor_id,
                old_fence_version=bound_ver,
                new_fence_version=new_fence.version,
                partial_frame=partial,
            )
            quarantines.extend(recs)
        return FenceUpdateResult(
            fence=new_fence,
            invalidated_sessions=tuple(stale_ids),
            invalidated_quarantines=tuple(quarantines),
        )


def _canonicalize_events(
    early: list[RouteDecision],
    committed: list[RouteDecision],
    quarantined: list[dict[str, Any]],
    enc_diags: list[EncodingDiagnostic],
) -> dict[str, Any]:
    def _norm_decision(dec: RouteDecision) -> dict[str, Any]:
        return {
            "stage": dec.stage.value,
            "approved": dec.approved,
            "plot_id": dec.plot_id,
            "directive_kind": dec.directive_kind,
            "fence_version": dec.fence_version,
            "deduplicated": dec.deduplicated,
            "char_start": dec.char_start,
            "char_end": dec.char_end,
            "payload": dec.payload,
            "guard_verdict": dec.guard_verdict,
        }

    def _norm_q(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "fault_code": item["fault_code"],
            "severity": item["severity"],
            "char_start": item["char_start"],
            "char_end": item["char_end"],
            "recovery_action": item["recovery_action"],
        }

    return {
        "early_emitted": [_norm_decision(d) for d in early],
        "committed_actions": [_norm_decision(d) for d in committed],
        "quarantined": [_norm_q(q) for q in quarantined],
        "encoding_diagnostics": [d.to_dict() for d in enc_diags],
    }


def verify_chunk_split_equivalence(
    payload: bytes,
    *,
    seed: int = 42,
    tractor_id: str = "TR-EQ-01",
) -> dict[str, Any]:
    """Verify bit-for-bit event equivalence across single, 1-byte, and random chunk splits."""
    rng = random.Random(seed)
    random_slices: list[bytes] = []
    pos = 0
    while pos < len(payload):
        step = rng.randint(1, 17)
        random_slices.append(payload[pos : pos + step])
        pos += step

    modes: dict[str, list[bytes]] = {
        "single_chunk": [payload],
        "one_byte": [payload[i : i + 1] for i in range(len(payload))],
        "random_chunks": random_slices,
    }

    canonical_by_mode: dict[str, dict[str, Any]] = {}
    decoded_by_mode: dict[str, str] = {}

    for mode_name, chunks in modes.items():
        with tempfile.TemporaryDirectory(prefix=f"agri_eq_{mode_name}_") as tmp_dir:
            coord = PrescriptionPipelineCoordinator(tmp_dir)
            try:
                snap = coord.open_session(tractor_id=tractor_id, session_id=f"eq-{mode_name}")
                early: list[RouteDecision] = []
                committed: list[RouteDecision] = []
                quarantined: list[dict[str, Any]] = []
                enc_diags: list[EncodingDiagnostic] = []
                if not chunks:
                    res = coord.feed_chunk(snap.session_id, b"", eof=True)
                    early.extend(res.early_emitted)
                    committed.extend(res.committed_actions)
                    quarantined.extend(res.quarantined)
                    enc_diags.extend(res.encoding_diagnostics)
                else:
                    for idx, piece in enumerate(chunks):
                        is_last = idx == len(chunks) - 1
                        res = coord.feed_chunk(snap.session_id, piece, eof=is_last)
                        early.extend(res.early_emitted)
                        committed.extend(res.committed_actions)
                        quarantined.extend(res.quarantined)
                        enc_diags.extend(res.encoding_diagnostics)
                decoded_by_mode[mode_name] = coord.session_decoded_text(snap.session_id)
                canonical_by_mode[mode_name] = _canonicalize_events(
                    early, committed, quarantined, enc_diags
                )
            finally:
                coord.close()

    base = canonical_by_mode["single_chunk"]
    base_text = decoded_by_mode["single_chunk"]
    diffs: list[str] = []
    for mode_name in ("one_byte", "random_chunks"):
        if decoded_by_mode[mode_name] != base_text:
            diffs.append(f"decoded_text mismatch for {mode_name}")
        if canonical_by_mode[mode_name] != base:
            diffs.append(f"event_stream mismatch for {mode_name}")

    return {
        "equivalent": not diffs,
        "payload_bytes": len(payload),
        "decoded_chars": len(base_text),
        "early_emitted_count": len(base["early_emitted"]),
        "committed_action_count": len(base["committed_actions"]),
        "quarantined_count": len(base["quarantined"]),
        "encoding_diagnostic_count": len(base["encoding_diagnostics"]),
        "diffs": diffs,
    }
