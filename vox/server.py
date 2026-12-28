"""vox serve：本地服务，一个端口承载三样东西——
  /           WebUI
  /api/*      原生 API（WebUI 用的就是它，Agent 也可以用）
  /v1/*       OpenAI 兼容 API：POST /v1/audio/speech、GET /v1/models
  /llms.txt   给 Agent 看的接口说明
默认只监听 127.0.0.1。
"""
from __future__ import annotations

import email.policy
import json
import os
import posixpath
import re
import signal
import subprocess
import sys
import tempfile
import traceback
from email.parser import BytesParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import audio, catalog, clones, hub, paths, speakers, stt

WEB = Path(__file__).parent / "web"
MAX_UPLOAD = 1 << 30   # 上传的音频 / 视频最大 1 GB（整个读进内存；更长的录音先切段或压缩）


def llms_txt(base: str) -> str:
    ms = "\n".join(f"- {m['id']}{'（短名 ' + m['alias'] + '）' if m.get('alias') and m['alias'] != m['id'] else ''}：{m['name']}，参数 {', '.join(m['params'])}" for m in hub.models(mine=True))
    return f"""# vox

> 本地语音服务：统一接口调用多个语音合成（TTS）和语音识别（STT）模型。OpenAI 兼容，CLI / HTTP / WebUI 用同一套模型 ID、音色 ID 和参数名。

## 已添加的模型（能直接调用的）
{ms}
全部模型（含未下载、未连接）：GET /api/models；只看已添加的：?mine=1；只看某家：?provider=

## 合成（OpenAI 兼容）
POST {base}v1/audio/speech
{{"model": "local/qwen3", "input": "你好", "voice": "serena", "instructions": "轻快友好", "speed": 1.0, "response_format": "mp3"}}
扩展参数：seed（可复现）、lang、temperature、top_p、top_k、repetition_penalty；cache=false 跳过缓存重新合成（同样的请求默认直接返回上次的结果）。voice 也可写音色引用：预置音色 "qwen3:serena"、预设 "preset:<id>"、克隆音色 "clone:<id>"（要用支持克隆的模型；不写 model 时用默认的克隆模型）。
第一次在会收费的云端（如 MiniMax）用克隆音色会被拒绝并说明费用，确认后加 "accept_fee": true 重发。
返回音频字节；响应头 X-Vox-Id、X-Vox-Seed、X-Vox-Duration。

## 识别（OpenAI 兼容）
POST {base}v1/audio/transcriptions   multipart：file（音频 / 视频）、model、language、prompt、response_format、timestamp_granularities[]
response_format：json（默认）/ text / srt / vtt / verbose_json（分句与逐词时间戳）/ diarized_json（带说话人，需模型支持）
不填 model 用默认识别模型。识别模型见 GET /api/models?task=stt。

## 原生 API（JSON）
POST /api/transcribe             multipart：file + model / language / prompt / hotwords（逗号分隔）/ words / diarize / identify / identify_threshold / cache；返回完整转写记录
GET  /api/speakers               已注册说话人声纹列表（仅摘要元数据，不暴露原始向量、不留原声）；GET /api/speakers/<name> 摘要详情；POST /api/speakers/delete {{"name"}}
GET  /api/transcripts?limit=     转写记录；GET /api/transcripts/<id>?format=txt|srt|vtt|json 全文或导出；GET /api/transcripts/<id>/audio 原音频（压缩副本）；POST /api/transcripts/delete {{"id"}}
GET  /api/models                 模型与状态（not_downloaded / downloading / ready / loaded / needs_key），mine 表示在已添加的模型里
POST /api/models/add {{"model"}} 或 {{"provider","remote"}}   添加模型（本地 = 开始下载）；GET /api/models/pull?model= 查下载进度
POST /api/models/remove {{"model","delete_files"?}}   移除模型（本地要 delete_files: true，会删除模型文件）
POST /api/providers/discover {{"provider"}}   在线查询这家现在提供的模型（本地 = HuggingFace）
POST /api/models/load | /api/models/unload {{"model"}}
GET  /api/voices?model=&lang=&gender=&q=   音色库
POST /api/voices/sample {{"ref": "qwen3:serena"}}   生成 / 取音色样本
POST /api/speech {{同 /v1/audio/speech}}   返回 JSON：id、request（含实际种子）、dur、url
GET  /api/history?limit=&star=   POST /api/history/update {{"id","star"|"delete"}}   POST /api/asr {{"id"}}
GET/POST /api/presets            预设（音色 + 语气 + 语速 + 种子）；POST /api/presets/delete {{"id"}}
GET  /api/clones                 克隆音色；GET /clones/<id>/sample.wav 原始录音
POST /api/clones                 multipart：file（参考录音，10–20 秒、一个人）+ name / model（首选模型）/ text（文字稿，留空自动识别）/ lang / consent（同意声明录音，部分云端需要）
POST /api/clones/update {{"id","name"?,"text"?,"model"?}}；POST /api/clones/consent（multipart：id + consent）；POST /api/clones/delete {{"id"}}（顺带删除云端注册的音色）
GET  /api/status                 服务状态、已加载模型、内存
GET  /api/providers              Provider 与连接状态；POST /api/keys {{"env","value"}} 保存凭证（不会回显）
GET  /api/registry | POST /api/registry/update   模型注册表版本 / 拉取新版
POST /api/providers/add {{"id","config":{{"name","base_url","auth","instructions","native_speed","fetch_voices","voices","model_filter"}},"key"?,"overwrite"?}}
     自定义 Provider（OpenAI 兼容：自建服务、代理、新厂商）；POST /api/providers/test 同样的参数只试连不保存；POST /api/providers/remove {{"id"}}
GET  /v1/audio/voices?model=     音色列表（扩展，与 Kokoro-FastAPI 同写法）：另一台 vox 可以把这台当自定义 Provider 接入

## CLI 等价
vox models --json | vox models --all | vox models fetch openrouter | vox models add <模型 ID> | vox voices -m qwen3 --json | vox say "你好" -m qwen3 -v serena -i "轻快友好" --json
vox models --task stt --all | vox transcribe 会议.m4a -m qwen3-asr -o 会议.txt | vox transcribe 访谈.mp3 -m whisper-turbo -f srt | vox transcripts
"""


_LOCAL_ORIGIN_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)


def _is_speaker_route(raw_path: str) -> bool:
    dec = unquote(urlparse(raw_path).path)
    norm = posixpath.normpath(dec)
    return (
        dec == "/api/speakers"
        or dec.startswith("/api/speakers/")
        or norm == "/api/speakers"
        or norm.startswith("/api/speakers/")
    )


def _is_local_origin(origin: str | None) -> bool:
    return bool(origin and _LOCAL_ORIGIN_RE.fullmatch(origin.strip()))


class Handler(SimpleHTTPRequestHandler):
    server_version = "vox"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    def log_message(self, fmt, *args):
        if self.path.startswith(("/api/", "/v1/")):
            super().log_message(fmt, *args)

    def _check_speaker_origin(self) -> bool:
        if not _is_speaker_route(self.path):
            return True
        origin = self.headers.get("Origin") if self.headers else None
        if origin and not _is_local_origin(origin):
            self._json({"error": "声纹接口仅允许本机来源访问"}, 403)
            return False
        return True

    def end_headers(self):
        if _is_speaker_route(self.path):
            origin = self.headers.get("Origin") if getattr(self, "headers", None) else None
            if _is_local_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin.strip())
                self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")  # 方便本机其他页面 / 工具调用
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Expose-Headers", "X-Vox-Id, X-Vox-Seed, X-Vox-Duration")
        if getattr(self, "_static", False):   # 网页文件：每次先问服务端（没变就回 304），升级后不会继续用浏览器缓存里的旧版
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_OPTIONS(self):
        if not self._check_speaker_origin():
            return
        self.send_response(204)
        self.end_headers()

    # ---- 响应工具 ----
    def _json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, f: Path, ctype: str, extra: dict | None = None, cache=True):
        data = f.read_bytes()
        # 支持 Range：长音频点句跳转时浏览器按区间取，没有它 Chrome 跳不到没缓冲的位置
        rg = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if rg and (rg[1] or rg[2]):
            n = len(data)
            a, b = (int(rg[1]), int(rg[2]) if rg[2] else n - 1) if rg[1] else (max(0, n - int(rg[2])), n - 1)
            if a >= n:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{n}")
                self.end_headers()
                return
            b = min(b, n - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{n}")
            data = data[a:b + 1]
        else:
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if cache:
            self.send_header("Cache-Control", "max-age=31536000, immutable")
        for k, v in (extra or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            raise hub.VoxError("请求体不是合法 JSON")

    def _run(self, fn, openai=False):
        try:
            res = fn()
            if res is not None:
                self._json(res)
        except (hub.VoxError, SystemExit, ValueError) as e:
            msg = str(e)
            self._json({"error": {"message": msg, "type": "invalid_request_error"}} if openai else {"error": msg}, 400)
        except Exception as e:
            traceback.print_exc()
            self._json({"error": {"message": str(e), "type": "server_error"}} if openai else {"error": f"{type(e).__name__}: {e}"}, 500)

    # ---- 路由 ----
    def do_GET(self):
        if not self._check_speaker_origin():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p == "/llms.txt":
            body = llms_txt(f"http://{self.headers.get('Host', '127.0.0.1')}/").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if p == "/v1/audio/voices":   # 扩展：音色列表（与 Kokoro-FastAPI 等服务同一写法），别的 vox 或工具可以把 vox 当 Provider 接入
            return self._run(lambda: {"voices": [{"id": v["voice"] if q.get("model") else v["ref"], "name": v["name"], "gender": v["gender"],
                                                  "lang": v["lang"], "description": v["description"]}
                                                 for v in hub.voices(model=q.get("model"), with_samples=False) if v["kind"] == "builtin"]}, openai=True)
        if p == "/v1/models":
            return self._run(lambda: {"object": "list", "data": [
                {"id": m["id"], "object": "model", "created": 0, "owned_by": m["provider"], "status": m["status"]} for m in hub.models(mine=True)]}, openai=True)
        routes = {
            "/api/status": hub.status,
            "/api/models": lambda: hub.models(q.get("provider"), {"1": True, "0": False}.get(q.get("mine", "")), q.get("task")),
            "/api/transcripts": lambda: stt.records(int(q["limit"]) if q.get("limit") else None),
            "/api/registry": hub.registry_info,
            "/api/models/pull": lambda: hub.pull_status(q.get("model", "")),
            "/api/voices": lambda: hub.voices(model=q.get("model"), lang=q.get("lang"), gender=q.get("gender"), q=q.get("q")),
            "/api/history": lambda: hub.history(int(q["limit"]) if q.get("limit") else None, {"1": True, "0": False}.get(q.get("star", ""))),
            "/api/presets": hub.presets,
            "/api/clones": lambda: [{**c, "sample": f"/clones/{c['id']}/sample.wav"} for c in clones.records()],
            "/api/speakers": speakers.list_speakers,
            "/api/settings": hub.settings,
            "/api/catalog": lambda: {"instructions": catalog.INSTRUCTION_EXAMPLES, "design": catalog.DESIGN_EXAMPLES},
            "/api/providers": hub.provider_list,
        }
        if p in routes:
            return self._run(routes[p])
        m = re.fullmatch(r"/api/transcripts/([0-9a-f]{16})/audio", p)
        if m:
            f = stt.audio_path(m[1])
            return self._file(f, "audio/mp4", cache=False) if f else self.send_error(404)
        m = re.fullmatch(r"/api/transcripts/([0-9a-f]{16})", p)
        if m:
            return self._run(lambda: self._transcript(m[1], q.get("format", "json"), bool(q.get("download"))))
        if p.startswith("/api/speakers/"):
            target = unquote(p[len("/api/speakers/"):])
            return self._run(lambda: speakers.show_speaker(target, include_vectors=False))
        m = re.fullmatch(r"/clones/([\w\u4e00-\u9fff-]{1,64})/sample\.wav", unquote(p))
        if m:
            f = clones.DIR / m[1] / "sample.wav"
            return self._file(f, "audio/wav", cache=False) if f.exists() else self.send_error(404)   # 同一个 ID 可以重录，不能长缓存
        m = re.fullmatch(r"/(clips|samples)/([0-9a-f]{16})\.(wav|mp3|flac|opus|aac)", p)
        if m:
            f = (hub.CLIPS if m[1] == "clips" else hub.SAMPLES) / f"{m[2]}.wav"
            if not f.exists():
                return self.send_error(404)
            f = audio.convert(f, m[3])
            return self._file(f, audio.FORMATS[m[3]], {"Content-Disposition": f'inline; filename="vox-{m[2]}.{m[3]}"'})
        if p in ("/voices", "/playground", "/compare", "/transcribe", "/models", "/providers", "/api-docs") or p.startswith("/models/"):
            self.path = "/index.html"
        self._static = True
        return super().do_GET()

    def do_POST(self):
        if not self._check_speaker_origin():
            return
        p = urlparse(self.path).path
        if p == "/v1/audio/speech":
            return self._run(self._openai_speech, openai=True)
        if p == "/v1/audio/transcriptions":
            return self._run(self._openai_transcribe, openai=True)
        if p == "/api/clones":   # 新建克隆音色：file = 参考录音，consent = 同意声明录音（可选），name / text / lang
            return self._run(self._clone_upload)
        if p == "/api/clones/consent":   # 给已有的克隆音色补交同意声明录音：id + consent
            return self._run(self._clone_consent)
        if p == "/api/transcribe":
            return self._run(lambda: self._upload(lambda f, fn, form: stt.transcribe(f, {
                **{k: form.get(k) for k in ("model", "language", "prompt", "hotwords", "words", "diarize", "identify", "identify_threshold")},
                **({"cache": False} if str(form.get("cache")).lower() in ("false", "0") else {})}, source=form.get("source") or "webui", filename=fn)))
        routes = {
            "/api/speech": lambda b: self._speech_json(b),
            "/api/models/pull": lambda b: hub.pull(b.get("model", ""), background=True),
            "/api/models/load": lambda b: hub.load(b.get("model", "")),
            "/api/models/unload": lambda b: hub.unload(b.get("model", "")),
            "/api/voices/sample": lambda b: hub.sample(b.get("ref", "")),
            "/api/history/update": lambda b: (hub.update_history(b.get("id", ""), b.get("star"), bool(b.get("delete"))), {"ok": True})[1],
            "/api/asr": lambda b: {"id": b.get("id"), "text": hub.asr(b.get("id", ""))},
            "/api/presets": lambda b: hub.save_preset(b.get("name", "").strip() or "未命名预设", b.get("request", {}), b.get("id")),
            "/api/presets/delete": lambda b: (hub.delete_preset(b.get("id", "")), {"ok": True})[1],
            "/api/clones/update": lambda b: hub.update_clone(b.get("id", ""), b.get("name"), b.get("text"), model=b.get("model") or None),
            "/api/clones/delete": lambda b: hub.delete_clone(b.get("id", "")),
            "/api/settings": lambda b: hub.set_settings(sample_text=b.get("sample_text"), favorites=b.get("favorites")),
            "/api/keys": lambda b: hub.set_key(b.get("env", ""), b.get("value", "")),
            "/api/keys/delete": lambda b: hub.delete_key(b.get("env", "")),
            "/api/voices/refresh": lambda b: {"model": b.get("model"), "count": hub.refresh_voices(b.get("model", ""))},
            "/api/estimate": lambda b: hub.estimate(hub.normalize(b)),
            "/api/providers/discover": lambda b: hub.discover(b.get("provider", "")),
            "/api/models/add": lambda b: hub.add_model(b.get("model"), b.get("provider"), b.get("remote"), b.get("name"), b.get("task") or "tts"),
            "/api/models/remove": lambda b: hub.remove_model(b.get("model", ""), bool(b.get("delete_files"))),
            "/api/registry/update": lambda b: hub.registry_update(b.get("url")),
            "/api/providers/add": lambda b: hub.provider_save(b.get("id", ""), b.get("config", {}), b.get("key"), bool(b.get("overwrite"))),
            "/api/providers/remove": lambda b: hub.provider_remove(b.get("id", "")),
            "/api/providers/test": lambda b: hub.provider_test(b.get("config"), b.get("id"), b.get("key")),
            "/api/transcripts/delete": lambda b: stt.delete(b.get("id", "")),
            "/api/speakers/delete": lambda b: speakers.remove_speaker(b.get("name") or b.get("id") or ""),
            "/api/speakers/rollback": lambda b: speakers.rollback_speaker(b.get("name") or b.get("id") or "", b.get("sample_id")),
        }
        if p not in routes:
            return self.send_error(404)
        self._run(lambda: routes[p](self._body()))

    # ---- 上传与识别 ----
    def _form(self):
        """解析 multipart/form-data：返回 (字段 {名: 值，同名多值为列表}, 文件 {名: (文件名, 字节)})。"""
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            raise hub.VoxError("请用 multipart/form-data 上传，音频放在 file 字段")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise hub.VoxError(f"文件太大（{n / 1e9:.1f} GB），上限 {MAX_UPLOAD / 1e9:.0f} GB；可以先切段或压缩")
        msg = BytesParser(policy=email.policy.HTTP).parsebytes(f"Content-Type: {ctype}\r\n\r\n".encode() + self.rfile.read(n))
        fields, files = {}, {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True) or b""
            if part.get_filename() is not None:
                files[name] = (part.get_filename(), data)
            else:
                v = data.decode("utf-8", "replace")
                if name in fields:   # 同名字段（如 timestamp_granularities[]）收成列表
                    fields[name] = (fields[name] if isinstance(fields[name], list) else [fields[name]]) + [v]
                else:
                    fields[name] = v
        return fields, files

    def _upload(self, fn):
        """上传的文件先落到临时目录（保留扩展名，ffmpeg 靠它判断格式），再交给 fn(路径, 原文件名, 字段)。"""
        form, files = self._form()
        if "file" not in files:
            raise hub.VoxError("缺少 file 字段（要识别的音频或视频）")
        name, data = files["file"]
        with tempfile.TemporaryDirectory(prefix="vox-upload-") as d:
            f = Path(d) / ("upload" + Path(name or "").suffix.lower()[:8])
            f.write_bytes(data)
            return fn(f, Path(name or "upload").name, form)

    def _clone_upload(self):
        form, files = self._form()
        if "file" not in files:
            raise hub.VoxError("缺少 file 字段（参考录音）")
        with tempfile.TemporaryDirectory(prefix="vox-clone-") as d:
            def keep(key):
                if key not in files:
                    return None
                name, data = files[key]
                f = Path(d) / (key + Path(name or "").suffix.lower()[:8])
                f.write_bytes(data)
                return f
            src, consent = keep("file"), keep("consent")
            return hub.create_clone(src, form.get("name") or "", text=form.get("text"), lang=form.get("lang") or None, consent=consent,
                                    filename=Path(files["file"][0] or "upload").name, cid=form.get("id") or None, model=form.get("model") or None)

    def _clone_consent(self):
        form, files = self._form()
        key = "consent" if "consent" in files else "file"
        if key not in files:
            raise hub.VoxError("缺少 consent 字段（同意声明录音）")
        name, data = files[key]
        with tempfile.TemporaryDirectory(prefix="vox-clone-") as d:
            f = Path(d) / ("consent" + Path(name or "").suffix.lower()[:8])
            f.write_bytes(data)
            return hub.update_clone(form.get("id", ""), consent=f)

    def _openai_transcribe(self):
        def run(f, name, form):
            fmt = form.get("response_format") or "json"
            if fmt not in ("json", "text", "srt", "vtt", "verbose_json", "diarized_json"):
                raise hub.VoxError(f"response_format 不支持 {fmt}")
            gran = form.get("timestamp_granularities[]") or []
            gran = gran if isinstance(gran, list) else [gran]
            rec = stt.transcribe(f, {"model": form.get("model"), "language": form.get("language"), "prompt": form.get("prompt"),
                                     "words": "word" in gran, "diarize": fmt == "diarized_json"}, source="api", filename=name)
            if fmt in ("text", "srt", "vtt"):
                body = stt.render(rec, "txt" if fmt == "text" else fmt).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/vtt; charset=utf-8" if fmt == "vtt" else "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Vox-Id", rec["id"])
                self.end_headers()
                self.wfile.write(body)
                return None
            if fmt == "json":
                return {"text": rec["text"]}
            segs = [{"id": i, "start": s["start"], "end": s["end"], "text": s["text"], **({"speaker": s["speaker"]} if s.get("speaker") else {})}
                    for i, s in enumerate(rec["segments"] if rec.get("timed") else [])]
            if fmt == "diarized_json":
                return {"text": rec["text"], "duration": rec["duration"], "segments": segs}
            return {"task": "transcribe", "language": rec.get("language"), "duration": rec["duration"], "text": rec["text"], "segments": segs,
                    **({"words": rec["words"]} if rec.get("words") else {})}
        return self._upload(run)

    def _transcript(self, cid, fmt, download):
        rec = stt.get(cid)
        if fmt == "json" and not download:
            return rec
        body = stt.render(rec, fmt).encode()
        self.send_response(200)
        self.send_header("Content-Type", {"vtt": "text/vtt", "json": "application/json"}.get(fmt, "text/plain") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if download:
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(Path(rec['file']).stem + '.' + fmt)}")
        self.end_headers()
        self.wfile.write(body)
        return None

    def _speech_json(self, b):
        rec = hub.speak(b, source=b.pop("source", "webui") if isinstance(b, dict) else "webui")
        return {**{k: v for k, v in rec.items() if k != "file"}, "url": f"/clips/{rec['id']}.wav"}

    def _openai_speech(self):
        b = self._body()
        fmt = b.pop("response_format", "mp3")
        b.pop("stream_format", None)
        if fmt not in audio.FORMATS:
            raise hub.VoxError(f"response_format 不支持 {fmt}，可选：{', '.join(audio.FORMATS)}")
        rec = hub.speak(b, source="api")
        f = audio.convert(Path(rec["file"]), fmt)
        self._file(f, audio.FORMATS[fmt], {"X-Vox-Id": rec["id"], "X-Vox-Seed": rec["request"].get("seed", ""), "X-Vox-Duration": rec["dur"]}, cache=False)


def _announce(host, port):
    """把地址写进数据目录的 server.json：同一份数据的 CLI 据此找到这个服务，数据目录不同的就找不到它。"""
    reach = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    paths.HOME.mkdir(parents=True, exist_ok=True)
    paths.SERVER_FILE.write_text(json.dumps({"url": f"http://{reach}:{port}", "pid": os.getpid(), "home": str(paths.HOME)}))


def _retract():
    try:
        if json.loads(paths.SERVER_FILE.read_text()).get("pid") == os.getpid():
            paths.SERVER_FILE.unlink()
    except (OSError, ValueError):
        pass


def serve(host="127.0.0.1", port=8765, open_browser=False):
    srv = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    _announce(host, port)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # kill 时也走 finally，清掉 server.json
    print(f"vox 已启动：{url}\n  WebUI  {url}\n  OpenAI 兼容  {url}v1/audio/speech\n  Agent 说明  {url}llms.txt\n  数据  {paths.HOME}\n  Ctrl+C 退出", flush=True)
    if open_browser:
        subprocess.Popen(["open", url])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _retract()
