"""说话人声纹（speakers）与转写自动具名测试。

覆盖：
  1. 测试环境完全隔离（monkeypatch + tmp_path，零全局环境变量污染、零外部模型目录触碰）
  2. 模型目录任务隔离（task=sv）、Kaldi 80 维 Fbank 与 mlx_audio 数值一致性、CAM++ ONNX 离线推理
  3. 声纹档案生命周期（0700 目录 / 0600 文件、零原声留存、时长加权球面质心、--segment 切窗）
  4. 防污染阈值拦截（low_similarity_rejected）与 --force 强制合入、按 sample_id 或默认最新一条 rollback 回滚
  5. 路径穿越与非法名称拦截、--from-vector 维度与有限浮点严格校验、阈值区间校验、未舍入阈值比较与并列保守拒识
  6. HTTP /api/speakers 原始声纹向量脱敏与本机来源（Origin / CORS）访问收敛
  7. vox transcribe --diarize --identify 向后兼容契约、缓存重匹配与合成双人音频 CLI 端到端实测

运行：.venv/bin/pytest tests/test_speakers.py
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_speech_like_wav(path: Path, freq_hz: float, duration_sec: float = 3.2, sr: int = 16000) -> Path:
    """生成带谐波与包络调制的合成测试音频（确定性、无任何真人录音）。"""
    t = np.arange(int(sr * duration_sec), dtype=np.float32) / float(sr)
    env = 0.65 + 0.35 * np.sin(2.0 * np.pi * 3.5 * t)
    sig = env * (
        0.55 * np.sin(2.0 * np.pi * freq_hz * t)
        + 0.25 * np.sin(2.0 * np.pi * freq_hz * 2.0 * t + 0.3)
        + 0.15 * np.sin(2.0 * np.pi * freq_hz * 3.0 * t + 0.7)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), (sig * 0.35).astype(np.float32), sr)
    return path


class _DeterministicSVEngine:
    """离线单元测试用的确定性 192 维声纹引擎：按音频主导基频映射到球面正交基底。"""

    def is_loaded(self) -> bool:
        return True

    def is_ready(self) -> bool:
        return True

    def embed(self, wav_16k: np.ndarray) -> np.ndarray:
        x = np.asarray(wav_16k, dtype=np.float32).reshape(-1)
        n = min(x.size, 16000 * 4)
        spec = np.abs(np.fft.rfft(x[:n]))
        freqs = np.fft.rfftfreq(n, d=1.0 / 16000.0)
        band = (freqs >= 80.0) & (freqs <= 1200.0)
        dom = float(freqs[band][int(np.argmax(spec[band]))]) if np.any(band) else 200.0
        vec = np.zeros(192, dtype=np.float32)
        bucket = int(round(dom / 90.0)) % 32
        base = bucket * 6
        offset = (dom - bucket * 90.0) / 90.0
        vec[base] = 1.0
        vec[base + 1] = 0.2 * float(np.cos(offset * np.pi))
        vec[base + 2] = 0.2 * float(np.sin(offset * np.pi))
        return vec / float(np.linalg.norm(vec))


def _stage_readonly_model(model_spec: dict | None, dst_models_root: Path) -> bool:
    """将本机已缓存的单个模型文件以只读软链挂载到当前测试的临时 models 目录，绝不把 VOX_MODELS 指向外部目录。"""
    if not model_spec or not model_spec.get("repo"):
        return False
    repo = model_spec["repo"]
    src_dir = Path.home() / ".vox" / "models" / repo
    if not src_dir.is_dir():
        return False
    files = model_spec.get("files")
    has_complete = (src_dir / ".vox-complete").is_file()
    has_partial = bool(files) and (src_dir / ".vox-complete-files.json").is_file()
    if not (has_complete or has_partial):
        return False
    if files and not all((src_dir / f).is_file() for f in files):
        return False

    dst_dir = dst_models_root / repo
    for item in src_dir.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(src_dir)
        target = dst_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            continue
        if item.name.startswith(".vox-"):
            shutil.copy2(item, target)
        else:
            target.symlink_to(item.resolve())
    return True


@pytest.fixture(autouse=True)
def isolated_vox_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """每个测试用例独占临时 VOX_HOME / VOX_MODELS / VOX_CONFIG / VOX_CACHE，结束后由 monkeypatch 自动完整还原。"""
    home = tmp_path / "vox_home"
    cfg = tmp_path / "vox_cfg"
    models = home / "models"
    cache = home / "cache"
    for d in (home, cfg, models, cache):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("VOX_HOME", str(home))
    monkeypatch.setenv("VOX_CONFIG", str(cfg))
    monkeypatch.setenv("VOX_MODELS", str(models))
    monkeypatch.setenv("VOX_CACHE", str(cache))
    monkeypatch.setenv("VOX_NO_SERVER", "1")
    monkeypatch.delenv("VOX_URL", raising=False)
    monkeypatch.delenv("VOX_SV_MODEL_ID", raising=False)

    from vox import catalog, clones, credentials, engines, fetch, hub, paths, speakers, stt
    from vox.providers import base as provider_base

    monkeypatch.setattr(paths, "HOME", home)
    monkeypatch.setattr(paths, "MODELS", models)
    monkeypatch.setattr(paths, "CACHE", cache)
    monkeypatch.setattr(paths, "CONFIG", cfg)
    monkeypatch.setattr(paths, "CLIPS", home / "clips")
    monkeypatch.setattr(paths, "TRANSCRIPTS", home / "transcripts")
    monkeypatch.setattr(paths, "SAMPLES", home / "samples")
    monkeypatch.setattr(paths, "HISTORY", home / "history.json")
    monkeypatch.setattr(paths, "PRESETS", home / "presets.json")
    monkeypatch.setattr(paths, "MY_VOICES", home / "my_voices.json")
    monkeypatch.setattr(paths, "CLONES", home / "clones")
    monkeypatch.setattr(paths, "SPEAKERS", home / "speakers")
    monkeypatch.setattr(paths, "SETTINGS", home / "settings.json")
    monkeypatch.setattr(paths, "MY_MODELS", home / "models.json")
    monkeypatch.setattr(paths, "CUSTOM_PROVIDERS", home / "providers.json")
    monkeypatch.setattr(paths, "SERVER_FILE", home / "server.json")
    monkeypatch.setattr(paths, "DISCOVERED", cache / "discovered")
    monkeypatch.setattr(paths, "VOICE_LISTS", cache / "voices")
    monkeypatch.setattr(paths, "REGISTRY_UPDATE", cache / "registry.json")
    monkeypatch.setattr(paths, "KOKORO_VOICES", cache / "kokoro-voices.json")
    monkeypatch.setattr(paths, "CREDENTIALS", cfg / "credentials.json")

    monkeypatch.setattr(fetch, "ROOT", models)
    monkeypatch.setattr(credentials, "PATH", cfg / "credentials.json")
    monkeypatch.setattr(catalog, "UPDATED", cache / "registry.json")
    monkeypatch.setattr(catalog, "DISCOVERED", cache / "discovered")
    monkeypatch.setattr(catalog, "PREFS", home / "models.json")
    monkeypatch.setattr(hub, "HOME", home)
    monkeypatch.setattr(hub, "CLIPS", home / "clips")
    monkeypatch.setattr(hub, "SAMPLES", home / "samples")
    monkeypatch.setattr(hub, "HIST", home / "history.json")
    monkeypatch.setattr(hub, "PRESETS", home / "presets.json")
    monkeypatch.setattr(hub, "SETTINGS", home / "settings.json")
    monkeypatch.setattr(hub, "MPREFS", home / "models.json")
    monkeypatch.setattr(clones, "DIR", home / "clones")
    monkeypatch.setattr(speakers, "DIR", home / "speakers")
    monkeypatch.setattr(stt, "DIR", home / "transcripts")
    monkeypatch.setattr(provider_base, "CACHE", cache / "voices")

    yield SimpleNamespace(home=home, cfg=cfg, models=models, cache=cache, tmp=tmp_path)
    engines.unload("local/campplus")


@pytest.fixture
def fake_sv(monkeypatch: pytest.MonkeyPatch):
    from vox import engines, speakers

    orig_get = engines.get
    fake_spec = {"id": "local/campplus", "task": "sv", "dim": 192, "engine": "onnx-sv"}
    fake_eng = _DeterministicSVEngine()
    monkeypatch.setattr(speakers, "_sv_model", lambda mid=None: fake_spec)
    monkeypatch.setattr(engines, "get", lambda m: fake_eng if m["id"] == "local/campplus" else orig_get(m))
    return fake_eng


# ---------- 1. 环境隔离、模型任务隔离与特征提取 ----------
def test_no_global_vox_models_pollution(isolated_vox_env):
    from vox import catalog, fetch, hub, paths

    default_real_models = (Path.home() / ".vox" / "models").resolve()
    assert paths.MODELS.resolve() == isolated_vox_env.models.resolve()
    assert fetch.ROOT.resolve() == isolated_vox_env.models.resolve()
    assert paths.MODELS.resolve() != default_real_models

    # 模拟外部预置模型目录与隔离目录同名模型的删除操作互不干扰
    ext_canary = isolated_vox_env.tmp / "external_models" / "mlx-community" / "Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit"
    ext_canary.mkdir(parents=True, exist_ok=True)
    (ext_canary / "model.safetensors").write_bytes(b"canary")
    (ext_canary / ".vox-complete").write_text("{}")

    m = catalog.find_model("local/qwen3-design")
    local_d = fetch.local_dir(m["repo"])
    local_d.mkdir(parents=True, exist_ok=True)
    (local_d / "model.safetensors").write_bytes(b"isolated")
    (local_d / ".vox-complete").write_text("{}")

    hub.remove_model(m["id"], delete_files=True)
    assert not local_d.exists()
    assert (ext_canary / "model.safetensors").read_bytes() == b"canary"


def test_sv_model_catalog_isolation():
    from vox import catalog, hub, stt

    m = catalog.find_model("campplus")
    assert m is not None
    assert m["id"] == "local/campplus"
    assert m["task"] == "sv"
    assert m["dim"] == 192
    assert not m["caps"].get("voices")
    with pytest.raises(hub.VoxError):
        hub.normalize({"model": "local/campplus", "input": "你好"})
    with pytest.raises(hub.VoxError):
        stt.normalize({"model": "local/campplus"})


def test_kaldi_fbank_matches_mlx_audio_dsp():
    import mlx.core as mx
    from mlx_audio.dsp import compute_fbank_kaldi
    from vox import engines

    rng = np.random.default_rng(42)
    wav = (0.2 * np.sin(2 * np.pi * 210 * np.arange(16000 * 2) / 16000.0) + 0.02 * rng.standard_normal(32000)).astype(np.float32)
    np_fbank = engines.kaldi_fbank_80(wav, sample_rate=16000, cmn=True)
    mlx_raw = np.asarray(
        compute_fbank_kaldi(
            mx.array(wav),
            sample_rate=16000,
            win_len=400,
            win_inc=160,
            num_mels=80,
            win_type="povey",
            preemphasis=0.97,
            dither=0.0,
            snip_edges=True,
            low_freq=20.0,
            high_freq=0.0,
        ),
        dtype=np.float32,
    )
    mlx_cmn = mlx_raw - mlx_raw.mean(axis=0, keepdims=True)
    assert np_fbank.shape == mlx_cmn.shape
    assert np_fbank.shape[1] == 80
    cos = float(np.sum(np_fbank * mlx_cmn) / (np.linalg.norm(np_fbank) * np.linalg.norm(mlx_cmn)))
    assert cos > 0.999999
    assert float(np.mean(np.abs(np_fbank - mlx_cmn))) < 5e-4
    assert float(np.max(np.abs(np_fbank - mlx_cmn))) < 2e-3


def test_campplus_onnx_offline_inference(isolated_vox_env):
    from vox import catalog, engines

    m = catalog.find_model("local/campplus")
    if not _stage_readonly_model(m, isolated_vox_env.models):
        pytest.skip("local/campplus 模型文件未缓存")
    eng = engines.get(m)
    assert eng.is_ready()
    wav_p = _make_speech_like_wav(isolated_vox_env.tmp / "probe_sv.wav", 180.0, duration_sec=3.0)
    wav, _ = sf.read(str(wav_p), dtype="float32")
    v1 = eng.embed(wav)
    t0 = time.perf_counter()
    v2 = eng.embed(wav)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert v1.shape == (192,)
    assert float(np.linalg.norm(v1)) == pytest.approx(1.0, abs=1e-5)
    assert float(np.dot(v1, v2)) == pytest.approx(1.0, abs=1e-6)
    assert elapsed_ms < 250.0


# ---------- 2. 声纹生命周期、防污染与回滚 ----------
def test_permissions_zero_audio_and_crud(isolated_vox_env, fake_sv):
    from vox import paths, speakers

    wav_a1 = _make_speech_like_wav(isolated_vox_env.tmp / "u_a1.wav", 180.0, duration_sec=3.0)
    wav_a2 = _make_speech_like_wav(isolated_vox_env.tmp / "u_a2.wav", 192.0, duration_sec=6.0)
    wav_b1 = _make_speech_like_wav(isolated_vox_env.tmp / "u_b1.wav", 540.0, duration_sec=4.0)

    added = speakers.add_speaker("Alice", wav_a1)
    assert added["name"] == "Alice"
    assert added["id"] == "alice"
    assert added["sample_count"] == 1

    assert stat.S_IMODE(paths.SPEAKERS.stat().st_mode) == 0o700
    assert stat.S_IMODE((paths.SPEAKERS / "alice.json").stat().st_mode) == 0o600
    stored_exts = {p.suffix.lower() for p in paths.SPEAKERS.rglob("*") if p.is_file()}
    assert stored_exts == {".json"}

    with pytest.raises(speakers.SpeakerError) as exc_info:
        speakers.add_speaker("Alice", wav_a2)
    assert exc_info.value.code == "speaker_exists"

    prof_before = speakers.show_speaker("Alice")
    c1 = np.asarray(prof_before["centroid"], dtype=np.float32)
    first_sid = prof_before["samples"][0]["sample_id"]

    enr = speakers.enroll_speaker("Alice", wav_a2)
    assert enr["sample_count"] == 2
    assert enr["similarity_to_prior"] > 0.95
    prof_after = speakers.show_speaker("alice")
    v1 = np.asarray(prof_after["samples"][0]["vector"], dtype=np.float64)
    v2 = np.asarray(prof_after["samples"][1]["vector"], dtype=np.float64)
    w1 = min(max(prof_after["samples"][0]["duration_sec"], 0.5), 15.0)
    w2 = min(max(prof_after["samples"][1]["duration_sec"], 0.5), 15.0)
    expected_c = (w1 * v1 + w2 * v2) / np.linalg.norm(w1 * v1 + w2 * v2)
    actual_c = np.asarray(prof_after["centroid"], dtype=np.float64)
    assert float(np.dot(expected_c, actual_c)) > 0.999999

    with pytest.raises(speakers.SpeakerError) as bad_ctx:
        speakers.enroll_speaker("Alice", wav_b1)
    assert bad_ctx.value.code == "low_similarity_rejected"
    assert speakers.show_speaker("Alice")["sample_count"] == 2

    forced = speakers.enroll_speaker("Alice", wav_b1, force=True)
    assert forced["forced"] is True
    assert forced["sample_count"] == 3

    rb1 = speakers.rollback_speaker("Alice", sample_id=forced["enrolled_sample_id"])
    assert rb1["sample_count"] == 2
    restored_c = np.asarray(speakers.show_speaker("Alice")["centroid"], dtype=np.float64)
    assert float(np.dot(expected_c, restored_c)) > 0.999999

    rb2 = speakers.rollback_speaker("Alice")
    assert rb2["sample_count"] == 1
    c_back = np.asarray(speakers.show_speaker("Alice")["centroid"], dtype=np.float32)
    assert float(np.dot(c1, c_back)) > 0.999999
    assert speakers.show_speaker("Alice")["samples"][0]["sample_id"] == first_sid

    with pytest.raises(speakers.SpeakerError) as last_ctx:
        speakers.rollback_speaker("Alice")
    assert last_ctx.value.code == "cannot_rollback_last_sample"

    rm = speakers.remove_speaker("Alice")
    assert rm["deleted"] is True
    assert speakers.list_speakers() == []


def test_segment_slicing_and_from_vector_zero_audio_workflow(isolated_vox_env, fake_sv):
    from vox import speakers

    wav_a1 = _make_speech_like_wav(isolated_vox_env.tmp / "s_a1.wav", 180.0, duration_sec=3.0)
    wav_b1 = _make_speech_like_wav(isolated_vox_env.tmp / "s_b1.wav", 540.0, duration_sec=4.0)
    wa, _ = sf.read(str(wav_a1), dtype="float32")
    wb, _ = sf.read(str(wav_b1), dtype="float32")
    combo = isolated_vox_env.tmp / "combo_ab.wav"
    sf.write(str(combo), np.concatenate([wa, wb]), 16000)

    speakers.add_speaker("SpeakerA", combo, segments=["0.2:2.8"])
    export_json = isolated_vox_env.tmp / "exported_candidates.json"
    segs = [
        {"start": 0.0, "end": 3.0, "speaker": "S01", "text": "第一段"},
        {"start": 3.1, "end": 6.9, "speaker": "S02", "text": "第二段"},
    ]
    idents = speakers.identify_audio(combo, segs, threshold=0.65, export_path=export_json)
    assert idents["S01"]["matched"] is True
    assert idents["S01"]["name"] == "SpeakerA"
    assert idents["S02"]["matched"] is False
    assert idents["S02"]["name"] is None
    assert stat.S_IMODE(export_json.stat().st_mode) == 0o600

    combo.unlink()
    assert not combo.exists()

    with pytest.raises(speakers.SpeakerError) as amb:
        speakers.add_speaker("SpeakerB", from_vector=export_json)
    assert amb.value.code == "ambiguous_speaker_vector"

    speakers.add_speaker("SpeakerB", from_vector=export_json, speaker_label="S02")
    enr_b = speakers.enroll_speaker("SpeakerB", from_vector=export_json, speaker_label="S02")
    assert enr_b["sample_count"] == 2
    prof_b = speakers.show_speaker("SpeakerB")
    ref_b = speakers.extract_from_audio(wav_b1)["vector"]
    assert speakers.cosine_similarity(prof_b["centroid"], ref_b) > 0.95


# ---------- 3. 五项安全与边界回归单测 ----------
def test_reject_path_traversal_and_never_misdelete_existing_profile(isolated_vox_env, fake_sv):
    from vox import paths, speakers

    wav = _make_speech_like_wav(isolated_vox_env.tmp / "demo.wav", 180.0, duration_sec=3.0)
    speakers.add_speaker("Demo", wav)
    assert (paths.SPEAKERS / "demo.json").is_file()

    bad_names = [
        "../Demo",
        "..\\Demo",
        "./Demo",
        "Demo/..",
        "a/b",
        "a\\b",
        "..",
        ".",
        ".Demo",
        "Demo\x00",
        "speaker:../Demo",
        "~/Demo",
        "C:Demo",
        "",
        "   ",
    ]
    for bad in bad_names:
        for fn in (
            lambda b=bad: speakers.remove_speaker(b),
            lambda b=bad: speakers.show_speaker(b),
            lambda b=bad: speakers.rollback_speaker(b),
            lambda b=bad: speakers.enroll_speaker(b, wav),
            lambda b=bad: speakers.add_speaker(b, wav),
        ):
            with pytest.raises(speakers.SpeakerError) as ctx:
                fn()
            assert ctx.value.code == "invalid_name", f"输入 {bad!r} 未返回 invalid_name"

    # 带标点的非穿越名称也不得静默清洗后误匹配已有 Demo
    with pytest.raises(speakers.SpeakerError) as nf:
        speakers.remove_speaker("Demo!")
    assert nf.value.code == "speaker_not_found"

    # CLI 实跑 vox speakers rm ../Demo 须返回退出码 1，且 Demo 档案完好无损
    proc = subprocess.run(
        [sys.executable, "-m", "vox.cli", "speakers", "rm", "../Demo", "--json"],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    err_out = json.loads(proc.stdout)
    assert err_out["ok"] is False
    assert err_out["error"]["code"] == "invalid_name"
    assert (paths.SPEAKERS / "demo.json").is_file()
    assert speakers.show_speaker("Demo")["name"] == "Demo"


def test_from_vector_strict_dimension_and_value_validation(isolated_vox_env, fake_sv):
    from vox import paths, speakers

    valid_192 = [1.0] + [0.0] * 191
    invalid_cases: list[tuple[str, str, set[str]]] = [
        ("short_2d.json", json.dumps({"vector": [1.0, 0.0]}), {"dimension_mismatch"}),
        ("self_256d.json", json.dumps({"dim": 256, "vector": [0.1] * 256}), {"dimension_mismatch"}),
        ("unlabeled_256d.json", json.dumps({"vector": [0.1] * 256}), {"dimension_mismatch"}),
        ("bad_declared_dim.json", json.dumps({"dim": 256, "vector": valid_192}), {"dimension_mismatch"}),
        ("multi_short.json", json.dumps({"speakers": {"S01": {"speech_sec": 2.5, "vector": [1.0, 0.0]}}}), {"dimension_mismatch"}),
        ("multi_256d.json", json.dumps({"dim": 256, "speakers": {"S01": {"speech_sec": 2.5, "dim": 256, "vector": [0.1] * 256}}}), {"dimension_mismatch"}),
        ("nan_vec.json", '{"vector": [NaN, ' + ", ".join(["0.1"] * 191) + "]}", {"invalid_vector"}),
        ("inf_vec.json", '{"vector": [Infinity, ' + ", ".join(["0.1"] * 191) + "]}", {"invalid_vector"}),
        ("zero_vec.json", json.dumps({"vector": [0.0] * 192}), {"invalid_vector"}),
        ("bool_vec.json", json.dumps({"vector": [True] + [0.1] * 191}), {"invalid_vector"}),
        ("str_vec.json", json.dumps({"vector": ["0.1"] * 192}), {"invalid_vector"}),
        ("wrong_task_model.json", json.dumps({"model": "local/qwen3", "vector": valid_192}), {"invalid_model_task"}),
        ("unknown_sv_model.json", json.dumps({"model": "local/nonexistent-sv", "vector": valid_192}), {"unknown_model"}),
    ]

    for fname, raw_json, expected_codes in invalid_cases:
        vf = isolated_vox_env.tmp / fname
        vf.write_text(raw_json, encoding="utf-8")
        with pytest.raises(speakers.SpeakerError) as ctx:
            speakers.add_speaker("BadVecUser", from_vector=vf)
        assert ctx.value.code in expected_codes, f"{fname} 期望 {expected_codes}，实际 {ctx.value.code}"

    # 确认没有任何脏档案落盘
    assert speakers.list_speakers() == []
    assert not paths.SPEAKERS.exists() or list(paths.SPEAKERS.glob("*.json")) == []

    # 同样验证对已注册说话人执行 enroll --from-vector 也会严格拦截错误维度
    ok_vf = isolated_vox_env.tmp / "ok_192.json"
    ok_vf.write_text(json.dumps({"vector": valid_192, "duration_sec": 3.0}), encoding="utf-8")
    speakers.add_speaker("ValidUser", from_vector=ok_vf)

    bad_vf = isolated_vox_env.tmp / "short_enroll.json"
    bad_vf.write_text(json.dumps({"vector": [1.0, 0.0]}), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "vox.cli", "speakers", "enroll", "ValidUser", "--from-vector", str(bad_vf), "--json"],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["error"]["code"] == "dimension_mismatch"
    assert speakers.show_speaker("ValidUser")["sample_count"] == 1


def test_http_speakers_redacts_vectors_and_restricts_cors(isolated_vox_env, fake_sv):
    from vox import server, speakers

    wav1 = _make_speech_like_wav(isolated_vox_env.tmp / "h1.wav", 180.0, duration_sec=3.0)
    wav2 = _make_speech_like_wav(isolated_vox_env.tmp / "h2.wav", 190.0, duration_sec=4.0)
    speakers.add_speaker("Demo", wav1)
    speakers.enroll_speaker("Demo", wav2)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"

    def request(method: str, path: str, headers: dict[str, str] | None = None, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = dict(headers or {})
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers.items()), (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as err:
            raw = err.read()
            return err.code, dict(err.headers.items()), (json.loads(raw) if raw else None)

    try:
        # 1. GET /api/speakers/<id> 不返回 centroid 与样本 vector，且无通配 CORS *
        code, hdrs, detail = request("GET", "/api/speakers/demo")
        assert code == 200
        assert detail["id"] == "demo"
        assert detail["name"] == "Demo"
        assert detail["sample_count"] == 2
        assert "centroid" not in detail
        assert len(detail["samples"]) == 2
        assert all("vector" not in s and "sample_id" in s for s in detail["samples"])
        assert hdrs.get("Access-Control-Allow-Origin") is None

        # 2. 本机 Origin（127.0.0.1 / localhost）精确回显，不发 *
        code, hdrs, lst = request("GET", "/api/speakers", headers={"Origin": f"http://localhost:{port}"})
        assert code == 200
        assert len(lst) == 1 and "centroid" not in lst[0]
        assert hdrs.get("Access-Control-Allow-Origin") == f"http://localhost:{port}"

        # 3. 跨站网页 Origin（外部域名及 null）一律 403 拒绝，不执行删除、不带 CORS 放行头
        for evil_origin in ("https://evil.example", "null"):
            c_get, h_get, _ = request("GET", "/api/speakers/demo", headers={"Origin": evil_origin})
            assert c_get == 403
            assert h_get.get("Access-Control-Allow-Origin") is None

            c_opt, h_opt, _ = request("OPTIONS", "/api/speakers/delete", headers={"Origin": evil_origin})
            assert c_opt == 403
            assert h_opt.get("Access-Control-Allow-Origin") is None

            c_del, h_del, _ = request("POST", "/api/speakers/delete", headers={"Origin": evil_origin}, body={"name": "Demo"})
            assert c_del == 403
            assert h_del.get("Access-Control-Allow-Origin") is None

        assert speakers.show_speaker("Demo")["sample_count"] == 2

        # 4. 编码路径穿越请求返回 400 且不误删
        c_trav, h_trav, _ = request("GET", "/api/speakers/..%2FDemo")
        assert c_trav == 400
        assert h_trav.get("Access-Control-Allow-Origin") is None

        # 5. 非声纹接口保持原有 CORS * 零回归
        c_st, h_st, _ = request("GET", "/api/status")
        assert c_st == 200
        assert h_st.get("Access-Control-Allow-Origin") == "*"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_threshold_validation_unrounded_comparison_and_tie_rejection(isolated_vox_env, fake_sv):
    from vox import speakers, stt

    wav_a = _make_speech_like_wav(isolated_vox_env.tmp / "thr_a.wav", 180.0, duration_sec=3.0)
    wav_b = _make_speech_like_wav(isolated_vox_env.tmp / "thr_b.wav", 540.0, duration_sec=3.0)
    speakers.add_speaker("Alice", wav_a)

    # 1. NaN / Inf / 越界阈值均须抛 invalid_threshold，防止 NaN 绕过防污染检查
    for bad_thr in (float("nan"), float("inf"), float("-inf"), -0.01, 1.01, True, "not-a-number"):
        with pytest.raises(speakers.SpeakerError) as e1:
            speakers.enroll_speaker("Alice", wav_b, min_similarity=bad_thr)  # type: ignore[arg-type]
        assert e1.value.code == "invalid_threshold"

        with pytest.raises(speakers.SpeakerError) as e2:
            speakers.identify_audio(wav_a, threshold=bad_thr)  # type: ignore[arg-type]
        assert e2.value.code == "invalid_threshold"

        with pytest.raises(stt.VoxError):
            stt._speaker_opts({"identify": True, "identify_threshold": bad_thr})

    assert speakers.show_speaker("Alice")["sample_count"] == 1

    # 2. 未舍入浮点相似度比较：原始相似度 0.64996（四舍五入后显示 0.65）低于阈值 0.65 时必须判 matched=False
    speakers.remove_speaker("Alice")
    q_vec = speakers.extract_from_audio(wav_a)["vector"].astype(np.float64)
    q_vec /= np.linalg.norm(q_vec)
    basis = np.zeros(192, dtype=np.float64)
    basis[100] = 1.0
    perp = basis - np.dot(basis, q_vec) * q_vec
    perp /= np.linalg.norm(perp)

    raw_sim = 0.64996
    near_vec = (raw_sim * q_vec + np.sqrt(1.0 - raw_sim * raw_sim) * perp).astype(np.float64)
    near_vf = isolated_vox_env.tmp / "near_thr.json"
    near_vf.write_text(json.dumps({"vector": near_vec.tolist(), "duration_sec": 3.0}), encoding="utf-8")
    speakers.add_speaker("Borderline", from_vector=near_vf)

    res_near = speakers.identify_audio(wav_a, threshold=0.65)
    assert res_near["S01"]["top_candidates"][0]["score"] == 0.65
    assert res_near["S01"]["matched"] is False
    assert res_near["S01"]["name"] is None
    speakers.remove_speaker("Borderline")

    # 3. Top-2 得分并列（差值 < 1e-6）时保守判 matched=False，不硬猜具名
    tie_vf = isolated_vox_env.tmp / "tie.json"
    tie_vf.write_text(json.dumps({"vector": q_vec.tolist(), "duration_sec": 3.0}), encoding="utf-8")
    speakers.add_speaker("TwinA", from_vector=tie_vf)
    speakers.add_speaker("TwinB", from_vector=tie_vf)

    res_tie = speakers.identify_audio(wav_a, threshold=0.65)
    assert len(res_tie["S01"]["top_candidates"]) == 2
    assert res_tie["S01"]["top_candidates"][0]["score"] >= 0.99
    assert res_tie["S01"]["matched"] is False
    assert res_tie["S01"]["name"] is None
    assert res_tie["S01"]["speaker_id"] is None


# ---------- 4. 转写集成与合成音频端到端测试 ----------
def test_backwards_compatibility_and_live_cache_reidentify(isolated_vox_env, monkeypatch: pytest.MonkeyPatch, fake_sv):
    from vox import hub, speakers, stt

    wa, _ = sf.read(str(_make_speech_like_wav(isolated_vox_env.tmp / "tx_a.wav", 180.0, 3.0)), dtype="float32")
    wb, _ = sf.read(str(_make_speech_like_wav(isolated_vox_env.tmp / "tx_b.wav", 540.0, 3.0)), dtype="float32")
    dialog_wav = isolated_vox_env.tmp / "tx_dialog.wav"
    sf.write(str(dialog_wav), np.concatenate([wa, wb]), 16000)
    speakers.add_speaker("林远", isolated_vox_env.tmp / "tx_a.wav")

    class FakeDiarizeSTT:
        def transcribe(self, wav, language=None, prompt=None, hotwords=None, duration=None):
            return {
                "text": "下午开始联调。\n好的我准备环境。",
                "language": "zh",
                "segments": [
                    {"start": 0.0, "end": 2.9, "text": "下午开始联调。", "speaker": "S01"},
                    {"start": 3.1, "end": 5.9, "text": "好的我准备环境。", "speaker": "S02"},
                ],
            }

    monkeypatch.setattr(hub, "_engine", lambda m: FakeDiarizeSTT())

    plain = stt.transcribe(dialog_wav, {"model": "moss", "diarize": True, "cache": False}, source="test")
    assert "speaker_identities" not in plain
    assert stt.render(plain, "txt") == "[S01] 下午开始联调。\n[S02] 好的我准备环境。\n"

    vec_file = isolated_vox_env.tmp / "tx_vectors.json"
    identified = stt.transcribe(
        dialog_wav,
        {"model": "moss", "diarize": True, "identify": True, "identify_threshold": 0.65, "export_speaker_vectors": str(vec_file)},
        source="test",
    )
    assert identified.get("cached") is True
    assert [s["speaker"] for s in identified["segments"]] == ["S01", "S02"]
    spks = identified["speaker_identities"]
    assert spks["S01"]["matched"] is True
    assert spks["S01"]["name"] == "林远"
    assert spks["S02"]["matched"] is False
    assert spks["S02"]["name"] is None
    assert stt.render(identified, "txt") == "[林远] 下午开始联调。\n[S02] 好的我准备环境。\n"
    assert stat.S_IMODE(vec_file.stat().st_mode) == 0o600

    speakers.enroll_speaker("苏晴", from_vector=vec_file, speaker_label="S02", create=True)
    identified_both = stt.transcribe(dialog_wav, {"model": "moss", "diarize": True, "identify": True}, source="test")
    assert identified_both["speaker_identities"]["S02"]["matched"] is True
    assert identified_both["speaker_identities"]["S02"]["name"] == "苏晴"
    assert stt.render(identified_both, "txt") == "[林远] 下午开始联调。\n[苏晴] 好的我准备环境。\n"


def test_real_campplus_cli_and_diarize_identify_e2e(isolated_vox_env):
    """使用纯合成双人中文语音 + 真实 CAM++ ONNX（在隔离的 tmp_path 模型软链目录内）执行 CLI 端到端验证。"""
    from vox import catalog

    m_sv = catalog.find_model("local/campplus")
    if not _stage_readonly_model(m_sv, isolated_vox_env.models):
        pytest.skip("local/campplus 未下载，跳过真实声纹端到端测试")
    if not Path("/usr/bin/say").is_file() or not shutil.which("ffmpeg"):
        pytest.skip("缺少 macOS say 或 ffmpeg，跳过合成语音测试")

    e2e_dir = isolated_vox_env.tmp / "e2e"
    e2e_dir.mkdir(parents=True, exist_ok=True)
    cli_env = os.environ.copy()
    vox_cmd = [sys.executable, "-m", "vox.cli"]

    def cli(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*vox_cmd, *args], env=cli_env, check=check, capture_output=True, text=True)

    a1, a2 = e2e_dir / "a1.wav", e2e_dir / "a2.wav"
    b1, b2 = e2e_dir / "b1.wav", e2e_dir / "b2.wav"
    for out_f, voice, line in (
        (a1, "Eddy (中文（中国大陆）)", "第一阶段的核心功能已经全部开发完成，下午开始集成测试。"),
        (a2, "Eddy (中文（中国大陆）)", "下周三之前我们会把完整的性能评估报告提交归档。"),
        (b1, "Meijia", "收到，我这边同步准备好压测环境和回归验证清单。"),
        (b2, "Meijia", "如果联调过程发现边界异常，我们第一时间同步修复。"),
    ):
        raw = out_f.with_suffix(".aiff")
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(raw), line], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-ac", "1", "-ar", "24000", str(out_f)], check=True)

    r_add = json.loads(cli("speakers", "add", "林远", str(a1), "--json").stdout)
    assert r_add["name"] == "林远"
    assert r_add["sample_count"] == 1

    r_enr_ok = json.loads(cli("speakers", "enroll", "林远", str(a2), "--json").stdout)
    assert r_enr_ok["sample_count"] == 2
    assert r_enr_ok["similarity_to_prior"] >= 0.60

    proc_bad = cli("speakers", "enroll", "林远", str(b1), "--json", check=False)
    assert proc_bad.returncode != 0
    err_payload = json.loads(proc_bad.stdout)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "low_similarity_rejected"
    assert err_payload["error"]["similarity"] < 0.45

    r_forced = json.loads(cli("speakers", "enroll", "林远", str(b1), "--force", "--json").stdout)
    assert r_forced["sample_count"] == 3
    r_rb = json.loads(cli("speakers", "rollback", "林远", "--sample-id", r_forced["enrolled_sample_id"], "--json").stdout)
    assert r_rb["sample_count"] == 2

    m_moss = catalog.find_model("local/moss-diarize")
    if _stage_readonly_model(m_moss, isolated_vox_env.models):
        pause = e2e_dir / "pause.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.6", str(pause)], check=True)
        concat_txt = e2e_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p}'" for p in (a2, pause, b1, pause, a1, pause, b2)) + "\n")
        dialog = e2e_dir / "dialog.m4a"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:a", "aac", str(dialog)], check=True)

        vec_json = e2e_dir / "dialog_vectors.json"
        tx = json.loads(cli(
            "transcribe", str(dialog), "--local", "-m", "moss", "--diarize", "--identify",
            "--export-speaker-vectors", str(vec_json), "--json",
        ).stdout)
        assert "speaker_identities" in tx
        spks = tx["speaker_identities"]
        assert len(spks) >= 2
        matched_names = {v["name"] for v in spks.values() if v["matched"]}
        unmatched_labels = [k for k, v in spks.items() if not v["matched"]]
        assert "林远" in matched_names
        assert len(unmatched_labels) >= 1
        for k in unmatched_labels:
            assert spks[k]["name"] is None

        cli("transcripts", "rm", tx["id"], "--json")
        dialog.unlink()
        assert not dialog.exists()

        target_spk = unmatched_labels[0]
        added_b = json.loads(cli("speakers", "add", "苏晴", "--from-vector", str(vec_json), "--speaker", target_spk, "--json").stdout)
        assert added_b["name"] == "苏晴"

        enr_b2 = json.loads(cli("speakers", "enroll", "苏晴", str(b2), "--json").stdout)
        assert enr_b2["similarity_to_prior"] >= 0.60


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
