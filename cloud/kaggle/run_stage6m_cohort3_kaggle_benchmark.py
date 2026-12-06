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
    FatalRollbackCorruptionError,
    compute_masked_suta_loss,
    compute_optimizer_state_hash,
    validate_optimizer_state,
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
OPTIMIZER_POLICY_ID = "PA-02-Policy-B-warm-start"
CANONICAL_STRATA = frozenset({"australia", "canada", "england", "south_asian", "us"})
APPROVED_SENTINEL_SPEAKERS_PER_STRATUM = 20
APPROVED_SENTINEL_TOTAL_SPEAKERS = 100
APPROVED_SENTINEL_CLIPS_PER_STRATUM = 300
APPROVED_SENTINEL_TOTAL_CLIPS = 1500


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


def _validate_rng_state(state: Any) -> None:
    """Validates structure and tensor integrity of serialized RNG state before restoring."""
    if not isinstance(state, dict):
        raise RuntimeError(f"Checkpoint rng_state must be dict, got {type(state).__name__}")
    for required_key in ("python", "numpy", "torch_cpu"):
        if required_key not in state or state[required_key] is None:
            raise RuntimeError(f"Checkpoint rng_state missing required key '{required_key}'.")
    py_state = state["python"]
    if not isinstance(py_state, tuple) or len(py_state) != 3:
        raise RuntimeError("Checkpoint rng_state['python'] has invalid structure.")
    np_state = state["numpy"]
    if not isinstance(np_state, tuple) or len(np_state) != 5:
        raise RuntimeError("Checkpoint rng_state['numpy'] has invalid structure.")
    torch_cpu = state["torch_cpu"]
    if not isinstance(torch_cpu, torch.Tensor) or torch_cpu.dtype != torch.uint8 or torch_cpu.ndim != 1 or torch_cpu.numel() == 0:
        raise RuntimeError("Checkpoint rng_state['torch_cpu'] must be a non-empty 1D uint8 Tensor.")
    if torch.cuda.is_available():
        if "torch_cuda" not in state or not isinstance(state["torch_cuda"], (list, tuple)) or len(state["torch_cuda"]) == 0:
            raise RuntimeError("Checkpoint rng_state missing CUDA RNG state on CUDA host.")
        for t in state["torch_cuda"]:
            if not isinstance(t, torch.Tensor) or t.dtype != torch.uint8 or t.numel() == 0:
                raise RuntimeError("Checkpoint rng_state['torch_cuda'] contains invalid tensor entry.")


def restore_full_rng_state(state: Dict[str, Any]) -> None:
    _validate_rng_state(state)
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


def compute_sentinel_errors(
    model: nn.Module,
    processor: Wav2Vec2Processor,
    eligible_recs: List[Dict[str, Any]],
    eligible_waves: List[np.ndarray],
    device: torch.device,
    batch_size: int = SENTINEL_BATCH_SIZE,
) -> List[int]:
    """
    Computes per-utterance edit-distance errors (S+D+I) over the canonical eligible_recs
    panel in batched order matching eligible_recs 1-to-1.
    """
    if len(eligible_recs) != len(eligible_waves):
        raise ValueError(
            f"Sentinel record/waveform length mismatch: {len(eligible_recs)} != {len(eligible_waves)}"
        )
    errors: List[int] = []
    for batch_start in range(0, len(eligible_recs), batch_size):
        batch_recs = eligible_recs[batch_start:batch_start + batch_size]
        batch_waves = eligible_waves[batch_start:batch_start + batch_size]
        hyps_batch = batch_transcribe(model, processor, batch_waves, device)
        if len(hyps_batch) != len(batch_recs):
            raise RuntimeError(
                f"batch_transcribe returned {len(hyps_batch)} hypotheses for {len(batch_recs)} inputs"
            )
        for i, rec in enumerate(batch_recs):
            hyp_norm = TextNormalizer.normalize(hyps_batch[i])
            m = compute_utterance_metrics(rec["reference"], hyp_norm)
            if m.reference_length != rec["ref_length"]:
                raise RuntimeError(
                    f"Reference length drift for {rec['recording_id']}: {m.reference_length} != {rec['ref_length']}"
                )
            errors.append(m.substitutions + m.deletions + m.insertions)
    return errors


def _is_adaptable_layernorm_key(param_name: str) -> bool:
    """Matches the LayerNorm parameter selection rule used by setup_suta_optimizer()."""
    return "layer_norm" in param_name or "layernorm" in param_name.lower()


def _extract_adaptable_state_dict(model: nn.Module) -> Dict[str, torch.Tensor]:
    """
    Extracts adaptable LayerNorm tensors for checkpoint persistence and verifies
    that every trainable parameter in the model is included in the snapshot.
    """
    state_dict = model.state_dict()
    adaptable = {k: v.detach().cpu() for k, v in state_dict.items() if _is_adaptable_layernorm_key(k)}
    trainable_names = {name for name, p in model.named_parameters() if p.requires_grad}
    missing = trainable_names - set(adaptable.keys())
    if missing:
        raise RuntimeError(
            f"Checkpoint LayerNorm filter missed trainable parameters: {sorted(missing)}"
        )
    return adaptable


def _assert_model_and_optimizer_finite(
    model: nn.Module,
    optimizer: torch.optim.Optimizer,
    arm_label: str,
) -> None:
    """Fail-closed finiteness check across parameters, floating buffers, and optimizer moments."""
    for name, param in model.named_parameters():
        if not torch.isfinite(param).all().item():
            raise RuntimeError(f"{arm_label} parameter '{name}' contains non-finite values.")
    for name, buf in model.named_buffers():
        if torch.is_floating_point(buf) and not torch.isfinite(buf).all().item():
            raise RuntimeError(f"{arm_label} buffer '{name}' contains non-finite values.")
    opt_finite, opt_err = validate_optimizer_state(optimizer)
    if not opt_finite:
        raise RuntimeError(f"{arm_label} optimizer state invalid: {opt_err}")


def build_eligible_sentinel_records(
    gate_records: List[Dict[str, Any]],
    canonical_strata: Set[str] | frozenset[str] = CANONICAL_STRATA,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Single-pass canonical filter over the full sentinel panel (U-05-A).
    Only zero-reference-length utterances may be excluded; excluded counts are recorded per stratum.
    """
    eligible_records: List[Dict[str, Any]] = []
    excluded_by_stratum: Dict[str, int] = {s: 0 for s in sorted(canonical_strata)}

    for idx, record in enumerate(gate_records):
        raw_transcript = record.get("transcript", "")
        reference = TextNormalizer.normalize(raw_transcript) if raw_transcript else ""
        reference_length = len(reference.split()) if reference.strip() else 0
        stratum = record.get("stratum_code", "unknown")
        if reference_length <= 0:
            excluded_by_stratum[stratum] = excluded_by_stratum.get(stratum, 0) + 1
            continue
        eligible_records.append({
            "recording_id": record["recording_id"],
            "speaker_id": record["speaker_id"],
            "stratum_code": stratum,
            "reference": reference,
            "ref_length": reference_length,
            "original_index": idx,
        })

    return eligible_records, excluded_by_stratum


def validate_and_summarize_sentinel_composition(
    gate_records: List[Dict[str, Any]],
    eligible_records: List[Dict[str, Any]],
    excluded_by_stratum: Dict[str, int],
    canonical_strata: Set[str] | frozenset[str] = CANONICAL_STRATA,
    min_speakers_per_stratum: int = APPROVED_SENTINEL_SPEAKERS_PER_STRATUM,
    expected_total_speakers: int = APPROVED_SENTINEL_TOTAL_SPEAKERS,
    expected_raw_clips_per_stratum: int = APPROVED_SENTINEL_CLIPS_PER_STRATUM,
    expected_raw_clips_total: int = APPROVED_SENTINEL_TOTAL_CLIPS,
) -> Dict[str, Any]:
    """
    Explicit pre- and post-filter validation of sentinel composition (WS-05).
    Verifies unique speakers per stratum, eligible clips per stratum, excluded counts
    per stratum, and presence of all five canonical strata without lowering approved bounds.
    """
    canonical_set = set(canonical_strata)
    if len(gate_records) != expected_raw_clips_total:
        raise ValueError(
            f"Raw sentinel clip count mismatch: expected {expected_raw_clips_total}, got {len(gate_records)}"
        )

    raw_clips_by_stratum: Dict[str, int] = {s: 0 for s in sorted(canonical_set)}
    raw_speakers_by_stratum: Dict[str, Set[str]] = {s: set() for s in sorted(canonical_set)}
    spk_to_stratum: Dict[str, str] = {}
    for r in gate_records:
        s = r.get("stratum_code")
        spk = r.get("speaker_id")
        if s not in canonical_set:
            raise ValueError(f"Non-canonical stratum in raw sentinel panel: '{s}'")
        if not spk:
            raise ValueError("Empty speaker_id in raw sentinel panel.")
        if spk in spk_to_stratum and spk_to_stratum[spk] != s:
            raise ValueError(
                f"Conflicting speaker stratum for '{spk}': '{spk_to_stratum[spk]}' vs '{s}'"
            )
        spk_to_stratum[spk] = s
        raw_clips_by_stratum[s] += 1
        raw_speakers_by_stratum[s].add(spk)

    for s in sorted(canonical_set):
        if raw_clips_by_stratum[s] != expected_raw_clips_per_stratum:
            raise ValueError(
                f"Raw clips mismatch for stratum '{s}': expected {expected_raw_clips_per_stratum}, got {raw_clips_by_stratum[s]}"
            )
        if len(raw_speakers_by_stratum[s]) < min_speakers_per_stratum:
            raise ValueError(
                f"Raw unique speakers below approved minimum for '{s}': {len(raw_speakers_by_stratum[s])} < {min_speakers_per_stratum}"
            )

    unexpected_excl_strata = set(excluded_by_stratum.keys()) - canonical_set
    if unexpected_excl_strata:
        raise ValueError(f"Unexpected strata in excluded sentinel records: {sorted(unexpected_excl_strata)}")

    eligible_clips_by_stratum: Dict[str, int] = {s: 0 for s in sorted(canonical_set)}
    retained_speaker_sets: Dict[str, Set[str]] = {s: set() for s in sorted(canonical_set)}
    all_retained_speakers: Set[str] = set()
    for rec in eligible_records:
        s = rec.get("stratum_code")
        spk = rec.get("speaker_id")
        if s not in canonical_set:
            raise ValueError(f"Non-canonical stratum in eligible sentinel records: '{s}'")
        if rec.get("ref_length", 0) <= 0:
            raise ValueError(f"Zero-reference-length utterance leaked into eligible_records: {rec.get('recording_id')}")
        eligible_clips_by_stratum[s] += 1
        retained_speaker_sets[s].add(spk)
        all_retained_speakers.add(spk)

    retained_speakers_by_stratum = {s: len(retained_speaker_sets[s]) for s in sorted(canonical_set)}
    excluded_norm_by_stratum = {s: int(excluded_by_stratum.get(s, 0)) for s in sorted(canonical_set)}

    for s in sorted(canonical_set):
        n_spk = retained_speakers_by_stratum[s]
        n_clips = eligible_clips_by_stratum[s]
        n_excl = excluded_norm_by_stratum[s]
        if n_spk < min_speakers_per_stratum:
            raise ValueError(
                f"Post-filter unique speaker count below approved minimum for stratum '{s}': "
                f"retained={n_spk} < required={min_speakers_per_stratum} "
                f"(excluded_zero_ref={n_excl})."
            )
        if n_spk < len(raw_speakers_by_stratum[s]):
            raise ValueError(
                f"Zero-reference filtering dropped all recordings for speaker(s) in stratum '{s}': "
                f"raw={len(raw_speakers_by_stratum[s])}, retained={n_spk}."
            )
        if n_clips <= 0 or n_clips < n_spk:
            raise ValueError(
                f"Insufficient eligible clips for stratum '{s}': clips={n_clips}, speakers={n_spk}."
            )
        if n_clips + n_excl != raw_clips_by_stratum[s]:
            raise ValueError(
                f"Sentinel accounting mismatch for stratum '{s}': "
                f"eligible({n_clips}) + excluded({n_excl}) != raw({raw_clips_by_stratum[s]})."
            )

    if len(all_retained_speakers) < expected_total_speakers:
        raise ValueError(
            f"Post-filter total unique speakers below approved count: "
            f"{len(all_retained_speakers)} < {expected_total_speakers}."
        )

    return {
        "total_inspected": len(gate_records),
        "eligible_count": len(eligible_records),
        "excluded_zero_ref_total": sum(excluded_norm_by_stratum.values()),
        "total_retained_speakers": len(all_retained_speakers),
        "canonical_strata": sorted(canonical_set),
        "retained_speakers_by_stratum": retained_speakers_by_stratum,
        "eligible_clips_by_stratum": eligible_clips_by_stratum,
        "excluded_by_stratum": excluded_norm_by_stratum,
    }


def build_sentinel_cache_identity(
    gate_records: List[Dict[str, Any]],
    parent_manifest_sha256: str,
    eligible_records: List[Dict[str, Any]],
    excluded_by_stratum: Dict[str, int],
    inference_config: Dict[str, Any],
) -> Tuple[str, str]:
    """
    Builds cryptographic digests for the sentinel manifest and inference configuration
    so cached live-model sentinel errors automatically invalidate on any manifest or config change.
    """
    manifest_payload = {
        "parent_manifest_sha256": parent_manifest_sha256,
        "gate_record_count": len(gate_records),
        "eligible_record_ids": [r["recording_id"] for r in eligible_records],
        "excluded_by_stratum": excluded_by_stratum,
        "gate_records": [
            {
                "recording_id": r["recording_id"],
                "speaker_id": r["speaker_id"],
                "stratum_code": r["stratum_code"],
                "transcript": r.get("transcript"),
            }
            for r in gate_records
        ],
    }
    manifest_hash = hashlib.sha256(
        json.dumps(manifest_payload, sort_keys=True).encode("utf-8")
    ).hexdigest()
    config_hash = hashlib.sha256(
        json.dumps(inference_config, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return manifest_hash, config_hash


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def save_verified_checkpoint(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    win_idx: int,
    run_id: str,
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    rec_lines_cnt: int,
    sentinel_panel_summary: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, Dict[str, str]]:
    """
    Atomically serializes verified model + optimizer state together with integrity hashes (D-03).
    Fails closed if parameters/optimizer states are non-finite or hash capture fails.
    """
    _assert_model_and_optimizer_finite(arm2_model, arm2_optimizer, "Arm 2")
    _assert_model_and_optimizer_finite(arm3_model, arm3_optimizer, "Arm 3")

    hashes = {
        "arm1_param_hash": compute_model_parameter_hash(arm1_model),
        "arm2_model_hash": compute_model_parameter_hash(arm2_model),
        "arm3_model_hash": compute_model_parameter_hash(arm3_model),
        "arm2_optimizer_hash": compute_optimizer_state_hash(arm2_optimizer),
        "arm3_optimizer_hash": compute_optimizer_state_hash(arm3_optimizer),
    }

    state_filename = f"state_win_{win_idx:04d}.pt"
    state_path = checkpoint_dir / state_filename
    tmp_state_path = checkpoint_dir / f".{state_filename}.tmp"

    payload = {
        "arm1_param_hash": hashes["arm1_param_hash"],
        "arm2_state": _extract_adaptable_state_dict(arm2_model),
        "arm2_opt_state": arm2_optimizer.state_dict(),
        "arm3_state": _extract_adaptable_state_dict(arm3_model),
        "arm3_opt_state": arm3_optimizer.state_dict(),
        "rng_state": capture_full_rng_state(),
        "records_jsonl_lines": rec_lines_cnt,
        "window_idx": win_idx,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "arm2_model_hash": hashes["arm2_model_hash"],
        "arm3_model_hash": hashes["arm3_model_hash"],
        "arm2_optimizer_hash": hashes["arm2_optimizer_hash"],
        "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
        "run_id": run_id,
        "sentinel_panel_summary": sentinel_panel_summary,
    }
    torch.save(payload, tmp_state_path)
    os.replace(tmp_state_path, state_path)

    _atomic_write_json(
        checkpoint_pointer,
        {
            "completed_window_idx": win_idx,
            "state_file": state_filename,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "optimizer_policy_id": OPTIMIZER_POLICY_ID,
            "arm3_model_hash": hashes["arm3_model_hash"],
            "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
        },
    )
    return state_path, hashes


def load_and_verify_checkpoint(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    records_jsonl: Path,
    num_windows: int,
    device: torch.device,
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
) -> Tuple[int, Optional[str]]:
    """
    Loads checkpoint and enforces strict model/optimizer/policy/RNG integrity before resuming
    OR returning completed-run status. Fails closed on any missing file, invalid pointer, or mismatch.
    """
    with open(checkpoint_pointer, "r", encoding="utf-8") as f:
        ckpt_info = json.load(f)

    last_win = ckpt_info.get("completed_window_idx", -1)
    if not isinstance(last_win, int) or isinstance(last_win, bool) or last_win < 0 or last_win >= num_windows:
        raise RuntimeError(
            f"Invalid completed_window_idx={last_win!r} in {checkpoint_pointer} (expected 0 <= idx < {num_windows})"
        )

    state_file_name = ckpt_info.get("state_file")
    if not state_file_name or not isinstance(state_file_name, str):
        raise RuntimeError(f"Checkpoint pointer missing valid 'state_file': {ckpt_info}")

    ckpt_pt_file = checkpoint_dir / state_file_name
    if not ckpt_pt_file.exists():
        raise FileNotFoundError(
            f"Checkpoint pointer references missing state file: {ckpt_pt_file}"
        )

    saved_state = torch.load(ckpt_pt_file, map_location=device, weights_only=False)
    if not isinstance(saved_state, dict):
        raise RuntimeError(f"Corrupt checkpoint payload type: {type(saved_state).__name__}")

    if saved_state.get("window_idx") != last_win:
        raise RuntimeError(
            f"Checkpoint window mismatch: pointer={last_win}, state={saved_state.get('window_idx')}"
        )

    ptr_run_id = ckpt_info.get("run_id")
    state_run_id = saved_state.get("run_id")
    if not ptr_run_id or not state_run_id or ptr_run_id != state_run_id:
        raise RuntimeError(
            f"Checkpoint run_id missing or mismatch: pointer={ptr_run_id!r}, state={state_run_id!r}"
        )

    ptr_policy_id = ckpt_info.get("optimizer_policy_id")
    state_policy_id = saved_state.get("optimizer_policy_id")
    if state_policy_id != OPTIMIZER_POLICY_ID or (ptr_policy_id is not None and ptr_policy_id != OPTIMIZER_POLICY_ID):
        raise RuntimeError(
            f"Checkpoint optimizer_policy_id mismatch: expected '{OPTIMIZER_POLICY_ID}', "
            f"pointer={ptr_policy_id!r}, state={state_policy_id!r}"
        )

    required_hash_keys = (
        "arm1_param_hash",
        "arm2_model_hash",
        "arm3_model_hash",
        "arm2_optimizer_hash",
        "arm3_optimizer_hash",
    )
    for k in required_hash_keys:
        val = saved_state.get(k)
        if not val or not isinstance(val, str) or val.startswith("HASH_CAPTURE_FAILED:"):
            raise RuntimeError(f"Checkpoint missing or invalid integrity hash '{k}': {val!r}")

    ptr_m3_hash = ckpt_info.get("arm3_model_hash")
    if not ptr_m3_hash or ptr_m3_hash != saved_state["arm3_model_hash"]:
        raise RuntimeError(
            f"Checkpoint pointer arm3_model_hash missing/mismatch: pointer={ptr_m3_hash!r}, state={saved_state['arm3_model_hash']!r}"
        )
    ptr_o3_hash = ckpt_info.get("arm3_optimizer_hash")
    if not ptr_o3_hash or ptr_o3_hash != saved_state["arm3_optimizer_hash"]:
        raise RuntimeError(
            f"Checkpoint pointer arm3_optimizer_hash missing/mismatch: pointer={ptr_o3_hash!r}, state={saved_state['arm3_optimizer_hash']!r}"
        )

    current_arm1_hash = compute_model_parameter_hash(arm1_model)
    if current_arm1_hash != saved_state["arm1_param_hash"]:
        raise RuntimeError(
            f"Frozen Arm 1 parameter hash mismatch on resume: expected={saved_state['arm1_param_hash']}, current={current_arm1_hash}"
        )

    for arm_label, target_model, state_key in (
        ("Arm 2", arm2_model, "arm2_state"),
        ("Arm 3", arm3_model, "arm3_state"),
    ):
        if state_key not in saved_state or not isinstance(saved_state[state_key], dict):
            raise RuntimeError(f"Checkpoint missing '{state_key}' dictionary for {arm_label}.")
        expected_ln_keys = {k for k in target_model.state_dict().keys() if _is_adaptable_layernorm_key(k)}
        saved_keys = set(saved_state[state_key].keys())
        missing_ln = expected_ln_keys - saved_keys
        if missing_ln:
            raise RuntimeError(
                f"Checkpoint {state_key} missing expected LayerNorm keys: {sorted(missing_ln)}"
            )
        load_res = target_model.load_state_dict(saved_state[state_key], strict=False)
        if load_res.unexpected_keys:
            raise RuntimeError(f"Unexpected keys in {arm_label} checkpoint state: {load_res.unexpected_keys}")

    if "arm2_opt_state" not in saved_state or "arm3_opt_state" not in saved_state:
        raise RuntimeError("Checkpoint missing optimizer state dicts ('arm2_opt_state' / 'arm3_opt_state').")
    arm2_optimizer.load_state_dict(saved_state["arm2_opt_state"])
    arm3_optimizer.load_state_dict(saved_state["arm3_opt_state"])

    _assert_model_and_optimizer_finite(arm2_model, arm2_optimizer, "Arm 2 (resumed)")
    _assert_model_and_optimizer_finite(arm3_model, arm3_optimizer, "Arm 3 (resumed)")

    hash_checks = [
        ("arm2_model_hash", compute_model_parameter_hash(arm2_model), saved_state["arm2_model_hash"]),
        ("arm3_model_hash", compute_model_parameter_hash(arm3_model), saved_state["arm3_model_hash"]),
        ("arm2_optimizer_hash", compute_optimizer_state_hash(arm2_optimizer), saved_state["arm2_optimizer_hash"]),
        ("arm3_optimizer_hash", compute_optimizer_state_hash(arm3_optimizer), saved_state["arm3_optimizer_hash"]),
    ]
    for label, actual, expected in hash_checks:
        if actual != expected:
            raise RuntimeError(
                f"Checkpoint integrity verification failed for {label}: expected={expected}, restored={actual}"
            )

    expected_lines_raw = saved_state.get("records_jsonl_lines")
    if not isinstance(expected_lines_raw, int) or isinstance(expected_lines_raw, bool) or expected_lines_raw < 0:
        raise RuntimeError(f"Checkpoint missing or invalid 'records_jsonl_lines': {expected_lines_raw!r}")
    if expected_lines_raw > 0 and not records_jsonl.exists():
        raise FileNotFoundError(
            f"Checkpoint expects {expected_lines_raw} lines in missing records JSONL: {records_jsonl}"
        )
    if records_jsonl.exists():
        with open(records_jsonl, "r", encoding="utf-8") as rf_chk:
            existing_lines = sum(1 for _ in rf_chk)
        if existing_lines < expected_lines_raw:
            raise RuntimeError(
                f"Prequential records JSONL truncated on resume: expected>={expected_lines_raw}, actual={existing_lines}"
            )

    if "rng_state" not in saved_state:
        raise RuntimeError("Checkpoint missing required 'rng_state'.")
    try:
        restore_full_rng_state(saved_state["rng_state"])
    except Exception as rng_exc:
        raise RuntimeError(f"Checkpoint RNG state invalid: {rng_exc}") from rng_exc

    if last_win >= num_windows - 1:
        print(
            f"  Completed checkpoint passed full integrity verification "
            f"(window_idx={last_win}, run_id={state_run_id})! Finalizing..."
        )
        return num_windows, state_run_id

    start_window_idx = last_win + 1
    print(f"  Verified hashes & restored live models, optimizers, and RNG state at window {start_window_idx}!")
    return start_window_idx, state_run_id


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

    canonical_strata = set(CANONICAL_STRATA)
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
    # WS-05 (Phase 8): Run-level UUID preserved across verified checkpoint resumes.
    run_id = str(uuid.uuid4())
    if resume and checkpoint_pointer.exists():
        print("\n[Step 5] Checkpoint Detected! Verifying Hashes & Inspecting Resume...")
        start_window_idx, resumed_run_id = load_and_verify_checkpoint(
            checkpoint_dir=checkpoint_dir,
            checkpoint_pointer=checkpoint_pointer,
            records_jsonl=records_jsonl,
            num_windows=num_windows,
            device=device,
            arm1_model=arm1_model,
            arm2_model=arm2_model,
            arm2_optimizer=arm2_optimizer,
            arm3_model=arm3_model,
            arm3_optimizer=arm3_optimizer,
        )
        if resumed_run_id:
            run_id = resumed_run_id
        print(f"  Resuming run_id={run_id} from window {start_window_idx} / {num_windows}...")
    print(f"  Active Run ID: {run_id}")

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
    eligible_records, excluded_by_stratum = build_eligible_sentinel_records(
        gate_records=gate_records,
        canonical_strata=canonical_strata,
    )
    sentinel_panel_summary = validate_and_summarize_sentinel_composition(
        gate_records=gate_records,
        eligible_records=eligible_records,
        excluded_by_stratum=excluded_by_stratum,
        canonical_strata=canonical_strata,
    )

    # Build the aligned waveform list from the same eligible_records order
    eligible_waves: List[np.ndarray] = [
        gate_cache[rec["recording_id"]] for rec in eligible_records
    ]

    print(
        f"  Eligible sentinel records: {sentinel_panel_summary['eligible_count']} / "
        f"{sentinel_panel_summary['total_inspected']} "
        f"({sentinel_panel_summary['total_retained_speakers']} unique speakers across 5 strata)"
    )
    print(f"  Retained unique speakers by stratum: {sentinel_panel_summary['retained_speakers_by_stratum']}")
    print(f"  Eligible clips by stratum:           {sentinel_panel_summary['eligible_clips_by_stratum']}")
    print(f"  Excluded (zero-ref-length) by stratum: {sentinel_panel_summary['excluded_by_stratum']}")

    # Pre-build the fixed arrays that never change between windows (speaker_ids, stratum_groups, ref_lengths)
    sentinel_speaker_ids:    List[str] = [rec["speaker_id"]   for rec in eligible_records]
    sentinel_stratum_groups: List[str] = [rec["stratum_code"] for rec in eligible_records]
    sentinel_ref_lengths:    List[int] = [rec["ref_length"]   for rec in eligible_records]

    # Mandatory pre-flight assertions (U-05-A alignment contract)
    assert len(sentinel_speaker_ids) == len(sentinel_stratum_groups), "speaker_ids / stratum_groups length mismatch"
    assert len(sentinel_speaker_ids) == len(sentinel_ref_lengths),    "speaker_ids / ref_lengths length mismatch"
    assert len(sentinel_speaker_ids) == len(eligible_waves),          "speaker_ids / eligible_waves length mismatch"
    assert all(length > 0 for length in sentinel_ref_lengths),        "Zero-length reference slipped through filter"
    assert set(sentinel_stratum_groups) == canonical_strata, (
        f"Missing required strata: observed={set(sentinel_stratum_groups)}"
    )
    print(
        f"  Sentinel composition & alignment assertions passed: "
        f"{len(eligible_records)} records, {sentinel_panel_summary['total_retained_speakers']} speakers, 5 strata verified."
    )

    # WS-05 (Phase 8): Live-error cache keyed to (live_model_hash, sentinel_manifest_hash, inference_config_hash, training_mode).
    _sentinel_inference_config = {
        "model_id": MODEL_ID,
        "sampling_rate": 16000,
        "padding": True,
        "decoding": "ctc_greedy_argmax",
        "sentinel_batch_size": SENTINEL_BATCH_SIZE,
        "text_normalizer": "TextNormalizer.normalize",
        "zero_ref_exclusion_rule": "reference_length <= 0",
        "device_type": device.type,
    }
    _sentinel_manifest_hash, _inference_config_hash = build_sentinel_cache_identity(
        gate_records=gate_records,
        parent_manifest_sha256=m_hash,
        eligible_records=eligible_records,
        excluded_by_stratum=excluded_by_stratum,
        inference_config=_sentinel_inference_config,
    )
    _live_error_cache: Dict[str, List[int]] = {}

    def get_or_compute_live_errors(
        current_live_model_hash: str,
        eligible_recs: List[Dict[str, Any]],
        eligible_waves_list: List[np.ndarray],
    ) -> List[int]:
        """
        Returns cached per-utterance live edit-distance error list if live model hash,
        sentinel manifest digest, inference config digest, and eval mode all match.
        """
        cache_key = (
            f"{current_live_model_hash}|{_sentinel_manifest_hash}"
            f"|{_inference_config_hash}|train={bool(arm3_model.training)}"
        )
        if cache_key in _live_error_cache:
            return _live_error_cache[cache_key]
        all_live_errors = compute_sentinel_errors(
            model=arm3_model,
            processor=processor,
            eligible_recs=eligible_recs,
            eligible_waves=eligible_waves_list,
            device=device,
            batch_size=SENTINEL_BATCH_SIZE,
        )
        _live_error_cache.clear()
        _live_error_cache[cache_key] = all_live_errors
        return all_live_errors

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
            opt_hash_before_adapt = arm3_manager.get_live_optimizer_hash()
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
                # Numerical guard fired: discard candidate, verify live invariant (model + optimizer), skip gate.
                # WS-05 INTERIM LIMITATION: `continue` is intentionally retained pending WS-06
                # centralized finalizer authorization. Because Arm 2 already promoted earlier in
                # this window, a crash/resume after a numerical-guard window without a checkpoint
                # is NOT safely resumable (window replay would double-step Arm 2). WS-06 must
                # coordinate model/optimizer state, checkpoints, and JSONL audit commits atomically.
                arm3_manager.discard_candidate(
                    candidate_arm3,
                    cand_optimizer,
                    expected_live_model_hash=hash_before_adapt,
                    expected_live_opt_hash=opt_hash_before_adapt,
                )
                del candidate_arm3, cand_optimizer
                print(f"[WS-05 GUARD] Arm 3 numerical guard fired at window {win_idx}: "
                      f"{arm3_result.numerical_status} — {arm3_result.failure_reason}")
                continue  # WS-06: replace with structured if/else + crash-consistent finalizer & checkpointing

            # WS-05: Evaluate Candidate against Full 1,500-clip Sentinel Panel (authoritative DSG gate)
            # U-05-A: Use canonical eligible_records list (single-pass, pre-built above).
            # All five arrays share the same index order — no speaker-ID membership alignment.

            # 1. Retrieve or compute per-utterance live errors (hash-keyed cache)
            current_live_hash = arm3_manager.get_live_model_hash()
            live_errors: List[int] = get_or_compute_live_errors(
                current_live_hash, eligible_records, eligible_waves
            )

            # 2. Compute per-utterance candidate errors via batched sentinel inference
            cand_errors: List[int] = compute_sentinel_errors(
                model=candidate_arm3,
                processor=processor,
                eligible_recs=eligible_records,
                eligible_waves=eligible_waves,
                device=device,
                batch_size=SENTINEL_BATCH_SIZE,
            )

            # 3. Mandatory alignment assertions before gate call (U-05-A contract)
            assert len(sentinel_speaker_ids) == len(sentinel_stratum_groups)
            assert len(sentinel_speaker_ids) == len(live_errors)
            assert len(sentinel_speaker_ids) == len(cand_errors)
            assert len(sentinel_speaker_ids) == len(sentinel_ref_lengths)
            assert all(length > 0 for length in sentinel_ref_lengths)
            assert set(sentinel_stratum_groups) == canonical_strata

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
                cand_model_hash_expected = compute_model_parameter_hash(candidate_arm3)
                cand_opt_hash_expected = compute_optimizer_state_hash(cand_optimizer)
                try:
                    new_model_hash, new_opt_hash = arm3_manager.promote_candidate(
                        candidate_arm3, cand_optimizer
                    )
                except FatalRollbackCorruptionError:
                    # FRC-1 / FRC-2: Live state corrupted/unknown — do NOT call discard_candidate().
                    del candidate_arm3, cand_optimizer
                    print(f"[WS-05 FATAL] Window {win_idx}: FatalRollbackCorruptionError during promote_candidate; aborting.")
                    raise
                except RuntimeError:
                    # Non-fatal promotion error: ACM rollback restored live state. Verify both hashes and fail closed.
                    arm3_manager.discard_candidate(
                        candidate_arm3,
                        cand_optimizer,
                        expected_live_model_hash=hash_before_adapt,
                        expected_live_opt_hash=opt_hash_before_adapt,
                    )
                    del candidate_arm3, cand_optimizer
                    raise
                assert new_model_hash == cand_model_hash_expected, (
                    f"Promoted model hash mismatch: {new_model_hash} != {cand_model_hash_expected}"
                )
                assert new_opt_hash == cand_opt_hash_expected, (
                    f"Promoted optimizer hash mismatch: {new_opt_hash} != {cand_opt_hash_expected}"
                )
                print(f"[WS-05 GATE] Window {win_idx}: ACCEPT "
                      f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
                      f"new_model_hash={new_model_hash[:12]})")
                # Invalidate live-error cache: live model has changed after promotion
                _live_error_cache.clear()
            else:
                # Gate rejected: discard candidate, verify live model + optimizer state invariance
                arm3_manager.discard_candidate(
                    candidate_arm3,
                    cand_optimizer,
                    expected_live_model_hash=hash_before_adapt,
                    expected_live_opt_hash=opt_hash_before_adapt,
                )
                print(f"[WS-05 GATE] Window {win_idx}: REJECT "
                      f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
                      f"reasons={gate_result.rejection_reasons[:1]})")

            del candidate_arm3, cand_optimizer

        # Checkpoint serialization
        if (win_idx + 1) % checkpoint_interval == 0 or win_idx == num_windows - 1:
            with open(records_jsonl, "r", encoding="utf-8") as rf_cnt:
                rec_lines_cnt = sum(1 for _ in rf_cnt)
            save_verified_checkpoint(
                checkpoint_dir=checkpoint_dir,
                checkpoint_pointer=checkpoint_pointer,
                win_idx=win_idx,
                run_id=run_id,
                arm1_model=arm1_model,
                arm2_model=arm2_model,
                arm2_optimizer=arm2_optimizer,
                arm3_model=arm3_model,
                arm3_optimizer=arm3_optimizer,
                rec_lines_cnt=rec_lines_cnt,
                sentinel_panel_summary=sentinel_panel_summary,
            )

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
        "output_tar": str(tar_path),
        "run_id": run_id,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "sentinel_panel_summary": sentinel_panel_summary,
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
