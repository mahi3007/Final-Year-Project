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
import platform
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
import transformers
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
PINNED_HF_REVISION = "22aad52d435eb6dbaf354bdad9b0da84ce7d6156"
ALLOWED_MISSING_MODEL_KEYS = frozenset({"wav2vec2.masked_spec_embed"})
REGISTERED_SEED = 20261101
WINDOW_SIZE_K = 4
# WS-05 (Phase 8): Sentinel inference batch size for 1,500-clip full panel evaluation.
# Placeholder value: TBD from WS-07 GPU testing (U-03). Sized conservatively for CPU runs.
SENTINEL_BATCH_SIZE = 50
OPTIMIZER_POLICY_ID = "PA-02-Policy-B-warm-start"
PROTOCOL_VERSION = "Stage 6M v1.5 (Section 14.7)"
AUDIT_SCHEMA_VERSION = "2.1"
CANONICAL_STRATA = frozenset({"australia", "canada", "england", "south_asian", "us"})
APPROVED_SENTINEL_SPEAKERS_PER_STRATUM = 20
APPROVED_SENTINEL_TOTAL_SPEAKERS = 100
APPROVED_SENTINEL_CLIPS_PER_STRATUM = 300
APPROVED_SENTINEL_TOTAL_CLIPS = 1500

AUDIT_REQUIRED_KEYS: Tuple[str, ...] = (
    "schema_version",
    "run_id",
    "window_idx",
    "timestamp_utc_start",
    "timestamp_utc_end",
    "arm3_acceptance_flag",
    "arm3_decision_reason",
    "candidate_promoted",
    "arm3_numerical_status",
    "arm3_live_model_hash_before",
    "arm3_live_model_hash_after",
)
AUDIT_CONDITIONAL_KEYS: Tuple[str, ...] = (
    "arm3_live_optimizer_hash_before",
    "arm3_live_optimizer_hash_after",
    "failure_stage",
    "failure_message",
    "gate_delta_r",
    "gate_ucb_r",
    "gate_ucb_max_group",
    "gate_worst_group",
    "gate_ucb_d",
    "gate_z_obf",
    "gate_rejection_reasons",
    "live_error_cache_hit",
    "arm3_numerical_failure_reason",
)
AUDIT_ALL_24_KEYS = frozenset(AUDIT_REQUIRED_KEYS + AUDIT_CONDITIONAL_KEYS)
assert len(AUDIT_REQUIRED_KEYS) == 11 and len(AUDIT_CONDITIONAL_KEYS) == 13 and len(AUDIT_ALL_24_KEYS) == 24

CLOSED_DECISION_REASONS = frozenset({
    "gate_accept",
    "gate_reject",
    "numerical_guard",
    "gate_error",
    "prediction_only",
    "unexpected_incomplete",
})
CLOSED_FAILURE_STAGES = frozenset({
    "numerical_guard",
    "sentinel_inference",
    "gate_evaluation",
    "promotion_failure",
    "fatal_rollback_corruption",
    "hash_capture",
    "checkpoint_commit",
    "unexpected",
})
STREAM_RECORD_REQUIRED_KEYS = frozenset({
    "window_idx",
    "recording_id",
    "speaker_id",
    "stratum_code",
    "hyp_arm1",
    "hyp_arm2",
    "hyp_arm3",
})
FRONTIER_SLOTS = ("frontier_slot_a.pt", "frontier_slot_b.pt")
WAL_FILENAME = "txn_wal.json"
GATE_ERROR_HALT_FILENAME = "RUN_HALTED_GATE_ERROR"
CORRUPTION_HALT_LOCK_FILENAME = "RUN_HALTED_CORRUPTION.lock"
FATAL_INCIDENT_FILENAME = "fatal_corruption_incident.json"
AUDIT_JSONL_FILENAME = "window_audit_records.jsonl"
HASH_FAILURE_PREFIX = "HASH_CAPTURE_FAILED:"


class WS06IntegrityError(RuntimeError):
    """Fail-closed integrity violation detected across WAL, checkpoint, or JSONLs."""


class DuplicateAuditRecordError(WS06IntegrityError):
    """Duplicate window_idx detected in committed audit log."""


class MissingAuditRecordError(WS06IntegrityError):
    """Gap in contiguous window_idx sequence detected in audit log."""


class RecordsBeyondCheckpointError(WS06IntegrityError):
    """JSONL records exist beyond committed checkpoint without matching PREPARED WAL."""


class AuditLogCorruptionError(WS06IntegrityError):
    """Malformed JSON or torn line detected in JSONL logs outside valid WAL roll-forward."""


class AuditSchemaValidationError(WS06IntegrityError):
    """Audit record violates Schema v2.1 (24-key, enum, finiteness, or conditional contract)."""


class AuditChainIntegrityError(WS06IntegrityError):
    """Cross-window hash chain continuity violated in committed audit log."""


class RunIdMismatchError(WS06IntegrityError):
    """run_id disagrees across checkpoint pointer, WAL, checkpoint payload, or audit log."""


class ReproducibilityMismatchError(WS06IntegrityError):
    """Runner SHA, git commit, protocol, config, or manifest changed across halt/resume."""


class HashCaptureError(WS06IntegrityError):
    """Model or optimizer hash capture failed."""


class RecoverableGateErrorHalt(RuntimeError):
    """Raised after durable WAL commit on recoverable gate_error (U-06 Option A)."""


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


def _assert_eval_mode(model: nn.Module, context_label: str) -> None:
    """Fail-closed guard verifying inference and SUTA paths remain strictly in eval() mode."""
    if bool(getattr(model, "training", False)):
        raise WS06IntegrityError(
            f"Stage 6M invariant violated: {context_label} model is in training=True mode; "
            f"eval() mode is mandatory to freeze dropout and masked_spec_embed time-masking."
        )
    for mod_name, mod in model.named_modules():
        if bool(getattr(mod, "training", False)):
            raise WS06IntegrityError(
                f"Stage 6M invariant violated: {context_label} submodule '{mod_name}' is in training=True mode."
            )


def batch_transcribe(
    model: nn.Module,
    processor: Wav2Vec2Processor,
    waveforms: List[np.ndarray],
    device: torch.device
) -> List[str]:
    """Batched forward pass and CTC greedy decoding."""
    _assert_eval_mode(model, "batch_transcribe")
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
    _assert_eval_mode(model, "compute_sentinel_errors")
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


def _fsync_dir(dir_path: Path) -> None:
    """Flushes directory metadata where supported (POSIX/Linux); no-op on Windows."""
    if os.name == "nt":
        return
    flags = getattr(os, "O_RDONLY", 0)
    fd = os.open(str(dir_path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, raw_bytes: bytes) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp")
    with open(tmp_path, "wb") as fh:
        fh.write(raw_bytes)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)
    _fsync_dir(path.parent)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    serialized = json.dumps(payload, indent=2, allow_nan=False).encode("utf-8")
    _atomic_write_bytes(path, serialized)


def _atomic_torch_save(path: Path, payload: Dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp")
    with open(tmp_path, "wb") as fh:
        torch.save(payload, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)
    _fsync_dir(path.parent)


def _compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_prefix_sha256_and_size(path: Path, prefix_bytes: Optional[int] = None) -> Tuple[int, int, str]:
    """
    Returns (file_size_bytes, prefix_line_count, sha256_of_prefix_or_full).
    Raises WS06IntegrityError if prefix_bytes exceeds actual file size.
    """
    if not path.exists():
        if prefix_bytes is not None and prefix_bytes > 0:
            raise WS06IntegrityError(f"Expected >= {prefix_bytes} bytes in missing file: {path}")
        return 0, 0, hashlib.sha256(b"").hexdigest()

    actual_size = path.stat().st_size
    if prefix_bytes is not None and actual_size < prefix_bytes:
        raise WS06IntegrityError(
            f"File truncated before committed offset {prefix_bytes} in {path}: actual={actual_size}"
        )
    limit = actual_size if prefix_bytes is None else prefix_bytes
    h = hashlib.sha256()
    remaining = limit
    line_count = 0
    with open(path, "rb") as fh:
        while remaining > 0:
            chunk = fh.read(min(65536, remaining))
            if not chunk:
                break
            h.update(chunk)
            line_count += chunk.count(b"\n")
            remaining -= len(chunk)
    if remaining != 0:
        raise WS06IntegrityError(f"Short read while hashing prefix of {path}: missing {remaining} bytes")
    return actual_size, line_count, h.hexdigest()


def _compute_post_append_digest(
    path: Path,
    expected_prefix_bytes: int,
    payload_bytes: bytes,
) -> Tuple[int, str, int, int, str, int]:
    """Computes exact pre- and post-append sizes, line counts, and SHA-256 digests."""
    if path.exists():
        actual_size = path.stat().st_size
        if actual_size != expected_prefix_bytes:
            raise WS06IntegrityError(
                f"Unexpected size drift in {path} prior to append: "
                f"actual={actual_size}, expected={expected_prefix_bytes}"
            )
    pre_size, pre_lines, pre_sha256 = _read_prefix_sha256_and_size(path, expected_prefix_bytes)
    h = hashlib.sha256()
    if path.exists() and expected_prefix_bytes > 0:
        with open(path, "rb") as fh:
            rem = expected_prefix_bytes
            while rem > 0:
                chunk = fh.read(min(65536, rem))
                if not chunk:
                    raise WS06IntegrityError(f"Unexpected EOF hashing {path}")
                h.update(chunk)
                rem -= len(chunk)
    h.update(payload_bytes)
    post_bytes = pre_size + len(payload_bytes)
    post_lines = pre_lines + payload_bytes.count(b"\n")
    return pre_size, pre_sha256, pre_lines, post_bytes, h.hexdigest(), post_lines


def _truncate_append_and_fsync(
    path: Path,
    expected_prefix_bytes: int,
    expected_prefix_sha256: str,
    payload_utf8: str,
) -> Tuple[int, int, str]:
    """
    Verifies committed prefix [0, expected_prefix_bytes), truncates any partial uncommitted tail,
    appends payload_utf8, fsyncs, and returns (post_size_bytes, post_line_count, post_sha256).
    """
    payload_bytes = payload_utf8.encode("utf-8")
    _, pre_lines, actual_pre_sha256 = _read_prefix_sha256_and_size(path, expected_prefix_bytes)
    if actual_pre_sha256 != expected_prefix_sha256:
        raise WS06IntegrityError(
            f"Prefix SHA-256 mismatch on {path} at offset {expected_prefix_bytes}: "
            f"expected={expected_prefix_sha256}, actual={actual_pre_sha256}"
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "r+b" if path.exists() else "w+b"
    with open(path, mode) as fh:
        fh.truncate(expected_prefix_bytes)
        fh.seek(expected_prefix_bytes)
        fh.write(payload_bytes)
        fh.flush()
        os.fsync(fh.fileno())
    _fsync_dir(path.parent)

    post_size, post_lines, post_sha256 = _read_prefix_sha256_and_size(path, None)
    expected_post_size = expected_prefix_bytes + len(payload_bytes)
    if post_size != expected_post_size:
        raise WS06IntegrityError(
            f"Post-append byte length mismatch on {path}: expected={expected_post_size}, actual={post_size}"
        )
    if post_lines != pre_lines + payload_bytes.count(b"\n"):
        raise WS06IntegrityError(f"Post-append newline count mismatch on {path}")
    return post_size, post_lines, post_sha256


def _capture_hash_or_marker(hash_fn: Any, target_obj: Any) -> Tuple[str, Optional[Exception]]:
    """Captures 64-char SHA-256 hex digest or explicit HASH_CAPTURE_FAILED marker; never swallows."""
    try:
        digest = hash_fn(target_obj)
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdefABCDEF" for c in digest):
            raise ValueError(f"Invalid digest format returned: {digest!r}")
        return digest.lower(), None
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:180]}"
        return f"{HASH_FAILURE_PREFIX}{msg}", exc


def _resolve_git_toplevel(cwd: Optional[Path] = None) -> Optional[Path]:
    """Returns the Git working-tree root directory if cwd is inside a Git checkout, else None."""
    target_cwd = cwd or PROJECT_ROOT
    try:
        top = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(target_cwd),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if top:
            return Path(top)
    except Exception:
        pass
    if (PROJECT_ROOT / ".git").exists():
        return PROJECT_ROOT
    return None


def _is_path_inside_root(candidate: Path, root: Path) -> bool:
    """Checks both lexical/normalized and symlink-resolved containment inside root."""
    cand_variants = (
        Path(os.path.normcase(os.path.abspath(str(candidate)))),
        Path(os.path.normcase(os.path.realpath(str(candidate)))),
    )
    root_variants = (
        Path(os.path.normcase(os.path.abspath(str(root)))),
        Path(os.path.normcase(os.path.realpath(str(root)))),
    )
    for cand_var in cand_variants:
        for root_var in root_variants:
            if cand_var == root_var or cand_var.is_relative_to(root_var):
                return True
    return False


def validate_external_run_directories(
    output_dir: Path,
    checkpoint_dir: Path,
    repo_root: Optional[Path] = None,
) -> None:
    """
    Fails closed when output_dir or checkpoint_dir resolves inside the Git working tree,
    preventing run artifacts from flipping untracked git-status provenance across resumes.
    """
    resolved_root = repo_root if repo_root is not None else _resolve_git_toplevel()
    if resolved_root is None:
        return
    for label, target_dir in (("output_dir", output_dir), ("checkpoint_dir", checkpoint_dir)):
        if _is_path_inside_root(target_dir, resolved_root):
            raise WS06IntegrityError(
                f"Unsafe {label}={target_dir!s}: run artifacts must reside outside the Git working tree "
                f"({resolved_root!s}) so git status --porcelain remains invariant across resumes."
            )


def _is_wal_prepared_for_window(wal_path: Path, win_idx: int) -> bool:
    """Returns True if txn_wal.json already records a durable PREPARED state for win_idx."""
    if not wal_path.exists():
        return False
    try:
        wal_data = json.loads(wal_path.read_text(encoding="utf-8"))
        return wal_data.get("wal_state") == "PREPARED" and wal_data.get("window_idx") == win_idx
    except Exception:
        return False


def _resolve_git_provenance() -> Tuple[str, str, Optional[bool]]:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(PROJECT_ROOT), stderr=subprocess.DEVNULL, text=True
        ).strip()
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(PROJECT_ROOT), stderr=subprocess.DEVNULL, text=True
        ).strip()
        dirty_out = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=str(PROJECT_ROOT), stderr=subprocess.DEVNULL, text=True
        ).strip()
        return commit, branch, bool(dirty_out)
    except Exception:
        return "UNKNOWN_NO_GIT", "UNKNOWN_NO_GIT", None


def _compute_package_tree_sha256(pkg_dir: Path) -> str:
    """Computes deterministic SHA-256 across all Python sources under src/dsg_ctta."""
    h = hashlib.sha256()
    if pkg_dir.exists():
        for py_path in sorted(pkg_dir.rglob("*.py")):
            rel = py_path.relative_to(pkg_dir).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(py_path.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def compute_processor_fingerprint(processor: Any) -> str:
    """Computes a deterministic SHA-256 fingerprint across semantic processor/tokenizer config & vocab."""
    feature_extractor = getattr(processor, "feature_extractor", None)
    tokenizer = getattr(processor, "tokenizer", None)
    if feature_extractor is None or tokenizer is None:
        raise WS06IntegrityError(
            "Processor missing required 'feature_extractor' or 'tokenizer' attribute for provenance hashing."
        )
    if not hasattr(feature_extractor, "to_dict") or not hasattr(tokenizer, "get_vocab"):
        raise WS06IntegrityError(
            "Processor feature_extractor/tokenizer missing required serialization methods."
        )

    exclude_keys = {"name_or_path", "local_files_only", "is_local", "tokenizer_file"}
    fe_cfg = {k: v for k, v in feature_extractor.to_dict().items() if k not in exclude_keys}
    vocab = tokenizer.get_vocab()
    if not isinstance(vocab, dict) or not vocab:
        raise WS06IntegrityError("Processor tokenizer vocabulary is empty or invalid.")
    raw_tok_init = dict(getattr(tokenizer, "init_kwargs", {}) or {})
    tok_cfg = {
        k: (v if isinstance(v, (bool, int, float, type(None), str, list, dict)) else str(v))
        for k, v in raw_tok_init.items()
        if k not in exclude_keys
    }
    payload = {
        "feature_extractor": fe_cfg,
        "tokenizer_config": tok_cfg,
        "tokenizer_vocab": vocab,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def collect_reproducibility_metadata(
    manifest_sha256: str,
    ledger_sha256: str,
    num_windows: int,
    num_updates: int,
    lr: float = 1e-4,
    suta_temperature: float = 2.5,
    suta_alpha: float = 0.5,
    device_type: Optional[str] = None,
    hf_revision: str = PINNED_HF_REVISION,
    hf_model_commit_hash: Optional[str] = None,
    processor: Optional[Any] = None,
    hf_processor_hash: Optional[str] = None,
) -> Dict[str, Any]:
    commit, branch, dirty = _resolve_git_provenance()
    runner_sha256 = compute_sha256(Path(__file__).resolve())
    dsg_ctta_tree_sha256 = _compute_package_tree_sha256(PROJECT_ROOT / "src" / "dsg_ctta")
    resolved_device_type = str(device_type or ("cuda" if torch.cuda.is_available() else "cpu"))
    resolved_hf_commit = str(hf_model_commit_hash or hf_revision)
    if processor is not None:
        resolved_proc_hash = compute_processor_fingerprint(processor)
        if hf_processor_hash is not None and hf_processor_hash != resolved_proc_hash:
            raise WS06IntegrityError(
                f"Explicit hf_processor_hash disagrees with loaded processor fingerprint: "
                f"{hf_processor_hash} != {resolved_proc_hash}"
            )
    elif hf_processor_hash:
        resolved_proc_hash = str(hf_processor_hash)
    else:
        raise ValueError("Either 'processor' or non-empty 'hf_processor_hash' is required for provenance metadata.")

    config_payload = {
        "protocol_version": PROTOCOL_VERSION,
        "audit_schema_version": AUDIT_SCHEMA_VERSION,
        "model_id": MODEL_ID,
        "hf_revision": hf_revision,
        "registered_seed": REGISTERED_SEED,
        "window_size_k": WINDOW_SIZE_K,
        "num_windows": num_windows,
        "num_updates": num_updates,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "lr": lr,
        "suta_temperature": suta_temperature,
        "suta_alpha": suta_alpha,
        "loss_fn": "compute_masked_suta_loss",
        "gate_epsilon_r_pp": 0.0,
        "gate_epsilon_g_pp": 2.0,
        "gate_epsilon_d_pp": 0.0,
        "gate_alpha_target": 0.05,
        "sentinel_batch_size": SENTINEL_BATCH_SIZE,
        "canonical_strata": sorted(CANONICAL_STRATA),
        "dataset_manifest_hash": manifest_sha256,
        "ledger_sha256": ledger_sha256,
    }
    config_hash = hashlib.sha256(json.dumps(config_payload, sort_keys=True).encode("utf-8")).hexdigest()
    cuda_ver = str(torch.version.cuda) if getattr(torch.version, "cuda", None) else "NONE"
    return {
        "protocol_version": PROTOCOL_VERSION,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "implementation_git_commit": commit,
        "implementation_git_branch": branch,
        "implementation_git_dirty": dirty,
        "runner_sha256": runner_sha256,
        "dsg_ctta_tree_sha256": dsg_ctta_tree_sha256,
        "config_hash": config_hash,
        "dataset_manifest_hash": manifest_sha256,
        "ledger_sha256": ledger_sha256,
        "python_version": platform.python_version(),
        "torch_version": torch.__version__,
        "transformers_version": transformers.__version__,
        "numpy_version": np.__version__,
        "cuda_version": cuda_ver,
        "device_type": resolved_device_type,
        "hf_model_commit_hash": resolved_hf_commit,
        "hf_processor_hash": resolved_proc_hash,
    }


def verify_reproducibility_metadata(
    expected_meta: Dict[str, Any],
    actual_meta: Dict[str, Any],
    context_label: str,
    require_exact_runner_and_git: bool = True,
) -> None:
    if not isinstance(expected_meta, dict) or not isinstance(actual_meta, dict):
        raise ReproducibilityMismatchError(f"Missing reproducibility_metadata in {context_label}")
    always_keys = (
        "protocol_version",
        "optimizer_policy_id",
        "config_hash",
        "dataset_manifest_hash",
        "ledger_sha256",
        "python_version",
        "torch_version",
        "transformers_version",
        "numpy_version",
        "cuda_version",
        "device_type",
        "hf_model_commit_hash",
        "hf_processor_hash",
    )
    for k in always_keys:
        if expected_meta.get(k) != actual_meta.get(k) or not expected_meta.get(k):
            raise ReproducibilityMismatchError(
                f"Reproducibility mismatch in {context_label} for '{k}': "
                f"saved={expected_meta.get(k)!r}, current={actual_meta.get(k)!r}"
            )
    if require_exact_runner_and_git:
        if expected_meta.get("runner_sha256") != actual_meta.get("runner_sha256"):
            raise ReproducibilityMismatchError(
                f"Runner SHA-256 changed since {context_label}: "
                f"saved={expected_meta.get('runner_sha256')!r}, current={actual_meta.get('runner_sha256')!r}. "
                f"Start a new run with a new run_id instead of resuming."
            )
        exp_tree = expected_meta.get("dsg_ctta_tree_sha256")
        act_tree = actual_meta.get("dsg_ctta_tree_sha256")
        if exp_tree is not None and exp_tree != act_tree:
            raise ReproducibilityMismatchError(
                f"src/dsg_ctta source tree SHA-256 changed since {context_label}: saved={exp_tree!r}, current={act_tree!r}"
            )
        exp_git = expected_meta.get("implementation_git_commit")
        act_git = actual_meta.get("implementation_git_commit")
        if exp_git != act_git and "UNKNOWN_NO_GIT" not in (exp_git, act_git):
            raise ReproducibilityMismatchError(
                f"Implementation git commit changed since {context_label}: saved={exp_git!r}, current={act_git!r}"
            )
        exp_dirty = expected_meta.get("implementation_git_dirty")
        act_dirty = actual_meta.get("implementation_git_dirty")
        if exp_dirty is not None and act_dirty is not None and exp_dirty != act_dirty:
            raise ReproducibilityMismatchError(
                f"Git working-tree dirty state changed since {context_label}: saved={exp_dirty!r}, current={act_dirty!r}"
            )


def _is_valid_sha256_or_marker(val: Any, allow_hash_failure_marker: bool) -> bool:
    if not isinstance(val, str):
        return False
    if val.startswith(HASH_FAILURE_PREFIX):
        return allow_hash_failure_marker and len(val) > len(HASH_FAILURE_PREFIX)
    return len(val) == 64 and all(c in "0123456789abcdefABCDEF" for c in val)


def validate_window_audit_record_v21(
    rec: Dict[str, Any],
    num_updates: Optional[int] = None,
    allow_hash_failure_marker: bool = False,
) -> None:
    """Strictly validates Schema v2.1 (11 required + 13 conditional = 24 fields)."""
    if not isinstance(rec, dict):
        raise AuditSchemaValidationError(f"Audit record must be dict, got {type(rec).__name__}")
    actual_keys = set(rec.keys())
    if actual_keys != AUDIT_ALL_24_KEYS:
        missing = sorted(AUDIT_ALL_24_KEYS - actual_keys)
        extra = sorted(actual_keys - AUDIT_ALL_24_KEYS)
        raise AuditSchemaValidationError(
            f"Schema v2.1 key set mismatch (expected exact 24 keys): missing={missing}, extra={extra}"
        )
    if rec["schema_version"] != AUDIT_SCHEMA_VERSION:
        raise AuditSchemaValidationError(f"Invalid schema_version={rec['schema_version']!r}")
    if not isinstance(rec["run_id"], str) or not rec["run_id"]:
        raise AuditSchemaValidationError("run_id must be a non-empty string")
    w = rec["window_idx"]
    if not isinstance(w, int) or isinstance(w, bool) or w < 0:
        raise AuditSchemaValidationError(f"Invalid window_idx={w!r}")
    for ts_key in ("timestamp_utc_start", "timestamp_utc_end"):
        if not isinstance(rec[ts_key], str) or not rec[ts_key]:
            raise AuditSchemaValidationError(f"{ts_key} must be non-empty ISO-8601 string")

    reason = rec["arm3_decision_reason"]
    if reason not in CLOSED_DECISION_REASONS:
        raise AuditSchemaValidationError(f"Invalid arm3_decision_reason={reason!r}")
    flag = rec["arm3_acceptance_flag"]
    promoted = rec["candidate_promoted"]
    if not isinstance(promoted, bool):
        raise AuditSchemaValidationError(f"candidate_promoted must be bool, got {promoted!r}")
    if flag is not None and not isinstance(flag, bool):
        raise AuditSchemaValidationError(f"arm3_acceptance_flag must be bool|None, got {flag!r}")

    f_stage = rec["failure_stage"]
    f_msg = rec["failure_message"]
    num_status = rec["arm3_numerical_status"]
    num_fail = rec["arm3_numerical_failure_reason"]
    o_before = rec["arm3_live_optimizer_hash_before"]
    o_after = rec["arm3_live_optimizer_hash_after"]
    cache_hit = rec["live_error_cache_hit"]

    if not _is_valid_sha256_or_marker(rec["arm3_live_model_hash_before"], allow_hash_failure_marker):
        raise AuditSchemaValidationError(f"Invalid arm3_live_model_hash_before={rec['arm3_live_model_hash_before']!r}")
    if not _is_valid_sha256_or_marker(rec["arm3_live_model_hash_after"], allow_hash_failure_marker):
        raise AuditSchemaValidationError(f"Invalid arm3_live_model_hash_after={rec['arm3_live_model_hash_after']!r}")

    if reason == "gate_accept":
        if flag is not True or promoted is not True or num_status != "SUCCESS_FINITE" or f_stage is not None or f_msg is not None or num_fail is not None:
            raise AuditSchemaValidationError("Inconsistent fields for gate_accept")
    elif reason == "gate_reject":
        if flag is not False or promoted is not False or num_status != "SUCCESS_FINITE" or f_stage is not None or f_msg is not None or num_fail is not None:
            raise AuditSchemaValidationError("Inconsistent fields for gate_reject")
    elif reason == "numerical_guard":
        if flag is not None or promoted is not False or f_stage != "numerical_guard" or not f_msg or not num_fail or not isinstance(num_status, str) or num_status == "SUCCESS_FINITE":
            raise AuditSchemaValidationError("Inconsistent fields for numerical_guard")
    elif reason == "gate_error":
        if flag is not None or promoted is not False or f_stage not in (CLOSED_FAILURE_STAGES - {"numerical_guard", "unexpected"}) or not f_msg:
            raise AuditSchemaValidationError("Inconsistent fields for gate_error")
    elif reason == "prediction_only":
        if flag is not None or promoted is not False or num_status is not None or f_stage is not None or f_msg is not None or num_fail is not None or o_before is not None or o_after is not None or cache_hit is not None:
            raise AuditSchemaValidationError("Inconsistent fields for prediction_only")
    elif reason == "unexpected_incomplete":
        if flag is not None or promoted is not False or f_stage != "unexpected" or not f_msg:
            raise AuditSchemaValidationError("Inconsistent fields for unexpected_incomplete")

    # Conditional optimizer hashes required whenever non-terminal
    is_non_terminal = (reason != "prediction_only") if num_updates is None else (w < num_updates)
    if is_non_terminal:
        if not _is_valid_sha256_or_marker(o_before, allow_hash_failure_marker) or not _is_valid_sha256_or_marker(o_after, allow_hash_failure_marker):
            raise AuditSchemaValidationError("Non-terminal window missing valid optimizer hashes")
    else:
        if reason == "prediction_only" and (o_before is not None or o_after is not None):
            raise AuditSchemaValidationError("prediction_only window must have null optimizer hashes")

    if cache_hit is not None and not isinstance(cache_hit, bool):
        raise AuditSchemaValidationError("live_error_cache_hit must be bool|None")

    gate_float_keys = ("gate_delta_r", "gate_ucb_r", "gate_ucb_max_group", "gate_ucb_d", "gate_z_obf")
    gate_all_keys = gate_float_keys + ("gate_worst_group", "gate_rejection_reasons")
    gate_must_be_populated = reason in ("gate_accept", "gate_reject") or (
        reason == "gate_error" and f_stage == "promotion_failure"
    )
    gate_optional_all_or_none = reason == "gate_error" and f_stage in (
        "fatal_rollback_corruption",
        "hash_capture",
    )
    if gate_must_be_populated or (gate_optional_all_or_none and any(rec[gk] is not None for gk in gate_all_keys)):
        for gk in gate_float_keys:
            val = rec[gk]
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
                raise AuditSchemaValidationError(f"Gate float field '{gk}' invalid: {val!r}")
        if not isinstance(rec["gate_worst_group"], str) or not rec["gate_worst_group"]:
            raise AuditSchemaValidationError("gate_worst_group must be non-empty string")
        reasons = rec["gate_rejection_reasons"]
        if not isinstance(reasons, list) or not all(isinstance(item, str) for item in reasons):
            raise AuditSchemaValidationError("gate_rejection_reasons must be list[str]")
        if reason == "gate_accept" and reasons:
            raise AuditSchemaValidationError("gate_accept must have empty gate_rejection_reasons")
        if reason == "gate_reject" and not reasons:
            raise AuditSchemaValidationError("gate_reject must have non-empty gate_rejection_reasons")
    elif reason in ("numerical_guard", "prediction_only", "unexpected_incomplete") or f_stage in (
        "sentinel_inference",
        "gate_evaluation",
        "fatal_rollback_corruption",
        "hash_capture",
    ):
        for gk in gate_all_keys:
            if rec[gk] is not None:
                raise AuditSchemaValidationError(f"Gate field '{gk}' must be null when gate did not produce a decision")

    try:
        json.dumps(rec, allow_nan=False)
    except ValueError as exc:
        raise AuditSchemaValidationError(f"Non-finite value in audit record: {exc}") from exc


class WindowAuditContext:
    """In-memory coordinator enforcing single finalization and exact 24-key Schema v2.1 output."""

    def __init__(self, record: Dict[str, Any], pre_hash_error: Optional[Exception] = None):
        self.record = record
        self._pre_hash_error = pre_hash_error
        self._finalized = False

    @classmethod
    def initialize(
        cls,
        run_id: str,
        window_idx: int,
        is_terminal: bool,
        arm3_manager: AtomicCandidateManager,
    ) -> "WindowAuditContext":
        m_before, m_err = _capture_hash_or_marker(lambda mgr: mgr.get_live_model_hash(), arm3_manager)
        o_before: Optional[str] = None
        o_err: Optional[Exception] = None
        if not is_terminal:
            o_before, o_err = _capture_hash_or_marker(lambda mgr: mgr.get_live_optimizer_hash(), arm3_manager)
        pre_err = m_err or o_err
        record: Dict[str, Any] = {
            "schema_version": AUDIT_SCHEMA_VERSION,
            "run_id": run_id,
            "window_idx": window_idx,
            "timestamp_utc_start": datetime.now(timezone.utc).isoformat(),
            "timestamp_utc_end": None,
            "arm3_acceptance_flag": None,
            "arm3_decision_reason": "prediction_only" if is_terminal else None,
            "candidate_promoted": False,
            "arm3_numerical_status": None,
            "arm3_live_model_hash_before": m_before,
            "arm3_live_model_hash_after": None,
            "arm3_live_optimizer_hash_before": o_before,
            "arm3_live_optimizer_hash_after": None,
            "failure_stage": None,
            "failure_message": None,
            "gate_delta_r": None,
            "gate_ucb_r": None,
            "gate_ucb_max_group": None,
            "gate_worst_group": None,
            "gate_ucb_d": None,
            "gate_z_obf": None,
            "gate_rejection_reasons": None,
            "live_error_cache_hit": None,
            "arm3_numerical_failure_reason": None,
        }
        ctx = cls(record=record, pre_hash_error=pre_err)
        if pre_err is not None:
            ctx.mark_gate_error("hash_capture", f"Pre-window hash capture failed: {pre_err}")
        return ctx

    def mark_numerical_guard(self, failure_reason: Optional[str]) -> None:
        reason_text = (failure_reason or "Non-finite adaptation status")[:1000]
        self.record.update({
            "arm3_acceptance_flag": None,
            "arm3_decision_reason": "numerical_guard",
            "candidate_promoted": False,
            "failure_stage": "numerical_guard",
            "failure_message": reason_text,
            "arm3_numerical_failure_reason": reason_text,
        })

    def mark_gate_decision(self, gate_result: Any, cache_hit: bool) -> None:
        self.record.update({
            "gate_delta_r": float(gate_result.delta_r),
            "gate_ucb_r": float(gate_result.ucb_r),
            "gate_ucb_max_group": float(gate_result.ucb_max_group),
            "gate_worst_group": str(gate_result.worst_group),
            "gate_ucb_d": float(gate_result.ucb_d),
            "gate_z_obf": float(gate_result.z_obf),
            "gate_rejection_reasons": list(gate_result.rejection_reasons),
            "live_error_cache_hit": bool(cache_hit),
        })

    def mark_promoted(self) -> None:
        self.record.update({
            "arm3_acceptance_flag": True,
            "arm3_decision_reason": "gate_accept",
            "candidate_promoted": True,
            "failure_stage": None,
            "failure_message": None,
        })

    def mark_rejected(self) -> None:
        self.record.update({
            "arm3_acceptance_flag": False,
            "arm3_decision_reason": "gate_reject",
            "candidate_promoted": False,
            "failure_stage": None,
            "failure_message": None,
        })

    def mark_gate_error(
        self,
        failure_stage: str,
        failure_message: str,
        cache_hit: Optional[bool] = None,
    ) -> None:
        update: Dict[str, Any] = {
            "arm3_acceptance_flag": None,
            "arm3_decision_reason": "gate_error",
            "candidate_promoted": False,
            "failure_stage": failure_stage,
            "failure_message": str(failure_message)[:1000],
        }
        if cache_hit is not None:
            update["live_error_cache_hit"] = bool(cache_hit)
        self.record.update(update)

    def mark_unexpected_incomplete(self, message: str) -> None:
        self.record.update({
            "arm3_acceptance_flag": None,
            "arm3_decision_reason": "unexpected_incomplete",
            "candidate_promoted": False,
            "failure_stage": "unexpected",
            "failure_message": str(message)[:1000],
        })

    def finalize_window_record(
        self,
        arm3_manager: AtomicCandidateManager,
        arm3_model: nn.Module,
        arm3_optimizer: torch.optim.Optimizer,
        is_terminal: bool,
        num_updates: Optional[int] = None,
        allow_hash_failure_for_incident: bool = False,
    ) -> Tuple[Dict[str, Any], Optional[Exception]]:
        if self._finalized:
            raise RuntimeError(
                f"WindowAuditContext double-finalization blocked at window_idx={self.record.get('window_idx')}"
            )
        self._finalized = True

        m_after, m_after_err = _capture_hash_or_marker(
            lambda m: arm3_manager.get_live_model_hash() if m is arm3_manager.live_model else compute_model_parameter_hash(m),
            arm3_model,
        )
        o_after: Optional[str] = None
        o_after_err: Optional[Exception] = None
        if not is_terminal:
            o_after, o_after_err = _capture_hash_or_marker(
                lambda o: arm3_manager.get_live_optimizer_hash() if o is arm3_manager.live_optimizer else compute_optimizer_state_hash(o),
                arm3_optimizer,
            )

        self.record["arm3_live_model_hash_after"] = m_after
        self.record["arm3_live_optimizer_hash_after"] = o_after
        self.record["timestamp_utc_end"] = datetime.now(timezone.utc).isoformat()

        hash_err = self._pre_hash_error or m_after_err or o_after_err
        if hash_err is not None and self.record.get("failure_stage") != "fatal_rollback_corruption":
            self.mark_gate_error("hash_capture", f"Hash capture failed: {hash_err}")

        if self.record.get("arm3_decision_reason") is None:
            self.mark_unexpected_incomplete("Finalizer reached without arm3_decision_reason set")

        validate_window_audit_record_v21(
            self.record,
            num_updates=num_updates,
            allow_hash_failure_marker=(allow_hash_failure_for_incident or hash_err is not None),
        )
        return dict(self.record), hash_err


def _capture_verified_hashes(
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
) -> Dict[str, str]:
    pairs = (
        ("arm1_param_hash", compute_model_parameter_hash, arm1_model),
        ("arm2_model_hash", compute_model_parameter_hash, arm2_model),
        ("arm3_model_hash", compute_model_parameter_hash, arm3_model),
        ("arm2_optimizer_hash", compute_optimizer_state_hash, arm2_optimizer),
        ("arm3_optimizer_hash", compute_optimizer_state_hash, arm3_optimizer),
    )
    hashes: Dict[str, str] = {}
    for key, fn, obj in pairs:
        digest, exc = _capture_hash_or_marker(fn, obj)
        if exc is not None:
            raise HashCaptureError(f"Failed to capture {key}: {digest}") from exc
        hashes[key] = digest
    return hashes


def stage_frontier_slot(
    checkpoint_dir: Path,
    target_slot_name: str,
    win_idx: int,
    run_id: str,
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    records_jsonl_lines: int,
    records_jsonl_bytes: int,
    records_jsonl_sha256: str,
    audit_jsonl_lines: int,
    audit_jsonl_bytes: int,
    audit_jsonl_sha256: str,
    sentinel_panel_summary: Optional[Dict[str, Any]] = None,
    reproducibility_metadata: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, str, str, Dict[str, str]]:
    """
    Atomically stages the inactive frontier slot (.tmp -> fsync -> os.replace)
    preserving D-03 model/optimizer/RNG hashes and exact JSONL byte/hash anchors.
    """
    _assert_model_and_optimizer_finite(arm2_model, arm2_optimizer, "Arm 2")
    _assert_model_and_optimizer_finite(arm3_model, arm3_optimizer, "Arm 3")
    hashes = _capture_verified_hashes(arm1_model, arm2_model, arm2_optimizer, arm3_model, arm3_optimizer)

    slot_path = checkpoint_dir / target_slot_name
    payload = {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "frontier_slot": target_slot_name,
        "arm1_param_hash": hashes["arm1_param_hash"],
        "arm2_state": _extract_adaptable_state_dict(arm2_model),
        "arm2_opt_state": arm2_optimizer.state_dict(),
        "arm3_state": _extract_adaptable_state_dict(arm3_model),
        "arm3_opt_state": arm3_optimizer.state_dict(),
        "rng_state": capture_full_rng_state(),
        "records_jsonl_lines": records_jsonl_lines,
        "records_jsonl_bytes": records_jsonl_bytes,
        "records_jsonl_sha256": records_jsonl_sha256,
        "audit_jsonl_lines": audit_jsonl_lines,
        "audit_jsonl_bytes": audit_jsonl_bytes,
        "audit_jsonl_sha256": audit_jsonl_sha256,
        "window_idx": win_idx,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "arm2_model_hash": hashes["arm2_model_hash"],
        "arm3_model_hash": hashes["arm3_model_hash"],
        "arm2_optimizer_hash": hashes["arm2_optimizer_hash"],
        "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
        "run_id": run_id,
        "sentinel_panel_summary": sentinel_panel_summary,
        "reproducibility_metadata": reproducibility_metadata,
    }
    _atomic_torch_save(slot_path, payload)
    slot_sha256 = compute_sha256(slot_path)
    return slot_path, target_slot_name, slot_sha256, hashes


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
    records_jsonl_bytes: int = 0,
    records_jsonl_sha256: str = "",
    audit_jsonl_lines: int = 0,
    audit_jsonl_bytes: int = 0,
    audit_jsonl_sha256: str = "",
    reproducibility_metadata: Optional[Dict[str, Any]] = None,
) -> Tuple[Path, Dict[str, str]]:
    """Archival milestone helper; atomically writes state_win_{win_idx:04d}.pt and pointer."""
    state_filename = f"state_win_{win_idx:04d}.pt"
    state_path, _, state_sha256, hashes = stage_frontier_slot(
        checkpoint_dir=checkpoint_dir,
        target_slot_name=state_filename,
        win_idx=win_idx,
        run_id=run_id,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
        records_jsonl_lines=rec_lines_cnt,
        records_jsonl_bytes=records_jsonl_bytes,
        records_jsonl_sha256=records_jsonl_sha256,
        audit_jsonl_lines=audit_jsonl_lines,
        audit_jsonl_bytes=audit_jsonl_bytes,
        audit_jsonl_sha256=audit_jsonl_sha256,
        sentinel_panel_summary=sentinel_panel_summary,
        reproducibility_metadata=reproducibility_metadata,
    )
    _atomic_write_json(
        checkpoint_pointer,
        {
            "schema_version": AUDIT_SCHEMA_VERSION,
            "completed_window_idx": win_idx,
            "state_file": state_filename,
            "state_file_sha256": state_sha256,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "optimizer_policy_id": OPTIMIZER_POLICY_ID,
            "arm3_model_hash": hashes["arm3_model_hash"],
            "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
            "records_jsonl_lines": rec_lines_cnt,
            "records_jsonl_bytes": records_jsonl_bytes,
            "records_jsonl_sha256": records_jsonl_sha256,
            "audit_jsonl_lines": audit_jsonl_lines,
            "audit_jsonl_bytes": audit_jsonl_bytes,
            "audit_jsonl_sha256": audit_jsonl_sha256,
            "reproducibility_metadata": reproducibility_metadata,
        },
    )
    return state_path, hashes


def next_frontier_slot(active_slot: Optional[str]) -> str:
    return FRONTIER_SLOTS[1] if active_slot == FRONTIER_SLOTS[0] else FRONTIER_SLOTS[0]


def stage_and_prepare_wal_transaction(
    checkpoint_dir: Path,
    records_jsonl: Path,
    audit_jsonl: Path,
    win_idx: int,
    num_windows: int,
    checkpoint_interval: int,
    run_id: str,
    active_slot: Optional[str],
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    pending_stream_payload_utf8: str,
    audit_record: Dict[str, Any],
    reproducibility_metadata: Dict[str, Any],
    sentinel_panel_summary: Optional[Dict[str, Any]] = None,
    halt_gate_error_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """T5 (CHECKPOINT_STAGED) -> T6 (WAL_PREPARED): durable commit intent point."""
    validate_window_audit_record_v21(audit_record, allow_hash_failure_marker=False)
    pending_audit_payload_utf8 = json.dumps(audit_record, allow_nan=False) + "\n"
    stream_bytes = pending_stream_payload_utf8.encode("utf-8")
    audit_bytes = pending_audit_payload_utf8.encode("utf-8")

    expected_pre_r = 0 if win_idx == 0 else records_jsonl.stat().st_size if records_jsonl.exists() else 0
    expected_pre_a = 0 if win_idx == 0 else audit_jsonl.stat().st_size if audit_jsonl.exists() else 0
    pre_r_size, pre_r_sha, pre_r_lines, post_r_size, post_r_sha, post_r_lines = _compute_post_append_digest(
        records_jsonl, expected_pre_r, stream_bytes
    )
    pre_a_size, pre_a_sha, pre_a_lines, post_a_size, post_a_sha, post_a_lines = _compute_post_append_digest(
        audit_jsonl, expected_pre_a, audit_bytes
    )

    target_slot = next_frontier_slot(active_slot)
    _, _, target_slot_sha256, hashes = stage_frontier_slot(
        checkpoint_dir=checkpoint_dir,
        target_slot_name=target_slot,
        win_idx=win_idx,
        run_id=run_id,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
        records_jsonl_lines=post_r_lines,
        records_jsonl_bytes=post_r_size,
        records_jsonl_sha256=post_r_sha,
        audit_jsonl_lines=post_a_lines,
        audit_jsonl_bytes=post_a_size,
        audit_jsonl_sha256=post_a_sha,
        sentinel_panel_summary=sentinel_panel_summary,
        reproducibility_metadata=reproducibility_metadata,
    )

    is_milestone = ((win_idx + 1) % checkpoint_interval == 0) or (win_idx == num_windows - 1)
    wal_payload: Dict[str, Any] = {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "wal_state": "PREPARED",
        "run_id": run_id,
        "window_idx": win_idx,
        "prev_window_idx": win_idx - 1,
        "prev_slot": active_slot,
        "target_slot": target_slot,
        "target_slot_sha256": target_slot_sha256,
        "arm3_model_hash": hashes["arm3_model_hash"],
        "arm3_optimizer_hash": hashes["arm3_optimizer_hash"],
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "is_milestone_window": is_milestone,
        "milestone_state_file": f"state_win_{win_idx:04d}.pt" if is_milestone else None,
        "pre_records_bytes": pre_r_size,
        "pre_records_lines": pre_r_lines,
        "pre_records_sha256": pre_r_sha,
        "post_records_bytes": post_r_size,
        "post_records_lines": post_r_lines,
        "post_records_sha256": post_r_sha,
        "pending_stream_payload_utf8": pending_stream_payload_utf8,
        "pre_audit_bytes": pre_a_size,
        "pre_audit_lines": pre_a_lines,
        "pre_audit_sha256": pre_a_sha,
        "post_audit_bytes": post_a_size,
        "post_audit_lines": post_a_lines,
        "post_audit_sha256": post_a_sha,
        "pending_audit_payload_utf8": pending_audit_payload_utf8,
        "reproducibility_metadata": reproducibility_metadata,
        "halt_gate_error_payload": halt_gate_error_payload,
        "prepared_utc": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_write_json(checkpoint_dir / WAL_FILENAME, wal_payload)
    return wal_payload


def append_wal_logs_and_fsync(
    records_jsonl: Path,
    audit_jsonl: Path,
    wal_payload: Dict[str, Any],
) -> None:
    """T7 (AUDIT_AND_STREAM_APPENDED): idempotently truncates tail and fsyncs both JSONLs."""
    r_size, r_lines, r_sha = _truncate_append_and_fsync(
        records_jsonl,
        wal_payload["pre_records_bytes"],
        wal_payload["pre_records_sha256"],
        wal_payload["pending_stream_payload_utf8"],
    )
    if (r_size, r_lines, r_sha) != (
        wal_payload["post_records_bytes"],
        wal_payload["post_records_lines"],
        wal_payload["post_records_sha256"],
    ):
        raise WS06IntegrityError("records_jsonl post-append verification mismatch against WAL")

    a_size, a_lines, a_sha = _truncate_append_and_fsync(
        audit_jsonl,
        wal_payload["pre_audit_bytes"],
        wal_payload["pre_audit_sha256"],
        wal_payload["pending_audit_payload_utf8"],
    )
    if (a_size, a_lines, a_sha) != (
        wal_payload["post_audit_bytes"],
        wal_payload["post_audit_lines"],
        wal_payload["post_audit_sha256"],
    ):
        raise WS06IntegrityError("audit_jsonl post-append verification mismatch against WAL")


def commit_wal_frontier_pointer(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    wal_payload: Dict[str, Any],
) -> None:
    """T8a/b: Atomically updates checkpoint_latest.json, optional milestone snapshot, and halt marker."""
    pointer_payload = {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "completed_window_idx": wal_payload["window_idx"],
        "state_file": wal_payload["target_slot"],
        "state_file_sha256": wal_payload["target_slot_sha256"],
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "run_id": wal_payload["run_id"],
        "optimizer_policy_id": wal_payload["optimizer_policy_id"],
        "arm3_model_hash": wal_payload["arm3_model_hash"],
        "arm3_optimizer_hash": wal_payload["arm3_optimizer_hash"],
        "records_jsonl_bytes": wal_payload["post_records_bytes"],
        "records_jsonl_lines": wal_payload["post_records_lines"],
        "records_jsonl_sha256": wal_payload["post_records_sha256"],
        "audit_jsonl_bytes": wal_payload["post_audit_bytes"],
        "audit_jsonl_lines": wal_payload["post_audit_lines"],
        "audit_jsonl_sha256": wal_payload["post_audit_sha256"],
        "milestone_state_file": wal_payload.get("milestone_state_file"),
        "reproducibility_metadata": wal_payload.get("reproducibility_metadata"),
    }
    _atomic_write_json(checkpoint_pointer, pointer_payload)

    milestone_name = wal_payload.get("milestone_state_file")
    if wal_payload.get("is_milestone_window") and milestone_name:
        slot_bytes = (checkpoint_dir / wal_payload["target_slot"]).read_bytes()
        if _compute_bytes_sha256(slot_bytes) != wal_payload["target_slot_sha256"]:
            raise WS06IntegrityError("Frontier slot digest changed before archival milestone copy")
        _atomic_write_bytes(checkpoint_dir / milestone_name, slot_bytes)

    halt_payload = wal_payload.get("halt_gate_error_payload")
    if halt_payload is not None:
        _atomic_write_json(checkpoint_dir / GATE_ERROR_HALT_FILENAME, halt_payload)


def mark_wal_committed(checkpoint_dir: Path, wal_payload: Dict[str, Any]) -> None:
    """T8c (WINDOW_COMPLETE): Marks txn_wal.json COMMITTED once pointer + JSONLs agree."""
    committed = dict(wal_payload)
    committed["wal_state"] = "COMMITTED"
    committed["committed_utc"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(checkpoint_dir / WAL_FILENAME, committed)


def commit_window_transaction(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    records_jsonl: Path,
    audit_jsonl: Path,
    win_idx: int,
    num_windows: int,
    checkpoint_interval: int,
    run_id: str,
    active_slot: Optional[str],
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    pending_stream_payload_utf8: str,
    audit_record: Dict[str, Any],
    reproducibility_metadata: Dict[str, Any],
    sentinel_panel_summary: Optional[Dict[str, Any]] = None,
    halt_gate_error_payload: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, str]]:
    """Executes atomic per-window WAL two-phase commit T5 -> T8."""
    wal_payload = stage_and_prepare_wal_transaction(
        checkpoint_dir=checkpoint_dir,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=win_idx,
        num_windows=num_windows,
        checkpoint_interval=checkpoint_interval,
        run_id=run_id,
        active_slot=active_slot,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
        pending_stream_payload_utf8=pending_stream_payload_utf8,
        audit_record=audit_record,
        reproducibility_metadata=reproducibility_metadata,
        sentinel_panel_summary=sentinel_panel_summary,
        halt_gate_error_payload=halt_gate_error_payload,
    )
    append_wal_logs_and_fsync(records_jsonl=records_jsonl, audit_jsonl=audit_jsonl, wal_payload=wal_payload)
    commit_wal_frontier_pointer(
        checkpoint_dir=checkpoint_dir, checkpoint_pointer=checkpoint_pointer, wal_payload=wal_payload
    )
    mark_wal_committed(checkpoint_dir=checkpoint_dir, wal_payload=wal_payload)
    return wal_payload["target_slot"], {
        "arm3_model_hash": wal_payload["arm3_model_hash"],
        "arm3_optimizer_hash": wal_payload["arm3_optimizer_hash"],
    }


def commit_and_handle_window_outcome(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    records_jsonl: Path,
    audit_jsonl: Path,
    win_idx: int,
    num_windows: int,
    checkpoint_interval: int,
    run_id: str,
    active_slot: Optional[str],
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    pending_stream_payload_utf8: str,
    audit_record: Dict[str, Any],
    reproducibility_metadata: Dict[str, Any],
    sentinel_panel_summary: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, str]]:
    """Commits the finalized window via WAL and enforces U-06 Option A Commit-Then-Halt on gate_error."""
    reason = audit_record.get("arm3_decision_reason")
    halt_payload: Optional[Dict[str, Any]] = None
    if reason == "gate_error":
        halt_payload = {
            "halt_type": GATE_ERROR_HALT_FILENAME,
            "run_id": run_id,
            "halted_window_idx": win_idx,
            "next_window_idx": win_idx + 1,
            "failure_stage": audit_record.get("failure_stage"),
            "failure_message": audit_record.get("failure_message"),
            "committed_checkpoint_window_idx": win_idx,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "reproducibility_metadata": reproducibility_metadata,
        }

    new_slot, hashes = commit_window_transaction(
        checkpoint_dir=checkpoint_dir,
        checkpoint_pointer=checkpoint_pointer,
        records_jsonl=records_jsonl,
        audit_jsonl=audit_jsonl,
        win_idx=win_idx,
        num_windows=num_windows,
        checkpoint_interval=checkpoint_interval,
        run_id=run_id,
        active_slot=active_slot,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
        pending_stream_payload_utf8=pending_stream_payload_utf8,
        audit_record=audit_record,
        reproducibility_metadata=reproducibility_metadata,
        sentinel_panel_summary=sentinel_panel_summary,
        halt_gate_error_payload=halt_payload,
    )

    if reason == "gate_error":
        raise RecoverableGateErrorHalt(
            f"U-06 Option A Commit-Then-Halt at window {win_idx} "
            f"(failure_stage={audit_record.get('failure_stage')!r}, run_id={run_id}): "
            f"window committed durably with RUN_HALTED_GATE_ERROR marker; halted before window {win_idx + 1}."
        )
    return new_slot, hashes


def write_fatal_corruption_quarantine(
    checkpoint_dir: Path,
    run_id: str,
    win_idx: int,
    arm_label: str,
    error: BaseException,
    diagnostic_audit_record: Optional[Dict[str, Any]],
    reproducibility_metadata: Dict[str, Any],
) -> None:
    """
    Quarantines FatalRollbackCorruptionError without calling discard_candidate()
    and without modifying active frontier slots or JSONL audit/stream logs.
    """
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    incident_payload = {
        "halt_type": CORRUPTION_HALT_LOCK_FILENAME,
        "run_id": run_id,
        "window_idx": win_idx,
        "arm_label": arm_label,
        "error_type": type(error).__name__,
        "error_message": str(error),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "diagnostic_audit_record": diagnostic_audit_record,
        "reproducibility_metadata": reproducibility_metadata,
    }
    _atomic_write_json(checkpoint_dir / FATAL_INCIDENT_FILENAME, incident_payload)
    _atomic_write_json(
        checkpoint_dir / CORRUPTION_HALT_LOCK_FILENAME,
        {
            "locked": True,
            "run_id": run_id,
            "window_idx": win_idx,
            "arm_label": arm_label,
            "incident_file": FATAL_INCIDENT_FILENAME,
            "timestamp_utc": incident_payload["timestamp_utc"],
        },
    )


def scan_window_audit_log(
    audit_jsonl_path: Path,
    expected_run_id: str,
    committed_win: int,
    num_windows: int,
    num_updates: int,
) -> Dict[int, Dict[str, Any]]:
    """
    Parses and validates all records in window_audit_records.jsonl against
    Schema v2.1, run_id, contiguity [0..committed_win], and hash-chain invariants.
    """
    if not audit_jsonl_path.exists():
        if committed_win >= 0:
            raise MissingAuditRecordError(f"Missing committed audit log: {audit_jsonl_path}")
        return {}

    records_by_win: Dict[int, Dict[str, Any]] = {}
    with open(audit_jsonl_path, "r", encoding="utf-8") as fh:
        for line_num, raw_line in enumerate(fh, start=1):
            stripped = raw_line.rstrip("\r\n")
            if not stripped:
                raise AuditLogCorruptionError(f"Blank/corrupt line {line_num} in {audit_jsonl_path}")
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as je:
                raise AuditLogCorruptionError(
                    f"Malformed JSON at line {line_num} of {audit_jsonl_path}: {je}"
                ) from je
            if not isinstance(rec, dict):
                raise AuditLogCorruptionError(f"Non-object JSON at line {line_num} of {audit_jsonl_path}")
            if rec.get("run_id") != expected_run_id:
                raise RunIdMismatchError(
                    f"Audit log run_id mismatch at line {line_num}: expected={expected_run_id!r}, got={rec.get('run_id')!r}"
                )
            validate_window_audit_record_v21(rec, num_updates=num_updates, allow_hash_failure_marker=False)
            w = rec["window_idx"]
            if w > committed_win or w >= num_windows:
                raise RecordsBeyondCheckpointError(
                    f"Audit record for window {w} exceeds committed frontier {committed_win}"
                )
            if w in records_by_win:
                raise DuplicateAuditRecordError(
                    f"Duplicate audit record for window_idx={w} (run_id={expected_run_id})"
                )
            records_by_win[w] = rec

    for expected_w in range(committed_win + 1):
        if expected_w not in records_by_win:
            raise MissingAuditRecordError(
                f"Missing audit record for committed window_idx={expected_w} in {audit_jsonl_path}"
            )
        rec = records_by_win[expected_w]
        if not rec["candidate_promoted"] and rec["arm3_live_model_hash_after"] != rec["arm3_live_model_hash_before"]:
            raise AuditChainIntegrityError(
                f"Unpromoted window {expected_w} altered Arm 3 model hash: "
                f"{rec['arm3_live_model_hash_before']} != {rec['arm3_live_model_hash_after']}"
            )
        if not rec["candidate_promoted"] and expected_w < num_updates:
            if rec["arm3_live_optimizer_hash_after"] != rec["arm3_live_optimizer_hash_before"]:
                raise AuditChainIntegrityError(
                    f"Unpromoted window {expected_w} altered Arm 3 optimizer hash"
                )
        if expected_w > 0:
            prev_rec = records_by_win[expected_w - 1]
            if rec["arm3_live_model_hash_before"] != prev_rec["arm3_live_model_hash_after"]:
                raise AuditChainIntegrityError(
                    f"Model hash chain break between window {expected_w - 1} and {expected_w}: "
                    f"{prev_rec['arm3_live_model_hash_after']} != {rec['arm3_live_model_hash_before']}"
                )
            if expected_w < num_updates and prev_rec["arm3_live_optimizer_hash_after"] is not None:
                if rec["arm3_live_optimizer_hash_before"] != prev_rec["arm3_live_optimizer_hash_after"]:
                    raise AuditChainIntegrityError(
                        f"Optimizer hash chain break between window {expected_w - 1} and {expected_w}"
                    )

    return records_by_win


def scan_prequential_stream_log(
    records_jsonl_path: Path,
    committed_win: int,
    num_clips: int,
) -> int:
    """Verifies JSON validity, schema keys, and exact clip-window layout up to committed_win."""
    if not records_jsonl_path.exists():
        if committed_win >= 0:
            raise WS06IntegrityError(f"Missing prequential stream log: {records_jsonl_path}")
        return 0
    expected_windows = [
        w
        for w in range(committed_win + 1)
        for _ in range(min(WINDOW_SIZE_K, max(0, num_clips - w * WINDOW_SIZE_K)))
    ]
    actual_lines = 0
    with open(records_jsonl_path, "r", encoding="utf-8") as fh:
        for line_num, raw_line in enumerate(fh, start=1):
            stripped = raw_line.rstrip("\r\n")
            if not stripped:
                raise AuditLogCorruptionError(f"Blank/corrupt line {line_num} in {records_jsonl_path}")
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as je:
                raise AuditLogCorruptionError(
                    f"Malformed JSON at line {line_num} of {records_jsonl_path}: {je}"
                ) from je
            if not isinstance(rec, dict) or not STREAM_RECORD_REQUIRED_KEYS.issubset(rec.keys()):
                raise AuditSchemaValidationError(f"Stream record missing required keys at line {line_num}")
            if actual_lines >= len(expected_windows):
                if isinstance(rec.get("window_idx"), int) and rec["window_idx"] > committed_win:
                    raise RecordsBeyondCheckpointError(
                        f"Stream record at line {line_num} has window_idx={rec['window_idx']} > committed {committed_win}"
                    )
                raise RecordsBeyondCheckpointError(
                    f"Extra stream record line {line_num} beyond expected count {len(expected_windows)}"
                )
            if rec["window_idx"] != expected_windows[actual_lines]:
                raise WS06IntegrityError(
                    f"Stream window_idx mismatch at line {line_num}: "
                    f"expected={expected_windows[actual_lines]}, got={rec['window_idx']}"
                )
            actual_lines += 1

    if actual_lines != len(expected_windows):
        raise WS06IntegrityError(
            f"Stream log truncated: expected {len(expected_windows)} lines for committed_win={committed_win}, actual={actual_lines}"
        )
    return actual_lines


def _verify_and_restore_pt_payload(
    ckpt_pt_file: Path,
    expected_pt_sha256: Optional[str],
    ckpt_info: Dict[str, Any],
    device: torch.device,
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
) -> Dict[str, Any]:
    """Loads .pt payload, verifies file SHA-256 + internal hashes, restores states + RNG."""
    if not ckpt_pt_file.exists():
        raise FileNotFoundError(f"Checkpoint state file missing: {ckpt_pt_file}")
    if expected_pt_sha256 is not None:
        actual_pt_sha256 = compute_sha256(ckpt_pt_file)
        if actual_pt_sha256 != expected_pt_sha256:
            raise WS06IntegrityError(
                f"Checkpoint .pt file digest mismatch ({ckpt_pt_file.name}): "
                f"expected={expected_pt_sha256}, actual={actual_pt_sha256}"
            )

    saved_state = torch.load(ckpt_pt_file, map_location=device, weights_only=False)
    if not isinstance(saved_state, dict):
        raise WS06IntegrityError(f"Corrupt checkpoint payload type: {type(saved_state).__name__}")

    last_win = ckpt_info.get("completed_window_idx", saved_state.get("window_idx"))
    if saved_state.get("window_idx") != last_win:
        raise WS06IntegrityError(
            f"Checkpoint window mismatch: pointer={last_win}, state={saved_state.get('window_idx')}"
        )

    ptr_run_id = ckpt_info.get("run_id")
    state_run_id = saved_state.get("run_id")
    if not ptr_run_id or not state_run_id or ptr_run_id != state_run_id:
        raise RunIdMismatchError(
            f"Checkpoint run_id missing or mismatch: pointer={ptr_run_id!r}, state={state_run_id!r}"
        )

    ptr_policy_id = ckpt_info.get("optimizer_policy_id")
    state_policy_id = saved_state.get("optimizer_policy_id")
    if state_policy_id != OPTIMIZER_POLICY_ID or (ptr_policy_id is not None and ptr_policy_id != OPTIMIZER_POLICY_ID):
        raise WS06IntegrityError(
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
        if not val or not isinstance(val, str) or val.startswith(HASH_FAILURE_PREFIX):
            raise WS06IntegrityError(f"Checkpoint missing or invalid integrity hash '{k}': {val!r}")

    if ckpt_info.get("arm3_model_hash") != saved_state["arm3_model_hash"]:
        raise WS06IntegrityError("Checkpoint pointer arm3_model_hash missing/mismatch")
    if ckpt_info.get("arm3_optimizer_hash") != saved_state["arm3_optimizer_hash"]:
        raise WS06IntegrityError("Checkpoint pointer arm3_optimizer_hash missing/mismatch")

    current_arm1_hash = compute_model_parameter_hash(arm1_model)
    if current_arm1_hash != saved_state["arm1_param_hash"]:
        raise WS06IntegrityError(
            f"Frozen Arm 1 parameter hash mismatch: expected={saved_state['arm1_param_hash']}, current={current_arm1_hash}"
        )

    for arm_label, target_model, state_key in (
        ("Arm 2", arm2_model, "arm2_state"),
        ("Arm 3", arm3_model, "arm3_state"),
    ):
        if state_key not in saved_state or not isinstance(saved_state[state_key], dict):
            raise WS06IntegrityError(f"Checkpoint missing '{state_key}' dictionary for {arm_label}.")
        expected_ln_keys = {k for k in target_model.state_dict().keys() if _is_adaptable_layernorm_key(k)}
        saved_keys = set(saved_state[state_key].keys())
        missing_ln = expected_ln_keys - saved_keys
        if missing_ln:
            raise WS06IntegrityError(f"Checkpoint {state_key} missing expected LayerNorm keys: {sorted(missing_ln)}")
        load_res = target_model.load_state_dict(saved_state[state_key], strict=False)
        if load_res.unexpected_keys:
            raise WS06IntegrityError(f"Unexpected keys in {arm_label} checkpoint state: {load_res.unexpected_keys}")

    if "arm2_opt_state" not in saved_state or "arm3_opt_state" not in saved_state:
        raise WS06IntegrityError("Checkpoint missing optimizer state dicts ('arm2_opt_state' / 'arm3_opt_state').")
    arm2_optimizer.load_state_dict(saved_state["arm2_opt_state"])
    arm3_optimizer.load_state_dict(saved_state["arm3_opt_state"])

    _assert_model_and_optimizer_finite(arm2_model, arm2_optimizer, "Arm 2 (resumed)")
    _assert_model_and_optimizer_finite(arm3_model, arm3_optimizer, "Arm 3 (resumed)")
    arm1_model.eval()
    arm2_model.eval()
    arm3_model.eval()
    _assert_eval_mode(arm1_model, "Arm 1 (resumed)")
    _assert_eval_mode(arm2_model, "Arm 2 (resumed)")
    _assert_eval_mode(arm3_model, "Arm 3 (resumed)")

    hash_checks = [
        ("arm2_model_hash", compute_model_parameter_hash(arm2_model), saved_state["arm2_model_hash"]),
        ("arm3_model_hash", compute_model_parameter_hash(arm3_model), saved_state["arm3_model_hash"]),
        ("arm2_optimizer_hash", compute_optimizer_state_hash(arm2_optimizer), saved_state["arm2_optimizer_hash"]),
        ("arm3_optimizer_hash", compute_optimizer_state_hash(arm3_optimizer), saved_state["arm3_optimizer_hash"]),
    ]
    for label, actual, expected in hash_checks:
        if actual != expected:
            raise WS06IntegrityError(
                f"Checkpoint integrity verification failed for {label}: expected={expected}, restored={actual}"
            )

    if "rng_state" not in saved_state:
        raise WS06IntegrityError("Checkpoint missing required 'rng_state'.")
    try:
        restore_full_rng_state(saved_state["rng_state"])
    except Exception as rng_exc:
        raise WS06IntegrityError(f"Checkpoint RNG state invalid: {rng_exc}") from rng_exc

    return saved_state


def assert_clean_start_directory(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    records_jsonl: Path,
    audit_jsonl: Path,
) -> None:
    """Blocks fresh --no-resume execution when prior run/halt artifacts already exist."""
    lock_file = checkpoint_dir / CORRUPTION_HALT_LOCK_FILENAME
    if lock_file.exists():
        raise WS06IntegrityError(
            f"Refusing start: permanent corruption quarantine {CORRUPTION_HALT_LOCK_FILENAME} present in {checkpoint_dir}"
        )
    dirty = []
    for p in (
        checkpoint_pointer,
        checkpoint_dir / WAL_FILENAME,
        checkpoint_dir / GATE_ERROR_HALT_FILENAME,
        *(checkpoint_dir / slot for slot in FRONTIER_SLOTS),
    ):
        if p.exists():
            dirty.append(str(p))
    for jp in (records_jsonl, audit_jsonl):
        if jp.exists() and jp.stat().st_size > 0:
            dirty.append(str(jp))
    if dirty:
        raise WS06IntegrityError(
            f"Refusing non-resumed start into dirty output/checkpoint directory; existing artifacts: {dirty}"
        )


def _cleanup_stale_tmp_files(directory: Path) -> None:
    if not directory.exists():
        return
    for tmp_item in directory.glob(".*.tmp"):
        if tmp_item.is_file():
            tmp_item.unlink()


def reconcile_and_recover(
    checkpoint_dir: Path,
    checkpoint_pointer: Path,
    records_jsonl: Path,
    audit_jsonl: Path,
    num_windows: int,
    num_updates: int,
    num_clips: int,
    device: torch.device,
    arm1_model: nn.Module,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    expected_repro_meta: Dict[str, Any],
    authorize_gate_error_resume: bool = False,
) -> Tuple[int, Optional[str], Optional[str]]:
    """
    Executes WS-06 startup reconciliation across lock files, WAL (PREPARED vs COMMITTED),
    checkpoint_latest.json, alternating frontier slots, and both JSONLs.
    Returns (start_window_idx, active_run_id, active_frontier_slot).
    """
    lock_path = checkpoint_dir / CORRUPTION_HALT_LOCK_FILENAME
    if lock_path.exists():
        raise WS06IntegrityError(
            f"Run halted under {CORRUPTION_HALT_LOCK_FILENAME}: inspect {checkpoint_dir / FATAL_INCIDENT_FILENAME}. "
            f"Automatic resumption is permanently blocked."
        )

    wal_path = checkpoint_dir / WAL_FILENAME
    gate_halt_path = checkpoint_dir / GATE_ERROR_HALT_FILENAME
    has_records = records_jsonl.exists() and records_jsonl.stat().st_size > 0
    has_audit = audit_jsonl.exists() and audit_jsonl.stat().st_size > 0

    if not any((checkpoint_pointer.exists(), wal_path.exists(), gate_halt_path.exists(), has_records, has_audit)):
        _cleanup_stale_tmp_files(checkpoint_dir)
        for slot in FRONTIER_SLOTS:
            orphan_slot = checkpoint_dir / slot
            if orphan_slot.exists():
                orphan_slot.unlink()
        return 0, None, None

    if not checkpoint_pointer.exists() and not wal_path.exists():
        raise WS06IntegrityError(
            "Orphaned output artifacts (JSONL/gate-error marker) exist without checkpoint_latest.json or txn_wal.json."
        )

    ckpt_info: Optional[Dict[str, Any]] = None
    if checkpoint_pointer.exists():
        with open(checkpoint_pointer, "r", encoding="utf-8") as fh:
            ckpt_info = json.load(fh)
        last_ptr_win = ckpt_info.get("completed_window_idx", -1)
        if not isinstance(last_ptr_win, int) or isinstance(last_ptr_win, bool) or last_ptr_win < 0 or last_ptr_win >= num_windows:
            raise WS06IntegrityError(f"Invalid completed_window_idx={last_ptr_win!r} in {checkpoint_pointer}")

    wal_data: Optional[Dict[str, Any]] = None
    if wal_path.exists():
        with open(wal_path, "r", encoding="utf-8") as fh:
            wal_data = json.load(fh)

    _cleanup_stale_tmp_files(checkpoint_dir)

    # Phase A: Reconcile in-flight PREPARED WAL (Roll-Forward after T6, or Case C pointer reconcile)
    if wal_data is not None and wal_data.get("wal_state") == "PREPARED":
        wal_win = wal_data.get("window_idx")
        if not isinstance(wal_win, int) or isinstance(wal_win, bool) or wal_win < 0 or wal_win >= num_windows:
            raise WS06IntegrityError(f"Invalid WAL window_idx={wal_win!r}")

        if ckpt_info is None:
            if wal_win != 0 or wal_data.get("prev_window_idx") != -1 or wal_data.get("pre_records_bytes") != 0 or wal_data.get("pre_audit_bytes") != 0:
                raise WS06IntegrityError("PREPARED WAL without checkpoint_latest.json is only valid for window_idx=0")
        else:
            ptr_win = ckpt_info["completed_window_idx"]
            if wal_data.get("run_id") != ckpt_info.get("run_id"):
                raise RunIdMismatchError("WAL run_id does not match checkpoint_latest.json run_id")
            if wal_win not in (ptr_win + 1, ptr_win):
                raise WS06IntegrityError(f"WAL window_idx={wal_win} incompatible with pointer={ptr_win}")

        verify_reproducibility_metadata(
            wal_data.get("reproducibility_metadata", {}), expected_repro_meta, "PREPARED WAL"
        )
        target_slot = wal_data["target_slot"]
        target_slot_sha = wal_data["target_slot_sha256"]
        target_slot_path = checkpoint_dir / target_slot
        if not target_slot_path.exists() or compute_sha256(target_slot_path) != target_slot_sha:
            raise WS06IntegrityError(
                f"PREPARED WAL frontier slot missing or digest mismatch: {target_slot_path}"
            )
        # Validate prefix integrity and complete appends/pointer atomically without replaying wal_win
        append_wal_logs_and_fsync(records_jsonl=records_jsonl, audit_jsonl=audit_jsonl, wal_payload=wal_data)
        commit_wal_frontier_pointer(
            checkpoint_dir=checkpoint_dir, checkpoint_pointer=checkpoint_pointer, wal_payload=wal_data
        )
        mark_wal_committed(checkpoint_dir=checkpoint_dir, wal_payload=wal_data)
        with open(checkpoint_pointer, "r", encoding="utf-8") as fh:
            ckpt_info = json.load(fh)

    elif wal_data is not None and wal_data.get("wal_state") == "COMMITTED":
        if ckpt_info is None:
            raise WS06IntegrityError("COMMITTED WAL found without checkpoint_latest.json")
        if wal_data.get("window_idx") != ckpt_info.get("completed_window_idx"):
            raise WS06IntegrityError(
                f"WAL window mismatch: wal={wal_data.get('window_idx')}, pointer={ckpt_info.get('completed_window_idx')}"
            )
        if wal_data.get("run_id") != ckpt_info.get("run_id"):
            raise RunIdMismatchError("WAL run_id disagrees with checkpoint pointer")
    elif wal_data is not None:
        raise WS06IntegrityError(f"Unknown WAL state: {wal_data.get('wal_state')!r}")

    if ckpt_info is None:
        raise WS06IntegrityError("Recovery reached committed state verification without checkpoint_latest.json")

    committed_win = ckpt_info["completed_window_idx"]
    run_id = ckpt_info["run_id"]
    active_slot = ckpt_info["state_file"]
    verify_reproducibility_metadata(
        ckpt_info.get("reproducibility_metadata"), expected_repro_meta, "checkpoint_latest.json"
    )

    # Phase B: Verify exact byte size and SHA-256 of both JSONLs against checkpoint_latest.json
    for label, jpath, bytes_key, sha_key, lines_key in (
        ("prequential_stream_records.jsonl", records_jsonl, "records_jsonl_bytes", "records_jsonl_sha256", "records_jsonl_lines"),
        (AUDIT_JSONL_FILENAME, audit_jsonl, "audit_jsonl_bytes", "audit_jsonl_sha256", "audit_jsonl_lines"),
    ):
        actual_size, actual_lines, actual_sha = _read_prefix_sha256_and_size(jpath, None)
        if bytes_key in ckpt_info and actual_size != ckpt_info[bytes_key]:
            raise WS06IntegrityError(
                f"{label} byte size mismatch on recovery: expected={ckpt_info[bytes_key]}, actual={actual_size}"
            )
        if lines_key in ckpt_info and actual_lines != ckpt_info[lines_key]:
            raise WS06IntegrityError(
                f"{label} line count mismatch on recovery: expected={ckpt_info[lines_key]}, actual={actual_lines}"
            )
        if sha_key in ckpt_info and ckpt_info[sha_key] and actual_sha != ckpt_info[sha_key]:
            raise WS06IntegrityError(
                f"{label} SHA-256 mismatch on recovery: expected={ckpt_info[sha_key]}, actual={actual_sha}"
            )

    # Phase C: Full audit log + stream log structural & hash-chain verification
    audit_map = scan_window_audit_log(
        audit_jsonl_path=audit_jsonl,
        expected_run_id=run_id,
        committed_win=committed_win,
        num_windows=num_windows,
        num_updates=num_updates,
    )
    scan_prequential_stream_log(records_jsonl_path=records_jsonl, committed_win=committed_win, num_clips=num_clips)

    # Phase D: Restore & verify .pt state + RNG + model/optimizer hashes
    saved_state = _verify_and_restore_pt_payload(
        ckpt_pt_file=checkpoint_dir / active_slot,
        expected_pt_sha256=ckpt_info.get("state_file_sha256"),
        ckpt_info=ckpt_info,
        device=device,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
    )
    if saved_state["arm3_model_hash"] != audit_map[committed_win]["arm3_live_model_hash_after"]:
        raise AuditChainIntegrityError(
            "Committed frontier slot Arm 3 model hash disagrees with last audit record after-hash"
        )
    if committed_win < num_updates and saved_state["arm3_optimizer_hash"] != audit_map[committed_win]["arm3_live_optimizer_hash_after"]:
        raise AuditChainIntegrityError(
            "Committed frontier slot Arm 3 optimizer hash disagrees with last audit record after-hash"
        )
    verify_reproducibility_metadata(
        saved_state.get("reproducibility_metadata"),
        expected_repro_meta,
        f"frontier slot {active_slot}",
    )

    # Phase E: U-06 Option A gate-error halt enforcement (distinct from RUN_HALTED_CORRUPTION.lock)
    if gate_halt_path.exists():
        with open(gate_halt_path, "r", encoding="utf-8") as fh:
            halt_info = json.load(fh)
        if halt_info.get("run_id") != run_id or halt_info.get("halted_window_idx") != committed_win:
            raise WS06IntegrityError(
                f"RUN_HALTED_GATE_ERROR mismatch: marker={halt_info}, committed_win={committed_win}, run_id={run_id}"
            )
        if not authorize_gate_error_resume:
            raise WS06IntegrityError(
                f"Run halted cleanly at window {committed_win} under {GATE_ERROR_HALT_FILENAME} "
                f"(failure_stage={halt_info.get('failure_stage')!r}). Resumption requires explicit authorization "
                f"after confirming transient cause and identical code/config/manifest."
            )
        verify_reproducibility_metadata(
            halt_info.get("reproducibility_metadata", {}),
            expected_repro_meta,
            GATE_ERROR_HALT_FILENAME,
            require_exact_runner_and_git=True,
        )
        cleared_name = f"{GATE_ERROR_HALT_FILENAME}.cleared_{run_id}_{committed_win:04d}.json"
        os.replace(gate_halt_path, checkpoint_dir / cleared_name)
        _fsync_dir(checkpoint_dir)

    if committed_win >= num_windows - 1:
        print(
            f"  Completed checkpoint passed full WS-06 integrity verification "
            f"(window_idx={committed_win}, run_id={run_id})!"
        )
        return num_windows, run_id, active_slot

    start_window_idx = committed_win + 1
    print(f"  WS-06 recovered run_id={run_id} cleanly to window {start_window_idx} (slot={active_slot})!")
    return start_window_idx, run_id, active_slot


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
    """Compatibility wrapper verifying single checkpoint pointer + .pt + records JSONL."""
    with open(checkpoint_pointer, "r", encoding="utf-8") as f:
        ckpt_info = json.load(f)
    last_win = ckpt_info.get("completed_window_idx", -1)
    if not isinstance(last_win, int) or isinstance(last_win, bool) or last_win < 0 or last_win >= num_windows:
        raise WS06IntegrityError(f"Invalid completed_window_idx={last_win!r} in {checkpoint_pointer}")
    state_file_name = ckpt_info.get("state_file")
    if not state_file_name or not isinstance(state_file_name, str):
        raise WS06IntegrityError(f"Checkpoint pointer missing valid 'state_file': {ckpt_info}")

    saved_state = _verify_and_restore_pt_payload(
        ckpt_pt_file=checkpoint_dir / state_file_name,
        expected_pt_sha256=ckpt_info.get("state_file_sha256"),
        ckpt_info=ckpt_info,
        device=device,
        arm1_model=arm1_model,
        arm2_model=arm2_model,
        arm2_optimizer=arm2_optimizer,
        arm3_model=arm3_model,
        arm3_optimizer=arm3_optimizer,
    )
    expected_lines_raw = saved_state.get("records_jsonl_lines")
    if not isinstance(expected_lines_raw, int) or isinstance(expected_lines_raw, bool) or expected_lines_raw < 0:
        raise WS06IntegrityError(f"Checkpoint missing or invalid 'records_jsonl_lines': {expected_lines_raw!r}")
    if expected_lines_raw > 0 and not records_jsonl.exists():
        raise FileNotFoundError(f"Checkpoint expects {expected_lines_raw} lines in missing records JSONL: {records_jsonl}")
    if records_jsonl.exists():
        with open(records_jsonl, "r", encoding="utf-8") as rf_chk:
            existing_lines = sum(1 for _ in rf_chk)
        if existing_lines != expected_lines_raw:
            raise WS06IntegrityError(
                f"Prequential records JSONL line mismatch on resume: expected={expected_lines_raw}, actual={existing_lines}"
            )
    if last_win >= num_windows - 1:
        return num_windows, saved_state["run_id"]
    return last_win + 1, saved_state["run_id"]


def _run_arm2_window_update(
    arm2_manager: AtomicCandidateManager,
    arm2_model: nn.Module,
    arm2_optimizer: torch.optim.Optimizer,
    arm3_manager: AtomicCandidateManager,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    adapt_inputs: Any,
    audio_lengths: List[int],
    win_idx: int,
    num_updates: int,
    run_id: str,
    checkpoint_dir: Path,
    window_audit: WindowAuditContext,
    repro_meta: Dict[str, Any],
) -> None:
    """Executes Arm 2 unconditional safe transaction; quarantines on fatal rollback corruption."""
    arm2_m_before, arm2_m_err = _capture_hash_or_marker(compute_model_parameter_hash, arm2_model)
    arm2_o_before, arm2_o_err = _capture_hash_or_marker(compute_optimizer_state_hash, arm2_optimizer)
    if arm2_m_err is not None or arm2_o_err is not None:
        raise HashCaptureError(
            f"Arm 2 pre-adaptation hash capture failed at window {win_idx}: {arm2_m_before}, {arm2_o_before}"
        )

    _assert_eval_mode(arm2_model, f"Arm 2 live (window {win_idx})")
    arm2_cand_model, arm2_cand_opt = arm2_manager.create_candidate()
    arm2_cand_model.eval()
    _assert_eval_mode(arm2_cand_model, f"Arm 2 candidate SUTA (window {win_idx})")
    arm2_result = arm2_manager.execute_candidate_transaction(
        candidate_model=arm2_cand_model,
        candidate_optimizer=arm2_cand_opt,
        loss_fn=lambda: compute_masked_suta_loss(
            model=arm2_cand_model,
            input_values=adapt_inputs.input_values,
            audio_lengths=audio_lengths,
            temperature=2.5,
            alpha=0.5,
        )[0],
    )
    if arm2_result.numerical_status != "SUCCESS_FINITE":
        arm2_manager.discard_candidate(
            arm2_cand_model,
            arm2_cand_opt,
            expected_live_model_hash=arm2_m_before,
            expected_live_opt_hash=arm2_o_before,
        )
        del arm2_cand_model, arm2_cand_opt
        print(
            f"[WS-03 GUARD] Arm 2 numerical guard fired at window {win_idx}: "
            f"{arm2_result.numerical_status} — {arm2_result.failure_reason}"
        )
        return

    try:
        arm2_manager.promote_candidate(arm2_cand_model, arm2_cand_opt)
    except FatalRollbackCorruptionError as fatal_err:
        del arm2_cand_model, arm2_cand_opt
        window_audit.mark_gate_error(
            "fatal_rollback_corruption", f"Arm 2 FatalRollbackCorruptionError: {fatal_err}"
        )
        diag_rec: Optional[Dict[str, Any]] = None
        try:
            diag_rec, _ = window_audit.finalize_window_record(
                arm3_manager=arm3_manager,
                arm3_model=arm3_model,
                arm3_optimizer=arm3_optimizer,
                is_terminal=False,
                num_updates=num_updates,
                allow_hash_failure_for_incident=True,
            )
        except Exception:
            diag_rec = dict(window_audit.record)
        write_fatal_corruption_quarantine(
            checkpoint_dir=checkpoint_dir,
            run_id=run_id,
            win_idx=win_idx,
            arm_label="Arm 2",
            error=fatal_err,
            diagnostic_audit_record=diag_rec,
            reproducibility_metadata=repro_meta,
        )
        raise
    except RuntimeError as arm2_promo_err:
        arm2_manager.discard_candidate(
            arm2_cand_model,
            arm2_cand_opt,
            expected_live_model_hash=arm2_m_before,
            expected_live_opt_hash=arm2_o_before,
        )
        del arm2_cand_model, arm2_cand_opt
        raise WS06IntegrityError(
            f"Arm 2 promotion failed (rolled back cleanly) at window {win_idx}: {arm2_promo_err}"
        ) from arm2_promo_err
    del arm2_cand_model, arm2_cand_opt


def _run_arm3_window_update(
    arm3_manager: AtomicCandidateManager,
    arm3_model: nn.Module,
    arm3_optimizer: torch.optim.Optimizer,
    adapt_inputs: Any,
    audio_lengths: List[int],
    win_idx: int,
    num_updates: int,
    run_id: str,
    checkpoint_dir: Path,
    processor: Wav2Vec2Processor,
    device: torch.device,
    eligible_records: List[Dict[str, Any]],
    eligible_waves: List[np.ndarray],
    sentinel_speaker_ids: List[str],
    sentinel_stratum_groups: List[str],
    sentinel_ref_lengths: List[int],
    canonical_strata: Set[str],
    safety_gate: StreamingSentinelSafetyGateV14,
    get_or_compute_live_errors_fn: Any,
    live_error_cache: Dict[str, List[int]],
    window_audit: WindowAuditContext,
    repro_meta: Dict[str, Any],
) -> None:
    """
    Executes Arm 3 Policy B candidate adaptation, sentinel gate evaluation,
    and atomic promotion/discard. Never uses loop `continue`; populates
    `window_audit` for every outcome and quarantines immediately on fatal rollback.
    """
    _assert_eval_mode(arm3_model, f"Arm 3 live (window {win_idx})")
    hash_before_adapt = arm3_manager.get_live_model_hash()
    opt_hash_before_adapt = arm3_manager.get_live_optimizer_hash()
    candidate_arm3, cand_optimizer = arm3_manager.create_candidate()
    candidate_arm3.eval()
    _assert_eval_mode(candidate_arm3, f"Arm 3 candidate SUTA (window {win_idx})")

    arm3_result = arm3_manager.execute_candidate_transaction(
        candidate_model=candidate_arm3,
        candidate_optimizer=cand_optimizer,
        loss_fn=lambda: compute_masked_suta_loss(
            model=candidate_arm3,
            input_values=adapt_inputs.input_values,
            audio_lengths=audio_lengths,
            temperature=2.5,
            alpha=0.5,
        )[0],
    )
    window_audit.record["arm3_numerical_status"] = arm3_result.numerical_status

    if arm3_result.numerical_status != "SUCCESS_FINITE":
        arm3_manager.discard_candidate(
            candidate_arm3,
            cand_optimizer,
            expected_live_model_hash=hash_before_adapt,
            expected_live_opt_hash=opt_hash_before_adapt,
        )
        del candidate_arm3, cand_optimizer
        window_audit.mark_numerical_guard(arm3_result.failure_reason)
        print(
            f"[WS-06 GUARD] Arm 3 numerical guard fired at window {win_idx}: "
            f"{arm3_result.numerical_status} — {arm3_result.failure_reason}"
        )
        return

    cache_hit: Optional[bool] = None
    try:
        current_live_hash = arm3_manager.get_live_model_hash()
        live_errors, cache_hit = get_or_compute_live_errors_fn(
            current_live_hash, eligible_records, eligible_waves
        )
        cand_errors = compute_sentinel_errors(
            model=candidate_arm3,
            processor=processor,
            eligible_recs=eligible_records,
            eligible_waves=eligible_waves,
            device=device,
            batch_size=SENTINEL_BATCH_SIZE,
        )
        assert len(sentinel_speaker_ids) == len(sentinel_stratum_groups)
        assert len(sentinel_speaker_ids) == len(live_errors)
        assert len(sentinel_speaker_ids) == len(cand_errors)
        assert len(sentinel_speaker_ids) == len(sentinel_ref_lengths)
        assert all(length > 0 for length in sentinel_ref_lengths)
        assert set(sentinel_stratum_groups) == canonical_strata
    except Exception as sent_exc:
        arm3_manager.discard_candidate(
            candidate_arm3,
            cand_optimizer,
            expected_live_model_hash=hash_before_adapt,
            expected_live_opt_hash=opt_hash_before_adapt,
        )
        del candidate_arm3, cand_optimizer
        window_audit.mark_gate_error(
            "sentinel_inference", f"{type(sent_exc).__name__}: {sent_exc}", cache_hit=cache_hit
        )
        return

    try:
        gate_result = safety_gate.evaluate_candidate(
            window_id=win_idx,
            speaker_ids=sentinel_speaker_ids,
            stratum_groups=sentinel_stratum_groups,
            live_errors=live_errors,
            cand_errors=cand_errors,
            ref_lengths=sentinel_ref_lengths,
        )
    except Exception as gate_exc:
        arm3_manager.discard_candidate(
            candidate_arm3,
            cand_optimizer,
            expected_live_model_hash=hash_before_adapt,
            expected_live_opt_hash=opt_hash_before_adapt,
        )
        del candidate_arm3, cand_optimizer
        window_audit.mark_gate_error(
            "gate_evaluation", f"{type(gate_exc).__name__}: {gate_exc}", cache_hit=cache_hit
        )
        return

    window_audit.mark_gate_decision(gate_result, bool(cache_hit))
    if not gate_result.passed_gate:
        arm3_manager.discard_candidate(
            candidate_arm3,
            cand_optimizer,
            expected_live_model_hash=hash_before_adapt,
            expected_live_opt_hash=opt_hash_before_adapt,
        )
        del candidate_arm3, cand_optimizer
        window_audit.mark_rejected()
        print(
            f"[WS-06 GATE] Window {win_idx}: REJECT "
            f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
            f"reasons={gate_result.rejection_reasons[:1]})"
        )
        return

    cand_model_hash_expected = compute_model_parameter_hash(candidate_arm3)
    cand_opt_hash_expected = compute_optimizer_state_hash(cand_optimizer)
    try:
        new_model_hash, new_opt_hash = arm3_manager.promote_candidate(candidate_arm3, cand_optimizer)
        if new_model_hash != cand_model_hash_expected or new_opt_hash != cand_opt_hash_expected:
            raise RuntimeError(
                f"Promoted hash mismatch: model=({new_model_hash} vs {cand_model_hash_expected}), "
                f"opt=({new_opt_hash} vs {cand_opt_hash_expected})"
            )
    except FatalRollbackCorruptionError as fatal_err:
        del candidate_arm3, cand_optimizer
        window_audit.mark_gate_error(
            "fatal_rollback_corruption",
            f"FatalRollbackCorruptionError: {fatal_err}",
            cache_hit=bool(cache_hit),
        )
        fatal_rec, _ = window_audit.finalize_window_record(
            arm3_manager=arm3_manager,
            arm3_model=arm3_model,
            arm3_optimizer=arm3_optimizer,
            is_terminal=False,
            num_updates=num_updates,
            allow_hash_failure_for_incident=True,
        )
        write_fatal_corruption_quarantine(
            checkpoint_dir=checkpoint_dir,
            run_id=run_id,
            win_idx=win_idx,
            arm_label="Arm 3",
            error=fatal_err,
            diagnostic_audit_record=fatal_rec,
            reproducibility_metadata=repro_meta,
        )
        print(f"[WS-06 FATAL] Window {win_idx}: FatalRollbackCorruptionError during promote_candidate; quarantined.")
        raise
    except RuntimeError as promo_err:
        arm3_manager.discard_candidate(
            candidate_arm3,
            cand_optimizer,
            expected_live_model_hash=hash_before_adapt,
            expected_live_opt_hash=opt_hash_before_adapt,
        )
        del candidate_arm3, cand_optimizer
        window_audit.mark_gate_error(
            "promotion_failure", f"{type(promo_err).__name__}: {promo_err}", cache_hit=bool(cache_hit)
        )
        return

    live_error_cache.clear()
    window_audit.mark_promoted()
    del candidate_arm3, cand_optimizer
    print(
        f"[WS-06 GATE] Window {win_idx}: ACCEPT "
        f"(delta_r={gate_result.delta_r:+.4f}%, ucb_r={gate_result.ucb_r:+.4f}%, "
        f"new_model_hash={new_model_hash[:12]})"
    )


def initialize_frozen_and_adapted_arms(
    device: torch.device,
    model_id: str = MODEL_ID,
    revision: str = PINNED_HF_REVISION,
    lr: float = 1e-4,
    local_files_only: bool = False,
) -> Tuple[Any, nn.Module, nn.Module, torch.optim.Optimizer, nn.Module, torch.optim.Optimizer, str]:
    """
    Loads the frozen base model once at an immutable revision, enforces clean loading_info
    with deterministic zero-initialization for missing unused wav2vec2.masked_spec_embed,
    clones Arm 2 and Arm 3 via copy.deepcopy(), and verifies H1 == H2 == H3 in eval() mode.
    """
    processor = Wav2Vec2Processor.from_pretrained(
        model_id,
        revision=revision,
        local_files_only=local_files_only,
    )
    loaded = Wav2Vec2ForCTC.from_pretrained(
        model_id,
        revision=revision,
        local_files_only=local_files_only,
        output_loading_info=True,
    )
    if not (isinstance(loaded, tuple) and len(loaded) == 2 and isinstance(loaded[1], dict)):
        raise WS06IntegrityError(
            "Wav2Vec2ForCTC.from_pretrained(..., output_loading_info=True) did not return (model, loading_info)."
        )
    arm1_model, loading_info = loaded

    missing_keys = set(loading_info.get("missing_keys") or ())
    unexpected_keys = set(loading_info.get("unexpected_keys") or ())
    mismatched_keys = set(loading_info.get("mismatched_keys") or ())
    error_msgs = list(loading_info.get("error_msgs") or ())
    disallowed_missing = missing_keys - set(ALLOWED_MISSING_MODEL_KEYS)
    if disallowed_missing or unexpected_keys or mismatched_keys or error_msgs:
        raise WS06IntegrityError(
            f"Unexpected checkpoint loading report for {model_id}@{revision}: "
            f"disallowed_missing={sorted(disallowed_missing)}, unexpected={sorted(unexpected_keys)}, "
            f"mismatched={sorted(mismatched_keys)}, errors={error_msgs}"
        )

    param_map = dict(arm1_model.named_parameters())
    if "wav2vec2.masked_spec_embed" in missing_keys and "wav2vec2.masked_spec_embed" not in param_map:
        raise WS06IntegrityError(
            "loading_info reported missing 'wav2vec2.masked_spec_embed', but parameter is absent from model."
        )
    if "wav2vec2.masked_spec_embed" in param_map:
        # Safe in Stage 6M because inference and SUTA both run strictly in eval() mode.
        with torch.no_grad():
            param_map["wav2vec2.masked_spec_embed"].zero_()
        param_map["wav2vec2.masked_spec_embed"].requires_grad = False

    arm1_model = arm1_model.to(device)
    arm1_model.eval()
    for p in arm1_model.parameters():
        p.requires_grad = False
    _assert_eval_mode(arm1_model, "Arm 1 initialization")

    resolved_commit = getattr(getattr(arm1_model, "config", None), "_commit_hash", None)
    if resolved_commit is not None and resolved_commit != revision:
        raise WS06IntegrityError(
            f"Loaded model commit hash {resolved_commit!r} does not match pinned revision {revision!r}."
        )
    hf_model_commit_hash = str(resolved_commit or revision)

    arm2_model = copy.deepcopy(arm1_model).to(device)
    arm2_model.eval()
    arm2_optimizer = setup_suta_optimizer(arm2_model, lr=lr)
    _assert_eval_mode(arm2_model, "Arm 2 initialization")

    arm3_model = copy.deepcopy(arm1_model).to(device)
    arm3_model.eval()
    arm3_optimizer = setup_suta_optimizer(arm3_model, lr=lr)
    _assert_eval_mode(arm3_model, "Arm 3 initialization")

    for arm_lbl, arm_mod in (("Arm 2", arm2_model), ("Arm 3", arm3_model)):
        arm_params = dict(arm_mod.named_parameters())
        if "wav2vec2.masked_spec_embed" in arm_params and arm_params["wav2vec2.masked_spec_embed"].requires_grad:
            raise WS06IntegrityError(f"{arm_lbl} wav2vec2.masked_spec_embed must keep requires_grad=False.")

    h1 = compute_model_parameter_hash(arm1_model)
    h2 = compute_model_parameter_hash(arm2_model)
    h3 = compute_model_parameter_hash(arm3_model)
    if h1 != h2 or h1 != h3:
        raise WS06IntegrityError(
            f"Pre-Window-0 initial arm hashes diverged after cloning: arm1={h1}, arm2={h2}, arm3={h3}"
        )
    return processor, arm1_model, arm2_model, arm2_optimizer, arm3_model, arm3_optimizer, hf_model_commit_hash


def run_cohort3_benchmark(
    manifest_path: Path,
    ledger_path: Path,
    audio_dir: Path,
    output_dir: Path,
    checkpoint_dir: Path,
    checkpoint_interval: int = 50,
    resume: bool = True,
    authorize_gate_error_resume: bool = False,
    local_files_only: bool = False,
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

    # Fail closed if run directories resolve inside a tracked Git working tree (FINDING-WS07-04).
    validate_external_run_directories(output_dir=output_dir, checkpoint_dir=checkpoint_dir)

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

    (
        processor,
        arm1_model,
        arm2_model,
        arm2_optimizer,
        arm3_model,
        arm3_optimizer,
        resolved_hf_commit_hash,
    ) = initialize_frozen_and_adapted_arms(
        device=device,
        model_id=MODEL_ID,
        revision=PINNED_HF_REVISION,
        lr=1e-4,
        local_files_only=local_files_only,
    )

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

    # 6. Checkpoint & Recovery State Setup (WS-06 WAL + Reproducibility Metadata)
    output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_pointer = checkpoint_dir / "checkpoint_latest.json"
    records_jsonl = output_dir / "prequential_stream_records.jsonl"
    audit_jsonl = output_dir / AUDIT_JSONL_FILENAME

    repro_meta = collect_reproducibility_metadata(
        manifest_sha256=m_hash,
        ledger_sha256=l_hash,
        num_windows=num_windows,
        num_updates=num_updates,
        device_type=device.type,
        hf_revision=PINNED_HF_REVISION,
        hf_model_commit_hash=resolved_hf_commit_hash,
        processor=processor,
    )

    start_window_idx = 0
    active_slot: Optional[str] = None
    run_id = str(uuid.uuid4())
    if resume:
        start_window_idx, resumed_run_id, active_slot = reconcile_and_recover(
            checkpoint_dir=checkpoint_dir,
            checkpoint_pointer=checkpoint_pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
            num_windows=num_windows,
            num_updates=num_updates,
            num_clips=num_clips,
            device=device,
            arm1_model=arm1_model,
            arm2_model=arm2_model,
            arm2_optimizer=arm2_optimizer,
            arm3_model=arm3_model,
            arm3_optimizer=arm3_optimizer,
            expected_repro_meta=repro_meta,
            authorize_gate_error_resume=authorize_gate_error_resume,
        )
        if resumed_run_id:
            run_id = resumed_run_id
    else:
        assert_clean_start_directory(
            checkpoint_dir=checkpoint_dir,
            checkpoint_pointer=checkpoint_pointer,
            records_jsonl=records_jsonl,
            audit_jsonl=audit_jsonl,
        )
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
        "hf_revision": PINNED_HF_REVISION,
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
    ) -> Tuple[List[int], bool]:
        """
        Returns (errors_list, cache_hit) if live model hash, sentinel manifest digest,
        inference config digest, and eval mode all match.
        """
        cache_key = (
            f"{current_live_model_hash}|{_sentinel_manifest_hash}"
            f"|{_inference_config_hash}|train={bool(arm3_model.training)}"
        )
        if cache_key in _live_error_cache:
            return _live_error_cache[cache_key], True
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
        return all_live_errors, False

    # 8. Main Streaming Adaptation Loop (WS-06 Two-Phase Recoverable Commit Protocol)
    t_stream_start = time.time()
    for win_idx in range(start_window_idx, num_windows):
        t_win_0 = time.time()
        is_terminal = win_idx >= num_updates
        start_clip = win_idx * WINDOW_SIZE_K
        end_clip = min(start_clip + WINDOW_SIZE_K, num_clips)
        batch_records = eval_records[start_clip:end_clip]

        window_audit = WindowAuditContext.initialize(
            run_id=run_id,
            window_idx=win_idx,
            is_terminal=is_terminal,
            arm3_manager=arm3_manager,
        )

        def _finalize_uncommitted_incident(err_exc: BaseException, filename_prefix: str) -> None:
            if not window_audit._finalized:
                if window_audit.record.get("arm3_decision_reason") is None:
                    window_audit.mark_unexpected_incomplete(f"{type(err_exc).__name__}: {err_exc}")
                diag_rec, _ = window_audit.finalize_window_record(
                    arm3_manager=arm3_manager,
                    arm3_model=arm3_model,
                    arm3_optimizer=arm3_optimizer,
                    is_terminal=is_terminal,
                    num_updates=num_updates,
                    allow_hash_failure_for_incident=True,
                )
            else:
                diag_rec = dict(window_audit.record)
            _atomic_write_json(
                checkpoint_dir / f"{filename_prefix}_win_{win_idx:04d}.json",
                {
                    "window_idx": win_idx,
                    "error_type": type(err_exc).__name__,
                    "error_message": str(err_exc),
                    "audit_record": diag_rec,
                    "reproducibility_metadata": repro_meta,
                },
            )

        try:
            if window_audit._pre_hash_error is not None:
                raise HashCaptureError(
                    f"Pre-window hash capture failed at window {win_idx}: {window_audit._pre_hash_error}"
                ) from window_audit._pre_hash_error

            # Load waveforms and run prequential inference (buffered in RAM until T7 WAL append)
            batch_waveforms = [
                load_and_resample_audio(audio_dir / f"{r['recording_id']}.mp3", target_sr=16000)[0]
                for r in batch_records
            ]
            hyps_arm1 = batch_transcribe(arm1_model, processor, batch_waveforms, device)
            hyps_arm2 = batch_transcribe(arm2_model, processor, batch_waveforms, device)
            hyps_arm3 = batch_transcribe(arm3_model, processor, batch_waveforms, device)

            pending_stream_lines = [
                json.dumps(
                    {
                        "window_idx": win_idx,
                        "recording_id": r["recording_id"],
                        "speaker_id": r["speaker_id"],
                        "stratum_code": r["stratum_code"],
                        "hyp_arm1": hyps_arm1[idx],
                        "hyp_arm2": hyps_arm2[idx],
                        "hyp_arm3": hyps_arm3[idx],
                    }
                )
                + "\n"
                for idx, r in enumerate(batch_records)
            ]
            pending_stream_payload_utf8 = "".join(pending_stream_lines)

            # Adaptation & Gate Evaluation (Terminal window U = W - 1 is prediction-only)
            if not is_terminal:
                adapt_inputs = processor(batch_waveforms, sampling_rate=16000, return_tensors="pt", padding=True).to(device)
                audio_lengths = [len(w) for w in batch_waveforms]

                _run_arm2_window_update(
                    arm2_manager=arm2_manager,
                    arm2_model=arm2_model,
                    arm2_optimizer=arm2_optimizer,
                    arm3_manager=arm3_manager,
                    arm3_model=arm3_model,
                    arm3_optimizer=arm3_optimizer,
                    adapt_inputs=adapt_inputs,
                    audio_lengths=audio_lengths,
                    win_idx=win_idx,
                    num_updates=num_updates,
                    run_id=run_id,
                    checkpoint_dir=checkpoint_dir,
                    window_audit=window_audit,
                    repro_meta=repro_meta,
                )

                _run_arm3_window_update(
                    arm3_manager=arm3_manager,
                    arm3_model=arm3_model,
                    arm3_optimizer=arm3_optimizer,
                    adapt_inputs=adapt_inputs,
                    audio_lengths=audio_lengths,
                    win_idx=win_idx,
                    num_updates=num_updates,
                    run_id=run_id,
                    checkpoint_dir=checkpoint_dir,
                    processor=processor,
                    device=device,
                    eligible_records=eligible_records,
                    eligible_waves=eligible_waves,
                    sentinel_speaker_ids=sentinel_speaker_ids,
                    sentinel_stratum_groups=sentinel_stratum_groups,
                    sentinel_ref_lengths=sentinel_ref_lengths,
                    canonical_strata=canonical_strata,
                    safety_gate=safety_gate,
                    get_or_compute_live_errors_fn=get_or_compute_live_errors,
                    live_error_cache=_live_error_cache,
                    window_audit=window_audit,
                    repro_meta=repro_meta,
                )

            # T4: Centralized finalization -> T5..T8 WAL commit (runs for ALL non-fatal outcomes)
            audit_rec, hash_exc = window_audit.finalize_window_record(
                arm3_manager=arm3_manager,
                arm3_model=arm3_model,
                arm3_optimizer=arm3_optimizer,
                is_terminal=is_terminal,
                num_updates=num_updates,
            )
            if hash_exc is not None:
                raise HashCaptureError(
                    f"Post-window hash capture failed at window {win_idx}: {hash_exc}"
                ) from hash_exc
        except FatalRollbackCorruptionError:
            raise
        except HashCaptureError as h_exc:
            _finalize_uncommitted_incident(h_exc, "uncommitted_hash_failure")
            raise
        except Exception as unexp_exc:
            _finalize_uncommitted_incident(unexp_exc, "uncommitted_unexpected")
            raise

        try:
            active_slot, _ = commit_and_handle_window_outcome(
                checkpoint_dir=checkpoint_dir,
                checkpoint_pointer=checkpoint_pointer,
                records_jsonl=records_jsonl,
                audit_jsonl=audit_jsonl,
                win_idx=win_idx,
                num_windows=num_windows,
                checkpoint_interval=checkpoint_interval,
                run_id=run_id,
                active_slot=active_slot,
                arm1_model=arm1_model,
                arm2_model=arm2_model,
                arm2_optimizer=arm2_optimizer,
                arm3_model=arm3_model,
                arm3_optimizer=arm3_optimizer,
                pending_stream_payload_utf8=pending_stream_payload_utf8,
                audit_record=audit_rec,
                reproducibility_metadata=repro_meta,
                sentinel_panel_summary=sentinel_panel_summary,
            )
        except RecoverableGateErrorHalt:
            # U-06 Option A window commit + RUN_HALTED_GATE_ERROR are already durable; preserve exact propagation.
            raise
        except HashCaptureError as h_exc:
            if not _is_wal_prepared_for_window(checkpoint_dir / WAL_FILENAME, win_idx):
                _finalize_uncommitted_incident(h_exc, "uncommitted_hash_failure")
            raise
        except Exception as commit_exc:
            if not _is_wal_prepared_for_window(checkpoint_dir / WAL_FILENAME, win_idx):
                _finalize_uncommitted_incident(commit_exc, "uncommitted_unexpected")
            raise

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
        "audit_jsonl_path": str(audit_jsonl),
        "run_id": run_id,
        "optimizer_policy_id": OPTIMIZER_POLICY_ID,
        "sentinel_panel_summary": sentinel_panel_summary,
        "reproducibility_metadata": repro_meta,
    }


def main():
    parser = argparse.ArgumentParser(description="Stage 6M Confirmatory Kaggle Runner")
    parser.add_argument("--custom-root", type=Path, default=None, help="Root path for datasets")
    parser.add_argument("--output-dir", type=Path, default=Path("/kaggle/working/stage6m_cohort3_results"))
    parser.add_argument("--checkpoint-dir", type=Path, default=Path("/kaggle/working/checkpoints/stage6m"))
    parser.add_argument("--checkpoint-interval", type=int, default=50)
    parser.add_argument("--no-resume", action="store_true", help="Disable checkpoint resume")
    parser.add_argument(
        "--authorize-gate-error-resume",
        action="store_true",
        help="Explicitly authorize resuming past RUN_HALTED_GATE_ERROR when code/config/manifest match identically",
    )
    args = parser.parse_args()

    manifest_path, ledger_path, audio_dir = resolve_paths(args.custom_root)
    run_cohort3_benchmark(
        manifest_path=manifest_path,
        ledger_path=ledger_path,
        audio_dir=audio_dir,
        output_dir=args.output_dir,
        checkpoint_dir=args.checkpoint_dir,
        checkpoint_interval=args.checkpoint_interval,
        resume=(not args.no_resume),
        authorize_gate_error_resume=args.authorize_gate_error_resume,
    )


if __name__ == "__main__":
    main()
