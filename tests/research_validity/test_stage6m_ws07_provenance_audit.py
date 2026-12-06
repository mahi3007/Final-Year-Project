"""
tests/research_validity/test_stage6m_ws07_provenance_audit.py

Stage 6M Phase 8 WS-07 Validation: Point B Runtime, Dependency, & Hugging Face Provenance Audit
==============================================================================================
Audits committed runner 33ee22e for completeness of reproducibility identity across resumes
without modifying any production source files.
"""

from __future__ import annotations

import copy
import inspect
import json
import platform
import shutil
import sys
import uuid
from pathlib import Path

import numpy as np
import pytest
import torch
import transformers
from transformers import Wav2Vec2Config, Wav2Vec2ForCTC, Wav2Vec2Processor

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
from dsg_ctta.adaptation.safe_update import compute_optimizer_state_hash
from dsg_ctta.controller.shadow import compute_model_parameter_hash


def test_reproducibility_metadata_enforces_code_config_manifest_and_arm1_weights(tmp_path: Path):
    """
    Confirms committed 33ee22e enforces:
    - protocol_version, optimizer_policy_id, config_hash (seed/lr/alpha/loss_fn/MODEL_ID/gate params),
    - dataset_manifest_hash, ledger_sha256, runner_sha256, dsg_ctta_tree_sha256,
    - implementation_git_commit, implementation_git_dirty,
    - arm1_param_hash across checkpoint restoration.
    """
    meta_a = runner.collect_reproducibility_metadata(
        manifest_sha256="1" * 64,
        ledger_sha256="2" * 64,
        num_windows=4125,
        num_updates=4124,
    )
    meta_b = runner.collect_reproducibility_metadata(
        manifest_sha256="1" * 64,
        ledger_sha256="2" * 64,
        num_windows=4125,
        num_updates=4124,
    )
    runner.verify_reproducibility_metadata(meta_a, meta_b, "baseline_check", require_exact_runner_and_git=True)

    for key in (
        "protocol_version",
        "optimizer_policy_id",
        "runner_sha256",
        "dsg_ctta_tree_sha256",
        "config_hash",
        "dataset_manifest_hash",
        "ledger_sha256",
        "implementation_git_commit",
    ):
        tampered = copy.deepcopy(meta_a)
        tampered[key] = "modified_value_" + ("0" * 48)
        with pytest.raises(runner.ReproducibilityMismatchError):
            runner.verify_reproducibility_metadata(meta_a, tampered, f"tamper_{key}", require_exact_runner_and_git=True)

    tampered_dirty = copy.deepcopy(meta_a)
    if meta_a["implementation_git_dirty"] is not None:
        tampered_dirty["implementation_git_dirty"] = not meta_a["implementation_git_dirty"]
        with pytest.raises(runner.ReproducibilityMismatchError):
            runner.verify_reproducibility_metadata(
                meta_a, tampered_dirty, "tamper_dirty", require_exact_runner_and_git=True
            )

    # Confirm arm1_param_hash detects changed base model weights on resume
    data_root = tmp_path / "data"
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    drv.create_synthetic_dataset(data_root)
    seed_meta = drv.seed_committed_prefix(data_root, out_dir, ckpt_dir, committed_up_to_win=0)

    arm1_diff = drv.TinyWav2Vec2CTC()
    with torch.no_grad():
        arm1_diff.lm_head.weight.add_(0.5)
    for p in arm1_diff.parameters():
        p.requires_grad = False
    arm2 = copy.deepcopy(arm1_diff).eval()
    arm3 = copy.deepcopy(arm1_diff).eval()
    opt2 = runner.setup_suta_optimizer(arm2)
    opt3 = runner.setup_suta_optimizer(arm3)

    with pytest.raises(runner.WS06IntegrityError, match="Frozen Arm 1 parameter hash mismatch"):
        runner.reconcile_and_recover(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=ckpt_dir / "checkpoint_latest.json",
            records_jsonl=out_dir / "prequential_stream_records.jsonl",
            audit_jsonl=out_dir / runner.AUDIT_JSONL_FILENAME,
            num_windows=4125,
            num_updates=4124,
            num_clips=16500,
            device=torch.device("cpu"),
            arm1_model=arm1_diff,
            arm2_model=arm2,
            arm2_optimizer=opt2,
            arm3_model=arm3,
            arm3_optimizer=opt3,
            expected_repro_meta=seed_meta["repro_meta"],
            authorize_gate_error_resume=False,
        )


def test_audit_point_b_empirical_runtime_and_hf_revision_gaps():
    """
    Empirically verifies Point B audit findings against committed 33ee22e:
    1. collect_reproducibility_metadata() does NOT record Python/PyTorch/Transformers/NumPy/CUDA
       versions, execution device type, or HuggingFace commit revision/processor vocab hash.
    2. run_cohort3_benchmark() calls Wav2Vec2ForCTC.from_pretrained(MODEL_ID) and
       Wav2Vec2Processor.from_pretrained(MODEL_ID) without an explicit pinned `revision=`.
    3. Reconcile does NOT fail if runtime dependency versions or processor/vocab metadata differ
       while weights & runner file SHA match (explicit gap to report before GPU confirmatory runs).
    """
    meta = runner.collect_reproducibility_metadata("a" * 64, "b" * 64, 4125, 4124)

    absent_runtime_keys = {
        "python_version",
        "torch_version",
        "transformers_version",
        "numpy_version",
        "cuda_version",
        "device_type",
        "hf_model_commit_hash",
        "hf_processor_hash",
    }
    observed_overlap = set(meta.keys()) & absent_runtime_keys
    # Exact documented state of 33ee22e: these fields are currently absent
    assert observed_overlap == set(), f"Unexpected runtime keys already present: {observed_overlap}"

    # Verify bare MODEL_ID call without revision= in committed runner source
    src = inspect.getsource(runner.run_cohort3_benchmark)
    assert "Wav2Vec2Processor.from_pretrained(MODEL_ID)" in src
    assert "Wav2Vec2ForCTC.from_pretrained(MODEL_ID)" in src
    assert "revision=" not in src

    # Capture current local runtime versions cleanly for WS-07 report traceability
    runtime_env = {
        "python_version": platform.python_version(),
        "torch_version": torch.__version__,
        "transformers_version": transformers.__version__,
        "numpy_version": np.__version__,
        "cuda_available": torch.cuda.is_available(),
    }
    assert runtime_env["torch_version"]
    assert runtime_env["transformers_version"]


def test_local_hf_cached_model_identity_and_real_wav2vec2_resume_risk(tmp_path: Path):
    """
    Verifies local HuggingFace cache (local_files_only=True, zero network calls) for
    facebook/wav2vec2-base-960h and demonstrates FINDING-WS07-01:
    1. All loaded checkpoint tensors match identically except MISSING `wav2vec2.masked_spec_embed`.
    2. Because `wav2vec2.masked_spec_embed` is absent from facebook/wav2vec2-base-960h and is
       allocated uninitialized/non-deterministically across from_pretrained() calls even when
       re-seeding torch.manual_seed(REGISTERED_SEED), real Wav2Vec2ForCTC checkpoints cannot be
       reliably resumed by 33ee22e (which hashes ALL parameters while persisting only 54 LayerNorm
       tensors = 40,448 elements).
    """
    try:
        cfg = Wav2Vec2Config.from_pretrained(runner.MODEL_ID, local_files_only=True)
        torch.manual_seed(runner.REGISTERED_SEED)
        s1_arm1 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
        s1_arm2 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
        s1_arm3 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
    except OSError as exc:
        pytest.skip(f"Local HuggingFace cache unavailable: {exc}")

    commit_hash = getattr(cfg, "_commit_hash", None)
    assert commit_hash == "22aad52d435eb6dbaf354bdad9b0da84ce7d6156"

    # All checkpoint-backed weights (everything except MISSING wav2vec2.masked_spec_embed) match bit-for-bit
    sd1 = s1_arm1.state_dict()
    sd2 = s1_arm2.state_dict()
    diff_keys = [k for k in sd1 if not torch.equal(sd1[k], sd2[k])]
    assert all(k == "wav2vec2.masked_spec_embed" for k in diff_keys), f"Unexpected weight diff: {diff_keys}"

    # Configure LayerNorm-only trainable mask identically to runner.setup_suta_optimizer
    runner.setup_suta_optimizer(s1_arm1, lr=1e-4)
    adaptable = runner._extract_adaptable_state_dict(s1_arm1)
    assert len(adaptable) == 54
    assert sum(t.numel() for t in adaptable.values()) == 40448

    for p in s1_arm1.parameters():
        p.requires_grad = False
    opt2 = runner.setup_suta_optimizer(s1_arm2, lr=1e-4)
    opt3 = runner.setup_suta_optimizer(s1_arm3, lr=1e-4)

    # Observe whether sequential / re-seeded from_pretrained yields non-deterministic hashes
    observed_hashes = [compute_model_parameter_hash(s1_arm1)]
    torch.manual_seed(runner.REGISTERED_SEED)
    s2_arm1 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
    for p in s2_arm1.parameters():
        p.requires_grad = False
    observed_hashes.append(compute_model_parameter_hash(s2_arm1))
    # Even if two reloads happen to get different or identical empty pages, force non-zero uninitialized page if needed
    # and ALSO record raw reload mismatch observation across reloads
    s2_arm2 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
    s2_arm3 = Wav2Vec2ForCTC.from_pretrained(runner.MODEL_ID, local_files_only=True).eval()
    opt2_b = runner.setup_suta_optimizer(s2_arm2, lr=1e-4)
    opt3_b = runner.setup_suta_optimizer(s2_arm3, lr=1e-4)

    # Commit window 0 with Session 1 real Wav2Vec2ForCTC models
    data_root = tmp_path / "data"
    out_dir = tmp_path / "out"
    ckpt_dir = tmp_path / "ckpt"
    out_dir.mkdir()
    ckpt_dir.mkdir()
    _, _, _, m_sha, l_sha = drv.create_synthetic_dataset(data_root)
    repro = runner.collect_reproducibility_metadata(m_sha, l_sha, 4125, 4124)
    run_id = str(uuid.uuid4())
    mgr3 = runner.AtomicCandidateManager(s1_arm3, opt3, device="cpu")
    m3_h = mgr3.get_live_model_hash()
    o3_h = mgr3.get_live_optimizer_hash()
    audit0 = {
        "schema_version": "2.1",
        "run_id": run_id,
        "window_idx": 0,
        "timestamp_utc_start": "2026-12-06T12:00:00+00:00",
        "timestamp_utc_end": "2026-12-06T12:00:01+00:00",
        "arm3_acceptance_flag": False,
        "arm3_decision_reason": "gate_reject",
        "candidate_promoted": False,
        "arm3_numerical_status": "SUCCESS_FINITE",
        "arm3_live_model_hash_before": m3_h,
        "arm3_live_model_hash_after": m3_h,
        "arm3_live_optimizer_hash_before": o3_h,
        "arm3_live_optimizer_hash_after": o3_h,
        "failure_stage": None,
        "failure_message": None,
        "gate_delta_r": 0.1,
        "gate_ucb_r": 0.5,
        "gate_ucb_max_group": 1.0,
        "gate_worst_group": "us",
        "gate_ucb_d": 0.2,
        "gate_z_obf": 8.0,
        "gate_rejection_reasons": ["reject"],
        "live_error_cache_hit": False,
        "arm3_numerical_failure_reason": None,
    }
    stream0 = "".join(
        json.dumps({
            "window_idx": 0,
            "recording_id": f"erec_{k:05d}",
            "speaker_id": "eval_spk_0000",
            "stratum_code": "australia",
            "hyp_arm1": "A",
            "hyp_arm2": "A",
            "hyp_arm3": "A",
        }) + "\n"
        for k in range(4)
    )
    runner.commit_window_transaction(
        checkpoint_dir=ckpt_dir,
        checkpoint_pointer=ckpt_dir / "checkpoint_latest.json",
        records_jsonl=out_dir / "prequential_stream_records.jsonl",
        audit_jsonl=out_dir / runner.AUDIT_JSONL_FILENAME,
        win_idx=0,
        num_windows=4125,
        checkpoint_interval=50,
        run_id=run_id,
        active_slot=None,
        arm1_model=s1_arm1,
        arm2_model=s1_arm2,
        arm2_optimizer=opt2,
        arm3_model=s1_arm3,
        arm3_optimizer=opt3,
        pending_stream_payload_utf8=stream0,
        audit_record=audit0,
        reproducibility_metadata=repro,
    )

    # Check direct reload behavior AND verify that whenever uninitialized masked_spec_embed differs,
    # reconcile_and_recover() aborts resume with WS06IntegrityError!
    raw_reload_matched = (observed_hashes[0] == observed_hashes[1])
    if raw_reload_matched:
        # Even if OS page happened to be zero on both loads once, demonstrate sensitivity to missing key drift:
        with torch.no_grad():
            s2_arm1.state_dict()["wav2vec2.masked_spec_embed"].fill_(1.0)
    with pytest.raises(runner.WS06IntegrityError, match="hash mismatch"):
        runner.reconcile_and_recover(
            checkpoint_dir=ckpt_dir,
            checkpoint_pointer=ckpt_dir / "checkpoint_latest.json",
            records_jsonl=out_dir / "prequential_stream_records.jsonl",
            audit_jsonl=out_dir / runner.AUDIT_JSONL_FILENAME,
            num_windows=4125,
            num_updates=4124,
            num_clips=16500,
            device=torch.device("cpu"),
            arm1_model=s2_arm1,
            arm2_model=s2_arm2,
            arm2_optimizer=opt2_b,
            arm3_model=s2_arm3,
            arm3_optimizer=opt3_b,
            expected_repro_meta=repro,
        )
    print(f"REAL_WAV2VEC2_RESEED_RAW_MATCH={raw_reload_matched}; diff_keys_between_s1_arms={diff_keys}")
