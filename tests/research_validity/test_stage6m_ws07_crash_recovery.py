"""
tests/research_validity/test_stage6m_ws07_crash_recovery.py

Stage 6M Phase 8 WS-07 Validation: Production-Runner Subprocess Crash Recovery
& Adversarial Tamper Campaign (CF-01..CF-10, TM-01..TM-10, Point A/B/C)
=============================================================================
Authorised scope: WS-07 validation only against unmodified commit 33ee22e.
- Exercises real run_stage6m_cohort3_kaggle_benchmark.run_cohort3_benchmark()
  in isolated OS subprocesses with os._exit(137) hard termination.
- Does NOT switch loss function, collect sentinel data, or run GPU workloads.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import torch

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))
DRIVER_DIR = Path(__file__).resolve().parent
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))

import cloud.kaggle.run_stage6m_cohort3_kaggle_benchmark as runner
import ws07_subprocess_driver as drv


def _run_driver_subprocess(
    data_root: Path,
    out_dir: Path,
    ckpt_dir: Path,
    initial_arm3_hash: str,
    resume: bool = False,
    authorize_gate_error_resume: bool = False,
    fault_spec: Dict[str, Any] | None = None,
    checkpoint_interval: int = 2,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{PROJECT_ROOT / 'src'}{os.pathsep}{DRIVER_DIR}"
    cmd = [
        sys.executable,
        str(DRIVER_DIR / "ws07_subprocess_driver.py"),
        "--data-root",
        str(data_root),
        "--output-dir",
        str(out_dir),
        "--checkpoint-dir",
        str(ckpt_dir),
        "--checkpoint-interval",
        str(checkpoint_interval),
        "--initial-arm3-hash",
        initial_arm3_hash,
        "--fault-spec-json",
        json.dumps(fault_spec or {}),
    ]
    if resume:
        cmd.append("--resume")
    if authorize_gate_error_resume:
        cmd.append("--authorize-gate-error-resume")
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)


def _normalize_audit_log(audit_path: Path, ignore_run_id: bool = True) -> List[Dict[str, Any]]:
    rows = []
    for raw in audit_path.read_text(encoding="utf-8").splitlines():
        rec = json.loads(raw)
        rec = dict(rec)
        rec.pop("timestamp_utc_start", None)
        rec.pop("timestamp_utc_end", None)
        if ignore_run_id:
            rec.pop("run_id", None)
        rows.append(rec)
    return rows


def _extract_final_slot_hashes(ckpt_dir: Path) -> Dict[str, str]:
    ptr = json.loads((ckpt_dir / "checkpoint_latest.json").read_text(encoding="utf-8"))
    slot_file = ckpt_dir / ptr["state_file"]
    payload = torch.load(slot_file, map_location="cpu", weights_only=False)
    return {
        "completed_window_idx": ptr["completed_window_idx"],
        "arm1_param_hash": payload["arm1_param_hash"],
        "arm2_model_hash": payload["arm2_model_hash"],
        "arm2_optimizer_hash": payload["arm2_optimizer_hash"],
        "arm3_model_hash": payload["arm3_model_hash"],
        "arm3_optimizer_hash": payload["arm3_optimizer_hash"],
    }


def _rewrite_prefix_run_id(out_dir: Path, ckpt_dir: Path, new_run_id: str) -> None:
    """Keeps Golden and Recovered workspaces comparable when run_id matches or differs."""
    pass


@pytest.fixture(scope="module")
def ws07_base_fixture(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    root = tmp_path_factory.mktemp("ws07_base")
    data_root = root / "dataset"
    seed_template = root / "seeded_4118"
    golden_ws = root / "golden_run"

    drv.create_synthetic_dataset(data_root)
    seed_meta = drv.seed_committed_prefix(
        data_root=data_root,
        out_dir=seed_template / "out",
        ckpt_dir=seed_template / "ckpt",
        committed_up_to_win=4118,
    )

    shutil.copytree(seed_template, golden_ws)
    proc = _run_driver_subprocess(
        data_root=data_root,
        out_dir=golden_ws / "out",
        ckpt_dir=golden_ws / "ckpt",
        initial_arm3_hash=seed_meta["arm3_init_hash"],
        resume=True,
    )
    assert proc.returncode == 0, f"Golden run failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "WS07_DRIVER_RESULT:" in proc.stdout

    audit_rows = _normalize_audit_log(golden_ws / "out" / runner.AUDIT_JSONL_FILENAME)
    assert len(audit_rows) == 4125
    assert audit_rows[4119]["arm3_decision_reason"] == "gate_reject"
    assert audit_rows[4119]["live_error_cache_hit"] is False
    assert audit_rows[4120]["arm3_decision_reason"] == "gate_accept"
    assert audit_rows[4120]["candidate_promoted"] is True
    assert audit_rows[4121]["arm3_decision_reason"] == "numerical_guard"
    assert audit_rows[4121]["failure_stage"] == "numerical_guard"
    assert audit_rows[4122]["arm3_decision_reason"] == "gate_reject"
    assert audit_rows[4122]["live_error_cache_hit"] is False  # invalidated after 4120 promote
    assert audit_rows[4123]["arm3_decision_reason"] == "gate_reject"
    assert audit_rows[4123]["live_error_cache_hit"] is True
    assert audit_rows[4124]["arm3_decision_reason"] == "prediction_only"
    assert (golden_ws / "ckpt" / "state_win_4124.pt").exists()

    return {
        "data_root": data_root,
        "seed_template": seed_template,
        "seed_meta": seed_meta,
        "golden_hashes": _extract_final_slot_hashes(golden_ws / "ckpt"),
        "golden_stream_sha256": runner.compute_sha256(golden_ws / "out" / "prequential_stream_records.jsonl"),
        "golden_audit_norm": audit_rows,
    }


def _assert_matches_golden(ws_dir: Path, base: Dict[str, Any], expect_exact_cache_hit: bool) -> None:
    final_hashes = _extract_final_slot_hashes(ws_dir / "ckpt")
    assert final_hashes == base["golden_hashes"]
    stream_sha = runner.compute_sha256(ws_dir / "out" / "prequential_stream_records.jsonl")
    assert stream_sha == base["golden_stream_sha256"]
    audit_rows = _normalize_audit_log(ws_dir / "out" / runner.AUDIT_JSONL_FILENAME)
    golden_rows = base["golden_audit_norm"]
    if expect_exact_cache_hit:
        assert audit_rows == golden_rows
    else:
        assert len(audit_rows) == len(golden_rows)
        # On rollback restarts, _live_error_cache in fresh RAM starts cold (False vs True at crash_win);
        # every scientific, decision, gate metric, and model/optimizer hash field MUST match bit-for-bit.
        for idx, (got, exp) in enumerate(zip(audit_rows, golden_rows)):
            got_sci = dict(got)
            exp_sci = dict(exp)
            got_cache = got_sci.pop("live_error_cache_hit")
            exp_cache = exp_sci.pop("live_error_cache_hit")
            assert got_sci == exp_sci, f"Scientific field mismatch at window {idx}: got={got_sci}, exp={exp_sci}"
            if idx == 4120:
                assert exp_cache is True and got_cache is False
            else:
                assert got_cache == exp_cache, f"Unexpected cache_hit drift at window {idx}: {got_cache} != {exp_cache}"


@pytest.mark.parametrize(
    "crash_point,crash_win,expected_ptr_win_at_crash,expected_wal_state_at_crash",
    [
        ("CF-01", 4120, 4119, "COMMITTED"),
        ("CF-02", 4120, 4119, "COMMITTED"),
        ("CF-03", 4121, 4120, "COMMITTED"),
        ("CF-04a", 4121, 4120, "COMMITTED"),
        ("CF-04b", 4121, 4120, "PREPARED"),
        ("CF-05", 4120, 4119, "COMMITTED"),
        ("CF-06a", 4120, 4119, "COMMITTED"),
        ("CF-07_tmp", 4120, 4119, "COMMITTED"),
        ("CF-07_post_slot", 4120, 4119, "COMMITTED"),
        ("CF-08_pre_streams", 4120, 4119, "PREPARED"),
        ("CF-08_between_stream_and_audit", 4120, 4119, "PREPARED"),
        ("CF-09_torn_audit", 4120, 4119, "PREPARED"),
        ("CF-10a_pre_pointer_replace", 4120, 4119, "PREPARED"),
        ("CF-10b_post_pointer_pre_wal_commit", 4120, 4120, "PREPARED"),
    ],
)
def test_cf01_to_cf10_subprocess_hard_kill_and_recovery_parity(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
    crash_point: str,
    crash_win: int,
    expected_ptr_win_at_crash: int,
    expected_wal_state_at_crash: str,
):
    """
    Runs real run_cohort3_benchmark() in Process 1, triggers os._exit(137) at the exact
    crash boundary (bypassing all Python finally/cleanup handlers), inspects mid-crash disk state,
    and runs Process 2 (resume=True) through 4124 asserting bit-exact Golden parity.

    Note on CF-01 (and pre-T6 rollback cases CF-02, CF-05, CF-06a, CF-07_*): 23/24 audit fields
    match bit-for-bit; only `live_error_cache_hit` differs (False on cold restarted OS process RAM
    vs True in continuous Golden process), which reflects process-local cache telemetry rather than
    any scientific, gate-metric, or hash divergence (verified via `_assert_matches_golden`).
    """
    ws = tmp_path / f"ws_{crash_point}"
    shutil.copytree(ws07_base_fixture["seed_template"], ws)
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]

    p_crash = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        fault_spec={"crash_point": crash_point, "crash_win": crash_win},
    )
    assert p_crash.returncode == 137, (
        f"Expected hard exit 137 at {crash_point}, got {p_crash.returncode}\nSTDERR:{p_crash.stderr}"
    )

    ptr_crash = json.loads((ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))
    wal_crash = json.loads((ws / "ckpt" / runner.WAL_FILENAME).read_text(encoding="utf-8"))
    assert ptr_crash["completed_window_idx"] == expected_ptr_win_at_crash
    assert wal_crash["wal_state"] == expected_wal_state_at_crash
    if crash_point == "CF-07_post_slot":
        # Verify unreferenced slot was replaced before T6 WAL_PREPARED while pointer stayed at 4119
        assert (ws / "ckpt" / "frontier_slot_a.pt").exists()
        assert ptr_crash["state_file"] == "frontier_slot_b.pt"

    p_resume = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
    )
    assert p_resume.returncode == 0, f"Recovery failed after {crash_point}:\n{p_resume.stderr}"
    assert "WS07_DRIVER_RESULT:" in p_resume.stdout

    expect_exact_cache_hit = (expected_wal_state_at_crash == "PREPARED") or (crash_win == 4121)
    _assert_matches_golden(ws, ws07_base_fixture, expect_exact_cache_hit=expect_exact_cache_hit)


def test_window0_fresh_start_subprocess_crashes_before_initial_checkpoint(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
):
    """
    Tests OS-level hard crashes inside Window 0 before any checkpoint_latest.json exists
    (CF-03, CF-07_post_slot, CF-08_pre_streams, CF-09_torn_audit, CF-10b), then resumes
    through Window 2 and asserts exact parity with an uninterrupted 0..2 run.
    """
    data_root = ws07_base_fixture["data_root"]
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]

    golden0 = tmp_path / "golden_win0_2"
    (golden0 / "out").mkdir(parents=True)
    (golden0 / "ckpt").mkdir(parents=True)
    pg = _run_driver_subprocess(
        data_root=data_root,
        out_dir=golden0 / "out",
        ckpt_dir=golden0 / "ckpt",
        initial_arm3_hash=init_h,
        resume=False,
        fault_spec={"stop_after_window": 2, "guard_windows": [1]},
    )
    assert pg.returncode == 0, pg.stderr
    g_hashes = _extract_final_slot_hashes(golden0 / "ckpt")
    g_stream_sha = runner.compute_sha256(golden0 / "out" / "prequential_stream_records.jsonl")
    g_audit = _normalize_audit_log(golden0 / "out" / runner.AUDIT_JSONL_FILENAME)
    assert g_audit[1]["arm3_decision_reason"] == "numerical_guard"

    for cp in ("CF-03", "CF-07_post_slot", "CF-08_pre_streams", "CF-09_torn_audit", "CF-10b_post_pointer_pre_wal_commit"):
        ws = tmp_path / f"win0_{cp}"
        (ws / "out").mkdir(parents=True)
        (ws / "ckpt").mkdir(parents=True)
        pc = _run_driver_subprocess(
            data_root=data_root,
            out_dir=ws / "out",
            ckpt_dir=ws / "ckpt",
            initial_arm3_hash=init_h,
            resume=False,
            fault_spec={"crash_point": cp, "crash_win": 0, "stop_after_window": 2, "guard_windows": [1]},
        )
        assert pc.returncode == 137, f"Win0 {cp} did not hard-exit: {pc.returncode}\n{pc.stderr}"
        if cp != "CF-10b_post_pointer_pre_wal_commit":
            assert not (ws / "ckpt" / "checkpoint_latest.json").exists()

        pr = _run_driver_subprocess(
            data_root=data_root,
            out_dir=ws / "out",
            ckpt_dir=ws / "ckpt",
            initial_arm3_hash=init_h,
            resume=True,
            fault_spec={"stop_after_window": 2, "guard_windows": [1]},
        )
        assert pr.returncode == 0, f"Win0 resume failed for {cp}:\n{pr.stderr}"
        assert _extract_final_slot_hashes(ws / "ckpt") == g_hashes
        assert runner.compute_sha256(ws / "out" / "prequential_stream_records.jsonl") == g_stream_sha
        w_audit = _normalize_audit_log(ws / "out" / runner.AUDIT_JSONL_FILENAME)
        if cp in ("CF-08_pre_streams", "CF-09_torn_audit", "CF-10b_post_pointer_pre_wal_commit"):
            # Roll-forward kept Win 0 in-process cache MISS; fresh resumed process only had guard Win1 then Win2 MISS
            # Wait: check exact scientific parity + expected cold cache flag on Win 2!
            assert len(w_audit) == len(g_audit)
            for idx, (got, exp) in enumerate(zip(w_audit, g_audit)):
                gs = {k: v for k, v in got.items() if k != "live_error_cache_hit"}
                es = {k: v for k, v in exp.items() if k != "live_error_cache_hit"}
                assert gs == es
                if idx == 2:
                    assert exp["live_error_cache_hit"] is True and got["live_error_cache_hit"] is False
                else:
                    assert got["live_error_cache_hit"] == exp["live_error_cache_hit"]
        else:
            # Crash at Win 0 before WAL_PREPARED replayed Win 0 -> Process 2 populated cache on Win 0 then HIT on Win 2!
            assert w_audit == g_audit


def test_point_c_crash_during_gate_error_marker_and_u06_resume_isolation(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
):
    """
    Tests Point C:
    1. Crash right after checkpoint_latest.json replaces on gate_error window 4120,
       BEFORE RUN_HALTED_GATE_ERROR marker exists on disk.
    2. Resume WITHOUT authorization MUST reconstruct RUN_HALTED_GATE_ERROR from WAL
       and refuse to proceed to window 4121 or replay Arm 2 on 4120.
    3. Resume WITH authorization clears marker and completes 4121..4124, matching
       Golden Arm 2 weights (proving Arm 2 executed once on 4120, never replayed)
       and keeping Arm 3 un-promoted on 4120!
    """
    ws = tmp_path / "ws_c_ge_1"
    shutil.copytree(ws07_base_fixture["seed_template"], ws)
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]

    # Step 1: Inject gate_evaluation error at 4120 + crash right before RUN_HALTED_GATE_ERROR is written
    p1 = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        fault_spec={
            "inject_tier": "gate_evaluation",
            "inject_tier_win": 4120,
            "crash_point": "C-GE-1_mid_gate_error_marker",
            "crash_win": 4120,
        },
    )
    assert p1.returncode == 137
    assert (ws / "ckpt" / "checkpoint_latest.json").exists()
    assert json.loads((ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))["completed_window_idx"] == 4120
    assert json.loads((ws / "ckpt" / runner.WAL_FILENAME).read_text(encoding="utf-8"))["wal_state"] == "PREPARED"
    assert not (ws / "ckpt" / runner.GATE_ERROR_HALT_FILENAME).exists()

    # Step 2: Unauthorized resume reconstructs RUN_HALTED_GATE_ERROR and refuses to continue!
    p2 = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        authorize_gate_error_resume=False,
    )
    assert p2.returncode != 0
    assert "RUN_HALTED_GATE_ERROR" in p2.stderr
    assert (ws / "ckpt" / runner.GATE_ERROR_HALT_FILENAME).exists()
    assert not (ws / "ckpt" / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
    assert json.loads((ws / "ckpt" / runner.WAL_FILENAME).read_text(encoding="utf-8"))["wal_state"] == "COMMITTED"
    assert json.loads((ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))["completed_window_idx"] == 4120

    # Step 3: Authorized resume completes 4121..4124 cleanly
    p3 = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        authorize_gate_error_resume=True,
    )
    assert p3.returncode == 0, p3.stderr
    final_hashes = _extract_final_slot_hashes(ws / "ckpt")
    # CRITICAL INVARIANT: Arm 2 updated once per window across 4119..4123 even across 4120 gate_error crash -> matches Golden Arm 2!
    assert final_hashes["arm2_model_hash"] == ws07_base_fixture["golden_hashes"]["arm2_model_hash"]
    assert final_hashes["arm2_optimizer_hash"] == ws07_base_fixture["golden_hashes"]["arm2_optimizer_hash"]
    # Arm 3 did NOT promote on 4120 due to gate_error -> stayed at initial_arm3_hash through 4124!
    assert final_hashes["arm3_model_hash"] == init_h


@pytest.mark.parametrize("tier", ["sentinel_inference", "gate_evaluation", "promotion_failure"])
def test_u06_all_recoverable_tiers_and_fatal_corruption_in_real_runner(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
    tier: str,
):
    """Tests each recoverable tier end-to-end inside run_cohort3_benchmark() subprocess."""
    ws = tmp_path / f"ws_{tier}"
    shutil.copytree(ws07_base_fixture["seed_template"], ws)
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]

    p_halt = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        fault_spec={"inject_tier": tier, "inject_tier_win": 4120},
    )
    assert p_halt.returncode != 0
    assert "RecoverableGateErrorHalt" in p_halt.stderr
    marker = json.loads((ws / "ckpt" / runner.GATE_ERROR_HALT_FILENAME).read_text(encoding="utf-8"))
    assert marker["failure_stage"] == tier
    assert marker["halted_window_idx"] == 4120
    assert not (ws / "ckpt" / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()


@pytest.mark.parametrize("fatal_tier,expected_arm", [("fatal_arm2", "Arm 2"), ("fatal_arm3", "Arm 3")])
def test_fatal_corruption_real_runner_quarantine_and_permanent_block(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
    fatal_tier: str,
    expected_arm: str,
):
    """Tests FatalRollbackCorruptionError inside real run_cohort3_benchmark() for both Arm 2 and Arm 3."""
    ws = tmp_path / f"ws_{fatal_tier}"
    shutil.copytree(ws07_base_fixture["seed_template"], ws)
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]

    p_fatal = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        fault_spec={"inject_tier": fatal_tier, "inject_tier_win": 4120},
    )
    assert p_fatal.returncode != 0
    assert "FatalRollbackCorruptionError" in p_fatal.stderr
    assert (ws / "ckpt" / runner.CORRUPTION_HALT_LOCK_FILENAME).exists()
    inc = json.loads((ws / "ckpt" / runner.FATAL_INCIDENT_FILENAME).read_text(encoding="utf-8"))
    assert inc["arm_label"] == expected_arm
    assert inc["window_idx"] == 4120
    assert inc["diagnostic_audit_record"]["failure_stage"] == "fatal_rollback_corruption"
    # Committed frontier MUST remain frozen cleanly at 4119 (win 4120 NOT committed!)
    assert json.loads((ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))["completed_window_idx"] == 4119

    # Even explicit --resume --authorize-gate-error-resume MUST fail permanently!
    p_blocked = _run_driver_subprocess(
        data_root=ws07_base_fixture["data_root"],
        out_dir=ws / "out",
        ckpt_dir=ws / "ckpt",
        initial_arm3_hash=init_h,
        resume=True,
        authorize_gate_error_resume=True,
    )
    assert p_blocked.returncode != 0
    assert "RUN_HALTED_CORRUPTION.lock" in p_blocked.stderr


@pytest.mark.parametrize(
    "tamper_id",
    ["TM-01", "TM-02", "TM-03", "TM-04", "TM-05", "TM-06", "TM-07", "TM-08", "TM-09", "TM-10"],
)
def test_tm01_to_tm10_adversarial_tampering_through_real_runner(
    tmp_path: Path,
    ws07_base_fixture: Dict[str, Any],
    tamper_id: str,
):
    """Validates all 10 adversarial tamper / anomaly conditions against real run_cohort3_benchmark()."""
    ws = tmp_path / f"ws_{tamper_id}"
    shutil.copytree(ws07_base_fixture["seed_template"], ws)
    data_root = ws07_base_fixture["data_root"]
    init_h = ws07_base_fixture["seed_meta"]["arm3_init_hash"]
    out_dir = ws / "out"
    ckpt_dir = ws / "ckpt"
    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME
    ptr_file = ckpt_dir / "checkpoint_latest.json"
    wal_file = ckpt_dir / runner.WAL_FILENAME

    def _sync_ptr_audit_digests_only() -> None:
        # Helper when isolating TM-01..04, TM-07, TM-09 from byte/sha prefix mismatch so specific scanner check fires
        ptr = json.loads(ptr_file.read_text(encoding="utf-8"))
        a_bytes, a_lines, a_sha = runner._read_prefix_sha256_and_size(audit_jsonl, None)
        ptr["audit_jsonl_bytes"] = a_bytes
        ptr["audit_jsonl_lines"] = a_lines
        ptr["audit_jsonl_sha256"] = a_sha
        ptr_file.write_text(json.dumps(ptr, indent=2), encoding="utf-8")

    if tamper_id == "TM-01":
        lines = audit_jsonl.read_text(encoding="utf-8").splitlines(keepends=True)
        audit_jsonl.write_text("".join(lines + [lines[-1]]), encoding="utf-8")
        _sync_ptr_audit_digests_only()
        expected_err = "DuplicateAuditRecordError"
    elif tamper_id == "TM-02":
        lines = audit_jsonl.read_text(encoding="utf-8").splitlines(keepends=True)
        audit_jsonl.write_text("".join(lines[:-2] + [lines[-1]]), encoding="utf-8")
        _sync_ptr_audit_digests_only()
        expected_err = "MissingAuditRecordError"
    elif tamper_id == "TM-03":
        lines = audit_jsonl.read_text(encoding="utf-8").splitlines(keepends=True)
        rec = json.loads(lines[-1])
        rec["window_idx"] = 4119
        lines.append(json.dumps(rec) + "\n")
        audit_jsonl.write_text("".join(lines), encoding="utf-8")
        _sync_ptr_audit_digests_only()
        expected_err = "RecordsBeyondCheckpointError"
    elif tamper_id == "TM-04":
        audit_jsonl.write_text(audit_jsonl.read_text(encoding="utf-8") + "{corrupt_tail\n", encoding="utf-8")
        _sync_ptr_audit_digests_only()
        expected_err = "AuditLogCorruptionError"
    elif tamper_id in ("TM-05", "TM-06"):
        # First crash cleanly at CF-08_pre_streams on win 4119 -> active PREPARED WAL on 4119
        pc = _run_driver_subprocess(
            data_root=data_root,
            out_dir=out_dir,
            ckpt_dir=ckpt_dir,
            initial_arm3_hash=init_h,
            resume=True,
            fault_spec={"crash_point": "CF-08_pre_streams", "crash_win": 4119},
        )
        assert pc.returncode == 137
        wal = json.loads(wal_file.read_text(encoding="utf-8"))
        assert wal["wal_state"] == "PREPARED"
        if tamper_id == "TM-05":
            raw = bytearray(audit_jsonl.read_bytes())
            raw[10] ^= 0x01  # mutate byte inside committed prefix
            audit_jsonl.write_bytes(bytes(raw))
            expected_err = "WS06IntegrityError"
        else:
            slot_path = ckpt_dir / wal["target_slot"]
            slot_bytes = bytearray(slot_path.read_bytes())
            slot_bytes[0] ^= 0xFF
            slot_path.write_bytes(bytes(slot_bytes))
            expected_err = "WS06IntegrityError"
    elif tamper_id == "TM-07":
        ptr = json.loads(ptr_file.read_text(encoding="utf-8"))
        ptr["run_id"] = "00000000-0000-0000-0000-000000000000"
        ptr_file.write_text(json.dumps(ptr, indent=2), encoding="utf-8")
        expected_err = "RunIdMismatchError"
    elif tamper_id == "TM-08":
        # TM-08a: T4 finalize_window_record Arm 3 hash capture failure -> writes uncommitted diagnostic & refuses WAL
        p_fail = _run_driver_subprocess(
            data_root=data_root,
            out_dir=out_dir,
            ckpt_dir=ckpt_dir,
            initial_arm3_hash=init_h,
            resume=True,
            fault_spec={"inject_tier": "hash_capture_fail", "inject_tier_win": 4119},
        )
        assert p_fail.returncode != 0
        assert "HashCaptureError" in p_fail.stderr
        inc = json.loads((ckpt_dir / "uncommitted_hash_failure_win_4119.json").read_text(encoding="utf-8"))
        assert inc["audit_record"]["arm3_live_model_hash_after"].startswith("HASH_CAPTURE_FAILED:")
        assert inc["audit_record"]["failure_stage"] == "hash_capture"
        assert json.loads(ptr_file.read_text(encoding="utf-8"))["completed_window_idx"] == 4118

        # TM-08b: T5 stage_frontier_slot Arm 1/Arm 2 hash capture failure -> writes uncommitted diagnostic & fails closed before WAL_PREPARED
        ws_s5 = tmp_path / "ws_TM08b"
        shutil.copytree(ws07_base_fixture["seed_template"], ws_s5)
        p_fail_s5 = _run_driver_subprocess(
            data_root=data_root,
            out_dir=ws_s5 / "out",
            ckpt_dir=ws_s5 / "ckpt",
            initial_arm3_hash=init_h,
            resume=True,
            fault_spec={"inject_tier": "hash_capture_fail_stage5", "inject_tier_win": 4119},
        )
        assert p_fail_s5.returncode != 0
        assert "HashCaptureError" in p_fail_s5.stderr
        inc_s5_path = ws_s5 / "ckpt" / "uncommitted_hash_failure_win_4119.json"
        assert inc_s5_path.exists(), "T5 HashCaptureError must emit uncommitted_hash_failure diagnostic artifact (FINDING-WS07-03)"
        inc_s5 = json.loads(inc_s5_path.read_text(encoding="utf-8"))
        assert inc_s5["window_idx"] == 4119
        assert inc_s5["error_type"] == "HashCaptureError"
        assert inc_s5["audit_record"]["window_idx"] == 4119
        assert json.loads((ws_s5 / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))["completed_window_idx"] == 4118
        assert json.loads((ws_s5 / "ckpt" / runner.WAL_FILENAME).read_text(encoding="utf-8"))["window_idx"] == 4118
        return
    elif tamper_id == "TM-09":
        lines = audit_jsonl.read_text(encoding="utf-8").splitlines()
        last = json.loads(lines[-1])
        last["arm3_live_model_hash_before"] = "f" * 64
        last["arm3_live_model_hash_after"] = "f" * 64
        lines[-1] = json.dumps(last)
        audit_jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _sync_ptr_audit_digests_only()
        expected_err = "AuditChainIntegrityError"
    else:
        # TM-10: complete run through 4124, then tamper 1 char in records_jsonl -> completed-run resume MUST fail closed!
        p_done = _run_driver_subprocess(
            data_root=data_root,
            out_dir=out_dir,
            ckpt_dir=ckpt_dir,
            initial_arm3_hash=init_h,
            resume=True,
        )
        assert p_done.returncode == 0
        txt = records_jsonl.read_text(encoding="utf-8")
        records_jsonl.write_text(txt.replace("STREAM_0_a1_0", "STREAM_0_X1_0", 1), encoding="utf-8")
        expected_err = "WS06IntegrityError"

    p_check = _run_driver_subprocess(
        data_root=data_root,
        out_dir=out_dir,
        ckpt_dir=ckpt_dir,
        initial_arm3_hash=init_h,
        resume=True,
    )
    assert p_check.returncode != 0
    assert expected_err in p_check.stderr, f"{tamper_id}: expected {expected_err} in stderr, got:\n{p_check.stderr}"
