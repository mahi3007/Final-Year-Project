"""
tests/research_validity/ws07_subprocess_driver.py

WS-07 Test-Only Production-Runner Subprocess Driver
==================================================
Invokes the unmodified committed WS-06 runner (commit 33ee22e):
  cloud.kaggle.run_stage6m_cohort3_kaggle_benchmark.run_cohort3_benchmark()
on CPU inside isolated OS subprocesses, with test-only deterministic synthetic
fixtures and OS-level `os._exit(137)` fault-injection hooks (bypassing Python
`finally` and atexit cleanup).

Does NOT modify any production code or research protocol.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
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


REF_WORDS_20 = " ".join(f"W{i:02d}" for i in range(1, 21))
WINDOW_4120_ACCEPT = 4120
WINDOW_4121_GUARD = 4121


class TinyCTCOutput:
    def __init__(self, logits: torch.Tensor):
        self.logits = logits


class TinyWav2Vec2CTC(nn.Module):
    """Minimal synthetic LayerNorm-adaptable CTC module compatible with runner."""

    def __init__(self, vocab_size: int = 12, hidden: int = 8):
        super().__init__()
        torch.manual_seed(20261101)
        self.conv = nn.Conv1d(1, hidden, kernel_size=10, stride=5)
        self.layer_norm = nn.LayerNorm(hidden)
        self.lm_head = nn.Linear(hidden, vocab_size)
        self.config = type(
            "Cfg",
            (),
            {"pad_token_id": 0, "_commit_hash": runner.PINNED_HF_REVISION},
        )()

    def _get_feat_extract_output_lengths(self, input_lengths: torch.Tensor) -> torch.Tensor:
        return torch.clamp((input_lengths - 10) // 5 + 1, min=1)

    def forward(self, input_values: torch.Tensor) -> TinyCTCOutput:
        h = self.conv(input_values.unsqueeze(1)).transpose(1, 2)
        h = self.layer_norm(h)
        return TinyCTCOutput(self.lm_head(h))


class TinyBatchInputs:
    def __init__(self, input_values: torch.Tensor):
        self.input_values = input_values

    def to(self, _device: torch.device) -> "TinyBatchInputs":
        return self

    def __getattr__(self, name: str) -> Any:
        if name == "input_values":
            return self.input_values
        raise AttributeError(name)


class _TinyFeatureExtractor:
    def to_dict(self) -> Dict[str, Any]:
        return {
            "feature_extractor_type": "TinyFeatureExtractor",
            "feature_size": 1,
            "sampling_rate": 16000,
            "padding_value": 0.0,
            "padding_side": "right",
            "return_attention_mask": False,
            "do_normalize": True,
        }


class _TinyTokenizer:
    init_kwargs = {
        "bos_token": "<s>",
        "eos_token": "</s>",
        "unk_token": "<unk>",
        "pad_token": "<pad>",
        "word_delimiter_token": "|",
        "do_lower_case": False,
    }

    def get_vocab(self) -> Dict[str, int]:
        return {"<pad>": 0, "<s>": 1, "</s>": 2, "<unk>": 3, "|": 4, "A": 5, "D": 6, "U": 7, "M": 8, "Y": 9, "H": 10, "P": 11}


class TinyProcessor:
    def __init__(self) -> None:
        self.feature_extractor = _TinyFeatureExtractor()
        self.tokenizer = _TinyTokenizer()

    def __call__(
        self,
        waveforms: List[np.ndarray],
        sampling_rate: int = 16000,
        return_tensors: str = "pt",
        padding: bool = True,
    ) -> TinyBatchInputs:
        max_len = max(len(w) for w in waveforms)
        arr = np.zeros((len(waveforms), max_len), dtype=np.float32)
        for i, w in enumerate(waveforms):
            arr[i, : len(w)] = w
        return TinyBatchInputs(torch.from_numpy(arr))

    def batch_decode(self, pred_ids: torch.Tensor) -> List[str]:
        return ["DUMMY HYP"] * pred_ids.shape[0]


def _make_hyp_with_subs(n_subs: int) -> str:
    tokens = REF_WORDS_20.split()
    for i in range(n_subs):
        tokens[i] = f"BAD{i:02d}"
    return " ".join(tokens)


def build_synthetic_gate_panel() -> List[Dict[str, Any]]:
    strata = sorted(runner.CANONICAL_STRATA)
    panel: List[Dict[str, Any]] = []
    for s in strata:
        for spk_i in range(20):
            spk_id = f"gate_{s}_spk_{spk_i:02d}"
            for clip_i in range(15):
                rec_id = f"grec_{s}_{spk_i:02d}_{clip_i:02d}"
                transcript = "" if (spk_i == 0 and clip_i == 0 and s in ("australia", "us")) else REF_WORDS_20
                panel.append({
                    "recording_id": rec_id,
                    "speaker_id": spk_id,
                    "stratum_code": s,
                    "panel_role": "gate_reference",
                    "transcript": transcript,
                })
    assert len(panel) == 1500
    return panel


def _encode_rec_id_waveform(rec_id: str) -> np.ndarray:
    """
    Deterministic waveform encoding recording identity directly in sample metadata
    without consuming global RNG state.
    - Evaluation clip 'erec_{clip_idx:05d}': wave[0] = 1.0 + clip_idx
    - Gate clip 'grec_{s}_{spk_i}_{clip_i}': wave[0] = -float(idx_tag) - 100.0
    """
    wave = np.zeros(80, dtype=np.float32)
    t = np.linspace(0.0, 1.0, 80, dtype=np.float32)
    if rec_id.startswith("erec_"):
        clip_idx = int(rec_id.split("_")[1])
        win_idx = clip_idx // runner.WINDOW_SIZE_K
        clip_slot = clip_idx % runner.WINDOW_SIZE_K
        freq = 2.0 + 0.01 * (win_idx % 37) + 0.1 * clip_slot
        wave[:] = 0.25 * np.sin(2.0 * np.pi * freq * t)
        wave[0] = float(win_idx) + 1.0
        wave[1] = float(clip_slot)
    else:
        digest = int(hashlib.sha256(rec_id.encode("utf-8")).hexdigest()[:6], 16)
        strata_map = {"australia": 1, "canada": 2, "england": 3, "south_asian": 4, "us": 5}
        parts = rec_id.split("_")
        # grec_{stratum}_{spk}_{clip} (south_asian has underscore)
        s_code = "south_asian" if "south_asian" in rec_id else parts[1]
        s_id = strata_map[s_code]
        wave[:] = 0.15 * np.cos(2.0 * np.pi * (1.5 + (digest % 17) * 0.05) * t)
        wave[0] = -float(s_id)
    return wave


def create_synthetic_dataset(base_dir: Path) -> Tuple[Path, Path, Path, str, str]:
    """Writes Stage 6M-compatible 16,500 eval + 1,500 gate + 975 reserve manifest & ledger."""
    base_dir.mkdir(parents=True, exist_ok=True)
    splits_dir = base_dir / "splits"
    audio_dir = base_dir / "audio"
    splits_dir.mkdir(exist_ok=True)
    audio_dir.mkdir(exist_ok=True)

    strata = sorted(runner.CANONICAL_STRATA)
    eval_records: List[Dict[str, Any]] = []
    for clip_i in range(16500):
        spk_num = clip_i // 15
        s = strata[spk_num % 5]
        eval_records.append({
            "recording_id": f"erec_{clip_i:05d}",
            "speaker_id": f"eval_spk_{spk_num:04d}",
            "stratum_code": s,
            "panel_role": "evaluation",
            "transcript": None,
        })

    gate_records = build_synthetic_gate_panel()
    res_records = [
        {
            "recording_id": f"rrec_{i:04d}",
            "speaker_id": f"res_spk_{i // 15:02d}",
            "stratum_code": "australia",
            "panel_role": "australian_reserve",
            "transcript": None,
        }
        for i in range(975)
    ]

    manifest_path = splits_dir / "stage6m_cohort3_online_inference_manifest.json"
    ledger_path = splits_dir / "stage6m_cohort3_materialization_disposition_ledger.csv"
    manifest_path.write_text(
        json.dumps({"records": eval_records + gate_records + res_records}), encoding="utf-8"
    )
    ledger_path.write_text("recording_id,status\nsynthetic,MATERIALIZED\n", encoding="utf-8")
    m_sha = runner.compute_sha256(manifest_path)
    l_sha = runner.compute_sha256(ledger_path)
    return manifest_path, ledger_path, audio_dir, m_sha, l_sha


def seed_committed_prefix(
    data_root: Path,
    out_dir: Path,
    ckpt_dir: Path,
    committed_up_to_win: int = 4118,
    checkpoint_interval: int = 2,
) -> Dict[str, Any]:
    """
    Constructs a cryptographically valid committed history for windows 0..committed_up_to_win
    (including contiguous JSONLs and frontier_slot_a.pt) using real runner schemas and repro meta,
    so production run_cohort3_benchmark(resume=True) starts genuinely at committed_up_to_win + 1.
    """
    manifest_path, ledger_path, _, m_sha, l_sha = (
        data_root / "splits" / "stage6m_cohort3_online_inference_manifest.json",
        data_root / "splits" / "stage6m_cohort3_materialization_disposition_ledger.csv",
        data_root / "audio",
        "",
        "",
    )
    m_sha = runner.compute_sha256(manifest_path)
    l_sha = runner.compute_sha256(ledger_path)

    out_dir.mkdir(parents=True, exist_ok=True)
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    torch.manual_seed(runner.REGISTERED_SEED)
    np.random.seed(runner.REGISTERED_SEED)
    arm1 = TinyWav2Vec2CTC().eval()
    for p in arm1.parameters():
        p.requires_grad = False
    arm2 = copy.deepcopy(arm1).eval()
    arm3 = copy.deepcopy(arm1).eval()
    opt2 = runner.setup_suta_optimizer(arm2, lr=1e-4)
    opt3 = runner.setup_suta_optimizer(arm3, lr=1e-4)

    arm3_m_hash = compute_model_parameter_hash(arm3)
    arm3_o_hash = compute_optimizer_state_hash(opt3)
    run_id = str(uuid.uuid4())
    num_windows = 4125
    num_updates = 4124
    repro_meta = runner.collect_reproducibility_metadata(
        manifest_sha256=m_sha,
        ledger_sha256=l_sha,
        num_windows=num_windows,
        num_updates=num_updates,
        device_type="cpu",
        hf_revision=runner.PINNED_HF_REVISION,
        hf_model_commit_hash=runner.PINNED_HF_REVISION,
        processor=TinyProcessor(),
    )

    records_jsonl = out_dir / "prequential_stream_records.jsonl"
    audit_jsonl = out_dir / runner.AUDIT_JSONL_FILENAME

    strata = sorted(runner.CANONICAL_STRATA)
    with open(records_jsonl, "wb") as rf, open(audit_jsonl, "wb") as af:
        for w in range(committed_up_to_win + 1):
            for clip_slot in range(runner.WINDOW_SIZE_K):
                clip_i = w * runner.WINDOW_SIZE_K + clip_slot
                spk_num = clip_i // 15
                s = strata[spk_num % 5]
                rec_line = (
                    json.dumps({
                        "window_idx": w,
                        "recording_id": f"erec_{clip_i:05d}",
                        "speaker_id": f"eval_spk_{spk_num:04d}",
                        "stratum_code": s,
                        "hyp_arm1": f"STREAM_{w}_a1_{clip_slot}",
                        "hyp_arm2": f"STREAM_{w}_a2_{clip_slot}",
                        "hyp_arm3": f"STREAM_{w}_a3_{clip_slot}",
                    })
                    + "\n"
                ).encode("utf-8")
                rf.write(rec_line)

            audit_rec = {
                "schema_version": "2.1",
                "run_id": run_id,
                "window_idx": w,
                "timestamp_utc_start": "2026-12-06T12:00:00+00:00",
                "timestamp_utc_end": "2026-12-06T12:00:00+00:00",
                "arm3_acceptance_flag": False,
                "arm3_decision_reason": "gate_reject",
                "candidate_promoted": False,
                "arm3_numerical_status": "SUCCESS_FINITE",
                "arm3_live_model_hash_before": arm3_m_hash,
                "arm3_live_model_hash_after": arm3_m_hash,
                "arm3_live_optimizer_hash_before": arm3_o_hash,
                "arm3_live_optimizer_hash_after": arm3_o_hash,
                "failure_stage": None,
                "failure_message": None,
                "gate_delta_r": 0.0,
                "gate_ucb_r": 1.0,
                "gate_ucb_max_group": 1.5,
                "gate_worst_group": "us",
                "gate_ucb_d": 0.5,
                "gate_z_obf": 8.0,
                "gate_rejection_reasons": ["seeded_prefix_reject"],
                "live_error_cache_hit": w > 0,
                "arm3_numerical_failure_reason": None,
            }
            runner.validate_window_audit_record_v21(audit_rec, num_updates=num_updates)
            af.write((json.dumps(audit_rec, allow_nan=False) + "\n").encode("utf-8"))

    r_bytes, r_lines, r_sha = runner._read_prefix_sha256_and_size(records_jsonl, None)
    a_bytes, a_lines, a_sha = runner._read_prefix_sha256_and_size(audit_jsonl, None)
    active_slot = "frontier_slot_a.pt"
    _, _, slot_sha, hashes = runner.stage_frontier_slot(
        checkpoint_dir=ckpt_dir,
        target_slot_name=active_slot,
        win_idx=committed_up_to_win,
        run_id=run_id,
        arm1_model=arm1,
        arm2_model=arm2,
        arm2_optimizer=opt2,
        arm3_model=arm3,
        arm3_optimizer=opt3,
        records_jsonl_lines=r_lines,
        records_jsonl_bytes=r_bytes,
        records_jsonl_sha256=r_sha,
        audit_jsonl_lines=a_lines,
        audit_jsonl_bytes=a_bytes,
        audit_jsonl_sha256=a_sha,
        reproducibility_metadata=repro_meta,
    )
    pointer = ckpt_dir / "checkpoint_latest.json"
    runner._atomic_write_json(
        pointer,
        {
            "schema_version": "2.1",
            "completed_window_idx": committed_up_to_win,
            "state_file": active_slot,
            "state_file_sha256": slot_sha,
            "timestamp_utc": "2026-12-06T12:00:00+00:00",
            "run_id": run_id,
            "optimizer_policy_id": runner.OPTIMIZER_POLICY_ID,
            "arm3_model_hash": hashes["arm3_model_hash"],
            "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
            "records_jsonl_bytes": r_bytes,
            "records_jsonl_lines": r_lines,
            "records_jsonl_sha256": r_sha,
            "audit_jsonl_bytes": a_bytes,
            "audit_jsonl_lines": a_lines,
            "audit_jsonl_sha256": a_sha,
            "milestone_state_file": None,
            "reproducibility_metadata": repro_meta,
        },
    )
    wal_stub = {
        "schema_version": "2.1",
        "wal_state": "COMMITTED",
        "run_id": run_id,
        "window_idx": committed_up_to_win,
        "prev_window_idx": committed_up_to_win - 1,
        "prev_slot": None,
        "target_slot": active_slot,
        "target_slot_sha256": slot_sha,
        "arm3_model_hash": hashes["arm3_model_hash"],
        "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
        "optimizer_policy_id": runner.OPTIMIZER_POLICY_ID,
        "reproducibility_metadata": repro_meta,
    }
    runner._atomic_write_json(ckpt_dir / runner.WAL_FILENAME, wal_stub)
    return {
        "run_id": run_id,
        "arm3_init_hash": arm3_m_hash,
        "committed_up_to_win": committed_up_to_win,
        "repro_meta": repro_meta,
    }


def _install_runner_test_shims(
    m_sha: str,
    l_sha: str,
    initial_arm3_hash: str,
    fault_spec: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Replaces external I/O (and optionally synthetic weights when use_real_model=False)
    cleanly in-memory for the child process while preserving 100% of runner WAL,
    checkpoint, audit, gate, initialization, and ACM logic.
    """
    runner.EXPECTED_ONLINE_MANIFEST_SHA256 = m_sha
    runner.EXPECTED_LEDGER_SHA256 = l_sha
    use_real_model = bool(fault_spec.get("use_real_model", False))

    state: Dict[str, Any] = {
        "active_win_idx": None,
        "live_arm3_ref": None,
        "gate_win_trigger": None,
        "arm2_steps_executed": [],
    }

    if not use_real_model:
        base_toy = TinyWav2Vec2CTC().eval()
        proc = TinyProcessor()

        def _fake_model_from_pretrained(_id, *args, **kwargs):
            mod = copy.deepcopy(base_toy)
            if kwargs.get("output_loading_info"):
                return mod, {"missing_keys": set(), "unexpected_keys": set(), "mismatched_keys": set(), "error_msgs": []}
            return mod

        def _fake_proc_from_pretrained(_id, *args, **kwargs):
            return proc

        runner.Wav2Vec2ForCTC = type(
            "FakeModelCls",
            (),
            {"from_pretrained": staticmethod(_fake_model_from_pretrained)},
        )
        runner.Wav2Vec2Processor = type(
            "FakeProcCls",
            (),
            {"from_pretrained": staticmethod(_fake_proc_from_pretrained)},
        )

    def fake_load_audio(clip_path: Path, target_sr: int = 16000) -> Tuple[np.ndarray, int]:
        rec_id = clip_path.stem
        if rec_id.startswith("erec_"):
            clip_idx = int(rec_id.split("_")[1])
            state["active_win_idx"] = clip_idx // runner.WINDOW_SIZE_K
            if use_real_model:
                t = np.linspace(0.0, 0.1, 1600, dtype=np.float32)
                freq = 180.0 + float((clip_idx % 19) * 11)
                return (0.15 * np.sin(2.0 * np.pi * freq * t)).astype(np.float32), target_sr
        elif use_real_model:
            t = np.linspace(0.0, 0.025, 400, dtype=np.float32)
            digest = int(hashlib.sha256(rec_id.encode("utf-8")).hexdigest()[:4], 16)
            return (0.10 * np.cos(2.0 * np.pi * (120.0 + float(digest % 29) * 5.0) * t)).astype(np.float32), target_sr
        return _encode_rec_id_waveform(rec_id), target_sr

    runner.load_and_resample_audio = fake_load_audio

    if not use_real_model:
        def fake_batch_transcribe(model: nn.Module, _proc: Any, waveforms: List[np.ndarray], _dev: Any) -> List[str]:
            runner._assert_eval_mode(model, "fake_batch_transcribe")
            if not waveforms:
                return []
            w0 = float(waveforms[0][0])
            model_hash = compute_model_parameter_hash(model)
            # Stream clip waveforms encode positive win_idx + 1.0
            if w0 >= 1.0:
                win_idx = int(round(w0)) - 1
                state["active_win_idx"] = win_idx
                return [f"STREAM_W{win_idx}_K{k}_{model_hash[:8]}" for k in range(len(waveforms))]

            # Sentinel panel waveforms encode negative stratum id (-1..-5)
            strata_inv = {-1: "australia", -2: "canada", -3: "england", -4: "south_asian", -5: "us"}
            eval_win = state["active_win_idx"]
            is_live = (state["live_arm3_ref"] is model) or (model_hash == initial_arm3_hash)
            # Note: if candidate didn't diverge or at win 4120 promote check, distinguish by identity
            if state["live_arm3_ref"] is not None:
                is_live = model is state["live_arm3_ref"]

            hyps = []
            for w in waveforms:
                s_code = strata_inv.get(int(round(float(w[0]))), "england")
                if is_live:
                    if model_hash == initial_arm3_hash:
                        # Pre-promotion live errors: aus=20%(4), mid=40%(8), us=70%(14) -> D = 50pp
                        if s_code == "australia":
                            hyps.append(_make_hyp_with_subs(4))
                        elif s_code == "us":
                            hyps.append(_make_hyp_with_subs(14))
                        else:
                            hyps.append(_make_hyp_with_subs(8))
                    else:
                        # Post-4120 promoted live errors: uniform 10%(2)
                        hyps.append(_make_hyp_with_subs(2))
                else:
                    if eval_win == WINDOW_4120_ACCEPT:
                        # Window 4120 candidate drops all strata to 10%(2) -> REAL OBF ACCEPT!
                        hyps.append(_make_hyp_with_subs(2))
                    else:
                        # All other windows candidate regresses to 30%(6) -> REAL OBF REJECT
                        hyps.append(_make_hyp_with_subs(6))
            return hyps

        runner.batch_transcribe = fake_batch_transcribe

    orig_acm_init = runner.AtomicCandidateManager.__init__

    def spy_acm_init(self_acm, live_model, live_optimizer, device="cpu"):
        orig_acm_init(self_acm, live_model, live_optimizer, device=device)
        # Second ACM created in run_cohort3_benchmark Step 4 is arm3_manager
        state["live_arm3_ref"] = live_model

    runner.AtomicCandidateManager.__init__ = spy_acm_init

    # Inject deterministic numerical guard for Arm 3 on Window 4121 (and Track 1 Window 1 if requested)
    orig_loss_fn = runner.compute_masked_suta_loss
    guard_wins = set(fault_spec.get("guard_windows", [WINDOW_4121_GUARD]))
    per_win_loss_calls: Dict[int, int] = {}

    def controlled_suta_loss(model, input_values, audio_lengths, temperature=2.5, alpha=0.5):
        win_idx = state["active_win_idx"]
        cnt = per_win_loss_calls.get(win_idx, 0) + 1
        per_win_loss_calls[win_idx] = cnt
        # Call #1 in a window is Arm 2; Call #2 in a window is Arm 3
        if win_idx in guard_wins and cnt == 2:
            return (
                torch.tensor(float("nan"), requires_grad=True),
                torch.tensor(float("nan")),
                torch.tensor(float("nan")),
            )
        return orig_loss_fn(model, input_values, audio_lengths, temperature=temperature, alpha=alpha)

    runner.compute_masked_suta_loss = controlled_suta_loss

    # Gate-error / promotion / hash / fatal-corruption operational injections (non-crash scenarios)
    inject_tier_win = fault_spec.get("inject_tier_win")
    inject_tier = fault_spec.get("inject_tier")
    if inject_tier and inject_tier_win is not None:
        if inject_tier == "sentinel_inference":
            orig_cse = runner.compute_sentinel_errors

            def fail_cse(**kw):
                if state["active_win_idx"] == inject_tier_win:
                    raise RuntimeError("injected sentinel inference OOM")
                return orig_cse(**kw)

            runner.compute_sentinel_errors = fail_cse
        elif inject_tier == "gate_evaluation":
            orig_eval = runner.StreamingSentinelSafetyGateV14.evaluate_candidate

            def fail_gate(self_g, **kw):
                if kw.get("window_id") == inject_tier_win:
                    raise ValueError("injected gate evaluation failure")
                return orig_eval(self_g, **kw)

            runner.StreamingSentinelSafetyGateV14.evaluate_candidate = fail_gate
        elif inject_tier == "promotion_failure":
            orig_promo = runner.AtomicCandidateManager.promote_candidate

            def fail_promo(self_acm, cand_m, cand_o):
                if state["active_win_idx"] == inject_tier_win and self_acm.live_model is state["live_arm3_ref"]:
                    raise RuntimeError("injected recoverable promotion failure after rollback")
                return orig_promo(self_acm, cand_m, cand_o)

            runner.AtomicCandidateManager.promote_candidate = fail_promo
        elif inject_tier == "fatal_arm3":
            orig_p = runner.AtomicCandidateManager.promote_candidate
            runner.AtomicCandidateManager.promote_candidate = lambda self_acm, cm, co: (  # type: ignore
                (_ for _ in ()).throw(FatalRollbackCorruptionError("injected Arm 3 fatal rollback corruption"))
                if (state["active_win_idx"] == inject_tier_win and self_acm.live_model is state["live_arm3_ref"])
                else orig_p(self_acm, cm, co)
            )
        elif inject_tier == "fatal_arm2":
            orig_p2 = runner.AtomicCandidateManager.promote_candidate
            runner.AtomicCandidateManager.promote_candidate = lambda self_acm, cm, co: (  # type: ignore
                (_ for _ in ()).throw(FatalRollbackCorruptionError("injected Arm 2 fatal rollback corruption"))
                if (state["active_win_idx"] == inject_tier_win and self_acm.live_model is not state["live_arm3_ref"])
                else orig_p2(self_acm, cm, co)
            )
        elif inject_tier == "hash_capture_fail":
            import dsg_ctta.adaptation.safe_update as su_mod
            orig_runner_hash = runner.compute_model_parameter_hash

            def fail_hash_both(m):
                if state["active_win_idx"] == inject_tier_win and state.get("trigger_hash_fail"):
                    raise RuntimeError("injected post-window arm3 hash capture error")
                return orig_runner_hash(m)

            runner.compute_model_parameter_hash = fail_hash_both
            su_mod.compute_model_parameter_hash = fail_hash_both
            orig_fin = runner.WindowAuditContext.finalize_window_record

            def arm_hash_fail(self_ctx, **kw):
                if self_ctx.record.get("window_idx") == inject_tier_win:
                    state["trigger_hash_fail"] = True
                return orig_fin(self_ctx, **kw)

            runner.WindowAuditContext.finalize_window_record = arm_hash_fail
        elif inject_tier == "hash_capture_fail_stage5":
            orig_cmp_hash = runner.compute_model_parameter_hash

            def fail_hash_s5(m):
                if state["active_win_idx"] == inject_tier_win and state.get("trigger_s5_hash_fail"):
                    raise RuntimeError("injected T5 stage_frontier_slot hash capture error")
                return orig_cmp_hash(m)

            runner.compute_model_parameter_hash = fail_hash_s5
            orig_stage = runner.stage_frontier_slot

            def arm_s5_hash_fail(**kw):
                if kw.get("win_idx") == inject_tier_win:
                    state["trigger_s5_hash_fail"] = True
                return orig_stage(**kw)

            runner.stage_frontier_slot = arm_s5_hash_fail

    # Track stop_after_window cleanly for early-stream tests (Track 1)
    stop_after_win = fault_spec.get("stop_after_window")
    if stop_after_win is not None:
        orig_commit = runner.commit_and_handle_window_outcome

        def stop_after_hook(**kw):
            res = orig_commit(**kw)
            if kw["win_idx"] == stop_after_win:
                raise SystemExit(0)
            return res

        runner.commit_and_handle_window_outcome = stop_after_hook

    # OS-level hard termination hooks (os._exit(137) bypassing finally & cleanup!)
    crash_point = fault_spec.get("crash_point")
    crash_win = fault_spec.get("crash_win")
    if crash_point is not None and crash_win is not None:
        _arm_os_exit_crash_hook(crash_point=crash_point, crash_win=int(crash_win), state=state)

    return state


def _arm_os_exit_crash_hook(crash_point: str, crash_win: int, state: Dict[str, Any]) -> None:
    """Attaches real os._exit(137) crash injection for CF-01..CF-10 and gate-error crash points."""
    if crash_point == "CF-01":
        orig = runner.AtomicCandidateManager.create_candidate

        def hook(self_acm):
            if state["active_win_idx"] == crash_win:
                os._exit(137)
            return orig(self_acm)

        runner.AtomicCandidateManager.create_candidate = hook

    elif crash_point == "CF-02":
        orig = runner.AtomicCandidateManager.execute_candidate_transaction

        def hook(self_acm, candidate_model, candidate_optimizer, loss_fn, max_grad_norm=1.0):
            if state["active_win_idx"] == crash_win and self_acm.live_model is state["live_arm3_ref"]:
                # Mutate candidate model weights in RAM mid-adaptation, then hard kill!
                with torch.no_grad():
                    for p in candidate_model.parameters():
                        if p.requires_grad:
                            p.add_(0.01)
                os._exit(137)
            return orig(self_acm, candidate_model, candidate_optimizer, loss_fn, max_grad_norm=max_grad_norm)

        runner.AtomicCandidateManager.execute_candidate_transaction = hook

    elif crash_point == "CF-03":
        orig = runner.AtomicCandidateManager.promote_candidate

        def hook(self_acm, cand_m, cand_o):
            res = orig(self_acm, cand_m, cand_o)
            # Kill immediately AFTER Arm 2 promoted in RAM, BEFORE Arm 3 runs!
            if state["active_win_idx"] == crash_win and self_acm.live_model is not state["live_arm3_ref"]:
                os._exit(137)
            return res

        runner.AtomicCandidateManager.promote_candidate = hook

    elif crash_point == "CF-04a":
        orig = runner.WindowAuditContext.mark_numerical_guard

        def hook(self_ctx, reason):
            orig(self_ctx, reason)
            if self_ctx.record.get("window_idx") == crash_win:
                os._exit(137)

        runner.WindowAuditContext.mark_numerical_guard = hook

    elif crash_point == "CF-04b":
        orig = runner.append_wal_logs_and_fsync

        def hook(records_jsonl, audit_jsonl, wal_payload):
            if wal_payload.get("window_idx") == crash_win:
                os._exit(137)
            return orig(records_jsonl, audit_jsonl, wal_payload)

        runner.append_wal_logs_and_fsync = hook

    elif crash_point == "CF-05":
        orig = runner.AtomicCandidateManager.promote_candidate

        def hook(self_acm, cand_m, cand_o):
            if state["active_win_idx"] == crash_win and self_acm.live_model is state["live_arm3_ref"]:
                # Gate already accepted -> crash BEFORE promote_candidate mutates RAM!
                os._exit(137)
            return orig(self_acm, cand_m, cand_o)

        runner.AtomicCandidateManager.promote_candidate = hook

    elif crash_point == "CF-06a":
        orig_promo = runner.AtomicCandidateManager.promote_candidate

        def hook(self_acm, cand_m, cand_o):
            if state["active_win_idx"] == crash_win and self_acm.live_model is state["live_arm3_ref"]:
                # Crash mid-promotion: live_model loaded, live_optimizer NOT loaded yet!
                self_acm.live_model.load_state_dict(cand_m.state_dict())
                os._exit(137)
            return orig_promo(self_acm, cand_m, cand_o)

        runner.AtomicCandidateManager.promote_candidate = hook

    elif crash_point == "CF-07_tmp":
        orig_save = runner._atomic_torch_save

        def hook(path, payload):
            if payload.get("window_idx") == crash_win:
                tmp_path = path.with_name(f".{path.name}.tmp")
                tmp_path.write_bytes(b"TORN_PARTIAL_PT_TMP")
                os._exit(137)
            return orig_save(path, payload)

        runner._atomic_torch_save = hook

    elif crash_point == "CF-07_post_slot":
        orig_stage = runner.stage_frontier_slot

        def hook(**kw):
            res = orig_stage(**kw)
            if kw.get("win_idx") == crash_win:
                # Inactive slot replaced on disk, hard kill BEFORE T6 WAL_PREPARED!
                os._exit(137)
            return res

        runner.stage_frontier_slot = hook

    elif crash_point == "CF-08_pre_streams":
        orig_append = runner.append_wal_logs_and_fsync

        def hook(records_jsonl, audit_jsonl, wal_payload):
            if wal_payload.get("window_idx") == crash_win:
                # WAL_PREPARED + target_slot committed; crash BEFORE either JSONL append!
                os._exit(137)
            return orig_append(records_jsonl, audit_jsonl, wal_payload)

        runner.append_wal_logs_and_fsync = hook

    elif crash_point == "CF-08_between_stream_and_audit":
        orig_trunc = runner._truncate_append_and_fsync
        calls = {"n": 0}

        def hook(path, expected_prefix_bytes, expected_prefix_sha256, payload_utf8):
            if path.name == runner.AUDIT_JSONL_FILENAME and state["active_win_idx"] == crash_win:
                # Stream log already succeeded; hard kill BEFORE audit append!
                os._exit(137)
            calls["n"] += 1
            return orig_trunc(path, expected_prefix_bytes, expected_prefix_sha256, payload_utf8)

        runner._truncate_append_and_fsync = hook

    elif crash_point == "CF-09_torn_audit":
        orig_trunc = runner._truncate_append_and_fsync

        def hook(path, expected_prefix_bytes, expected_prefix_sha256, payload_utf8):
            if path.name == runner.AUDIT_JSONL_FILENAME and state["active_win_idx"] == crash_win:
                # Write incomplete torn JSON fragment beyond pre_audit_bytes, then hard kill!
                mode = "r+b" if path.exists() else "w+b"
                with open(path, mode) as fh:
                    fh.seek(expected_prefix_bytes)
                    fh.write(b'{"schema_version": "2.1", "torn_partial_line": ')
                    fh.flush()
                    os.fsync(fh.fileno())
                os._exit(137)
            return orig_trunc(path, expected_prefix_bytes, expected_prefix_sha256, payload_utf8)

        runner._truncate_append_and_fsync = hook

    elif crash_point == "CF-10a_pre_pointer_replace":
        orig_commit_ptr = runner.commit_wal_frontier_pointer

        def hook(checkpoint_dir, checkpoint_pointer, wal_payload):
            if wal_payload.get("window_idx") == crash_win:
                # Write torn .checkpoint_latest.json.tmp BEFORE os.replace!
                tmp_ptr = checkpoint_pointer.with_name(f".{checkpoint_pointer.name}.tmp")
                tmp_ptr.write_bytes(b'{"torn_ptr": ')
                os._exit(137)
            return orig_commit_ptr(checkpoint_dir, checkpoint_pointer, wal_payload)

        runner.commit_wal_frontier_pointer = hook

    elif crash_point == "CF-10b_post_pointer_pre_wal_commit":
        orig_mark = runner.mark_wal_committed

        def hook(checkpoint_dir, wal_payload):
            if wal_payload.get("window_idx") == crash_win:
                # checkpoint_latest.json already replaced; crash BEFORE WAL marked COMMITTED!
                os._exit(137)
            return orig_mark(checkpoint_dir, wal_payload)

        runner.mark_wal_committed = hook

    elif crash_point == "C-GE-1_mid_gate_error_marker":
        orig_write_json = runner._atomic_write_json

        def hook(path, payload):
            if path.name == runner.GATE_ERROR_HALT_FILENAME and payload.get("halted_window_idx") == crash_win:
                # checkpoint_latest.json already committed; WAL still PREPARED -> crash BEFORE RUN_HALTED_GATE_ERROR exists!
                os._exit(137)
            return orig_write_json(path, payload)

        runner._atomic_write_json = hook

    else:
        raise ValueError(f"Unknown crash_point: {crash_point!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description="WS-07 Test-Only Runner Subprocess Driver")
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-interval", type=int, default=2)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--authorize-gate-error-resume", action="store_true")
    parser.add_argument("--initial-arm3-hash", type=str, required=True)
    parser.add_argument("--fault-spec-json", type=str, default="{}")
    args = parser.parse_args()

    manifest_path = args.data_root / "splits" / "stage6m_cohort3_online_inference_manifest.json"
    ledger_path = args.data_root / "splits" / "stage6m_cohort3_materialization_disposition_ledger.csv"
    audio_dir = args.data_root / "audio"
    m_sha = runner.compute_sha256(manifest_path)
    l_sha = runner.compute_sha256(ledger_path)

    fault_spec = json.loads(args.fault_spec_json)
    _install_runner_test_shims(
        m_sha=m_sha,
        l_sha=l_sha,
        initial_arm3_hash=args.initial_arm3_hash,
        fault_spec=fault_spec,
    )

    result = runner.run_cohort3_benchmark(
        manifest_path=manifest_path,
        ledger_path=ledger_path,
        audio_dir=audio_dir,
        output_dir=args.output_dir,
        checkpoint_dir=args.checkpoint_dir,
        checkpoint_interval=args.checkpoint_interval,
        resume=args.resume,
        authorize_gate_error_resume=args.authorize_gate_error_resume,
        local_files_only=bool(fault_spec.get("use_real_model", False)),
    )
    print("WS07_DRIVER_RESULT:" + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
