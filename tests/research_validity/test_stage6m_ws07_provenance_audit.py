"""
tests/research_validity/test_stage6m_ws07_provenance_audit.py

Stage 6M Phase 8 WS-07 Remediation: Real-Model Initialization, Runtime/HF Provenance,
Eval-Mode Invariants, Multi-Process Resume Parity & Output-Directory Containment Tests
=======================================================================================
"""

from __future__ import annotations

import copy
import inspect
import json
import os
import platform
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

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
from dsg_ctta.adaptation.safe_update import compute_masked_suta_loss, compute_optimizer_state_hash
from dsg_ctta.controller.shadow import compute_model_parameter_hash


def _run_driver_subprocess(
    data_root: Path,
    out_dir: Path,
    ckpt_dir: Path,
    initial_arm3_hash: str,
    resume: bool,
    fault_spec: Dict[str, Any] | None = None,
    checkpoint_interval: int = 2,
    timeout_s: int = 300,
) -> subprocess.CompletedProcess:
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
    return subprocess.run(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


def _normalize_audit_prefix(audit_path: Path) -> List[Dict[str, Any]]:
    rows = []
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        rec.pop("timestamp_utc_start", None)
        rec.pop("timestamp_utc_end", None)
        rec.pop("run_id", None)
        rows.append(rec)
    return rows


def test_reproducibility_metadata_enforces_code_config_manifest_runtime_hf_and_arm1_weights(tmp_path: Path):
    """
    Confirms remediated provenance verification enforces:
    - protocol_version, optimizer_policy_id, config_hash, dataset_manifest_hash, ledger_sha256,
    - runner_sha256, dsg_ctta_tree_sha256, implementation_git_commit, implementation_git_dirty,
    - runtime environment (python/torch/transformers/numpy/cuda/device_type),
    - pinned Hugging Face commit revision & processor fingerprint,
    - arm1_param_hash across checkpoint restoration.
    """
    proc = drv.TinyProcessor()
    meta_a = runner.collect_reproducibility_metadata(
        manifest_sha256="1" * 64,
        ledger_sha256="2" * 64,
        num_windows=4125,
        num_updates=4124,
        device_type="cpu",
        hf_revision=runner.PINNED_HF_REVISION,
        hf_model_commit_hash=runner.PINNED_HF_REVISION,
        processor=proc,
    )
    meta_b = runner.collect_reproducibility_metadata(
        manifest_sha256="1" * 64,
        ledger_sha256="2" * 64,
        num_windows=4125,
        num_updates=4124,
        device_type="cpu",
        hf_revision=runner.PINNED_HF_REVISION,
        hf_model_commit_hash=runner.PINNED_HF_REVISION,
        processor=proc,
    )
    runner.verify_reproducibility_metadata(meta_a, meta_b, "baseline_check", require_exact_runner_and_git=True)

    # Fail closed if neither processor nor explicit hf_processor_hash is provided
    with pytest.raises(ValueError, match="hf_processor_hash"):
        runner.collect_reproducibility_metadata("1" * 64, "2" * 64, 4125, 4124)

    for key in (
        "protocol_version",
        "optimizer_policy_id",
        "runner_sha256",
        "dsg_ctta_tree_sha256",
        "config_hash",
        "dataset_manifest_hash",
        "ledger_sha256",
        "implementation_git_commit",
        "python_version",
        "torch_version",
        "transformers_version",
        "numpy_version",
        "cuda_version",
        "device_type",
        "hf_model_commit_hash",
        "hf_processor_hash",
    ):
        tampered = copy.deepcopy(meta_a)
        tampered[key] = "modified_value_" + ("0" * 48)
        with pytest.raises(runner.ReproducibilityMismatchError):
            runner.verify_reproducibility_metadata(
                meta_a, tampered, f"tamper_{key}", require_exact_runner_and_git=True
            )
        missing = copy.deepcopy(meta_a)
        missing.pop(key)
        with pytest.raises(runner.ReproducibilityMismatchError):
            runner.verify_reproducibility_metadata(
                meta_a, missing, f"missing_{key}", require_exact_runner_and_git=True
            )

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

    arm1_diff = drv.TinyWav2Vec2CTC().eval()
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


def test_remediated_runtime_and_hf_revision_pinning_and_processor_fingerprint(monkeypatch: pytest.MonkeyPatch):
    """
    Verifies FINDING-WS07-02 remediation:
    1. All runtime + HF commit + processor fingerprint fields are serialized cleanly.
    2. Runner initialization pins immutable HF commit revision and requests output_loading_info=True.
    3. Processor fingerprint ignores local_files_only cache hints yet fails closed on vocab/config drift.
    4. initialize_frozen_and_adapted_arms fails closed on unexpected missing/unexpected/mismatched keys.
    """
    assert runner.PINNED_HF_REVISION == "22aad52d435eb6dbaf354bdad9b0da84ce7d6156"
    init_src = inspect.getsource(runner.initialize_frozen_and_adapted_arms)
    assert "revision=revision" in init_src
    assert "output_loading_info=True" in init_src

    try:
        real_proc = Wav2Vec2Processor.from_pretrained(
            runner.MODEL_ID, revision=runner.PINNED_HF_REVISION, local_files_only=True
        )
    except OSError as exc:
        pytest.skip(f"Local HuggingFace processor cache unavailable: {exc}")

    meta = runner.collect_reproducibility_metadata(
        "a" * 64,
        "b" * 64,
        4125,
        4124,
        device_type="cpu",
        hf_revision=runner.PINNED_HF_REVISION,
        hf_model_commit_hash=runner.PINNED_HF_REVISION,
        processor=real_proc,
    )
    assert meta["python_version"] == platform.python_version()
    assert meta["torch_version"] == torch.__version__
    assert meta["transformers_version"] == transformers.__version__
    assert meta["numpy_version"] == np.__version__
    expected_cuda = str(torch.version.cuda) if getattr(torch.version, "cuda", None) else "NONE"
    assert meta["cuda_version"] == expected_cuda
    assert meta["device_type"] == "cpu"
    assert meta["hf_model_commit_hash"] == runner.PINNED_HF_REVISION
    assert len(meta["hf_processor_hash"]) == 64

    # Invariant across local_files_only True vs False, sensitive to vocab/config change
    fp_offline = runner.compute_processor_fingerprint(real_proc)
    proc_online_like = copy.deepcopy(real_proc)
    proc_online_like.tokenizer.init_kwargs["local_files_only"] = False
    assert runner.compute_processor_fingerprint(proc_online_like) == fp_offline

    proc_vocab_drift = copy.deepcopy(real_proc)
    orig_get_vocab = proc_vocab_drift.tokenizer.get_vocab
    proc_vocab_drift.tokenizer.get_vocab = lambda: {**orig_get_vocab(), "DRIFT": 99}
    assert runner.compute_processor_fingerprint(proc_vocab_drift) != fp_offline

    # Test fail-closed loading_info rejection in initialize_frozen_and_adapted_arms
    toy_base = drv.TinyWav2Vec2CTC().eval()
    monkeypatch.setattr(runner.Wav2Vec2Processor, "from_pretrained", staticmethod(lambda *a, **k: drv.TinyProcessor()))

    for bad_info in (
        {"missing_keys": {"wav2vec2.masked_spec_embed", "lm_head.weight"}, "unexpected_keys": set(), "mismatched_keys": set(), "error_msgs": []},
        {"missing_keys": set(), "unexpected_keys": {"extra.weight"}, "mismatched_keys": set(), "error_msgs": []},
        {"missing_keys": set(), "unexpected_keys": set(), "mismatched_keys": {"lm_head.weight"}, "error_msgs": []},
        {"missing_keys": set(), "unexpected_keys": set(), "mismatched_keys": set(), "error_msgs": ["corrupt shard"]},
    ):
        monkeypatch.setattr(
            runner.Wav2Vec2ForCTC,
            "from_pretrained",
            staticmethod(lambda *a, _info=bad_info, **k: (copy.deepcopy(toy_base), _info)),
        )
        with pytest.raises(runner.WS06IntegrityError, match="Unexpected checkpoint loading report"):
            runner.initialize_frozen_and_adapted_arms(torch.device("cpu"))

    bad_rev_model = copy.deepcopy(toy_base)
    bad_rev_model.config._commit_hash = "0000000000000000000000000000000000000000"
    monkeypatch.setattr(
        runner.Wav2Vec2ForCTC,
        "from_pretrained",
        staticmethod(lambda *a, **k: (copy.deepcopy(bad_rev_model), {"missing_keys": set(), "unexpected_keys": set(), "mismatched_keys": set(), "error_msgs": []})),
    )
    with pytest.raises(runner.WS06IntegrityError, match="does not match pinned revision"):
        runner.initialize_frozen_and_adapted_arms(torch.device("cpu"))


def test_real_wav2vec2_masked_spec_embed_parity_eval_guards_and_deterministic_init(monkeypatch: pytest.MonkeyPatch):
    """
    Validates FINDING-WS07-01 empirically on real cached facebook/wav2vec2-base-960h:
    1. Inference logits, SUTA total/entropy/MCC losses, and all 54 LayerNorm gradients are
       bit-for-bit identical whether masked_spec_embed is raw/perturbed vs zero-initialized in eval().
    2. initialize_frozen_and_adapted_arms() produces all-zero requires_grad=False masked_spec_embed,
       strict eval() mode on every submodule, H1 == H2 == H3 pre-Window-0, and deterministic
       arm1_param_hash across independent calls.
    3. Fail-closed eval-mode guards reject .train() models on all inference and adaptation paths.
    """
    try:
        cfg = Wav2Vec2Config.from_pretrained(
            runner.MODEL_ID, revision=runner.PINNED_HF_REVISION, local_files_only=True
        )
        raw_model, load_info = Wav2Vec2ForCTC.from_pretrained(
            runner.MODEL_ID,
            revision=runner.PINNED_HF_REVISION,
            local_files_only=True,
            output_loading_info=True,
        )
        raw_proc = Wav2Vec2Processor.from_pretrained(
            runner.MODEL_ID, revision=runner.PINNED_HF_REVISION, local_files_only=True
        )
    except OSError as exc:
        pytest.skip(f"Local HuggingFace cache unavailable: {exc}")

    assert getattr(cfg, "_commit_hash", None) == runner.PINNED_HF_REVISION
    assert set(load_info["missing_keys"]) == {"wav2vec2.masked_spec_embed"}

    # Build deterministic 1600-sample batch (0.1s at 16 kHz)
    t = np.linspace(0.0, 0.1, 1600, dtype=np.float32)
    waveforms = [
        (0.2 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32),
        (0.2 * np.cos(2.0 * np.pi * 330.0 * t)).astype(np.float32),
    ]
    audio_lengths = [len(w) for w in waveforms]
    inputs = raw_proc(waveforms, sampling_rate=16000, return_tensors="pt", padding=True)

    # Compare perturbed masked_spec_embed vs zero-initialized masked_spec_embed in eval() mode
    perturbed_model = copy.deepcopy(raw_model).eval()
    with torch.no_grad():
        perturbed_model.wav2vec2.masked_spec_embed.fill_(7.25)
    runner.setup_suta_optimizer(perturbed_model, lr=1e-4)

    zero_model = copy.deepcopy(raw_model).eval()
    with torch.no_grad():
        zero_model.wav2vec2.masked_spec_embed.zero_()
    runner.setup_suta_optimizer(zero_model, lr=1e-4)

    with torch.no_grad():
        logits_p = perturbed_model(inputs.input_values).logits
        logits_z = zero_model(inputs.input_values).logits
    assert torch.equal(logits_p, logits_z)
    assert runner.batch_transcribe(perturbed_model, raw_proc, waveforms, torch.device("cpu")) == runner.batch_transcribe(
        zero_model, raw_proc, waveforms, torch.device("cpu")
    )

    perturbed_model.zero_grad(set_to_none=True)
    loss_p, em_p, mcc_p = compute_masked_suta_loss(perturbed_model, inputs.input_values, audio_lengths, temperature=2.5, alpha=0.5)
    loss_p.backward()

    zero_model.zero_grad(set_to_none=True)
    loss_z, em_z, mcc_z = compute_masked_suta_loss(zero_model, inputs.input_values, audio_lengths, temperature=2.5, alpha=0.5)
    loss_z.backward()

    assert torch.equal(loss_p, loss_z)
    assert torch.equal(em_p, em_z)
    assert torch.equal(mcc_p, mcc_z)
    ln_params_p = {n: p for n, p in perturbed_model.named_parameters() if p.requires_grad}
    ln_params_z = {n: p for n, p in zero_model.named_parameters() if p.requires_grad}
    assert len(ln_params_p) == 54 and len(ln_params_z) == 54
    for n in ln_params_p:
        assert ln_params_p[n].grad is not None and ln_params_z[n].grad is not None
        assert torch.equal(ln_params_p[n].grad, ln_params_z[n].grad), f"Gradient drift in {n}"
    assert perturbed_model.wav2vec2.masked_spec_embed.grad is None
    assert zero_model.wav2vec2.masked_spec_embed.grad is None

    # Verify two independent initializations produce bit-exact identical frozen & cloned arms
    res1 = runner.initialize_frozen_and_adapted_arms(torch.device("cpu"), local_files_only=True)
    res2 = runner.initialize_frozen_and_adapted_arms(torch.device("cpu"), local_files_only=True)
    _, a1_r1, a2_r1, _, a3_r1, _, c_r1 = res1
    _, a1_r2, a2_r2, _, a3_r2, _, c_r2 = res2
    assert c_r1 == runner.PINNED_HF_REVISION and c_r2 == runner.PINNED_HF_REVISION

    for mod in (a1_r1, a2_r1, a3_r1, a1_r2, a2_r2, a3_r2):
        assert not mod.training
        assert all(not m.training for m in mod.modules())
        embed = dict(mod.named_parameters())["wav2vec2.masked_spec_embed"]
        assert torch.count_nonzero(embed).item() == 0
        assert not embed.requires_grad

    assert len(runner._extract_adaptable_state_dict(a2_r1)) == 54
    assert sum(v.numel() for v in runner._extract_adaptable_state_dict(a2_r1).values()) == 40448
    h1_r1 = compute_model_parameter_hash(a1_r1)
    assert h1_r1 == compute_model_parameter_hash(a2_r1) == compute_model_parameter_hash(a3_r1)
    assert h1_r1 == compute_model_parameter_hash(a1_r2)

    # Verify fail-closed eval-mode guards on inference and adaptation entry points
    bad_toy = drv.TinyWav2Vec2CTC().train()
    with pytest.raises(runner.WS06IntegrityError, match="training=True mode"):
        runner.batch_transcribe(bad_toy, drv.TinyProcessor(), waveforms[:1], torch.device("cpu"))
    with pytest.raises(runner.WS06IntegrityError, match="training=True mode"):
        runner.compute_sentinel_errors(bad_toy, drv.TinyProcessor(), [], [], torch.device("cpu"))

    sub_bad_toy = drv.TinyWav2Vec2CTC().eval()
    sub_bad_toy.layer_norm.train()
    with pytest.raises(runner.WS06IntegrityError, match="submodule 'layer_norm'"):
        runner._assert_eval_mode(sub_bad_toy, "test_sub")

    bad_arm2_opt = runner.setup_suta_optimizer(bad_toy, lr=1e-4)
    bad_arm2_mgr = runner.AtomicCandidateManager(bad_toy, bad_arm2_opt, device="cpu")
    with pytest.raises(runner.WS06IntegrityError, match="Arm 2 live"):
        runner._run_arm2_window_update(
            arm2_manager=bad_arm2_mgr,
            arm2_model=bad_toy,
            arm2_optimizer=bad_arm2_opt,
            arm3_manager=bad_arm2_mgr,
            arm3_model=bad_toy,
            arm3_optimizer=bad_arm2_opt,
            adapt_inputs=None,
            audio_lengths=[80],
            win_idx=0,
            num_updates=1,
            run_id="r",
            checkpoint_dir=Path("."),
            window_audit=None,  # type: ignore[arg-type]
            repro_meta={},
        )


def test_real_wav2vec2_multiprocess_fresh_start_adapt_and_resume_parity(tmp_path: Path):
    """
    End-to-end real facebook/wav2vec2-base-960h (local_files_only=True) multi-process test:
    - Golden OS process starts cleanly (resume=False), executes real SUTA adaptation on Window 0..2,
      confirming H1 != H2 post-adaptation.
    - Process 1 starts cleanly (resume=False), adapts Window 0 & 1, stages WAL_PREPARED(1), and
      terminates via os._exit(137) at CF-08_pre_streams (pointer stays at 0).
    - Process 2 starts in a new OS process (resume=True), reloads real Wav2Vec2ForCTC cleanly, passes
      reconcile_and_recover() with independent Arm 1/Arm 2/Arm 3 hashes, rolls forward Window 1,
      executes Window 2, and matches Golden hashes/audit/stream bit-for-bit.
    """
    cache_check = Wav2Vec2Config.from_pretrained
    try:
        cache_check(runner.MODEL_ID, revision=runner.PINNED_HF_REVISION, local_files_only=True)
    except OSError as exc:
        pytest.skip(f"Local HuggingFace cache unavailable: {exc}")

    data_root = tmp_path / "dataset"
    drv.create_synthetic_dataset(data_root)

    golden_ws = tmp_path / "golden_real"
    p_gold = _run_driver_subprocess(
        data_root=data_root,
        out_dir=golden_ws / "out",
        ckpt_dir=golden_ws / "ckpt",
        initial_arm3_hash="unused_real_model",
        resume=False,
        fault_spec={"use_real_model": True, "stop_after_window": 2},
        checkpoint_interval=50,
    )
    assert p_gold.returncode == 0, f"Real Golden run failed:\nSTDOUT:{p_gold.stdout}\nSTDERR:{p_gold.stderr}"

    gold_ptr = json.loads((golden_ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))
    assert gold_ptr["completed_window_idx"] == 2
    gold_slot = torch.load(golden_ws / "ckpt" / gold_ptr["state_file"], map_location="cpu", weights_only=False)
    # Real SUTA step MUST have moved Arm 2 LayerNorm parameters away from frozen Arm 1
    assert gold_slot["arm2_model_hash"] != gold_slot["arm1_param_hash"]

    rec_ws = tmp_path / "recovered_real"
    p_crash = _run_driver_subprocess(
        data_root=data_root,
        out_dir=rec_ws / "out",
        ckpt_dir=rec_ws / "ckpt",
        initial_arm3_hash="unused_real_model",
        resume=False,
        fault_spec={"use_real_model": True, "crash_point": "CF-08_pre_streams", "crash_win": 1},
        checkpoint_interval=50,
    )
    assert p_crash.returncode == 137, f"Expected hard exit 137 on real CF-08:\nSTDERR:{p_crash.stderr}"
    crash_ptr = json.loads((rec_ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))
    crash_wal = json.loads((rec_ws / "ckpt" / runner.WAL_FILENAME).read_text(encoding="utf-8"))
    assert crash_ptr["completed_window_idx"] == 0
    assert crash_wal["wal_state"] == "PREPARED" and crash_wal["window_idx"] == 1

    # Fresh OS process reloads real facebook/wav2vec2-base-960h and recovers cleanly through window 2!
    p_res = _run_driver_subprocess(
        data_root=data_root,
        out_dir=rec_ws / "out",
        ckpt_dir=rec_ws / "ckpt",
        initial_arm3_hash="unused_real_model",
        resume=True,
        fault_spec={"use_real_model": True, "stop_after_window": 2},
        checkpoint_interval=50,
    )
    assert p_res.returncode == 0, f"Real resume run failed:\nSTDOUT:{p_res.stdout}\nSTDERR:{p_res.stderr}"

    res_ptr = json.loads((rec_ws / "ckpt" / "checkpoint_latest.json").read_text(encoding="utf-8"))
    assert res_ptr["completed_window_idx"] == 2
    res_slot = torch.load(rec_ws / "ckpt" / res_ptr["state_file"], map_location="cpu", weights_only=False)

    for hash_key in (
        "arm1_param_hash",
        "arm2_model_hash",
        "arm2_optimizer_hash",
        "arm3_model_hash",
        "arm3_optimizer_hash",
    ):
        assert res_slot[hash_key] == gold_slot[hash_key], f"Real resume mismatch on {hash_key}"

    assert runner.compute_sha256(rec_ws / "out" / "prequential_stream_records.jsonl") == runner.compute_sha256(
        golden_ws / "out" / "prequential_stream_records.jsonl"
    )
    rec_rows = _normalize_audit_prefix(rec_ws / "out" / runner.AUDIT_JSONL_FILENAME)
    gold_rows = _normalize_audit_prefix(golden_ws / "out" / runner.AUDIT_JSONL_FILENAME)
    assert len(rec_rows) == len(gold_rows) == 3
    assert rec_rows[:2] == gold_rows[:2]
    # Window 2 is the first non-promoted window evaluated in a fresh restarted OS process:
    # 23/24 fields match bit-for-bit; only process-local `live_error_cache_hit` telemetry starts False vs True.
    got2 = dict(rec_rows[2])
    exp2 = dict(gold_rows[2])
    assert got2.pop("live_error_cache_hit") is False
    assert exp2.pop("live_error_cache_hit") is True
    assert got2 == exp2


def test_output_dir_outside_git_tree_and_symlink_containment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    Validates FINDING-WS07-04:
    1. _resolve_git_provenance() continues running `git status --porcelain` (including untracked files).
    2. Output and checkpoint directories inside the Git working tree fail closed before creation.
    3. Symlinked paths resolving into (or originating inside) the Git tree also fail closed.
    4. External directories (pytest tmp_path, /kaggle/working/...) are allowed.
    """
    git_src = inspect.getsource(runner._resolve_git_provenance)
    assert '"--untracked-files=no"' not in git_src
    assert '"--porcelain"' in git_src

    # External tmp_path allowed against real repo root
    runner.validate_external_run_directories(
        output_dir=tmp_path / "external_results",
        checkpoint_dir=tmp_path / "external_checkpoints",
    )

    # Paths inside Git tree rejected cleanly
    with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
        runner.validate_external_run_directories(
            output_dir=PROJECT_ROOT / "bad_internal_results",
            checkpoint_dir=tmp_path / "external_checkpoints",
        )
    with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
        runner.validate_external_run_directories(
            output_dir=tmp_path / "external_results",
            checkpoint_dir=PROJECT_ROOT / "bad_internal_ckpt",
        )
    with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
        runner.validate_external_run_directories(
            output_dir=PROJECT_ROOT,
            checkpoint_dir=tmp_path / "external_checkpoints",
        )

    # Synthetic symlink containment checks (real symlink if permitted on OS, plus realpath containment test)
    fake_repo = tmp_path / "repo_tree"
    fake_repo.mkdir()
    outside = tmp_path / "outside_dir"
    outside.mkdir()

    # Case 1: Path via lexical location outside repo that realpath-resolves into repo
    link_to_repo = tmp_path / "link_to_repo"
    real_symlink_ok = False
    try:
        os.symlink(str(fake_repo / "sub_out"), str(link_to_repo), target_is_directory=True)
        real_symlink_ok = True
    except OSError:
        real_symlink_ok = False

    if real_symlink_ok:
        with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
            runner.validate_external_run_directories(
                output_dir=link_to_repo,
                checkpoint_dir=outside / "ckpt",
                repo_root=fake_repo,
            )
    else:
        orig_realpath = os.path.realpath

        def mocked_realpath(p: Any) -> str:
            if Path(str(p)).name == "link_to_repo":
                return str(fake_repo / "sub_out")
            return orig_realpath(p)

        monkeypatch.setattr(os.path, "realpath", mocked_realpath)
        with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
            runner.validate_external_run_directories(
                output_dir=tmp_path / "link_to_repo",
                checkpoint_dir=outside / "ckpt",
                repo_root=fake_repo,
            )
        monkeypatch.undo()

    # Case 2: Path via lexical location inside repo that symlink-resolves outside repo must STILL fail closed
    inside_link = fake_repo / "inside_link_out"
    assert runner._is_path_inside_root(inside_link, fake_repo)
    with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
        runner.validate_external_run_directories(
            output_dir=inside_link,
            checkpoint_dir=outside / "ckpt",
            repo_root=fake_repo,
        )

    # End-to-end: run_cohort3_benchmark fails closed BEFORE creating directories inside PROJECT_ROOT
    forbidden_out = PROJECT_ROOT / "ws07_forbidden_output_dir_test"
    forbidden_ckpt = PROJECT_ROOT / "ws07_forbidden_ckpt_dir_test"
    assert not forbidden_out.exists() and not forbidden_ckpt.exists()
    with pytest.raises(runner.WS06IntegrityError, match="outside the Git working tree"):
        runner.run_cohort3_benchmark(
            manifest_path=tmp_path / "missing_manifest.json",
            ledger_path=tmp_path / "missing_ledger.csv",
            audio_dir=tmp_path,
            output_dir=forbidden_out,
            checkpoint_dir=forbidden_ckpt,
            resume=False,
        )
    assert not forbidden_out.exists() and not forbidden_ckpt.exists()
