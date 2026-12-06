"""
tests/unit/test_ws06_wal_and_audit.py

Stage 6M Phase 8 WS-06 Unit and WAL Transaction Tests
=======================================================
Authorised scope: WS-06 unit and transaction verification only (no WS-07
multi-window crash campaign or storage performance benchmarking, no GPU, no
real audio/transcripts, no corrected-loss switch).
"""

from __future__ import annotations

import copy
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Tuple

import numpy as np
import pytest
import torch
import torch.nn as nn

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import cloud.kaggle.run_stage6m_cohort3_kaggle_benchmark as runner
from dsg_ctta.adaptation.safe_update import (
    AtomicCandidateManager,
    FatalRollbackCorruptionError,
    compute_optimizer_state_hash,
)
from dsg_ctta.controller.shadow import compute_model_parameter_hash


class ToyLayerNormCTC(nn.Module):
    """Minimal synthetic LayerNorm-only adaptable CTC model for unit tests."""

    def __init__(self, hidden: int = 6, vocab: int = 8, seed: int = 0):
        super().__init__()
        torch.manual_seed(seed)
        self.proj = nn.Linear(4, hidden)
        self.layer_norm = nn.LayerNorm(hidden)
        self.head = nn.Linear(hidden, vocab)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.head(self.layer_norm(self.proj(x)))


def _make_three_arms() -> Tuple[
    nn.Module,
    nn.Module,
    torch.optim.Optimizer,
    AtomicCandidateManager,
    nn.Module,
    torch.optim.Optimizer,
    AtomicCandidateManager,
]:
    arm1 = ToyLayerNormCTC(seed=101)
    for p in arm1.parameters():
        p.requires_grad = False
    arm1.eval()

    arm2 = copy.deepcopy(arm1)
    arm2.eval()
    arm2_opt = runner.setup_suta_optimizer(arm2, lr=1e-3)
    arm2_mgr = AtomicCandidateManager(live_model=arm2, live_optimizer=arm2_opt, device="cpu")

    arm3 = copy.deepcopy(arm1)
    arm3.eval()
    arm3_opt = runner.setup_suta_optimizer(arm3, lr=1e-3)
    arm3_mgr = AtomicCandidateManager(live_model=arm3, live_optimizer=arm3_opt, device="cpu")
    return arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr


def _step_model(model: nn.Module, opt: torch.optim.Optimizer, seed: int = 1) -> None:
    torch.manual_seed(seed)
    x = torch.randn(2, 5, 4)
    opt.zero_grad()
    loss = (model(x) ** 2).mean()
    loss.backward()
    opt.step()


def _make_repro_meta(
    git_commit: str = "deadbeef1234",
    runner_sha: str = "a" * 64,
    src_tree_sha: str = "f" * 64,
    config_hash: str = "b" * 64,
    manifest_hash: str = "c" * 64,
    ledger_hash: str = "d" * 64,
    python_version: str = "3.11.9",
    torch_version: str = "2.11.0+cpu",
    transformers_version: str = "5.17.0",
    numpy_version: str = "1.26.4",
    cuda_version: str = "NONE",
    device_type: str = "cpu",
    hf_model_commit_hash: str = runner.PINNED_HF_REVISION,
    hf_processor_hash: str = "1" * 64,
) -> Dict[str, Any]:
    return {
        "protocol_version": runner.PROTOCOL_VERSION,
        "optimizer_policy_id": runner.OPTIMIZER_POLICY_ID,
        "implementation_git_commit": git_commit,
        "implementation_git_branch": "stage6m-phase8-remediation",
        "implementation_git_dirty": False,
        "runner_sha256": runner_sha,
        "dsg_ctta_tree_sha256": src_tree_sha,
        "config_hash": config_hash,
        "dataset_manifest_hash": manifest_hash,
        "ledger_sha256": ledger_hash,
        "python_version": python_version,
        "torch_version": torch_version,
        "transformers_version": transformers_version,
        "numpy_version": numpy_version,
        "cuda_version": cuda_version,
        "device_type": device_type,
        "hf_model_commit_hash": hf_model_commit_hash,
        "hf_processor_hash": hf_processor_hash,
    }


def _make_stream_payload(win_idx: int, tag: str = "hyp") -> str:
    lines = []
    for k in range(runner.WINDOW_SIZE_K):
        rec = {
            "window_idx": win_idx,
            "recording_id": f"rec_{win_idx:04d}_{k}",
            "speaker_id": f"spk_{k}",
            "stratum_code": "us",
            "hyp_arm1": f"{tag}_a1_{win_idx}_{k}",
            "hyp_arm2": f"{tag}_a2_{win_idx}_{k}",
            "hyp_arm3": f"{tag}_a3_{win_idx}_{k}",
        }
        lines.append(json.dumps(rec) + "\n")
    return "".join(lines)


def _make_valid_audit_record(
    run_id: str,
    win_idx: int,
    m_before: str,
    m_after: str,
    o_before: str | None,
    o_after: str | None,
    reason: str = "gate_reject",
    failure_stage: str | None = None,
    failure_message: str | None = None,
    num_status: str | None = "SUCCESS_FINITE",
    num_fail_reason: str | None = None,
    cache_hit: bool | None = False,
) -> Dict[str, Any]:
    flag_map = {
        "gate_accept": True,
        "gate_reject": False,
        "numerical_guard": None,
        "gate_error": None,
        "prediction_only": None,
        "unexpected_incomplete": None,
    }
    gate_called = reason in ("gate_accept", "gate_reject") or (
        reason == "gate_error" and failure_stage in ("promotion_failure", "fatal_rollback_corruption")
    )
    return {
        "schema_version": "2.1",
        "run_id": run_id,
        "window_idx": win_idx,
        "timestamp_utc_start": "2026-12-06T12:00:00+00:00",
        "timestamp_utc_end": "2026-12-06T12:00:01+00:00",
        "arm3_acceptance_flag": flag_map[reason],
        "arm3_decision_reason": reason,
        "candidate_promoted": reason == "gate_accept",
        "arm3_numerical_status": num_status,
        "arm3_live_model_hash_before": m_before,
        "arm3_live_model_hash_after": m_after,
        "arm3_live_optimizer_hash_before": o_before,
        "arm3_live_optimizer_hash_after": o_after,
        "failure_stage": failure_stage,
        "failure_message": failure_message,
        "gate_delta_r": -0.5 if gate_called else None,
        "gate_ucb_r": 0.1 if gate_called else None,
        "gate_ucb_max_group": 0.4 if gate_called else None,
        "gate_worst_group": "us" if gate_called else None,
        "gate_ucb_d": -0.2 if gate_called else None,
        "gate_z_obf": 2.0 if gate_called else None,
        "gate_rejection_reasons": ([] if reason == "gate_accept" else ["non_inferiority"]) if gate_called else None,
        "live_error_cache_hit": cache_hit,
        "arm3_numerical_failure_reason": num_fail_reason,
    }


def test_schema_v21_field_inventory_and_locked_runner_constraints():
    assert len(runner.AUDIT_REQUIRED_KEYS) == 11
    assert len(runner.AUDIT_CONDITIONAL_KEYS) == 13
    assert len(runner.AUDIT_ALL_24_KEYS) == 24
    assert set(runner.AUDIT_REQUIRED_KEYS).isdisjoint(runner.AUDIT_CONDITIONAL_KEYS)
    assert "_finalized" not in runner.AUDIT_ALL_24_KEYS
    for forbidden in ("loss_ent", "loss_mcc", "loss_div", "arm2_numerical_status"):
        assert forbidden not in runner.AUDIT_ALL_24_KEYS

    src_text = Path(runner.__file__).read_text(encoding="utf-8")
    assert "compute_masked_suta_loss_corrected" not in src_text
    assert "continue  # WS-06:" not in src_text


@pytest.mark.parametrize(
    "reason,failure_stage,failure_message,num_status,num_fail_reason,cache_hit,is_terminal",
    [
        ("gate_accept", None, None, "SUCCESS_FINITE", None, True, False),
        ("gate_reject", None, None, "SUCCESS_FINITE", None, False, False),
        ("numerical_guard", "numerical_guard", "non-finite loss", "FAILED_NONFINITE_LOSS", "non-finite loss", None, False),
        ("gate_error", "sentinel_inference", "oom", "SUCCESS_FINITE", None, False, False),
        ("gate_error", "gate_evaluation", "bad input", "SUCCESS_FINITE", None, True, False),
        ("gate_error", "promotion_failure", "rollback ok", "SUCCESS_FINITE", None, True, False),
        ("prediction_only", None, None, None, None, None, True),
        ("unexpected_incomplete", "unexpected", "unhandled", "SUCCESS_FINITE", None, None, False),
    ],
)
def test_schema_v21_validator_accepts_valid_and_rejects_violations(
    reason, failure_stage, failure_message, num_status, num_fail_reason, cache_hit, is_terminal
):
    m_hash = "1" * 64
    o_hash = None if is_terminal else ("2" * 64)
    m_after = ("3" * 64) if reason == "gate_accept" else m_hash
    o_after = ("4" * 64) if reason == "gate_accept" else o_hash
    rec = _make_valid_audit_record(
        run_id=str(uuid.uuid4()),
        win_idx=0,
        m_before=m_hash,
        m_after=m_after,
        o_before=o_hash,
        o_after=o_after,
        reason=reason,
        failure_stage=failure_stage,
        failure_message=failure_message,
        num_status=num_status,
        num_fail_reason=num_fail_reason,
        cache_hit=cache_hit,
    )
    runner.validate_window_audit_record_v21(rec)

    bad_extra = dict(rec)
    bad_extra["_finalized"] = True
    with pytest.raises(runner.AuditSchemaValidationError):
        runner.validate_window_audit_record_v21(bad_extra)

    bad_missing = dict(rec)
    bad_missing.pop("schema_version")
    with pytest.raises(runner.AuditSchemaValidationError):
        runner.validate_window_audit_record_v21(bad_missing)

    bad_marker = dict(rec)
    bad_marker["arm3_live_model_hash_after"] = "HASH_CAPTURE_FAILED:RuntimeError:boom"
    with pytest.raises(runner.AuditSchemaValidationError):
        runner.validate_window_audit_record_v21(bad_marker, allow_hash_failure_marker=False)

    if rec["gate_delta_r"] is not None:
        bad_nan = dict(rec)
        bad_nan["gate_delta_r"] = float("nan")
        with pytest.raises(runner.AuditSchemaValidationError):
            runner.validate_window_audit_record_v21(bad_nan)


def test_centralized_finalizer_double_call_and_hash_capture_failure():
    _, _, _, _, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    ctx = runner.WindowAuditContext.initialize(
        run_id="run-001",
        window_idx=0,
        is_terminal=False,
        arm3_manager=arm3_mgr,
    )
    rec, hash_exc = ctx.finalize_window_record(
        arm3_manager=arm3_mgr,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        is_terminal=False,
    )
    assert hash_exc is None
    assert rec["arm3_decision_reason"] == "unexpected_incomplete"
    assert rec["failure_stage"] == "unexpected"
    assert set(rec.keys()) == runner.AUDIT_ALL_24_KEYS

    with pytest.raises(RuntimeError):
        ctx.finalize_window_record(
            arm3_manager=arm3_mgr,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            is_terminal=False,
        )

    # Non-swallowed hash capture failure check (L-14)
    ctx2 = runner.WindowAuditContext.initialize(
        run_id="run-001",
        window_idx=1,
        is_terminal=False,
        arm3_manager=arm3_mgr,
    )
    ctx2.mark_gate_decision(
        gate_result=type(
            "D",
            (),
            {
                "passed_gate": False,
                "delta_r": 0.0,
                "ucb_r": 0.1,
                "ucb_max_group": 0.2,
                "worst_group": "us",
                "ucb_d": 0.0,
                "z_obf": 2.0,
                "rejection_reasons": ["fail"],
            },
        )(),
        cache_hit=True,
    )
    orig_fn = arm3_mgr.get_live_optimizer_hash

    def broken_opt_hash():
        raise RuntimeError("corrupt optimizer tensor")

    arm3_mgr.get_live_optimizer_hash = broken_opt_hash
    try:
        rec2, hash_exc2 = ctx2.finalize_window_record(
            arm3_manager=arm3_mgr,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            is_terminal=False,
        )
    finally:
        arm3_mgr.get_live_optimizer_hash = orig_fn

    assert hash_exc2 is not None
    assert rec2["arm3_live_optimizer_hash_after"].startswith("HASH_CAPTURE_FAILED:RuntimeError:")
    assert rec2["arm3_decision_reason"] == "gate_error"
    assert rec2["failure_stage"] == "hash_capture"
    assert rec2["candidate_promoted"] is False


def test_wal_double_buffering_archival_snapshots_and_write_error_propagation(tmp_path: Path, monkeypatch):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    active_slot = None
    for win_idx in range(3):
        _step_model(arm2, arm2_opt, seed=win_idx + 10)
        m_hash = arm3_mgr.get_live_model_hash()
        o_hash = arm3_mgr.get_live_optimizer_hash()
        audit_rec = _make_valid_audit_record(
            run_id=run_id,
            win_idx=win_idx,
            m_before=m_hash,
            m_after=m_hash,
            o_before=o_hash,
            o_after=o_hash,
            reason="gate_reject",
        )
        active_slot, _ = runner.commit_window_transaction(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            win_idx=win_idx,
            num_windows=4,
            checkpoint_interval=2,
            run_id=run_id,
            active_slot=active_slot,
            arm1_model=arm1,
            arm2_model=arm2,
            arm2_optimizer=arm2_opt,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            pending_stream_payload_utf8=_make_stream_payload(win_idx),
            audit_record=audit_rec,
            reproducibility_metadata=repro,
        )
        expected_slot = "frontier_slot_a.pt" if win_idx % 2 == 0 else "frontier_slot_b.pt"
        assert active_slot == expected_slot
        assert json.loads(pointer.read_text(encoding="utf-8"))["state_file"] == expected_slot
        wal_data = json.loads((ckpt_dir / runner.WAL_FILENAME).read_text(encoding="utf-8"))
        assert wal_data["wal_state"] == "COMMITTED"
        assert wal_data["window_idx"] == win_idx

    # Archival milestone at win_idx=1 ((1+1)%2 == 0) only
    assert (ckpt_dir / "state_win_0001.pt").exists()
    assert not (ckpt_dir / "state_win_0000.pt").exists()
    assert not (ckpt_dir / "state_win_0002.pt").exists()
    assert len(audit_jsonl.read_text(encoding="utf-8").splitlines()) == 3
    assert len(records_jsonl.read_text(encoding="utf-8").splitlines()) == 3 * runner.WINDOW_SIZE_K

    # Logging/fsync write error must propagate, never silently continue (L-07)
    def failing_truncate_append(*args, **kwargs):
        raise OSError("simulated disk write error")

    monkeypatch.setattr(runner, "_truncate_append_and_fsync", failing_truncate_append)
    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    with pytest.raises(OSError, match="simulated disk write error"):
        runner.commit_window_transaction(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            win_idx=3,
            num_windows=4,
            checkpoint_interval=2,
            run_id=run_id,
            active_slot=active_slot,
            arm1_model=arm1,
            arm2_model=arm2,
            arm2_optimizer=arm2_opt,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            pending_stream_payload_utf8=_make_stream_payload(3),
            audit_record=_make_valid_audit_record(
                run_id=run_id,
                win_idx=3,
                m_before=m_hash,
                m_after=m_hash,
                o_before=None,
                o_after=None,
                reason="prediction_only",
                num_status=None,
                cache_hit=None,
            ),
            reproducibility_metadata=repro,
        )


def test_wal_prepared_rollforward_window0_and_torn_audit_tail_no_replay(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    # Prepare Window 0 (NO checkpoint_latest.json exists yet) and write torn tail garbage to JSONLs
    _step_model(arm2, arm2_opt, seed=7)
    arm2_expected_hash = compute_model_parameter_hash(arm2)
    arm2_opt_expected_hash = compute_optimizer_state_hash(arm2_opt)
    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    stream0 = _make_stream_payload(0)
    audit0 = _make_valid_audit_record(
        run_id=run_id,
        win_idx=0,
        m_before=m_hash,
        m_after=m_hash,
        o_before=o_hash,
        o_after=o_hash,
        reason="gate_reject",
    )
    runner.stage_and_prepare_wal_transaction(
        checkpoint_dir=ckpt_dir,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=0,
        num_windows=4,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        pending_stream_payload_utf8=stream0,
        audit_record=audit0,
        reproducibility_metadata=repro,
    )
    # Simulate crash halfway through writing JSONLs before checkpoint_latest.json exists
    records_jsonl.write_text(stream0[:25], encoding="utf-8")
    audit_jsonl.write_text('{"schema_version": "2.1", "broken_tail', encoding="utf-8")
    assert not pointer.exists()

    # Recover into fresh unadapted models: must roll-forward Window 0 without replay!
    r_arm1, r_arm2, r_arm2_opt, _, r_arm3, r_arm3_opt, _ = _make_three_arms()
    start_win, rec_run_id, rec_slot = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=4,
        num_updates=3,
        num_clips=16,
        device=torch.device("cpu"),
        arm1_model=r_arm1,
        arm2_model=r_arm2,
        arm2_optimizer=r_arm2_opt,
        arm3_model=r_arm3,
        arm3_optimizer=r_arm3_opt,
        expected_repro_meta=repro,
        authorize_gate_error_resume=False,
    )
    assert start_win == 1
    assert rec_run_id == run_id
    assert rec_slot == "frontier_slot_a.pt"
    assert pointer.exists()
    assert compute_model_parameter_hash(r_arm2) == arm2_expected_hash
    assert compute_optimizer_state_hash(r_arm2_opt) == arm2_opt_expected_hash
    assert json.loads((ckpt_dir / runner.WAL_FILENAME).read_text(encoding="utf-8"))["wal_state"] == "COMMITTED"
    assert len(audit_jsonl.read_text(encoding="utf-8").splitlines()) == 1
    assert records_jsonl.read_text(encoding="utf-8") == stream0

    # Window 1: test Case C (pointer already updated to win=1 while WAL still PREPARED)
    _step_model(r_arm2, r_arm2_opt, seed=9)
    arm2_w1_hash = compute_model_parameter_hash(r_arm2)
    stream1 = _make_stream_payload(1)
    audit1 = _make_valid_audit_record(
        run_id=run_id,
        win_idx=1,
        m_before=m_hash,
        m_after=m_hash,
        o_before=o_hash,
        o_after=o_hash,
        reason="gate_reject",
    )
    wal1 = runner.stage_and_prepare_wal_transaction(
        checkpoint_dir=ckpt_dir,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=1,
        num_windows=4,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=rec_slot,
        arm1_model=r_arm1,
        arm2_model=r_arm2,
        arm2_optimizer=r_arm2_opt,
        arm3_model=r_arm3,
        arm3_optimizer=r_arm3_opt,
        pending_stream_payload_utf8=stream1,
        audit_record=audit1,
        reproducibility_metadata=repro,
    )
    runner.append_wal_logs_and_fsync(
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        wal_payload=wal1,
    )
    runner.commit_wal_frontier_pointer(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        wal_payload=wal1,
    )
    # Simulate crash right AFTER pointer replaced BEFORE WAL marked COMMITTED
    assert json.loads((ckpt_dir / runner.WAL_FILENAME).read_text(encoding="utf-8"))["wal_state"] == "PREPARED"
    assert json.loads(pointer.read_text(encoding="utf-8"))["completed_window_idx"] == 1

    c_arm1, c_arm2, c_arm2_opt, _, c_arm3, c_arm3_opt, _ = _make_three_arms()
    start_win2, _, rec_slot2 = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=4,
        num_updates=3,
        num_clips=16,
        device=torch.device("cpu"),
        arm1_model=c_arm1,
        arm2_model=c_arm2,
        arm2_optimizer=c_arm2_opt,
        arm3_model=c_arm3,
        arm3_optimizer=c_arm3_opt,
        expected_repro_meta=repro,
        authorize_gate_error_resume=False,
    )
    assert start_win2 == 2
    assert rec_slot2 == "frontier_slot_b.pt"
    assert compute_model_parameter_hash(c_arm2) == arm2_w1_hash
    assert json.loads((ckpt_dir / runner.WAL_FILENAME).read_text(encoding="utf-8"))["wal_state"] == "COMMITTED"


def test_rollback_before_wal_prepared_prevents_arm2_double_adaptation(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    # Commit window 0 cleanly
    _step_model(arm2, arm2_opt, seed=1)
    arm2_w0_hash = compute_model_parameter_hash(arm2)
    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    active_slot, _ = runner.commit_window_transaction(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=0,
        num_windows=3,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        pending_stream_payload_utf8=_make_stream_payload(0),
        audit_record=_make_valid_audit_record(run_id, 0, m_hash, m_hash, o_hash, o_hash),
        reproducibility_metadata=repro,
    )

    # Simulate window 1 where Arm 2 stepped in RAM AND inactive slot_b was even staged (T5),
    # BEFORE T6 WAL_PREPARED! Leave stray .tmp file behind.
    _step_model(arm2, arm2_opt, seed=2)
    assert compute_model_parameter_hash(arm2) != arm2_w0_hash
    (ckpt_dir / ".frontier_slot_b.pt.tmp").write_bytes(b"torn")
    runner.stage_frontier_slot(
        checkpoint_dir=ckpt_dir,
        target_slot_name="frontier_slot_b.pt",
        win_idx=1,
        run_id=run_id,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        records_jsonl_lines=8,
        records_jsonl_bytes=100,
        records_jsonl_sha256="0" * 64,
        audit_jsonl_lines=2,
        audit_jsonl_bytes=200,
        audit_jsonl_sha256="0" * 64,
        reproducibility_metadata=repro,
    )

    # Restart MUST roll back to window 0 frontier_slot_a.pt (Arm 2 exact W=0 hash), ignoring slot_b!
    r_arm1, r_arm2, r_arm2_opt, _, r_arm3, r_arm3_opt, _ = _make_three_arms()
    start_win, _, rec_slot = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=3,
        num_updates=2,
        num_clips=12,
        device=torch.device("cpu"),
        arm1_model=r_arm1,
        arm2_model=r_arm2,
        arm2_optimizer=r_arm2_opt,
        arm3_model=r_arm3,
        arm3_optimizer=r_arm3_opt,
        expected_repro_meta=repro,
        authorize_gate_error_resume=False,
    )
    assert start_win == 1
    assert rec_slot == "frontier_slot_a.pt"
    assert compute_model_parameter_hash(r_arm2) == arm2_w0_hash
    assert not (ckpt_dir / ".frontier_slot_b.pt.tmp").exists()


def test_audit_scan_detects_duplicates_missing_beyond_checkpoint_chain_and_run_id(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    slot, _ = runner.commit_window_transaction(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=0,
        num_windows=3,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        pending_stream_payload_utf8=_make_stream_payload(0),
        audit_record=_make_valid_audit_record(run_id, 0, m_hash, m_hash, o_hash, o_hash),
        reproducibility_metadata=repro,
    )
    orig_audit = audit_jsonl.read_text(encoding="utf-8")

    # 1. Records beyond checkpoint without PREPARED WAL
    extra_rec = _make_valid_audit_record(run_id, 1, m_hash, m_hash, o_hash, o_hash)
    audit_jsonl.write_text(orig_audit + json.dumps(extra_rec) + "\n", encoding="utf-8")
    with pytest.raises(runner.RecordsBeyondCheckpointError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=0, num_windows=3, num_updates=2)

    # 2. Duplicate window index
    dup_rec = _make_valid_audit_record(run_id, 0, m_hash, m_hash, o_hash, o_hash)
    audit_jsonl.write_text(orig_audit + json.dumps(dup_rec) + "\n", encoding="utf-8")
    with pytest.raises(runner.DuplicateAuditRecordError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=0, num_windows=3, num_updates=2)

    # 3. Missing window index gap
    audit_jsonl.write_text(json.dumps(extra_rec) + "\n", encoding="utf-8")
    with pytest.raises(runner.MissingAuditRecordError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=1, num_windows=3, num_updates=2)

    # 4. Run ID mismatch
    foreign_rec = _make_valid_audit_record("different-run-id", 0, m_hash, m_hash, o_hash, o_hash)
    audit_jsonl.write_text(json.dumps(foreign_rec) + "\n", encoding="utf-8")
    with pytest.raises(runner.RunIdMismatchError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=0, num_windows=3, num_updates=2)

    # 5. Hash chain discontinuity between w0.after and w1.before
    broken_chain_rec1 = _make_valid_audit_record(run_id, 1, "f" * 64, "f" * 64, o_hash, o_hash)
    audit_jsonl.write_text(orig_audit + json.dumps(broken_chain_rec1) + "\n", encoding="utf-8")
    with pytest.raises(runner.AuditChainIntegrityError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=1, num_windows=3, num_updates=2)

    # 6. Malformed JSON line
    audit_jsonl.write_text("{corrupt_json\n", encoding="utf-8")
    with pytest.raises(runner.AuditLogCorruptionError):
        runner.scan_window_audit_log(audit_jsonl, run_id, committed_win=0, num_windows=3, num_updates=2)


def test_u06_recoverable_gate_error_commit_then_halt_and_resume_authorization(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    # Window 0: Arm 2 adapts validly; Arm 3 encounters recoverable gate_evaluation error
    _step_model(arm2, arm2_opt, seed=31)
    arm2_expected = compute_model_parameter_hash(arm2)
    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    ctx = runner.WindowAuditContext.initialize(
        run_id=run_id, window_idx=0, is_terminal=False, arm3_manager=arm3_mgr
    )
    ctx.record["arm3_numerical_status"] = "SUCCESS_FINITE"
    ctx.mark_gate_error(
        failure_stage="gate_evaluation",
        failure_message="ValueError: injected gate error",
        cache_hit=False,
    )
    audit0, hash_exc = ctx.finalize_window_record(
        arm3_manager=arm3_mgr, arm3_model=arm3, arm3_optimizer=arm3_opt, is_terminal=False
    )
    assert hash_exc is None

    with pytest.raises(runner.RecoverableGateErrorHalt):
        runner.commit_and_handle_window_outcome(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            win_idx=0,
            num_windows=4,
            checkpoint_interval=50,
            run_id=run_id,
            active_slot=None,
            arm1_model=arm1,
            arm2_model=arm2,
            arm2_optimizer=arm2_opt,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            pending_stream_payload_utf8=_make_stream_payload(0),
            audit_record=audit0,
            reproducibility_metadata=repro,
        )

    # Distinct RUN_HALTED_GATE_ERROR marker exists; RUN_HALTED_CORRUPTION.lock does NOT
    gate_marker = ckpt_dir / runner.GATE_ERROR_HALT_FILENAME
    corr_lock = ckpt_dir / runner.CORRUPTION_HALT_LOCK_FILENAME
    assert gate_marker.exists()
    assert not corr_lock.exists()
    assert json.loads(pointer.read_text(encoding="utf-8"))["completed_window_idx"] == 0
    assert json.loads(audit_jsonl.read_text(encoding="utf-8").splitlines()[0])["failure_stage"] == "gate_evaluation"

    # Resume WITHOUT authorization must fail closed
    r_arm1, r_arm2, r_arm2_opt, _, r_arm3, r_arm3_opt, _ = _make_three_arms()
    with pytest.raises(runner.WS06IntegrityError, match="RUN_HALTED_GATE_ERROR"):
        runner.reconcile_and_recover(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            num_windows=4,
            num_updates=3,
            num_clips=16,
            device=torch.device("cpu"),
            arm1_model=r_arm1,
            arm2_model=r_arm2,
            arm2_optimizer=r_arm2_opt,
            arm3_model=r_arm3,
            arm3_optimizer=r_arm3_opt,
            expected_repro_meta=repro,
            authorize_gate_error_resume=False,
        )

    # Resume WITH authorization but changed runner SHA / src tree / config / git / runtime / HF provenance MUST FAIL CLOSED
    for changed_repro in (
        _make_repro_meta(runner_sha="e" * 64),
        _make_repro_meta(src_tree_sha="9" * 64),
        _make_repro_meta(git_commit="cafebabe5678"),
        _make_repro_meta(config_hash="7" * 64),
        _make_repro_meta(hf_model_commit_hash="0" * 40),
        _make_repro_meta(hf_processor_hash="8" * 64),
        _make_repro_meta(torch_version="2.99.0"),
        _make_repro_meta(transformers_version="9.99.0"),
        _make_repro_meta(cuda_version="12.4"),
        _make_repro_meta(device_type="cuda"),
    ):
        with pytest.raises(runner.ReproducibilityMismatchError):
            runner.reconcile_and_recover(
                checkpoint_dir=ckpt_dir,
                checkpoint_pointer=pointer,
                records_jsonl=records_jsonl,
                audit_jsonl=audit_jsonl,
                num_windows=4,
                num_updates=3,
                num_clips=16,
                device=torch.device("cpu"),
                arm1_model=r_arm1,
                arm2_model=r_arm2,
                arm2_optimizer=r_arm2_opt,
                arm3_model=r_arm3,
                arm3_optimizer=r_arm3_opt,
                expected_repro_meta=changed_repro,
                authorize_gate_error_resume=True,
            )

    # Resume WITH explicit authorization + identical metadata advances cleanly to window 1 with Arm 2 preserved!
    start_win, _, _ = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=4,
        num_updates=3,
        num_clips=16,
        device=torch.device("cpu"),
        arm1_model=r_arm1,
        arm2_model=r_arm2,
        arm2_optimizer=r_arm2_opt,
        arm3_model=r_arm3,
        arm3_optimizer=r_arm3_opt,
        expected_repro_meta=repro,
        authorize_gate_error_resume=True,
    )
    assert start_win == 1
    assert not gate_marker.exists()
    assert compute_model_parameter_hash(r_arm2) == arm2_expected


def test_fatal_rollback_corruption_quarantine_and_permanent_resume_block(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    # Commit window 0 cleanly
    m_hash = arm3_mgr.get_live_model_hash()
    o_hash = arm3_mgr.get_live_optimizer_hash()
    runner.commit_window_transaction(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=0,
        num_windows=4,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        pending_stream_payload_utf8=_make_stream_payload(0),
        audit_record=_make_valid_audit_record(run_id, 0, m_hash, m_hash, o_hash, o_hash),
        reproducibility_metadata=repro,
    )

    # Write fatal corruption quarantine on window 1
    ctx = runner.WindowAuditContext.initialize(
        run_id=run_id, window_idx=1, is_terminal=False, arm3_manager=arm3_mgr
    )
    ctx.record["arm3_numerical_status"] = "SUCCESS_FINITE"
    ctx.mark_gate_error("fatal_rollback_corruption", "FatalRollbackCorruptionError: simulated")
    fatal_rec, _ = ctx.finalize_window_record(
        arm3_manager=arm3_mgr,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        is_terminal=False,
        allow_hash_failure_for_incident=True,
    )
    runner.write_fatal_corruption_quarantine(
        checkpoint_dir=ckpt_dir,
        run_id=run_id,
        win_idx=1,
        arm_label="Arm 3",
        error=FatalRollbackCorruptionError("simulated"),
        diagnostic_audit_record=fatal_rec,
        reproducibility_metadata=repro,
    )

    assert (ckpt_dir / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
    incident_file = ckpt_dir / runner.FATAL_INCIDENT_FILENAME
    assert incident_file.exists()
    incident = json.loads(incident_file.read_text(encoding="utf-8"))
    assert incident["diagnostic_audit_record"]["failure_stage"] == "fatal_rollback_corruption"
    # Committed frontier & audit log MUST remain frozen at window 0!
    assert json.loads(pointer.read_text(encoding="utf-8"))["completed_window_idx"] == 0
    assert len(audit_jsonl.read_text(encoding="utf-8").splitlines()) == 1

    # Resume MUST stay permanently blocked even with authorize_gate_error_resume=True
    with pytest.raises(runner.WS06IntegrityError, match="RUN_HALTED_CORRUPTION.lock"):
        runner.reconcile_and_recover(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            num_windows=4,
            num_updates=3,
            num_clips=16,
            device=torch.device("cpu"),
            arm1_model=arm1,
            arm2_model=arm2,
            arm2_optimizer=arm2_opt,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            expected_repro_meta=repro,
            authorize_gate_error_resume=True,
        )


def test_completed_run_jsonl_and_slot_tamper_fails_closed(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    m_hash = arm3_mgr.get_live_model_hash()
    for win_idx in range(2):
        is_term = win_idx == 1
        o_hash = None if is_term else arm3_mgr.get_live_optimizer_hash()
        reason = "prediction_only" if is_term else "gate_reject"
        audit_rec = _make_valid_audit_record(
            run_id=run_id,
            win_idx=win_idx,
            m_before=m_hash,
            m_after=m_hash,
            o_before=o_hash,
            o_after=o_hash,
            reason=reason,
            num_status=None if is_term else "SUCCESS_FINITE",
            cache_hit=None if is_term else False,
        )
        runner.commit_window_transaction(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            win_idx=win_idx,
            num_windows=2,
            checkpoint_interval=50,
            run_id=run_id,
            active_slot="frontier_slot_a.pt" if win_idx == 1 else None,
            arm1_model=arm1,
            arm2_model=arm2,
            arm2_optimizer=arm2_opt,
            arm3_model=arm3,
            arm3_optimizer=arm3_opt,
            pending_stream_payload_utf8=_make_stream_payload(win_idx),
            audit_record=audit_rec,
            reproducibility_metadata=repro,
        )

    # Completed run verifies cleanly and returns start_window_idx == 2
    r1, r2, ro2, _, r3, ro3, _ = _make_three_arms()
    start_w, _, _ = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=2,
        num_updates=1,
        num_clips=8,
        device=torch.device("cpu"),
        arm1_model=r1,
        arm2_model=r2,
        arm2_optimizer=ro2,
        arm3_model=r3,
        arm3_optimizer=ro3,
        expected_repro_meta=repro,
        authorize_gate_error_resume=False,
    )
    assert start_w == 2

    # Tamper stream JSONL byte while keeping line count -> must fail closed on completed run
    orig_stream = records_jsonl.read_text(encoding="utf-8")
    tampered_stream = orig_stream.replace("hyp_a1_0_0", "HYP_A1_0_0")
    records_jsonl.write_text(tampered_stream, encoding="utf-8")
    with pytest.raises(runner.WS06IntegrityError):
        runner.reconcile_and_recover(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            num_windows=2,
            num_updates=1,
            num_clips=8,
            device=torch.device("cpu"),
            arm1_model=r1,
            arm2_model=r2,
            arm2_optimizer=ro2,
            arm3_model=r3,
            arm3_optimizer=ro3,
            expected_repro_meta=repro,
            authorize_gate_error_resume=False,
        )


def test_dirty_directory_blocks_no_resume_start(tmp_path: Path):
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"

    (ckpt_dir / runner.WAL_FILENAME).write_text("{}", encoding="utf-8")
    with pytest.raises(runner.WS06IntegrityError):
        runner.assert_clean_start_directory(ckpt_dir, pointer, records_jsonl, audit_jsonl)


def test_window_numerical_guard_commits_arm2_and_audit_without_continue(tmp_path: Path):
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_three_arms()
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    pointer = ckpt_dir / "checkpoint_latest.json"
    run_id = str(uuid.uuid4())
    repro = _make_repro_meta()

    arm3_m_before = arm3_mgr.get_live_model_hash()
    arm3_o_before = arm3_mgr.get_live_optimizer_hash()
    arm2_m_before = arm2_mgr.get_live_model_hash()

    # Arm 2 executes valid update
    cand2, cand2_opt = arm2_mgr.create_candidate()
    res2 = arm2_mgr.execute_candidate_transaction(
        cand2, cand2_opt, loss_fn=lambda: (cand2(torch.randn(2, 5, 4)) ** 2).mean()
    )
    assert res2.numerical_status == "SUCCESS_FINITE"
    arm2_mgr.promote_candidate(cand2, cand2_opt)
    arm2_m_after = arm2_mgr.get_live_model_hash()
    assert arm2_m_after != arm2_m_before

    # Arm 3 triggers numerical guard via nan loss
    ctx = runner.WindowAuditContext.initialize(
        run_id=run_id, window_idx=0, is_terminal=False, arm3_manager=arm3_mgr
    )
    cand3, cand3_opt = arm3_mgr.create_candidate()
    res3 = arm3_mgr.execute_candidate_transaction(
        cand3,
        cand3_opt,
        loss_fn=lambda: (cand3(torch.randn(2, 5, 4)).sum() * float("nan")),
    )
    assert res3.numerical_status != "SUCCESS_FINITE"
    ctx.record["arm3_numerical_status"] = res3.numerical_status
    arm3_mgr.discard_candidate(
        cand3,
        cand3_opt,
        expected_live_model_hash=arm3_m_before,
        expected_live_opt_hash=arm3_o_before,
    )
    ctx.mark_numerical_guard(res3.failure_reason or "non-finite loss")
    audit_rec, hash_exc = ctx.finalize_window_record(
        arm3_manager=arm3_mgr,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        is_terminal=False,
    )
    assert hash_exc is None

    slot, _ = runner.commit_and_handle_window_outcome(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=0,
        num_windows=3,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=arm2_opt,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        pending_stream_payload_utf8=_make_stream_payload(0),
        audit_record=audit_rec,
        reproducibility_metadata=repro,
    )
    assert slot == "frontier_slot_a.pt"
    saved_audit = json.loads(audit_jsonl.read_text(encoding="utf-8").splitlines()[0])
    assert saved_audit["arm3_decision_reason"] == "numerical_guard"
    assert saved_audit["failure_stage"] == "numerical_guard"
    assert saved_audit["candidate_promoted"] is False
    assert saved_audit["arm3_live_model_hash_after"] == arm3_m_before

    # Restarting into fresh models restores Arm 2's committed update and invariant Arm 3!
    r1, r2, ro2, _, r3, ro3, _ = _make_three_arms()
    start_w, _, _ = runner.reconcile_and_recover(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        num_windows=3,
        num_updates=2,
        num_clips=12,
        device=torch.device("cpu"),
        arm1_model=r1,
        arm2_model=r2,
        arm2_optimizer=ro2,
        arm3_model=r3,
        arm3_optimizer=ro3,
        expected_repro_meta=repro,
        authorize_gate_error_resume=False,
    )
    assert start_w == 1
    assert compute_model_parameter_hash(r2) == arm2_m_after
    assert compute_model_parameter_hash(r3) == arm3_m_before


class _DummyCTCOut:
    def __init__(self, logits: torch.Tensor):
        self.logits = logits


class _DummyWav2Vec2CTC(nn.Module):
    def __init__(self, hidden: int = 8, vocab: int = 10, seed: int = 0):
        super().__init__()
        torch.manual_seed(seed)
        self.conv = nn.Conv1d(1, hidden, kernel_size=4, stride=2)
        self.layer_norm = nn.LayerNorm(hidden)
        self.lm_head = nn.Linear(hidden, vocab)

    def _get_feat_extract_output_lengths(self, input_lengths: torch.Tensor) -> torch.Tensor:
        return torch.clamp((input_lengths - 4) // 2 + 1, min=1)

    def forward(self, input_values: torch.Tensor) -> _DummyCTCOut:
        h = self.conv(input_values.unsqueeze(1)).transpose(1, 2)
        return _DummyCTCOut(self.lm_head(self.layer_norm(h)))


def _make_dummy_arms_and_ctx():
    arm1 = _DummyWav2Vec2CTC(seed=11)
    for p in arm1.parameters():
        p.requires_grad = False
    arm1.eval()
    arm2 = copy.deepcopy(arm1)
    arm2.eval()
    arm2_opt = runner.setup_suta_optimizer(arm2, lr=1e-3)
    arm2_mgr = AtomicCandidateManager(arm2, arm2_opt, device="cpu")
    arm3 = copy.deepcopy(arm1)
    arm3.eval()
    arm3_opt = runner.setup_suta_optimizer(arm3, lr=1e-3)
    arm3_mgr = AtomicCandidateManager(arm3, arm3_opt, device="cpu")
    return arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr


class _FakeProcessor:
    def batch_decode(self, pred_ids: torch.Tensor):
        return ["HELLO WORLD" for _ in range(pred_ids.shape[0])]


class _FakeGate:
    def __init__(self, passed: bool = True, raise_exc: Exception | None = None):
        self.passed = passed
        self.raise_exc = raise_exc

    def evaluate_candidate(self, **kwargs):
        if self.raise_exc is not None:
            raise self.raise_exc
        return type(
            "D",
            (),
            {
                "passed_gate": self.passed,
                "delta_r": -1.2 if self.passed else 0.5,
                "ucb_r": -0.3 if self.passed else 1.2,
                "ucb_max_group": 0.4 if self.passed else 2.5,
                "worst_group": "us",
                "ucb_d": -0.4 if self.passed else 0.8,
                "z_obf": 2.05,
                "rejection_reasons": [] if self.passed else ["non_inferiority"],
            },
        )()


def test_arm3_transaction_branches_accept_and_failure_tiers(tmp_path: Path, monkeypatch):
    eligible = [{"recording_id": f"g_{i}", "speaker_id": f"s_{i}", "stratum_code": "us", "reference": "HELLO WORLD", "ref_length": 2} for i in range(5)]
    waves = [np.ones(40, dtype=np.float32) for _ in range(5)]
    spk_ids = [r["speaker_id"] for r in eligible]
    strata = [r["stratum_code"] for r in eligible]
    ref_lens = [r["ref_length"] for r in eligible]
    adapt_inputs = type("B", (), {"input_values": torch.randn(2, 40)})()
    audio_lengths = [40, 40]
    repro = _make_repro_meta()

    # 1. gate_accept branch: promotes Arm 3 + clears live cache + WAL commits cleanly
    arm1, arm2, arm2_opt, arm2_mgr, arm3, arm3_opt, arm3_mgr = _make_dummy_arms_and_ctx()
    ckpt_dir = tmp_path / "accept_ckpt"
    out_dir = tmp_path / "accept_out"
    ckpt_dir.mkdir()
    out_dir.mkdir()
    m_before = arm3_mgr.get_live_model_hash()
    cache = {"stale": [0, 0, 0, 0, 0]}
    monkeypatch.setattr(runner, "compute_sentinel_errors", lambda **kw: [0, 0, 0, 0, 0])
    ctx = runner.WindowAuditContext.initialize("run-acc", 0, False, arm3_mgr)
    runner._run_arm3_window_update(
        arm3_manager=arm3_mgr,
        arm3_model=arm3,
        arm3_optimizer=arm3_opt,
        adapt_inputs=adapt_inputs,
        audio_lengths=audio_lengths,
        win_idx=0,
        num_updates=3,
        run_id="run-acc",
        checkpoint_dir=ckpt_dir,
        processor=_FakeProcessor(),
        device=torch.device("cpu"),
        eligible_records=eligible,
        eligible_waves=waves,
        sentinel_speaker_ids=spk_ids,
        sentinel_stratum_groups=strata,
        sentinel_ref_lengths=ref_lens,
        canonical_strata={"us"},
        safety_gate=_FakeGate(passed=True),
        get_or_compute_live_errors_fn=lambda h, r, w: ([1, 1, 1, 1, 1], False),
        live_error_cache=cache,
        window_audit=ctx,
        repro_meta=repro,
    )
    rec, err = ctx.finalize_window_record(arm3_mgr, arm3, arm3_opt, False, num_updates=3)
    assert err is None
    assert rec["arm3_decision_reason"] == "gate_accept"
    assert rec["candidate_promoted"] is True
    assert cache == {}
    assert arm3_mgr.get_live_model_hash() != m_before

    # 2. sentinel_inference, gate_evaluation, and recoverable promotion_failure -> Commit-Then-Halt
    for tier, setup_fn in (
        ("sentinel_inference", lambda: (monkeypatch.setattr(runner, "compute_sentinel_errors", lambda **kw: (_ for _ in ()).throw(RuntimeError("oom"))), _FakeGate(True))),
        ("gate_evaluation", lambda: (monkeypatch.setattr(runner, "compute_sentinel_errors", lambda **kw: [0, 0, 0, 0, 0]), _FakeGate(raise_exc=ValueError("bad gate")))),
        ("promotion_failure", lambda: (monkeypatch.setattr(runner, "compute_sentinel_errors", lambda **kw: [0, 0, 0, 0, 0]), _FakeGate(True))),
    ):
        a1, a2, ao2, am2, a3, ao3, am3 = _make_dummy_arms_and_ctx()
        t_ckpt = tmp_path / f"{tier}_ckpt"
        t_out = tmp_path / f"{tier}_out"
        t_ckpt.mkdir()
        t_out.mkdir()
        _, gate_obj = setup_fn()
        if tier == "promotion_failure":
            def fail_promo_runtime(cm, co):
                raise RuntimeError("rolled back")
            am3.promote_candidate = fail_promo_runtime  # type: ignore[method-assign]
        t_ctx = runner.WindowAuditContext.initialize(f"run-{tier}", 0, False, am3)
        runner._run_arm3_window_update(
            arm3_manager=am3,
            arm3_model=a3,
            arm3_optimizer=ao3,
            adapt_inputs=adapt_inputs,
            audio_lengths=audio_lengths,
            win_idx=0,
            num_updates=3,
            run_id=f"run-{tier}",
            checkpoint_dir=t_ckpt,
            processor=_FakeProcessor(),
            device=torch.device("cpu"),
            eligible_records=eligible,
            eligible_waves=waves,
            sentinel_speaker_ids=spk_ids,
            sentinel_stratum_groups=strata,
            sentinel_ref_lengths=ref_lens,
            canonical_strata={"us"},
            safety_gate=gate_obj,
            get_or_compute_live_errors_fn=lambda h, r, w: ([1, 1, 1, 1, 1], True),
            live_error_cache={},
            window_audit=t_ctx,
            repro_meta=repro,
        )
        t_rec, t_err = t_ctx.finalize_window_record(am3, a3, ao3, False, num_updates=3)
        assert t_err is None
        with pytest.raises(runner.RecoverableGateErrorHalt):
            runner.commit_and_handle_window_outcome(
                checkpoint_dir=t_ckpt,
                checkpoint_pointer=t_ckpt / "checkpoint_latest.json",
                records_jsonl=t_out / "prequential_stream_records.jsonl",
                audit_jsonl=t_out / runner.AUDIT_JSONL_FILENAME,
                win_idx=0,
                num_windows=4,
                checkpoint_interval=50,
                run_id=f"run-{tier}",
                active_slot=None,
                arm1_model=a1,
                arm2_model=a2,
                arm2_optimizer=ao2,
                arm3_model=a3,
                arm3_optimizer=ao3,
                pending_stream_payload_utf8=_make_stream_payload(0),
                audit_record=t_rec,
                reproducibility_metadata=repro,
            )
        assert (t_ckpt / runner.GATE_ERROR_HALT_FILENAME).exists()
        assert not (t_ckpt / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
        marker = json.loads((t_ckpt / runner.GATE_ERROR_HALT_FILENAME).read_text(encoding="utf-8"))
        assert marker["failure_stage"] == tier


def test_arm2_and_arm3_fatal_rollback_transaction_quarantines_without_discard(tmp_path: Path, monkeypatch):
    repro = _make_repro_meta()
    adapt_inputs = type("B", (), {"input_values": torch.randn(2, 40)})()
    audio_lengths = [40, 40]

    # Arm 2 FatalRollbackCorruptionError
    a1, a2, ao2, am2, a3, ao3, am3 = _make_dummy_arms_and_ctx()
    ckpt2 = tmp_path / "arm2_fatal_ckpt"
    ckpt2.mkdir()
    discard_called = {"count": 0}
    orig_discard2 = am2.discard_candidate
    am2.discard_candidate = lambda *a, **kw: (discard_called.__setitem__("count", discard_called["count"] + 1), orig_discard2(*a, **kw))[1]  # type: ignore[method-assign]
    am2.promote_candidate = lambda *a, **kw: (_ for _ in ()).throw(FatalRollbackCorruptionError("arm2 corrupt"))  # type: ignore[method-assign]
    ctx2 = runner.WindowAuditContext.initialize("run-f2", 0, False, am3)
    with pytest.raises(FatalRollbackCorruptionError):
        runner._run_arm2_window_update(
            arm2_manager=am2,
            arm2_model=a2,
            arm2_optimizer=ao2,
            arm3_manager=am3,
            arm3_model=a3,
            arm3_optimizer=ao3,
            adapt_inputs=adapt_inputs,
            audio_lengths=audio_lengths,
            win_idx=0,
            num_updates=3,
            run_id="run-f2",
            checkpoint_dir=ckpt2,
            window_audit=ctx2,
            repro_meta=repro,
        )
    assert discard_called["count"] == 0
    assert (ckpt2 / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
    assert not (ckpt2 / runner.WAL_FILENAME).exists()

    # Arm 3 FatalRollbackCorruptionError
    b1, b2, bo2, bm2, b3, bo3, bm3 = _make_dummy_arms_and_ctx()
    ckpt3 = tmp_path / "arm3_fatal_ckpt"
    ckpt3.mkdir()
    discard3 = {"count": 0}
    orig_discard3 = bm3.discard_candidate
    bm3.discard_candidate = lambda *a, **kw: (discard3.__setitem__("count", discard3["count"] + 1), orig_discard3(*a, **kw))[1]  # type: ignore[method-assign]
    bm3.promote_candidate = lambda *a, **kw: (_ for _ in ()).throw(FatalRollbackCorruptionError("arm3 corrupt"))  # type: ignore[method-assign]
    monkeypatch.setattr(runner, "compute_sentinel_errors", lambda **kw: [0, 0])
    ctx3 = runner.WindowAuditContext.initialize("run-f3", 0, False, bm3)
    eligible = [{"recording_id": f"g_{i}", "speaker_id": f"s_{i}", "stratum_code": "us", "reference": "HELLO", "ref_length": 1} for i in range(2)]
    with pytest.raises(FatalRollbackCorruptionError):
        runner._run_arm3_window_update(
            arm3_manager=bm3,
            arm3_model=b3,
            arm3_optimizer=bo3,
            adapt_inputs=adapt_inputs,
            audio_lengths=audio_lengths,
            win_idx=0,
            num_updates=3,
            run_id="run-f3",
            checkpoint_dir=ckpt3,
            processor=_FakeProcessor(),
            device=torch.device("cpu"),
            eligible_records=eligible,
            eligible_waves=[np.ones(40, dtype=np.float32)] * 2,
            sentinel_speaker_ids=["s_0", "s_1"],
            sentinel_stratum_groups=["us", "us"],
            sentinel_ref_lengths=[1, 1],
            canonical_strata={"us"},
            safety_gate=_FakeGate(True),
            get_or_compute_live_errors_fn=lambda h, r, w: ([1, 1], False),
            live_error_cache={},
            window_audit=ctx3,
            repro_meta=repro,
        )
    assert discard3["count"] == 0
    assert (ckpt3 / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
    inc3 = json.loads((ckpt3 / runner.FATAL_INCIDENT_FILENAME).read_text(encoding="utf-8"))
    assert inc3["arm_label"] == "Arm 3"
    assert inc3["diagnostic_audit_record"]["failure_stage"] == "fatal_rollback_corruption"
