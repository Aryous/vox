"""本地说话人声纹（speakers）：仅保存不可逆的 L2 归一化数学向量，绝不留存原始音频。

数据目录 ~/.vox/speakers/（目录权限 0700，每个说话人一个 <id>.json，文件权限 0600）：
  id                  说话人唯一标识（由名称规范化生成，也可用名称直接查找）
  name                显示名称
  model               提取声纹所用的本地声纹模型 ID（如 local/campplus，不同模型的向量空间不可混用）
  dim                 向量维度（CAM++ 为 192）
  centroid            L2 归一化后的加权球面质心向量（192 维 float）
  sample_count        当前生效的历史样本条数
  total_duration_sec  累计有效人声秒数
  created_at          创建时间（ISO-8601 UTC）
  updated_at          最近更新时间（ISO-8601 UTC）
  samples[]           历史样本数组（sample_id / duration_sec / created_at / source / similarity_to_prior / vector）

增量融合与防污染：
  - 每次 enroll 先校验新向量与当前 centroid 的余弦相似度；低于安全阈值（默认 0.45）时拒绝合并并返回错误码
    low_similarity_rejected，防止串音、切段漂移或误认污染声纹库（显式传 force=True 可强制合入）。
  - 保留最近 MAX_SAMPLES 条独立样本向量，按饱和有效时长权重 w_i = min(max(duration_sec, 0.5), 15.0)
    计算加权球面质心；支持按 sample_id 或默认回滚最近一次 enroll 并精确重算质心。
  - 支持直接从预提取的候选特征向量 JSON（--from-vector）完成注册或增量入库，上层可在转写完立即销毁临时音频。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from . import audio, catalog, engines, hub, paths

DIR = paths.SPEAKERS
PREFIX = "speaker:"
MIN_SPEECH_SEC = 1.0
MIN_IDENTIFY_SEC = 0.8
DEFAULT_ENROLL_MIN_SIMILARITY = 0.45
DEFAULT_IDENTIFY_THRESHOLD = 0.65
LOW_CONSISTENCY_FLOOR = 0.35
WEIGHT_CAP_SEC = 15.0
MAX_SAMPLES = 20
_LOCK = threading.RLock()


class SpeakerError(hub.VoxError):
    """带机器可读错误码的声纹异常。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.details}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_dir() -> Path:
    DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DIR, 0o700)
    except OSError:
        pass
    return DIR


def _validate_lookup_key(raw: str, *, allow_prefix: bool = False) -> str:
    if not isinstance(raw, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise SpeakerError("invalid_name", "无效的说话人名称")
    clean = raw.strip()
    if allow_prefix and clean.startswith(PREFIX):
        clean = clean[len(PREFIX):].strip()
    if (
        not clean
        or len(clean) > 64
        or "/" in raw
        or "\\" in raw
        or (os.sep and os.sep in raw)
        or (os.altsep and os.altsep in raw)
        or ":" in clean
        or ".." in clean
        or clean.startswith((".", "~"))
    ):
        raise SpeakerError("invalid_name", f"无效的说话人名称：{clean or raw}")
    return clean


def _validate_name(name: str) -> str:
    return _validate_lookup_key(name, allow_prefix=False)


def _validate_threshold(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise SpeakerError("invalid_threshold", f"{name} 的取值范围须在 [0.0, 1.0] 之间")
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise SpeakerError("invalid_threshold", f"无效的阈值 {name}：{value}") from None
    if not math.isfinite(v) or not (0.0 <= v <= 1.0):
        raise SpeakerError("invalid_threshold", f"{name} 的取值范围须在 [0.0, 1.0] 之间")
    return v


def _slug(name: str) -> str:
    clean = _validate_name(name)
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", clean).strip("-").lower()[:48]
    if not s:
        s = "spk-" + hashlib.sha1(clean.encode("utf-8")).hexdigest()[:10]
    return s


def _path_for_id(sid: str) -> Path:
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]{1,64}", sid or ""):
        raise SpeakerError("invalid_name", f"无效的说话人标识：{sid}")
    return _ensure_dir() / f"{sid}.json"


def _write_json_0600(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == DIR:
        try:
            os.chmod(DIR, 0o700)
        except OSError:
            pass
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        payload = (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        os.write(fd, payload)
    finally:
        os.close(fd)
    tmp.replace(path)


# ---------- 模型 ----------
def sv_models(mine: bool = False) -> list[dict]:
    return [m for m in catalog.MODELS if m["task"] == "sv" and (not mine or hub.is_mine(m))]


def default_sv_model() -> dict:
    pick = os.environ.get("VOX_SV_MODEL_ID") or hub.settings().get("sv_model")
    if pick:
        m = catalog.find_model(pick)
        if m and m["task"] == "sv" and hub.usable(m):
            return m
    for m in sv_models(mine=True):
        if hub.usable(m):
            return m
    local = next((m for m in catalog.MODELS if m["task"] == "sv" and m["provider"] == "local"), None)
    if local and hub.usable(local):
        return local
    hint = f"请先下载本地声纹模型：vox models add {catalog.short(local)}（约 {int((local.get('size_gb') or 0.03) * 1000)} MB）" if local else "暂无已登记的声纹模型"
    raise SpeakerError("model_not_ready", f"暂无可用的本地声纹模型。{hint}")


def _sv_model(mid: str | None = None) -> dict:
    if not mid:
        return default_sv_model()
    m = catalog.find_model(mid)
    if not m:
        raise SpeakerError("unknown_model", f"未知声纹模型：{mid}")
    if m["task"] != "sv":
        raise SpeakerError("invalid_model_task", f"{m['id']} 不是声纹识别模型")
    if not hub.usable(m):
        raise SpeakerError("model_not_ready", f"声纹模型 {m['id']} 尚未下载。下载命令：vox models add {catalog.short(m)}")
    return m


# ---------- 向量数学 ----------
def _normalize_vec(vec: Any, expected_dim: int | None = None) -> np.ndarray:
    try:
        arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    except Exception as exc:
        raise SpeakerError("invalid_vector", f"无效的向量数据：{exc}") from None
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise SpeakerError("invalid_vector", "向量包含非有限数值或为空")
    if expected_dim is not None and arr.size != expected_dim:
        raise SpeakerError("dimension_mismatch", f"向量维度不匹配：期望 {expected_dim}，实际 {arr.size}",
                           expected_dim=expected_dim, actual_dim=int(arr.size))
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        raise SpeakerError("invalid_vector", "向量范数为零")
    return (arr / norm).astype(np.float32, copy=False)


def _vec_to_list(vec: np.ndarray) -> list[float]:
    return [round(float(x), 7) for x in _normalize_vec(vec)]


def cosine_similarity(a: Any, b: Any) -> float:
    va = _normalize_vec(a)
    vb = _normalize_vec(b, expected_dim=va.size)
    return float(np.clip(np.dot(va, vb), -1.0, 1.0))


def _compute_centroid(samples: list[dict[str, Any]], dim: int) -> np.ndarray:
    if not samples:
        raise SpeakerError("invalid_vector", "样本列表为空，无法计算质心")
    acc = np.zeros(dim, dtype=np.float64)
    for s in samples:
        v = _normalize_vec(s["vector"], expected_dim=dim).astype(np.float64)
        dur = float(s.get("duration_sec") or 1.0)
        weight = min(max(dur, 0.5), WEIGHT_CAP_SEC)
        acc += weight * v
    norm = float(np.linalg.norm(acc))
    if norm <= 1e-12:
        # 极端对称抵消时退回最新一条有效样本
        return _normalize_vec(samples[-1]["vector"], expected_dim=dim)
    return (acc / norm).astype(np.float32)


# ---------- 音频切窗与声纹提取 ----------
def parse_segments(raw_segments: list[str] | None) -> list[tuple[float, float]] | None:
    """解析 ['1.5:6.0', '10:15.2'] 或逗号分隔片段为 [(start, end), ...]。"""
    if not raw_segments:
        return None
    out: list[tuple[float, float]] = []
    for item in raw_segments:
        for tok in str(item).split(","):
            tok = tok.strip()
            if not tok:
                continue
            m = re.fullmatch(r"(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)", tok)
            if not m:
                raise SpeakerError("invalid_segment", f"无效的时间片段格式「{tok}」，应为 start:end（单位秒，例如 1.5:8.0）")
            s, e = float(m.group(1)), float(m.group(2))
            if e <= s:
                raise SpeakerError("invalid_segment", f"时间片段结束时间须大于起始时间：{tok}")
            out.append((s, e))
    return out or None


def _active_speech(wav_16k: np.ndarray, sr: int = 16000) -> tuple[np.ndarray, float]:
    """能量门限剔除首尾及段间静音帧（保留前后 20 ms 辅音过渡），返回有效人声波形与秒数。"""
    x = np.asarray(wav_16k, dtype=np.float32).reshape(-1)
    win, hop = int(sr * 0.025), int(sr * 0.010)
    if x.size < win:
        return np.zeros(0, dtype=np.float32), 0.0
    frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop]
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.max(rms)) if rms.size else 0.0
    if peak < 1e-4:
        return np.zeros(0, dtype=np.float32), 0.0
    thr = max(1e-4, peak * 0.03)
    active = rms >= thr
    if not np.any(active):
        return np.zeros(0, dtype=np.float32), 0.0
    # 前后各膨胀 2 帧（±20 ms），避免吞掉清辅音起音与收尾
    dilated = active.copy()
    for shift in (-2, -1, 1, 2):
        if shift < 0:
            dilated[:shift] |= active[-shift:]
        else:
            dilated[shift:] |= active[:-shift]
    sample_mask = np.zeros(x.size, dtype=bool)
    idx = np.flatnonzero(dilated)
    for fi in idx:
        s = fi * hop
        sample_mask[s:min(x.size, s + win)] = True
    voiced = x[sample_mask]
    return voiced, float(voiced.size) / float(sr)


def _read_wav16k(path: Path) -> np.ndarray:
    import soundfile as sf

    data, sr = sf.read(str(path), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != 16000:
        raise ValueError(f"期望 16000 Hz 音频，收到 {sr} Hz")
    return np.asarray(data, dtype=np.float32).reshape(-1)


def _load_audio_16k(src: Path) -> np.ndarray:
    src = Path(src)
    if not src.is_file():
        raise SpeakerError("audio_not_found", f"找不到音频文件：{src}")
    if src.suffix.lower() == ".wav":
        try:
            return _read_wav16k(src)
        except Exception:
            pass
    with tempfile.TemporaryDirectory(prefix="vox-sv-") as work:
        wav = Path(work) / "in.wav"
        try:
            audio.to_wav16k(src, wav)
        except ValueError as exc:
            raise SpeakerError("invalid_audio", str(exc)) from None
        return _read_wav16k(wav)


def _embed_chunks(eng, chunks_16k: list[np.ndarray], min_sec: float = MIN_SPEECH_SEC, sr: int = 16000) -> tuple[np.ndarray, float, float | None]:
    """对一组音频切片去静音并提取聚合后的 L2 单位向量、有效语音总秒数、多段间一致性分数。"""
    voiced_pieces: list[np.ndarray] = []
    total_sec = 0.0
    for ch in chunks_16k:
        v, sec = _active_speech(ch, sr=sr)
        if sec > 0:
            voiced_pieces.append(v)
            total_sec += sec
    if total_sec < min_sec or not voiced_pieces:
        raise SpeakerError("insufficient_speech",
                           f"有效人声时长为 {total_sec:.2f} 秒，至少需要 {min_sec:.1f} 秒清晰人声",
                           duration_sec=round(total_sec, 3), min_required_sec=min_sec)

    # 将 >= 1.2 秒的独立长段分别提向量做长度加权池化，过短的碎片拼成整段再提，兼顾表征稳定度与簇内一致性检验
    long_vecs: list[np.ndarray] = []
    long_durs: list[float] = []
    short_buf: list[np.ndarray] = []
    short_sec = 0.0
    for v in voiced_pieces:
        sec = v.size / float(sr)
        if sec >= 1.2:
            # 超长单段按 10 秒滑窗切块，避免单次特征矩阵过大并获得段内一致性指标
            step = sr * 10
            if v.size > int(sr * 12):
                for off in range(0, v.size, step):
                    sub = v[off:off + step]
                    if sub.size >= int(sr * 1.2):
                        long_vecs.append(eng.embed(sub))
                        long_durs.append(sub.size / float(sr))
                    else:
                        short_buf.append(sub)
                        short_sec += sub.size / float(sr)
            else:
                long_vecs.append(eng.embed(v))
                long_durs.append(sec)
        else:
            short_buf.append(v)
            short_sec += sec

    if short_buf:
        merged_short = np.concatenate(short_buf)
        if merged_short.size >= int(sr * min(0.8, min_sec)) or not long_vecs:
            long_vecs.append(eng.embed(merged_short))
            long_durs.append(short_sec)

    dim = long_vecs[0].size
    acc = np.zeros(dim, dtype=np.float64)
    for vec, dur in zip(long_vecs, long_durs):
        acc += min(max(dur, 0.5), WEIGHT_CAP_SEC) * vec.astype(np.float64)
    pooled = _normalize_vec(acc, expected_dim=dim)

    consistency: float | None = None
    if len(long_vecs) >= 2:
        pairs = [float(np.dot(long_vecs[i], long_vecs[j]))
                 for i in range(len(long_vecs)) for j in range(i + 1, len(long_vecs))]
        consistency = float(np.mean(pairs))
    return pooled, total_sec, consistency


def extract_from_audio(src: Path, segments: list[tuple[float, float]] | None = None,
                       model: str | None = None, min_sec: float = MIN_SPEECH_SEC) -> dict[str, Any]:
    """从音频文件（可选若干起止秒区间）提取 L2 归一化声纹向量，不留存任何音频文件。"""
    m = _sv_model(model)
    eng = engines.get(m)
    wav = _load_audio_16k(Path(src))
    total_audio_sec = wav.size / 16000.0
    if segments:
        chunks = []
        used = []
        for s, e in segments:
            a = max(0, int(round(s * 16000)))
            b = min(wav.size, int(round(e * 16000)))
            if b <= a:
                raise SpeakerError("invalid_segment", f"时间片段 {s}:{e} 超出音频时长（{total_audio_sec:.2f}s）")
            chunks.append(wav[a:b])
            used.append({"start": round(a / 16000.0, 3), "end": round(b / 16000.0, 3), "duration_sec": round((b - a) / 16000.0, 3)})
    else:
        chunks = [wav]
        used = [{"start": 0.0, "end": round(total_audio_sec, 3), "duration_sec": round(total_audio_sec, 3)}]
    vec, speech_sec, consistency = _embed_chunks(eng, chunks, min_sec=min_sec, sr=16000)
    return {
        "model": m["id"],
        "dim": int(vec.size),
        "duration_sec": round(speech_sec, 3),
        "segments_used": used,
        "consistency": round(consistency, 4) if consistency is not None else None,
        "vector": vec,
    }


def _resolve_sv_model_spec(raw_model: Any, requested_model: str | None = None) -> tuple[dict, int]:
    mid = str(raw_model or requested_model or "local/campplus").strip()
    m = catalog.find_model(mid)
    if not m:
        raise SpeakerError("unknown_model", f"未知声纹模型：{mid}")
    if m["task"] != "sv":
        raise SpeakerError("invalid_model_task", f"{m['id']} 不是声纹识别模型")
    if requested_model:
        req_m = catalog.find_model(requested_model)
        if not req_m:
            raise SpeakerError("unknown_model", f"未知声纹模型：{requested_model}")
        if req_m["task"] != "sv":
            raise SpeakerError("invalid_model_task", f"{req_m['id']} 不是声纹识别模型")
        if req_m["id"] != m["id"]:
            raise SpeakerError("model_mismatch", f"指定的模型 {req_m['id']} 与向量文件模型 {m['id']} 不一致")
    expected_dim = int(m.get("dim") or 0)
    if expected_dim <= 0:
        raise SpeakerError("invalid_vector", f"模型 {m['id']} 未定义有效向量维度")
    return m, expected_dim


def _check_declared_dim(declared: Any, expected_dim: int) -> None:
    if declared is None:
        return
    if isinstance(declared, bool) or not isinstance(declared, int):
        raise SpeakerError("invalid_vector_file", f"无效的维度声明：{declared}")
    if declared != expected_dim:
        raise SpeakerError(
            "dimension_mismatch",
            f"声明的向量维度不匹配：期望 {expected_dim} 维，声明 {declared} 维",
            expected_dim=expected_dim,
            actual_dim=declared,
        )


def _parse_strict_vector(raw_vec: Any, expected_dim: int) -> np.ndarray:
    if not isinstance(raw_vec, (list, tuple)):
        raise SpeakerError("invalid_vector", "vector 字段须为浮点数数组")
    if len(raw_vec) != expected_dim:
        raise SpeakerError(
            "dimension_mismatch",
            f"向量维度不匹配：期望 {expected_dim} 维，实际 {len(raw_vec)} 维",
            expected_dim=expected_dim,
            actual_dim=len(raw_vec),
        )
    vals: list[float] = []
    for x in raw_vec:
        if not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(float(x)):
            raise SpeakerError("invalid_vector", "向量元素须全部为有限浮点数")
        vals.append(float(x))
    arr64 = np.asarray(vals, dtype=np.float64)
    norm = float(np.linalg.norm(arr64))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise SpeakerError("invalid_vector", "向量范数须大于零")
    unit = (arr64 / norm).astype(np.float32)
    if not np.all(np.isfinite(unit)) or float(np.linalg.norm(unit)) <= 1e-6:
        raise SpeakerError("invalid_vector", "向量归一化结果无效")
    return unit


def _parse_positive_duration(raw_dur: Any, *, min_sec: float | None = None) -> float:
    if isinstance(raw_dur, bool):
        raise SpeakerError("invalid_vector_file", "无效的语音时长字段")
    try:
        dur = float(raw_dur)
    except (TypeError, ValueError):
        raise SpeakerError("invalid_vector_file", f"无效的语音时长字段：{raw_dur}") from None
    if not math.isfinite(dur) or dur <= 0.0:
        if min_sec is not None and math.isfinite(dur) and dur >= 0.0:
            raise SpeakerError("insufficient_speech", f"候选向量有效语音时长过短（{dur:.2f}s）")
        raise SpeakerError("invalid_vector_file", f"无效的语音时长：{raw_dur}")
    if min_sec is not None and dur < min_sec:
        raise SpeakerError("insufficient_speech", f"候选向量有效语音时长过短（{dur:.2f}s）")
    return dur


def _load_vector_payload(
    vector_file: Path,
    speaker_label: str | None = None,
    requested_model: str | None = None,
) -> dict[str, Any]:
    """读取 --export-speaker-vectors 导出的多说话人向量文件或单条向量 JSON。"""
    p = Path(vector_file)
    if not p.is_file():
        raise SpeakerError("vector_file_not_found", f"找不到特征向量文件：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SpeakerError("invalid_vector_file", f"特征向量文件不是合法 JSON：{exc}") from None
    if not isinstance(data, dict):
        raise SpeakerError("invalid_vector_file", "特征向量文件顶层须为 JSON 对象")

    if isinstance(data.get("speakers"), dict):
        spks: dict[str, Any] = data["speakers"]
        if not spks:
            raise SpeakerError("empty_vector_file", "特征向量文件中没有任何说话人向量")
        if speaker_label:
            key = speaker_label.strip()
            if key not in spks:
                avail = ", ".join(sorted(spks.keys()))
                raise SpeakerError("speaker_label_not_found",
                                   f"特征向量文件中不存在说话人「{key}」（可选：{avail}）")
            entry = spks[key]
        elif len(spks) == 1:
            entry = next(iter(spks.values()))
        else:
            avail = ", ".join(sorted(spks.keys()))
            raise SpeakerError("ambiguous_speaker_vector",
                               f"特征向量文件包含多个说话人（{avail}），请通过 --speaker 指定要使用的说话人编号",
                               available_speakers=sorted(spks.keys()))
        if not isinstance(entry, dict) or "vector" not in entry:
            raise SpeakerError("invalid_vector_file", "说话人条目缺少 vector 字段")
        m, expected_dim = _resolve_sv_model_spec(entry.get("model") or data.get("model"), requested_model=requested_model)
        _check_declared_dim(data.get("dim"), expected_dim)
        _check_declared_dim(entry.get("dim"), expected_dim)
        vec = _parse_strict_vector(entry["vector"], expected_dim)
        raw_dur = entry["speech_sec"] if entry.get("speech_sec") is not None else entry.get("duration_sec", 0.0)
        dur = _parse_positive_duration(raw_dur, min_sec=MIN_IDENTIFY_SEC)
        return {"model": m["id"], "dim": expected_dim, "duration_sec": round(dur, 3), "vector": vec}

    if "vector" in data:
        m, expected_dim = _resolve_sv_model_spec(data.get("model"), requested_model=requested_model)
        _check_declared_dim(data.get("dim"), expected_dim)
        vec = _parse_strict_vector(data["vector"], expected_dim)
        raw_dur = data["duration_sec"] if data.get("duration_sec") is not None else data.get("speech_sec", 1.0)
        dur = _parse_positive_duration(raw_dur)
        return {"model": m["id"], "dim": expected_dim, "duration_sec": round(max(dur, 0.1), 3), "vector": vec}

    raise SpeakerError("invalid_vector_file", "特征向量文件缺少 vector 或 speakers 字段")


# ---------- 档案存取与 CRUD ----------
def _all_profiles() -> list[dict[str, Any]]:
    if not DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for f in sorted(DIR.glob("*.json")):
        if f.name.startswith("."):
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(rec, dict) and rec.get("id") and rec.get("name") and isinstance(rec.get("centroid"), list):
                out.append(rec)
        except Exception:
            continue
    out.sort(key=lambda r: (str(r.get("updated_at") or ""), str(r.get("name") or "")), reverse=True)
    return out


def _find_profile(name_or_id: str) -> tuple[Path, dict[str, Any]] | None:
    target = _validate_lookup_key(name_or_id, allow_prefix=True)
    if re.fullmatch(r"[\w\u4e00-\u9fff-]{1,64}", target):
        direct = DIR / f"{target.lower()}.json"
        if direct.is_file():
            try:
                rec = json.loads(direct.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and (rec.get("name") == target or rec.get("id") == target):
                    return direct, rec
            except Exception:
                pass
    for f in sorted(DIR.glob("*.json")) if DIR.exists() else []:
        if f.name.startswith("."):
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(rec, dict) and (rec.get("name") == target or rec.get("id") == target):
            return f, rec
    return None


def _summary(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": rec["id"],
        "name": rec["name"],
        "model": rec["model"],
        "dim": rec["dim"],
        "sample_count": rec.get("sample_count", len(rec.get("samples") or [])),
        "total_duration_sec": rec.get("total_duration_sec", 0.0),
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
    }


def list_speakers() -> list[dict[str, Any]]:
    with _LOCK:
        return [_summary(r) for r in _all_profiles()]


def show_speaker(name_or_id: str, *, include_vectors: bool = True) -> dict[str, Any]:
    with _LOCK:
        found = _find_profile(name_or_id)
        if not found:
            raise SpeakerError("speaker_not_found", f"说话人「{name_or_id}」不存在。查看已注册说话人：vox speakers list")
        rec = found[1]
        if include_vectors:
            return rec
        return {
            **_summary(rec),
            "samples": [{k: v for k, v in s.items() if k != "vector"} for s in (rec.get("samples") or []) if isinstance(s, dict)],
        }


def _make_sample(vec: np.ndarray, duration_sec: float, source: str, sim_to_prior: float | None = None) -> dict[str, Any]:
    now = _now_iso()
    raw_hash = hashlib.sha1(vec.tobytes() + f"{time.time_ns()}".encode()).hexdigest()[:8]
    return {
        "sample_id": f"s_{raw_hash}",
        "duration_sec": round(float(duration_sec), 3),
        "created_at": now,
        "source": source,
        "similarity_to_prior": round(float(sim_to_prior), 4) if sim_to_prior is not None else None,
        "vector": _vec_to_list(vec),
    }


def add_speaker(
    name: str,
    audio_path: Path | None = None,
    *,
    segments: list[str] | list[tuple[float, float]] | None = None,
    from_vector: Path | None = None,
    speaker_label: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """新建说话人并提取初始不可逆声纹向量（支持从音频或从候选特征向量文件创建）。"""
    clean_name = _validate_name(name)
    if bool(audio_path) == bool(from_vector):
        raise SpeakerError("invalid_arguments", "请提供音频文件路径或 --from-vector 向量文件（二选一）")

    if from_vector is not None:
        extracted = _load_vector_payload(Path(from_vector), speaker_label=speaker_label, requested_model=model)
        source = "vector"
    else:
        parsed_segs = parse_segments(segments) if (segments and isinstance(segments[0], str)) else segments  # type: ignore[arg-type]
        extracted = extract_from_audio(Path(audio_path), segments=parsed_segs, model=model)  # type: ignore[arg-type]
        source = "audio"

    with _LOCK:
        existing = _find_profile(clean_name)
        if existing:
            raise SpeakerError("speaker_exists",
                               f"说话人「{existing[1]['name']}」已存在；如需追加样本更新声纹，请使用 vox speakers enroll {clean_name} ...")
        base_id = _slug(clean_name)
        sid = base_id
        n = 2
        while _path_for_id(sid).exists():
            sid = f"{base_id}-{n}"
            n += 1

        now = _now_iso()
        vec: np.ndarray = extracted["vector"]
        sample = _make_sample(vec, extracted["duration_sec"], source=source, sim_to_prior=None)
        rec: dict[str, Any] = {
            "schema": 1,
            "id": sid,
            "name": clean_name,
            "model": extracted["model"],
            "dim": int(extracted["dim"]),
            "sample_count": 1,
            "total_duration_sec": sample["duration_sec"],
            "created_at": now,
            "updated_at": now,
            "centroid": _vec_to_list(vec),
            "samples": [sample],
        }
        _write_json_0600(_path_for_id(sid), rec)
        return {**_summary(rec), "added_sample_id": sample["sample_id"]}


def enroll_speaker(
    name_or_id: str,
    audio_path: Path | None = None,
    *,
    segments: list[str] | list[tuple[float, float]] | None = None,
    from_vector: Path | None = None,
    speaker_label: str | None = None,
    force: bool = False,
    min_similarity: float = DEFAULT_ENROLL_MIN_SIMILARITY,
    create: bool = False,
) -> dict[str, Any]:
    """向已有说话人增量融合新样本向量，默认开启防污染余弦阈值拦截（低于 0.45 拒绝合并）。"""
    min_sim = _validate_threshold(min_similarity, "min_similarity")
    _validate_lookup_key(name_or_id, allow_prefix=True)
    if bool(audio_path) == bool(from_vector):
        raise SpeakerError("invalid_arguments", "请提供音频文件路径或 --from-vector 向量文件（二选一）")

    with _LOCK:
        found = _find_profile(name_or_id)
        if not found:
            if create:
                return add_speaker(
                    name_or_id,
                    audio_path,
                    segments=segments,
                    from_vector=from_vector,
                    speaker_label=speaker_label,
                )
            raise SpeakerError("speaker_not_found",
                               f"说话人「{name_or_id}」不存在；新建说话人请使用 vox speakers add {name_or_id} ...")
        pfile, rec = found

    if from_vector is not None:
        extracted = _load_vector_payload(Path(from_vector), speaker_label=speaker_label)
        source = "vector"
    else:
        parsed_segs = parse_segments(segments) if (segments and isinstance(segments[0], str)) else segments  # type: ignore[arg-type]
        extracted = extract_from_audio(Path(audio_path), segments=parsed_segs, model=rec["model"])  # type: ignore[arg-type]
        source = "audio"

    with _LOCK:
        # 重新加锁读取最新状态，防止并发修改丢失
        found_latest = _find_profile(rec["id"])
        if not found_latest:
            raise SpeakerError("speaker_not_found", f"说话人「{name_or_id}」已被删除")
        pfile, rec = found_latest

        if extracted["model"] != rec["model"] or int(extracted["dim"]) != int(rec["dim"]):
            raise SpeakerError("model_mismatch",
                               f"声纹模型不匹配：档案为 {rec['model']}（{rec['dim']} 维），新样本为 {extracted['model']}（{extracted['dim']} 维）",
                               expected_model=rec["model"], actual_model=extracted["model"])

        prior_centroid = _normalize_vec(rec["centroid"], expected_dim=int(rec["dim"]))
        new_vec: np.ndarray = _normalize_vec(extracted["vector"], expected_dim=int(rec["dim"]))
        sim = float(np.clip(np.dot(prior_centroid, new_vec), -1.0, 1.0))

        if sim < min_sim and not force:
            raise SpeakerError(
                "low_similarity_rejected",
                f"新样本与「{rec['name']}」现有声纹相似度过低（{sim:.3f} < {min_sim:.2f}），已拒绝合并以防脏样本污染；确认无误请添加 --force",
                speaker=rec["name"],
                similarity=round(sim, 4),
                threshold=round(min_sim, 4),
            )

        sample = _make_sample(new_vec, extracted["duration_sec"], source=source, sim_to_prior=sim)
        samples = list(rec.get("samples") or []) + [sample]
        if len(samples) > MAX_SAMPLES:
            # 保留最早的初始锚点样本与最近 MAX_SAMPLES - 1 条样本
            samples = [samples[0]] + samples[-(MAX_SAMPLES - 1):]

        new_centroid = _compute_centroid(samples, int(rec["dim"]))
        rec["samples"] = samples
        rec["sample_count"] = len(samples)
        rec["total_duration_sec"] = round(sum(float(s.get("duration_sec") or 0.0) for s in samples), 3)
        rec["centroid"] = _vec_to_list(new_centroid)
        rec["updated_at"] = _now_iso()
        _write_json_0600(pfile, rec)
        return {
            **_summary(rec),
            "enrolled_sample_id": sample["sample_id"],
            "similarity_to_prior": round(sim, 4),
            "forced": bool(force and sim < min_sim),
        }


def rollback_speaker(name_or_id: str, sample_id: str | None = None) -> dict[str, Any]:
    """回滚指定 sample_id（默认回滚最新一条样本），并由剩余样本精确重算球面质心。"""
    with _LOCK:
        found = _find_profile(name_or_id)
        if not found:
            raise SpeakerError("speaker_not_found", f"说话人「{name_or_id}」不存在")
        pfile, rec = found
        samples = list(rec.get("samples") or [])
        if len(samples) <= 1:
            raise SpeakerError("cannot_rollback_last_sample",
                               f"说话人「{rec['name']}」仅剩最后 1 条样本，无法继续回滚；如需删除请使用 vox speakers rm {rec['name']}")
        if sample_id:
            target_idx = next((i for i, s in enumerate(samples) if s.get("sample_id") == sample_id), None)
            if target_idx is None:
                raise SpeakerError("sample_not_found", f"说话人「{rec['name']}」中不存在样本 {sample_id}")
            removed = samples.pop(target_idx)
        else:
            removed = samples.pop()

        new_centroid = _compute_centroid(samples, int(rec["dim"]))
        rec["samples"] = samples
        rec["sample_count"] = len(samples)
        rec["total_duration_sec"] = round(sum(float(s.get("duration_sec") or 0.0) for s in samples), 3)
        rec["centroid"] = _vec_to_list(new_centroid)
        rec["updated_at"] = _now_iso()
        _write_json_0600(pfile, rec)
        return {
            **_summary(rec),
            "removed_sample_id": removed["sample_id"],
            "removed_duration_sec": removed.get("duration_sec"),
        }


def remove_speaker(name_or_id: str) -> dict[str, Any]:
    with _LOCK:
        found = _find_profile(name_or_id)
        if not found:
            raise SpeakerError("speaker_not_found", f"说话人「{name_or_id}」不存在")
        pfile, rec = found
        pfile.unlink(missing_ok=True)
        return {"id": rec["id"], "name": rec["name"], "deleted": True}


# ---------- 转写说话人匹配与候选向量导出 ----------
def _non_overlapping_windows(segments: list[dict[str, Any]]) -> dict[str, list[tuple[float, float]]]:
    """按说话人聚类分句区间：剔除多人重叠区，并在紧邻换人边界内缩 0.12 秒以降低尾音串扰。"""
    labeled = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        s, e = float(seg.get("start") or 0.0), float(seg.get("end") or 0.0)
        if e <= s:
            continue
        spk = str(seg.get("speaker") or "").strip() or "S01"
        labeled.append((s, e, spk))

    labeled.sort(key=lambda x: (x[0], x[1]))
    by_spk: dict[str, list[tuple[float, float]]] = {}
    n = len(labeled)
    for i, (s, e, spk) in enumerate(labeled):
        by_spk.setdefault(spk, [])
        cur_s, cur_e = s, e
        # 扣除其他说话人的重叠时间窗
        intervals = [(cur_s, cur_e)]
        for j, (os_, oe_, ospk) in enumerate(labeled):
            if i == j or ospk == spk or oe_ <= cur_s or os_ >= cur_e:
                continue
            next_iv: list[tuple[float, float]] = []
            for a, b in intervals:
                if oe_ <= a or os_ >= b:
                    next_iv.append((a, b))
                else:
                    if os_ > a:
                        next_iv.append((a, os_))
                    if oe_ < b:
                        next_iv.append((oe_, b))
            intervals = next_iv
            if not intervals:
                break
        # 紧邻换人边界内缩 0.12 秒（仅对足够长的片段内缩，避免短句被切空）
        prev_diff = i > 0 and labeled[i - 1][2] != spk and (s - labeled[i - 1][1]) < 0.3
        next_diff = i + 1 < n and labeled[i + 1][2] != spk and (labeled[i + 1][0] - e) < 0.3
        for a, b in intervals:
            dur = b - a
            if dur > 1.5:
                if prev_diff and abs(a - s) < 1e-3:
                    a += 0.12
                if next_diff and abs(b - e) < 1e-3:
                    b -= 0.12
            if b - a >= 0.25:
                by_spk[spk].append((a, b))
    return by_spk


def identify_audio(
    audio_src: Path,
    segments: list[dict[str, Any]] | None = None,
    *,
    threshold: float = DEFAULT_IDENTIFY_THRESHOLD,
    export_path: Path | None = None,
    model: str | None = None,
    top_k: int = 3,
    is_wav16k: bool = False,
) -> dict[str, dict[str, Any]]:
    """对转写分段中的每个说话人提取聚合向量并与 ~/.vox/speakers/ 比对；可选以 0600 落盘候选向量 JSON。"""
    thr = _validate_threshold(threshold, "identify_threshold")

    m = _sv_model(model)
    eng = engines.get(m)
    dim = int(m.get("dim") or 192)
    wav = _read_wav16k(Path(audio_src)) if is_wav16k else _load_audio_16k(Path(audio_src))
    audio_dur = wav.size / 16000.0

    if segments and any(isinstance(s, dict) and float(s.get("end") or 0) > float(s.get("start") or 0) for s in segments):
        windows_by_spk = _non_overlapping_windows(segments)
    else:
        windows_by_spk = {"S01": [(0.0, audio_dur)]} if audio_dur > 0 else {}

    with _LOCK:
        profiles = [p for p in _all_profiles() if p.get("model") == m["id"] and int(p.get("dim") or 0) == dim]
    gallery = [(p, _normalize_vec(p["centroid"], expected_dim=dim)) for p in profiles]

    identities: dict[str, dict[str, Any]] = {}
    exported_speakers: dict[str, dict[str, Any]] = {}

    for spk, wins in windows_by_spk.items():
        # 按片段时长从长到短挑选至多 30 秒干净语音，减少大量半秒语气词噪声
        ranked = sorted(wins, key=lambda iv: iv[1] - iv[0], reverse=True)
        chosen: list[tuple[float, float]] = []
        acc_win_sec = 0.0
        for a, b in ranked:
            if acc_win_sec >= 30.0 and chosen:
                break
            chosen.append((a, b))
            acc_win_sec += b - a
        chosen.sort(key=lambda iv: iv[0])

        chunks = [wav[max(0, int(round(a * 16000))):min(wav.size, int(round(b * 16000)))] for a, b in chosen]
        used_meta = [{"start": round(a, 3), "end": round(b, 3), "duration_sec": round(b - a, 3)} for a, b in chosen]

        try:
            vec, speech_sec, consistency = _embed_chunks(eng, chunks, min_sec=MIN_IDENTIFY_SEC, sr=16000)
        except SpeakerError:
            identities[spk] = {
                "matched": False,
                "name": None,
                "speaker_id": None,
                "confidence": None,
                "top_candidates": [],
                "speech_sec": 0.0,
                "segments_used": used_meta,
            }
            continue

        raw_scored = [
            (float(np.clip(np.dot(vec, cvec), -1.0, 1.0)), prof)
            for prof, cvec in gallery
        ]
        raw_scored.sort(key=lambda x: x[0], reverse=True)
        is_tie = len(raw_scored) >= 2 and abs(raw_scored[0][0] - raw_scored[1][0]) < 1e-6
        top_cands = [{"id": p["id"], "name": p["name"], "score": round(sc, 4)} for sc, p in raw_scored[:top_k]]
        best = top_cands[0] if top_cands else None

        low_cons = consistency is not None and consistency < LOW_CONSISTENCY_FLOOR
        matched = bool(raw_scored and raw_scored[0][0] >= thr and not low_cons and not is_tie)

        info: dict[str, Any] = {
            "matched": matched,
            "name": best["name"] if matched else None,
            "speaker_id": best["id"] if matched else None,
            "confidence": best["score"] if best else None,
            "top_candidates": top_cands,
            "speech_sec": round(speech_sec, 3),
            "segments_used": used_meta,
        }
        if consistency is not None:
            info["consistency"] = round(consistency, 4)
        if low_cons:
            info["low_consistency"] = True
        identities[spk] = info

        exported_speakers[spk] = {
            "speaker_label": spk,
            **info,
            "vector": _vec_to_list(vec),
        }

    if export_path is not None:
        export_doc = {
            "schema": 1,
            "created_at": _now_iso(),
            "model": m["id"],
            "dim": dim,
            "audio_duration_sec": round(audio_dur, 3),
            "identify_threshold": round(thr, 4),
            "speakers": exported_speakers,
        }
        _write_json_0600(Path(export_path).expanduser(), export_doc)

    return identities
