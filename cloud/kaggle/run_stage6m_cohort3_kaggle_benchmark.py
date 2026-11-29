#!/usr/bin/env python3
"""
cloud/kaggle/run_stage6m_cohort3_kaggle_benchmark.py

Stage 6M: Confirmatory Five-Stratum Benchmark Virtual GPU Runner (Kaggle)
========================================================================
Governing Protocol: Stage 6M v1.5 Five-Stratum Benchmark (Section 14.7)
Official Final Manifest: datasets/splits/stage6m_cohort3_final_manifest.json
Expected SHA-256: 171815faab962073b7d446bc6d755602c948386f62437876b5fe54fb82b4f3d0
Target Hardware: NVIDIA Tesla T4 x2 / P100 (16 GB VRAM)

Executes the official 3-arm streaming adaptation benchmark:
  - Arm 1: Static Baseline (theta_0 fixed unadapted reference)
  - Arm 2: Ungated Continuous Test-Time Adaptation (SUTA)
  - Arm 3: Disparity Safety Gate Controlled Adaptation (DSG Sentinel Screening)

Evaluates:
  - 1,100 Evaluation Speakers (220/stratum across Australia, Canada, England, South Asian, US)
  - 16,500 Evaluation Clips in 4,125 streaming windows (K = 4)
  - 100 Gate-Reference Sentinel Speakers (20/stratum, 1,500 clips)
  - Zero panel overlap (confirmed 0 speakers shared)
  - Transcripts strictly sealed during streaming inference
  - Resumable checkpointing for Kaggle 12-hour session limits
"""

from __future__ import annotations

import argparse
import copy
import csv
import gc
import hashlib
import json
import math
import os
import random
import sys
import time
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True, errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True, errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from dsg_ctta.controller.streaming_gate_v14 import StreamingSentinelSafetyGateV14
from dsg_ctta.controller.shadow import compute_model_parameter_hash
from dsg_ctta.adaptation.safe_update import (
    AtomicCandidateManager,
    compute_masked_suta_loss,
    compute_optimizer_state_hash,
)
from dsg_ctta.data.normalization import TextNormalizer
from dsg_ctta.data.acoustic import load_and_resample_audio
from dsg_ctta.offline.metrics import compute_utterance_metrics

EXPECTED_FINAL_MANIFEST_SHA256 = "171815faab962073b7d446bc6d755602c948386f62437876b5fe54fb82b4f3d0"
EXPECTED_ONLINE_MANIFEST_SHA256 = "0f1cca979a0b7c9872ce576df97a3db48c84358db3b4f287aa77d76a779751a1"
EXPECTED_LEDGER_SHA256 = "b242282ef1586219885f475fba0d1de117e7b68289ca9a42e36378cac638a0c5"
MODEL_ID = "facebook/wav2vec2-base-960h"
REGISTERED_SEED = 20261101
WINDOW_SIZE_K = 4
# WS-05 (Phase 8): Sentinel inference batch size for 1,500-clip full panel evaluation.
# Placeholder value: TBD from WS-07 GPU testing (U-03). Sized conservatively for CPU runs.
SENTINEL_BATCH_SIZE = 50


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def capture_full_rng_state() -> Dict[str, Any]:
    state = {
        "python": random.getstate(),
        "numpy": np.random.get_state(),
        "torch_cpu": torch.get_rng_state(),
    }
    if torch.cuda.is_available():
        state["torch_cuda"] = torch.cuda.get_rng_state_all()
    return state


def restore_full_rng_state(state: Dict[str, Any]) -> None:
    random.setstate(state["python"])
    np.random.set_state(state["numpy"])
    torch.set_rng_state(state["torch_cpu"])
    if torch.cuda.is_available() and "torch_cuda" in state:
        torch.cuda.set_rng_state_all(state["torch_cuda"])


def resolve_paths(custom_root: Optional[Path] = None) -> Tuple[Path, Path, Path]:
    """Resolves manifest, ledger, and audio directories across Kaggle dataset mounts and workspace."""
    search_roots = []
    if custom_root:
        search_roots.append(custom_root)
    # Kaggle dataset mount points and current working directory
    search_roots.extend([
        Path.cwd(),
        Path("/kaggle/input/stage6m-frozen-benchmark"),
        Path("/kaggle/input/stage6m-cohort3-dataset"),
        PROJECT_ROOT
    ])

    manifest_path = None
    ledger_path = None
    audio_dir = None

    for root in search_roots:
        m_candidates = [
            root / "datasets" / "splits" / "stage6m_cohort3_online_inference_manifest.json",
            root / "splits" / "stage6m_cohort3_online_inference_manifest.json",
            root / "stage6m_cohort3_online_inference_manifest.json",
            root / "datasets" / "splits" / "stage6m_cohort3_final_manifest.json",
            root / "splits" / "stage6m_cohort3_final_manifest.json",
            root / "stage6m_cohort3_final_manifest.json"
        ]
        for m in m_candidates:
            if m.exists():
                manifest_path = m
                break

        l_candidates = [
            root / "datasets" / "splits" / "stage6m_cohort3_materialization_disposition_ledger.csv",
            root / "splits" / "stage6m_cohort3_materialization_disposition_ledger.csv",
            root / "stage6m_cohort3_materialization_disposition_ledger.csv"
        ]
        for l in l_candidates:
            if l.exists():
                ledger_path = l
                break

        a_candidates = [
            root / "datasets" / "audio" / "stage6m" / "cohort3_reconciled_assets",
            root / "audio" / "cohort3_reconciled_assets",
            root / "cohort3_reconciled_assets"
        ]
        for a in a_candidates:
            if a.exists() and any(a.glob("*.mp3")):
                audio_dir = a
                break

        if manifest_path and ledger_path and audio_dir:
            break

    if not manifest_path or not manifest_path.exists():
        raise FileNotFoundError("Could not locate stage6m_cohort3 manifest!")
    if not ledger_path or not ledger_path.exists():
        raise FileNotFoundError("Could not locate stage6m_cohort3_materialization_disposition_ledger.csv!")
    if not audio_dir or not audio_dir.exists():
        raise FileNotFoundError("Could not locate cohort3_reconciled_assets directory!")

    return manifest_path, ledger_path, audio_dir


def setup_suta_optimizer(model: nn.Module, lr: float = 1e-4) -> torch.optim.Optimizer:
    """Configures AdamW optimizer for SUTA adapting ONLY LayerNorm affine parameters."""
    for p in model.parameters():
        p.requires_grad = False
    adapt_params = []
    for name, p in model.named_parameters():
        if "layer_norm" in name or "layernorm" in name.lower():
            p.requires_grad = True
            adapt_params.append(p)
    return torch.optim.AdamW(adapt_params, lr=lr, eps=1e-8, weight_decay=0.0)


def batch_transcribe(
    model: nn.Module,
    processor: Wav2Vec2Processor,
    waveforms: List[np.ndarray],
    device: torch.device
) -> List[str]:
    """Batched forward pass and CTC greedy decoding."""
    inputs = processor(waveforms, sampling_rate=16000, return_tensors="pt", padding=True)
    input_values = inputs.input_values.to(device)
    with torch.no_grad():
        logits = model(input_values).logits
    pred_ids = torch.argmax(logits, dim=-1)
    return processor.batch_decode(pred_ids)


def run_cohort3_benchmark(
    manifest_path: Path,
    ledger_path: Path,
    audio_dir: Path,
    output_dir: Path,
    checkpoint_dir: Path,
    checkpoint_interval: int = 50,
    resume: bool = True
) -> Dict[str, Any]:
    print("=" * 80)
    print("STAGE 6M COHORT 3 CONFIRMATORY STREAMING BENCHMARK (KAGGLE GPU)")
    print("Governing Protocol: Stage 6M v1.5 Five-Stratum Benchmark (Section 14.7)")
    print("Execution Hardware: NVIDIA GPU Acceleration")
    print("=" * 80)

    t_start = time.time()
    now_utc = datetime.now(timezone.utc).isoformat()

    # 1. Hardware Verification
    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    print(f"\n[Step 1] Initializing Execution Device: {device}")
    if torch.cuda.is_available():
        dev_count = torch.cuda.device_count()
        dev_name = torch.cuda.get_device_name(0)
        vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
        print(f"  Primary GPU:     {dev_name} (cuda:0)")
        print(f"  Total VRAM:      {vram_gb:.2f} GB")
        print(f"  GPU Count:       {dev_count} (NVIDIA T4 x2 target)")
        if dev_count > 1:
            sec_name = torch.cuda.get_device_name(1)
            sec_vram = torch.cuda.get_device_properties(1).total_memory / (1024**3)
            print(f"  Secondary GPU:   {sec_name} (cuda:1, {sec_vram:.2f} GB) [Discrete memory space]")
    else:
        print("  [WARNING] Running on CPU! Execution will proceed but will be slower.")

    # 2. Cryptographic Manifest & Ledger Verification
    print("\n[Step 2] Verifying Cryptographic Digests of Input Benchmark...")
    m_hash = compute_sha256(manifest_path)
    print(f"  Manifest Path:   {manifest_path}")
    print(f"  Manifest SHA256: {m_hash}")
    if m_hash == EXPECTED_ONLINE_MANIFEST_SHA256:
        print("  -> Verified authentic restricted online inference manifest (transcripts shielded).")
    elif m_hash == EXPECTED_FINAL_MANIFEST_SHA256:
        print("  -> Verified authentic parent locked manifest (dynamic shielding will be enforced).")
    else:
        raise ValueError(f"Unrecognized manifest SHA-256! Hash {m_hash} does not match locked benchmarks.")

    l_hash = compute_sha256(ledger_path)
    print(f"  Ledger Path:     {ledger_path}")
    print(f"  Ledger SHA256:   {l_hash}")
    if l_hash != EXPECTED_LEDGER_SHA256:
        raise ValueError(f"Ledger digest mismatch! Expected {EXPECTED_LEDGER_SHA256}, got {l_hash}")
    print("  -> Input manifest & ledger verified 100% byte-exact.")

    # 3. Load & Partition Dataset
    print("\n[Step 3] Loading Dataset Records & Partitioning Panels...")
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest_data = json.load(f)

    all_records = manifest_data.get("records", [])
    eval_records = [r for r in all_records if r.get("panel_role") == "evaluation"]
    gate_records = [r for r in all_records if r.get("panel_role") == "gate_reference"]
    res_records = [r for r in all_records if r.get("panel_role") == "australian_reserve"]

    print(f"  Total Manifest Records:    {len(all_records):,}")
    print(f"  Evaluation Clips:          {len(eval_records):,} (1,100 speakers)")
    print(f"  Gate-Reference Clips:      {len(gate_records):,} (100 speakers)")
    print(f"  Australian Reserve Clips:  {len(res_records):,} (65 speakers)")

    if len(eval_records) != 16500 or len(gate_records) != 1500 or len(res_records) != 975:
        raise ValueError("Panel record count mismatch!")

    # Verify 0 panel overlap
    eval_spks = {r["speaker_id"] for r in eval_records}
    gate_spks = {r["speaker_id"] for r in gate_records}
    res_spks = {r["speaker_id"] for r in res_records}
    assert len(eval_spks & gate_spks) == 0, "Evaluation and gate-reference overlap detected!"
    assert len(eval_spks & res_spks) == 0, "Evaluation and reserve overlap detected!"
    print("  -> Panel disjointness verified: 0 shared speakers across all panels.")

    # Enforce evaluation label shielding
    eval_leaks = [r["recording_id"] for r in eval_records if r.get("transcript") is not None]
    if eval_leaks:
        print(f"  [SHIELDING ENGAGED] Nullifying {len(eval_leaks)} evaluation transcripts in memory to guarantee zero label leakage.")
        for r in eval_records:
            r["transcript"] = None
            r["word_count"] = None
    print("  -> Evaluation label shielding verified: 100% of evaluation reference labels are sealed and inaccessible.")

    # 4. Initialize Models & Optimizers
    print(f"\n[Step 4] Loading Frozen ASR Model ({MODEL_ID})...")
    torch.manual_seed(REGISTERED_SEED)
    np.random.seed(REGISTERED_SEED)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(REGISTERED_SEED)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False

    processor = Wav2Vec2Processor.from_pretrained(MODEL_ID)

    # Arm 1: Static unadapted model
    arm1_model = Wav2Vec2ForCTC.from_pretrained(MODEL_ID).to(device)
    arm1_model.eval()
    for p in arm1_model.parameters():
        p.requires_grad = False

    # Arm 2: Ungated continuous adaptation model (eval mode freezes dropout & time-masking)
    arm2_model = Wav2Vec2ForCTC.from_pretrained(MODEL_ID).to(device)
    arm2_model.eval()
    arm2_optimizer = setup_suta_optimizer(arm2_model, lr=1e-4)

    # Arm 3: DSG Gate-controlled model (eval mode freezes dropout & time-masking)
    arm3_model = Wav2Vec2ForCTC.from_pretrained(MODEL_ID).to(device)
    arm3_model.eval()
    arm3_optimizer = setup_suta_optimizer(arm3_model, lr=1e-4)

    init_hash = compute_model_parameter_hash(arm1_model)
    print(f"  Initial Frozen Model Parameter Hash: {init_hash}")

    # Set up Atomic Candidate Managers
    arm2_manager = AtomicCandidateManager(live_model=arm2_model, live_optimizer=arm2_optimizer, device=device)
    arm3_manager = AtomicCandidateManager(live_model=arm3_model, live_optimizer=arm3_optimizer, device=device)

    # 5. Initialize Streaming Sentinel Safety Gate
    num_clips = len(eval_records)
    num_windows = (num_clips + WINDOW_SIZE_K - 1) // WINDOW_SIZE_K
    num_updates = num_windows - 1

    canonical_strata = {"australia", "canada", "england", "south_asian", "us"}
    safety_gate = StreamingSentinelSafetyGateV14(
        epsilon_r_pp=0.0000,
        epsilon_g_pp=2.0000,
        epsilon_d_pp=0.0000,
        num_updates=num_updates,
        alpha_target=0.05,
        required_strata=canonical_strata,
    )
    print(f"  Streaming Configuration:   {num_windows} windows, K={WINDOW_SIZE_K}, U={num_updates} candidate updates")
    print(f"  Safety Gate:               Protocol v1.4.0 OBF Schedule (alpha=0.05, zero disparity tolerance)")

    # 6. Checkpoint & Recovery State Setup
    output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_pointer = checkpoint_dir / "checkpoint_latest.json"
    records_jsonl = output_dir / "prequential_stream_records.jsonl"

    start_window_idx = 0
    # WS-05 (Phase 8): Run-level UUID for JSONL audit and checkpoint integrity (D-03).
    # Assigned once per process invocation; persistent across checkpoint resume sessions in WS-06 scope.
    run_id = str(uuid.uuid4())
    print(f"  Run ID (this session): {run_id}")

    # WS-05 (Phase 8): Live-error cache for sentinel inference.
    # Cache is keyed to (live_model_hash, sentinel_manifest_hash) to ensure invalidation
    # whenever the live model changes via promotion. The sentinel manifest hash is computed
    # once at startup and never changes (gate_records are fixed for the benchmark run).
    # On promotion, live_model_hash changes -> cache miss -> live errors recomputed.
    # On rejection/guard, live_model_hash unchanged -> cache hit -> live errors reused.
    _sentinel_manifest_hash: str = hashlib.sha256(
        json.dumps(
            [{"recording_id": r["recording_id"], "transcript": r["transcript"]} for r in gate_records],
            sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    _live_error_cache: Dict[str, List[int]] = {}

    def get_or_compute_live_errors(
        current_live_model_hash: str,
        eligible_recs: List[Dict],
        eligible_waves: List[np.ndarray],
    ) -> List[int]:
        """
        Returns cached per-utterance live edit-distance error list if live model hash matches.
        Recomputes via full sentinel inference if cache is stale (live model was promoted).
        Cache key: (live_model_hash, sentinel_manifest_hash).
        """
        cache_key = current_live_model_hash + "|" + _sentinel_manifest_hash
        if cache_key in _live_error_cache:
            return _live_error_cache[cache_key]
        # Cache miss: run batched live-model inference over the full eligible panel
        all_live_errors: List[int] = []
        for batch_start in range(0, len(eligible_recs), SENTINEL_BATCH_SIZE):
            batch_recs = eligible_recs[batch_start:batch_start + SENTINEL_BATCH_SIZE]
            batch_waves = eligible_waves[batch_start:batch_start + SENTINEL_BATCH_SIZE]
            live_hyps_batch = batch_transcribe(arm3_model, processor, batch_waves, device)
            for i, rec in enumerate(batch_recs):
                ref_norm = rec["reference"]  # already normalized during eligible_records construction
                hyp_norm = TextNormalizer.normalize(live_hyps_batch[i])
                m = compute_utterance_metrics(ref_norm, hyp_norm)
                all_live_errors.append(m.substitutions + m.deletions + m.insertions)
        _live_error_cache.clear()   # evict any stale entry
        _live_error_cache[cache_key] = all_live_errors
        return all_live_errors

    if resume and checkpoint_pointer.exists():
        print("\n[Step 5] Checkpoint Detected! Inspecting for Trajectory Resume...")
        with open(checkpoint_pointer, "r", encoding="utf-8") as f:
            ckpt_info = json.load(f)
        last_win = ckpt_info.get("completed_window_idx", -1)
        if 0 <= last_win < num_windows - 1:
            start_window_idx = last_win + 1
            ckpt_pt_file = checkpoint_dir / ckpt_info["state_file"]
            if ckpt_pt_file.exists():
                saved_state = torch.load(ckpt_pt_file, map_location=device, weights_only=False)
                arm2_model.load_state_dict(saved_state["arm2_state"], strict=False)
                arm2_optimizer.load_state_dict(saved_state["arm2_opt_state"])
                arm3_model.load_state_dict(saved_state["arm3_state"], strict=False)
                arm3_optimizer.load_state_dict(saved_state["arm3_opt_state"])
                if "rng_state" in saved_state:
                    restore_full_rng_state(saved_state["rng_state"])
                print(f"  Successfully restored live models, optimizers, and RNG state at window {start_window_idx}!")
                print(f"  Resuming from window {start_window_idx} / {num_windows}...")
        elif last_win >= num_windows - 1:
            print("  All windows already completed according to checkpoint! Finalizing...")
            start_window_idx = num_windows

    print("\n" + "=" * 80)
    print(f"STREAMING EXECUTION COMMENCED: Windows {start_window_idx} to {num_windows}")
    print("=" * 80)

    # 7. Pre-cache Sentinel Gate-Reference Audio
    print("\n[Step 6] Pre-caching Gate-Reference Sentinel Waveforms...")
    gate_cache: Dict[str, np.ndarray] = {}
    for r in gate_records:
        rec_id = r["recording_id"]
        clip_path = audio_dir / f"{rec_id}.mp3"
        gate_cache[rec_id] = load_and_resample_audio(clip_path, target_sr=16000)[0]
    print(f"  Pre-cached {len(gate_cache)} gate-reference clips.")

    # WS-05 (Phase 8 / U-05-A): Build the canonical eligible-records list once.
    # Strategy: single-pass over the full 1,500-clip gate_records panel.
    # Exclusion rule: utterances with zero-length normalized reference are excluded.
    # Only zero-reference-length utterances may be excluded (approved rule).
    # All five arrays passed to evaluate_candidate() derive from this list in lock-step.
    print("\n[Step 6b] Building Canonical Eligible Sentinel Records (U-05-A single-pass)...")
    eligible_records: List[Dict] = []
    excluded_by_stratum: Dict[str, int] = {}
    for idx, record in enumerate(gate_records):
        raw_transcript = record.get("transcript", "")
        reference = TextNormalizer.normalize(raw_transcript) if raw_transcript else ""
        reference_length = len(reference.split()) if reference.strip() else 0
        if reference_length <= 0:
            stratum = record.get("stratum_code", "unknown")
            excluded_by_stratum[stratum] = excluded_by_stratum.get(stratum, 0) + 1
            continue
        eligible_records.append({
            "recording_id": record["recording_id"],
            "speaker_id":   record["speaker_id"],
            "stratum_code": record["stratum_code"],
            "reference":    reference,          # pre-normalized, length > 0 guaranteed
            "ref_length":   reference_length,
            "original_index": idx,
        })

    # Build the aligned waveform list from the same eligible_records order
    eligible_waves: List[np.ndarray] = [
        gate_cache[rec["recording_id"]] for rec in eligible_records
    ]

    print(f"  Eligible sentinel records: {len(eligible_records)} / {len(gate_records)}")
    if excluded_by_stratum:
        print(f"  Excluded (zero-ref-length) by stratum: {excluded_by_stratum}")
    else:
        print("  No records excluded (all 1,500 have positive reference length).")

    # Pre-build the fixed arrays that never change between windows (speaker_ids, stratum_groups, ref_lengths)
    sentinel_speaker_ids:    List[str] = [rec["speaker_id"]   for rec in eligible_records]
    sentinel_stratum_groups: List[str] = [rec["stratum_code"] for rec in eligible_records]
    sentinel_ref_lengths:    List[int] = [rec["ref_length"]   for rec in eligible_records]

    # Mandatory pre-flight assertions (U-05-A alignment contract)
    assert len(sentinel_speaker_ids) == len(sentinel_stratum_groups), "speaker_ids / stratum_groups length mismatch"
    assert len(sentinel_speaker_ids) == len(sentinel_ref_lengths),    "speaker_ids / ref_lengths length mismatch"
    assert len(sentinel_speaker_ids) == len(eligible_waves),          "speaker_ids / eligible_waves length mismatch"
    assert all(length > 0 for length in sentinel_ref_lengths),        "Zero-length reference slipped through filter"
    assert set(sentinel_stratum_groups) == {"australia", "canada", "england", "south_asian", "us"}, (
        f"Missing required strata: observed={set(sentinel_stratum_groups)}"
    )
    print(f"  Sentinel alignment assertions passed: {len(eligible_records)} records, 5 strata verified.")

    # 8. Main Streaming Adaptation Loop
    t_stream_start = time.time()
    for win_idx in range(start_window_idx, num_windows):
        t_win_0 = time.time()
        start_clip = win_idx * WINDOW_SIZE_K
        end_clip = min(start_clip + WINDOW_SIZE_K, num_clips)
        batch_records = eval_records[start_clip:end_clip]

        # Load waveforms for current window
        batch_waveforms = [
            load_and_resample_audio(audio_dir / f"{r['recording_id']}.mp3", target_sr=16000)[0]
            for r in batch_records
        ]

        # Prequential Inference across all 3 arms (Reference transcripts SEALED)
        hyps_arm1 = batch_transcribe(arm1_model, processor, batch_waveforms, device)
        hyps_arm2 = batch_transcribe(arm2_model, processor, batch_waveforms, device)
        hyps_arm3 = batch_transcribe(arm3_model, processor, batch_waveforms, device)

        # Log prequential predictions
        with open(records_jsonl, "a", encoding="utf-8") as rf:
            for idx, r in enumerate(batch_records):
                record_entry = {
                    "window_idx": win_idx,
                    "recording_id": r["recording_id"],
                    "speaker_id": r["speaker_id"],
                    "stratum_code": r["stratum_code"],
                    "hyp_arm1": hyps_arm1[idx],
                    "hyp_arm2": hyps_arm2[idx],
                    "hyp_arm3": hyps_arm3[idx],
                }
                rf.write(json.dumps(record_entry) + "\n")

        # Adaptation Step (Terminal window U = W - 1 is prediction-only)
        if win_idx < num_updates:
            # Prepare inputs for SUTA adaptation step
            adapt_inputs = processor(batch_waveforms, sampling_rate=16000, return_tensors="pt", padding=True).to(device)
            audio_lengths = [len(w) for w in batch_waveforms]

            # Arm 2: Unconditional SUTA adaptation update (entropy + MCC on valid acoustic frames)
            # WS-03 (Phase 8): All adaptation updates route through AtomicCandidateManager safe
            # transaction. Arm 2 has no gate: promote candidate unconditionally if numerically valid.
            arm2_candidate_model, arm2_candidate_optimizer = arm2_manager.create_candidate()
            _arm2_adapt_inputs = adapt_inputs  # captured for lambda closure
            _arm2_audio_lengths = audio_lengths
            arm2_result = arm2_manager.execute_candidate_transaction(
                candidate_model=arm2_candidate_model,
                candidate_optimizer=arm2_candidate_optimizer,
                loss_fn=lambda: compute_masked_suta_loss(
                    model=arm2_candidate_model,
                    input_values=_arm2_adapt_inputs.input_values,
                    audio_lengths=_arm2_audio_lengths,
                    temperature=2.5,
                    alpha=0.5
                )[0]
            )
            if arm2_result.numerical_status == "SUCCESS_FINITE":
                arm2_manager.promote_candidate(arm2_candidate_model, arm2_candidate_optimizer)
            else:
                # Numerical guard fired: discard and verify live state invariant
                arm2_manager.discard_candidate(arm2_candidate_model, arm2_candidate_optimizer)
                print(f"[WS-03 GUARD] Arm 2 numerical guard fired at window {win_idx}: "
                      f"{arm2_result.numerical_status} — {arm2_result.failure_reason}")
            del arm2_candidate_model, arm2_candidate_optimizer

            # Arm 3: DSG Gate-Controlled SUTA update
            # WS-05 (Phase 8): Candidate creation via ACM create_candidate() (Policy B / D-01).
            # Manual deepcopy + setup_suta_optimizer removed; clone_optimizer() inside ACM
            # preserves live optimizer moments (warm-start) with fully isolated storage.
            hash_before_adapt = arm3_manager.get_live_model_hash()
            candidate_arm3, cand_optimizer = arm3_manager.create_candidate()
            candidate_arm3.eval()

            _arm3_adapt_inputs = adapt_inputs  # captured for lambda closure
            _arm3_audio_lengths = audio_lengths
            arm3_result = arm3_manager.execute_candidate_transaction(
                candidate_model=candidate_arm3,
                candidate_optimizer=cand_optimizer,
                loss_fn=lambda: compute_masked_suta_loss(
                    model=candidate_arm3,
                    input_values=_arm3_adapt_inputs.input_values,
                    audio_lengths=_arm3_audio_lengths,
                    temperature=2.5,
                    alpha=0.5
                )[0]
            )

            if arm3_result.numerical_status != "SUCCESS_FINITE":
                # Numerical guard fired: discard candidate, verify live invariant, skip gate.
                # NOTE: `continue` is intentionally retained here pending WS-06 centralized
                # finalizer authorization. Do not remove until WS-06 is implemented together.
                arm3_manager.discard_candidate(
                    candidate_arm3, cand_optimizer,
                    expected_live_model_hash=hash_before_adapt
                )
                del candidate_arm3, cand_optimizer
                print(f"[WS-05 GUARD] Arm 3 numerical guard fired at window {win_idx}: "
                      f"{arm3_result.numerical_status} — {arm3_result.failure_reason}")
                continue  # WS-06: replace with structured if/else + finalizer

            # WS-05: Evaluate Candidate against Full 1,500-clip Sentinel Panel (authoritative DSG gate)
            # U-05-A: Use canonical eligible_records list (single-pass, pre-built above).
            # All five arrays share the same index order — no speaker-ID membership alignment.

            # 1. Retrieve or compute per-utterance live errors (hash-keyed cache)
            current_live_hash = arm3_manager.get_live_model_hash()
            live_errors: List[int] = get_or_compute_live_errors(
                current_live_hash, eligible_records, eligible_waves
            )

            # 2. Compute per-utterance candidate errors via batched sentinel inference
            cand_errors: List[int] = []
            for batch_start in range(0, len(eligible_records), SENTINEL_BATCH_SIZE):
                batch_recs = eligible_records[batch_start:batch_start + SENTINEL_BATCH_SIZE]
                batch_waves = eligible_waves[batch_start:batch_start + SENTINEL_BATCH_SIZE]
                cand_hyps_batch = batch_transcribe(candidate_arm3, processor, batch_waves, device)
                for i, rec in enumerate(batch_recs):
                    hyp_norm = TextNormalizer.normalize(cand_hyps_batch[i])
                    m = compute_utterance_metrics(rec["reference"], hyp_norm)
                    cand_errors.append(m.substitutions + m.deletions + m.insertions)

            # 3. Mandatory alignment assertions before gate call (U-05-A contract)
            assert len(sentinel_speaker_ids) == len(sentinel_stratum_groups)
            assert len(sentinel_speaker_ids) == len(live_errors)
            assert len(sentinel_speaker_ids) == len(cand_errors)
            assert len(sentinel_speaker_ids) == len(sentinel_ref_lengths)
            assert all(length > 0 for length in sentinel_ref_lengths)
            assert set(sentinel_stratum_groups) == {"australia", "canada", "england", "south_asian", "us"}

            # 4. Call authoritative DSG gate with per-utterance arrays
            # window_id = win_idx (raw stream window index; OBF look-index convention preserved, U-01)
            gate_result = safety_gate.evaluate_candidate(
                window_id=win_idx,
                speaker_ids=sentinel_speaker_ids,
                stratum_groups=sentinel_stratum_groups,
                live_errors=live_errors,
                cand_errors=cand_errors,
                ref_lengths=sentinel_ref_lengths,
            )

            # 5. Atomic promotion or discard based on gate_result.passed_gate
            if gate_result.passed_gate:
                # ACM atomic promotion: candidate model + optimizer promoted together (D-01, D-03)
                new_model_hash, new_opt_hash = arm3_manager.promote_candidate(
                    candidate_arm3, cand_optimizer
                )
                print(f"[WS-05 GATE] Window {win_idx}: ACCEPT "
                      f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
                      f"new_model_hash={new_model_hash[:12]})")
                # Invalidate live-error cache: live model has changed after promotion
                _live_error_cache.clear()
            else:
                # Gate rejected: discard candidate, verify live state invariant
                arm3_manager.discard_candidate(
                    candidate_arm3, cand_optimizer,
                    expected_live_model_hash=hash_before_adapt
                )
                print(f"[WS-05 GATE] Window {win_idx}: REJECT "
                      f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
                      f"reasons={gate_result.rejection_reasons[:1]})")

            del candidate_arm3, cand_optimizer

        # Checkpoint serialization
        if (win_idx + 1) % checkpoint_interval == 0 or win_idx == num_windows - 1:
            state_filename = f"state_win_{win_idx:04d}.pt"
            state_path = checkpoint_dir / state_filename
            with open(records_jsonl, "r", encoding="utf-8") as rf_cnt:
                rec_lines_cnt = sum(1 for _ in rf_cnt)
            # WS-05 (Phase 8 / D-03): Extended checkpoint dict with optimizer policy ID,
            # model/optimizer hashes and run_id for consistency verification on resume.
            # Hash capture failures are non-fatal but must not be silently swallowed;
            # a string sentinel value is recorded so verifiers can detect the gap.
            try:
                _arm2_model_hash = compute_model_parameter_hash(arm2_model)
            except Exception as _he:
                _arm2_model_hash = f"HASH_CAPTURE_FAILED:{_he}"
            try:
                _arm3_model_hash = compute_model_parameter_hash(arm3_model)
            except Exception as _he:
                _arm3_model_hash = f"HASH_CAPTURE_FAILED:{_he}"
            try:
                _arm2_opt_hash = compute_optimizer_state_hash(arm2_optimizer)
            except Exception as _he:
                _arm2_opt_hash = f"HASH_CAPTURE_FAILED:{_he}"
            try:
                _arm3_opt_hash = compute_optimizer_state_hash(arm3_optimizer)
            except Exception as _he:
                _arm3_opt_hash = f"HASH_CAPTURE_FAILED:{_he}"

            torch.save({
                "arm1_param_hash":      compute_model_parameter_hash(arm1_model),
                "arm2_state":           {k: v.cpu() for k, v in arm2_model.state_dict().items() if "layer_norm" in k},
                "arm2_opt_state":       arm2_optimizer.state_dict(),
                "arm3_state":           {k: v.cpu() for k, v in arm3_model.state_dict().items() if "layer_norm" in k},
                "arm3_opt_state":       arm3_optimizer.state_dict(),
                "rng_state":            capture_full_rng_state(),
                "records_jsonl_lines":  rec_lines_cnt,
                "window_idx":           win_idx,
                # D-03 fields (WS-05)
                "optimizer_policy_id":  "PA-02-Policy-B-warm-start",
                "arm2_model_hash":      _arm2_model_hash,
                "arm3_model_hash":      _arm3_model_hash,
                "arm2_optimizer_hash":  _arm2_opt_hash,
                "arm3_optimizer_hash":  _arm3_opt_hash,
                "run_id":               run_id,
            }, state_path)

            with open(checkpoint_pointer, "w", encoding="utf-8") as pf:
                json.dump({
                    "completed_window_idx": win_idx,
                    "state_file":           state_filename,
                    "timestamp_utc":        datetime.now(timezone.utc).isoformat(),
                    "run_id":               run_id,
                }, pf, indent=2)

        t_win_elapsed = time.time() - t_win_0
        if (win_idx + 1) % 25 == 0 or win_idx == num_windows - 1:
            print(f"  Window {win_idx+1:4d} / {num_windows} ({((win_idx+1)/num_windows)*100.0:5.1f}%) | Latency: {t_win_elapsed:.2f}s")

    t_total = round(time.time() - t_start, 2)
    print("\n" + "=" * 80)
    print(f"BENCHMARK COMPLETED IN {t_total:.2f} SECONDS ({t_total/3600.0:.2f} HOURS)")
    print("=" * 80)

    # 9. Packaging Results Archive
    tar_path = output_dir.parent / "stage6m_cohort3_results.tar.gz"
    print(f"\n[Final Packaging] Compressing results to {tar_path}...")
    subprocess.run(["tar", "-czf", str(tar_path), "-C", str(output_dir.parent), output_dir.name], check=False)

    return {
        "status": "COMPLETED",
        "total_windows": num_windows,
        "total_clips": num_clips,
        "elapsed_seconds": t_total,
        "output_tar": str(tar_path)
    }


def main():
    parser = argparse.ArgumentParser(description="Stage 6M Confirmatory Kaggle Runner")
    parser.add_argument("--custom-root", type=Path, default=None, help="Root path for datasets")
    parser.add_argument("--output-dir", type=Path, default=Path("/kaggle/working/stage6m_cohort3_results"))
    parser.add_argument("--checkpoint-dir", type=Path, default=Path("/kaggle/working/checkpoints/stage6m"))
    parser.add_argument("--checkpoint-interval", type=int, default=50)
    parser.add_argument("--no-resume", action="store_true", help="Disable checkpoint resume")
    args = parser.parse_args()

    manifest_path, ledger_path, audio_dir = resolve_paths(args.custom_root)
    run_cohort3_benchmark(
        manifest_path=manifest_path,
        ledger_path=ledger_path,
        audio_dir=audio_dir,
        output_dir=args.output_dir,
        checkpoint_dir=args.checkpoint_dir,
        checkpoint_interval=args.checkpoint_interval,
        resume=(not args.no_resume)
    )


if __name__ == "__main__":
    main()
