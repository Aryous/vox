"""说话人声纹（speakers）与转写自动具名测试。

覆盖：
  1. 模型目录隔离（task=sv）、Kaldi 80 维 Fbank 与 mlx_audio 数值一致性、CAM++ ONNX 离线加载与推理
  2. 声纹档案生命周期（0700 目录 / 0600 文件、零原声留存、时长加权球面质心、--segment 切窗）
  3. 防污染阈值拦截（low_similarity_rejected）与 --force 强制合入、按 sample_id 或默认最新一条 rollback 回滚
  4. 零音频留存闭环：--export-speaker-vectors（0600）导出候选向量 → 删除原音频 → --from-vector 延迟注册与增量入库
  5. vox transcribe --diarize --identify 向后兼容契约、缓存命中时动态重匹配、CLI 子命令 JSON 输出与合成双人音频端到端实测

运行：.venv/bin/python tests/test_speakers.py
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="vox-speakers-test-"))
DEFAULT_MODELS_DIR = Path.home() / ".vox" / "models"
os.environ["VOX_HOME"] = str(TMP / "home")
os.environ["VOX_CONFIG"] = str(TMP / "cfg")
os.environ["VOX_NO_SERVER"] = "1"
if DEFAULT_MODELS_DIR.is_dir():
    os.environ["VOX_MODELS"] = str(DEFAULT_MODELS_DIR)

import soundfile as sf  # noqa: E402
from vox import catalog, engines, hub, paths, speakers, stt  # noqa: E402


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


class SpeakerModelAndFeatureTest(unittest.TestCase):
    def test_sv_model_catalog_isolation(self):
        m = catalog.find_model("campplus")
        self.assertIsNotNone(m)
        self.assertEqual(m["id"], "local/campplus")
        self.assertEqual(m["task"], "sv")
        self.assertEqual(m["dim"], 192)
        self.assertFalse(m["caps"].get("voices"))
        with self.assertRaises(hub.VoxError):
            hub.normalize({"model": "local/campplus", "input": "你好"})
        with self.assertRaises(hub.VoxError):
            stt.normalize({"model": "local/campplus"})

    def test_kaldi_fbank_matches_mlx_audio_dsp(self):
        from mlx_audio.dsp import compute_fbank_kaldi
        import mlx.core as mx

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
        self.assertEqual(np_fbank.shape, mlx_cmn.shape)
        self.assertEqual(np_fbank.shape[1], 80)
        cos = float(np.sum(np_fbank * mlx_cmn) / (np.linalg.norm(np_fbank) * np.linalg.norm(mlx_cmn)))
        self.assertGreater(cos, 0.999999)
        self.assertLess(float(np.mean(np.abs(np_fbank - mlx_cmn))), 5e-4)
        self.assertLess(float(np.max(np.abs(np_fbank - mlx_cmn))), 2e-3)

    def test_campplus_onnx_offline_inference(self):
        m = catalog.find_model("local/campplus")
        eng = engines.get(m)
        if not eng.is_ready():
            self.skipTest("local/campplus 模型文件未缓存")
        wav_p = _make_speech_like_wav(TMP / "probe_sv.wav", 180.0, duration_sec=3.0)
        wav, _ = sf.read(str(wav_p), dtype="float32")
        # 预热一次后测量单次推理延迟
        v1 = eng.embed(wav)
        t0 = time.perf_counter()
        v2 = eng.embed(wav)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(v1.shape, (192,))
        self.assertAlmostEqual(float(np.linalg.norm(v1)), 1.0, places=5)
        self.assertAlmostEqual(float(np.dot(v1, v2)), 1.0, places=6)
        self.assertLess(elapsed_ms, 250.0)


class SpeakerLifecycleUnitTest(unittest.TestCase):
    def setUp(self):
        if paths.SPEAKERS.exists():
            shutil.rmtree(paths.SPEAKERS)
        self._orig_sv_model = speakers._sv_model
        self._orig_eng_get = engines.get
        fake_spec = {"id": "local/campplus", "task": "sv", "dim": 192, "engine": "onnx-sv"}
        speakers._sv_model = lambda mid=None: fake_spec
        self._fake_eng = _DeterministicSVEngine()
        engines.get = lambda m: self._fake_eng if m["id"] == "local/campplus" else self._orig_eng_get(m)

        self.wav_a1 = _make_speech_like_wav(TMP / "u_a1.wav", 180.0, duration_sec=3.0)
        self.wav_a2 = _make_speech_like_wav(TMP / "u_a2.wav", 192.0, duration_sec=6.0)
        self.wav_b1 = _make_speech_like_wav(TMP / "u_b1.wav", 540.0, duration_sec=4.0)

    def tearDown(self):
        speakers._sv_model = self._orig_sv_model
        engines.get = self._orig_eng_get
        if paths.SPEAKERS.exists():
            shutil.rmtree(paths.SPEAKERS)

    def test_permissions_zero_audio_and_crud(self):
        added = speakers.add_speaker("Alice", self.wav_a1)
        self.assertEqual(added["name"], "Alice")
        self.assertEqual(added["id"], "alice")
        self.assertEqual(added["sample_count"], 1)

        dir_mode = stat.S_IMODE(paths.SPEAKERS.stat().st_mode)
        file_mode = stat.S_IMODE((paths.SPEAKERS / "alice.json").stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)
        # 确保声纹目录下绝无任何音频文件残留
        stored_exts = {p.suffix.lower() for p in paths.SPEAKERS.rglob("*") if p.is_file()}
        self.assertEqual(stored_exts, {".json"})

        with self.assertRaises(speakers.SpeakerError) as ctx:
            speakers.add_speaker("Alice", self.wav_a2)
        self.assertEqual(ctx.exception.code, "speaker_exists")

        prof_before = speakers.show_speaker("Alice")
        c1 = np.asarray(prof_before["centroid"], dtype=np.float32)
        first_sid = prof_before["samples"][0]["sample_id"]

        # 增量 enroll：验证时长加权球面质心更新
        enr = speakers.enroll_speaker("Alice", self.wav_a2)
        self.assertEqual(enr["sample_count"], 2)
        self.assertGreater(enr["similarity_to_prior"], 0.95)
        prof_after = speakers.show_speaker("alice")
        v1 = np.asarray(prof_after["samples"][0]["vector"], dtype=np.float64)
        v2 = np.asarray(prof_after["samples"][1]["vector"], dtype=np.float64)
        w1 = min(max(prof_after["samples"][0]["duration_sec"], 0.5), 15.0)
        w2 = min(max(prof_after["samples"][1]["duration_sec"], 0.5), 15.0)
        expected_c = (w1 * v1 + w2 * v2) / np.linalg.norm(w1 * v1 + w2 * v2)
        actual_c = np.asarray(prof_after["centroid"], dtype=np.float64)
        self.assertGreater(float(np.dot(expected_c, actual_c)), 0.999999)

        # 防污染阈值拦截：异音色向量应被拒绝且不污染档案
        with self.assertRaises(speakers.SpeakerError) as bad_ctx:
            speakers.enroll_speaker("Alice", self.wav_b1)
        self.assertEqual(bad_ctx.exception.code, "low_similarity_rejected")
        self.assertEqual(speakers.show_speaker("Alice")["sample_count"], 2)

        # 显式 --force 允许合并，随后 rollback 可精确恢复原质心
        forced = speakers.enroll_speaker("Alice", self.wav_b1, force=True)
        self.assertTrue(forced["forced"])
        self.assertEqual(forced["sample_count"], 3)

        rb1 = speakers.rollback_speaker("Alice", sample_id=forced["enrolled_sample_id"])
        self.assertEqual(rb1["sample_count"], 2)
        restored_c = np.asarray(speakers.show_speaker("Alice")["centroid"], dtype=np.float64)
        self.assertGreater(float(np.dot(expected_c, restored_c)), 0.999999)

        # 默认无 sample_id 回滚最近一条，回到初始单样本质心
        rb2 = speakers.rollback_speaker("Alice")
        self.assertEqual(rb2["sample_count"], 1)
        c_back = np.asarray(speakers.show_speaker("Alice")["centroid"], dtype=np.float32)
        self.assertGreater(float(np.dot(c1, c_back)), 0.999999)
        self.assertEqual(speakers.show_speaker("Alice")["samples"][0]["sample_id"], first_sid)

        # 仅剩最后 1 条样本时拒绝继续回滚
        with self.assertRaises(speakers.SpeakerError) as last_ctx:
            speakers.rollback_speaker("Alice")
        self.assertEqual(last_ctx.exception.code, "cannot_rollback_last_sample")

        rm = speakers.remove_speaker("Alice")
        self.assertTrue(rm["deleted"])
        self.assertEqual(speakers.list_speakers(), [])

    def test_segment_slicing_and_from_vector_zero_audio_workflow(self):
        # 构造前半段 A（0~3s）、后半段 B（3~7s）的拼接音频
        wa, _ = sf.read(str(self.wav_a1), dtype="float32")
        wb, _ = sf.read(str(self.wav_b1), dtype="float32")
        combo = TMP / "combo_ab.wav"
        sf.write(str(combo), np.concatenate([wa, wb]), 16000)

        speakers.add_speaker("SpeakerA", combo, segments=["0.2:2.8"])
        export_json = TMP / "exported_candidates.json"
        segs = [
            {"start": 0.0, "end": 3.0, "speaker": "S01", "text": "第一段"},
            {"start": 3.1, "end": 6.9, "speaker": "S02", "text": "第二段"},
        ]
        idents = speakers.identify_audio(combo, segs, threshold=0.65, export_path=export_json)
        self.assertTrue(idents["S01"]["matched"])
        self.assertEqual(idents["S01"]["name"], "SpeakerA")
        self.assertFalse(idents["S02"]["matched"])
        self.assertIsNone(idents["S02"]["name"])
        self.assertEqual(stat.S_IMODE(export_json.stat().st_mode), 0o600)

        # 物理删除原音频后，仅凭导出的候选向量文件完成延迟注册与增量入库
        combo.unlink()
        self.assertFalse(combo.exists())

        with self.assertRaises(speakers.SpeakerError) as amb:
            speakers.add_speaker("SpeakerB", from_vector=export_json)
        self.assertEqual(amb.exception.code, "ambiguous_speaker_vector")

        speakers.add_speaker("SpeakerB", from_vector=export_json, speaker_label="S02")
        enr_b = speakers.enroll_speaker("SpeakerB", from_vector=export_json, speaker_label="S02")
        self.assertEqual(enr_b["sample_count"], 2)
        prof_b = speakers.show_speaker("SpeakerB")
        ref_b = speakers.extract_from_audio(self.wav_b1)["vector"]
        self.assertGreater(speakers.cosine_similarity(prof_b["centroid"], ref_b), 0.95)


class TranscribeIdentifyUnitTest(unittest.TestCase):
    def setUp(self):
        if paths.SPEAKERS.exists():
            shutil.rmtree(paths.SPEAKERS)
        self._orig_sv_model = speakers._sv_model
        self._orig_eng_get = engines.get
        self._orig_hub_eng = hub._engine
        fake_spec = {"id": "local/campplus", "task": "sv", "dim": 192, "engine": "onnx-sv"}
        speakers._sv_model = lambda mid=None: fake_spec
        self._fake_sv = _DeterministicSVEngine()
        engines.get = lambda m: self._fake_sv if m["id"] == "local/campplus" else self._orig_eng_get(m)

        wa, _ = sf.read(str(_make_speech_like_wav(TMP / "tx_a.wav", 180.0, 3.0)), dtype="float32")
        wb, _ = sf.read(str(_make_speech_like_wav(TMP / "tx_b.wav", 540.0, 3.0)), dtype="float32")
        self.dialog_wav = TMP / "tx_dialog.wav"
        sf.write(str(self.dialog_wav), np.concatenate([wa, wb]), 16000)
        speakers.add_speaker("林远", TMP / "tx_a.wav")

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

        hub._engine = lambda m: FakeDiarizeSTT()

    def tearDown(self):
        speakers._sv_model = self._orig_sv_model
        engines.get = self._orig_eng_get
        hub._engine = self._orig_hub_eng
        if paths.SPEAKERS.exists():
            shutil.rmtree(paths.SPEAKERS)

    def test_backwards_compatibility_and_live_cache_reidentify(self):
        # 1. 不传 identify 时：完全不新增 speaker_identities 字段，零回归
        plain = stt.transcribe(self.dialog_wav, {"model": "moss", "diarize": True, "cache": False}, source="test")
        self.assertNotIn("speaker_identities", plain)
        self.assertEqual(stt.render(plain, "txt"), "[S01] 下午开始联调。\n[S02] 好的我准备环境。\n")

        # 2. 命中 STT 缓存的同时开启 identify + export_speaker_vectors
        vec_file = TMP / "tx_vectors.json"
        identified = stt.transcribe(
            self.dialog_wav,
            {"model": "moss", "diarize": True, "identify": True, "identify_threshold": 0.65, "export_speaker_vectors": str(vec_file)},
            source="test",
        )
        self.assertTrue(identified.get("cached"))
        # 原 segments 的 speaker 字段仍保持 S01 / S02 不变
        self.assertEqual([s["speaker"] for s in identified["segments"]], ["S01", "S02"])
        spks = identified["speaker_identities"]
        self.assertTrue(spks["S01"]["matched"])
        self.assertEqual(spks["S01"]["name"], "林远")
        self.assertFalse(spks["S02"]["matched"])
        self.assertIsNone(spks["S02"]["name"])
        self.assertEqual(stt.render(identified, "txt"), "[林远] 下午开始联调。\n[S02] 好的我准备环境。\n")
        self.assertEqual(stat.S_IMODE(vec_file.stat().st_mode), 0o600)

        # 3. 用导出的候选向量注册 S02 为「苏晴」后，再次命中缓存转写可立即识别出双人
        speakers.enroll_speaker("苏晴", from_vector=vec_file, speaker_label="S02", create=True)
        identified_both = stt.transcribe(self.dialog_wav, {"model": "moss", "diarize": True, "identify": True}, source="test")
        self.assertTrue(identified_both["speaker_identities"]["S02"]["matched"])
        self.assertEqual(identified_both["speaker_identities"]["S02"]["name"], "苏晴")
        self.assertEqual(stt.render(identified_both, "txt"), "[林远] 下午开始联调。\n[苏晴] 好的我准备环境。\n")


class RealSyntheticEndToEndTest(unittest.TestCase):
    """使用纯合成双人中文语音 + 真实 CAM++ ONNX（及本机可用时的 MOSS 模型）执行 CLI 端到端测试。"""

    @classmethod
    def setUpClass(cls):
        m_sv = catalog.find_model("local/campplus")
        if not m_sv or not engines.get(m_sv).is_ready():
            raise unittest.SkipTest("local/campplus 未下载，跳过真实声纹端到端测试")
        if not Path("/usr/bin/say").is_file() or not shutil.which("ffmpeg"):
            raise unittest.SkipTest("缺少 macOS say 或 ffmpeg，跳过合成语音测试")

        cls.e2e_dir = TMP / "e2e"
        cls.e2e_dir.mkdir(parents=True, exist_ok=True)
        cls.env = os.environ.copy()
        cls.env["VOX_HOME"] = str(cls.e2e_dir / "home")
        cls.env["VOX_CONFIG"] = str(cls.e2e_dir / "cfg")
        cls.env["VOX_NO_SERVER"] = "1"
        if DEFAULT_MODELS_DIR.is_dir():
            cls.env["VOX_MODELS"] = str(DEFAULT_MODELS_DIR)
        cls.vox_cmd = [sys.executable, "-m", "vox.cli"]

        # 先生成两段不同音色的种子语音；若本地 voxcpm2 已下载则走 vox say 合成自然语音，否则直接用离线合成语音转 wav
        seed_a, seed_b = cls.e2e_dir / "seed_a.aiff", cls.e2e_dir / "seed_b.aiff"
        text_seed_a = "大家好，今天我们一起核对春季版本的接口设计与联调时间表。"
        text_seed_b = "没问题，自动化测试脚本和基准数据集我今天上午已经准备完毕。"
        subprocess.run(["/usr/bin/say", "-v", "Eddy (中文（中国大陆）)", "-o", str(seed_a), text_seed_a], check=True)
        subprocess.run(["/usr/bin/say", "-v", "Meijia", "-o", str(seed_b), text_seed_b], check=True)

        cls.a1, cls.a2 = cls.e2e_dir / "a1.wav", cls.e2e_dir / "a2.wav"
        cls.b1, cls.b2 = cls.e2e_dir / "b1.wav", cls.e2e_dir / "b2.wav"
        m_cpm = catalog.find_model("local/voxcpm2")
        if m_cpm and engines.get(m_cpm).is_ready():
            subprocess.run([*cls.vox_cmd, "clones", "add", str(seed_a), "-n", "synth-a", "--text", text_seed_a],
                           env=cls.env, check=True, capture_output=True)
            subprocess.run([*cls.vox_cmd, "clones", "add", str(seed_b), "-n", "synth-b", "--text", text_seed_b],
                           env=cls.env, check=True, capture_output=True)
            for out_f, voice, seed, line in (
                (cls.a1, "clone:synth-a", "7", "第一阶段的核心功能已经全部开发完成，下午开始集成测试。"),
                (cls.a2, "clone:synth-a", "11", "下周三之前我们会把完整的性能评估报告提交归档。"),
                (cls.b1, "clone:synth-b", "7", "收到，我这边同步准备好压测环境和回归验证清单。"),
                (cls.b2, "clone:synth-b", "11", "如果联调过程发现边界异常，我们第一时间同步修复。"),
            ):
                subprocess.run([*cls.vox_cmd, "say", line, "-m", "voxcpm2", "-v", voice, "--seed", seed, "--local", "-o", str(out_f)],
                               env=cls.env, check=True, capture_output=True)
        else:
            for out_f, voice, line in (
                (cls.a1, "Eddy (中文（中国大陆）)", "第一阶段的核心功能已经全部开发完成，下午开始集成测试。"),
                (cls.a2, "Eddy (中文（中国大陆）)", "下周三之前我们会把完整的性能评估报告提交归档。"),
                (cls.b1, "Meijia", "收到，我这边同步准备好压测环境和回归验证清单。"),
                (cls.b2, "Meijia", "如果联调过程发现边界异常，我们第一时间同步修复。"),
            ):
                raw = out_f.with_suffix(".aiff")
                subprocess.run(["/usr/bin/say", "-v", voice, "-o", str(raw), line], check=True)
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-ac", "1", "-ar", "24000", str(out_f)], check=True)

    def _cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*self.vox_cmd, *args], env=self.env, check=check, capture_output=True, text=True)

    def test_real_campplus_cli_and_diarize_identify_e2e(self):
        # 1. 注册说话人 A（林远）
        r_add = json.loads(self._cli("speakers", "add", "林远", str(self.a1), "--json").stdout)
        self.assertEqual(r_add["name"], "林远")
        self.assertEqual(r_add["sample_count"], 1)

        # 2. 同音色另一句增量 enroll 应高相似通过；异音色 enroll 应触发防污染拦截（返回码 1 + low_similarity_rejected）
        r_enr_ok = json.loads(self._cli("speakers", "enroll", "林远", str(self.a2), "--json").stdout)
        self.assertEqual(r_enr_ok["sample_count"], 2)
        self.assertGreaterEqual(r_enr_ok["similarity_to_prior"], 0.60)

        proc_bad = self._cli("speakers", "enroll", "林远", str(self.b1), "--json", check=False)
        self.assertNotEqual(proc_bad.returncode, 0)
        err_payload = json.loads(proc_bad.stdout)
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["error"]["code"], "low_similarity_rejected")
        self.assertLess(err_payload["error"]["similarity"], 0.45)

        # 3. 测试 --force 合入后再 rollback 回滚恢复
        r_forced = json.loads(self._cli("speakers", "enroll", "林远", str(self.b1), "--force", "--json").stdout)
        self.assertEqual(r_forced["sample_count"], 3)
        r_rb = json.loads(self._cli("speakers", "rollback", "林远", "--sample-id", r_forced["enrolled_sample_id"], "--json").stdout)
        self.assertEqual(r_rb["sample_count"], 2)

        # 4. 若本机已安装 local/moss-diarize，跑通完整「拼接双人对话 → 转写自动认出林远、拒猜未知人 → 删音频后凭导出向量注册苏晴」
        m_moss = catalog.find_model("local/moss-diarize")
        if m_moss and engines.get(m_moss).is_ready():
            pause = self.e2e_dir / "pause.wav"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.6", str(pause)], check=True)
            concat_txt = self.e2e_dir / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{p}'" for p in (self.a2, pause, self.b1, pause, self.a1, pause, self.b2)) + "\n")
            dialog = self.e2e_dir / "dialog.m4a"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:a", "aac", str(dialog)], check=True)

            vec_json = self.e2e_dir / "dialog_vectors.json"
            tx = json.loads(self._cli(
                "transcribe", str(dialog), "--local", "-m", "moss", "--diarize", "--identify",
                "--export-speaker-vectors", str(vec_json), "--json",
            ).stdout)
            self.assertIn("speaker_identities", tx)
            spks = tx["speaker_identities"]
            self.assertGreaterEqual(len(spks), 2)
            matched_names = {v["name"] for v in spks.values() if v["matched"]}
            unmatched_labels = [k for k, v in spks.items() if not v["matched"]]
            self.assertIn("林远", matched_names)
            self.assertGreaterEqual(len(unmatched_labels), 1)
            for k in unmatched_labels:
                self.assertIsNone(spks[k]["name"])

            # 立即清理转写副本与原对话音频（零音频留存），再用导出的向量文件注册「苏晴」
            self._cli("transcripts", "rm", tx["id"], "--json")
            dialog.unlink()
            self.assertFalse(dialog.exists())

            target_spk = unmatched_labels[0]
            added_b = json.loads(self._cli("speakers", "add", "苏晴", "--from-vector", str(vec_json), "--speaker", target_spk, "--json").stdout)
            self.assertEqual(added_b["name"], "苏晴")

            # 用预留的苏晴独立句子 b2.wav 验证新注册声纹高置信命中
            enr_b2 = json.loads(self._cli("speakers", "enroll", "苏晴", str(self.b2), "--json").stdout)
            self.assertGreaterEqual(enr_b2["similarity_to_prior"], 0.60)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
