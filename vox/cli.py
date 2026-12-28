"""vox：语音合成（TTS）与语音识别（STT）命令行。与 WebUI / HTTP API 共用同一套模型 ID、音色引用和参数名；所有命令都支持 --json。

  vox models                      已添加的模型（能直接用的）；--all 含未下载、未连接的；-p gemini 只看一家；--task stt 只看识别模型
  vox models fetch openrouter     在线查询这家现在提供的模型（local = HuggingFace）
  vox models add qwen3            添加模型：本地 = 下载，云端 = 加入清单；未登记的写 provider/模型名
  vox models rm <模型 ID>          移除模型（本地要加 --delete-files，会删除模型文件）
  vox models update               拉取新版模型注册表（只是数据，不含代码）
  vox voices -m qwen3             音色库
  vox sample qwen3:serena --play  试听音色样本
  vox say "你好" -m qwen3 -v serena -i "轻快友好" -o hi.mp3 --play
  vox history --star              历史（与 WebUI 共享）
  vox batch script.json -o vo/    多角色脚本批量合成
  vox transcribe 会议.m4a          语音识别（音频 / 视频）；-m qwen3-asr 选模型，--diarize --identify 匹配本地声纹
  vox speakers                    本地说话人声纹（仅存不可逆向量）：list / show / add / enroll / rollback / rm
  vox transcripts                 转写记录；vox transcripts show <id> -f srt 导出
  vox keys set MINIMAX_API_KEY    配置云端 Provider 的 Key（输入不回显）
  vox providers add my-kokoro --base-url http://127.0.0.1:8880/v1 --no-key
                                  自定义 Provider（OpenAI 兼容：自建服务、代理、新厂商）
  vox serve --open                本地服务：WebUI + OpenAI 兼容 API

vox 服务在运行时（默认 http://127.0.0.1:8765），say / transcribe / sample / load / unload 会交给服务执行，直接用已加载的模型。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import paths


def _find_server():
    """VOX_URL 明确指定的服务直接用；否则看当前数据目录的 server.json（服务启动时写、退出时删），最后才试默认端口。"""
    if os.environ.get("VOX_URL"):
        return os.environ["VOX_URL"].rstrip("/"), True
    try:
        info = json.loads(paths.SERVER_FILE.read_text())
        os.kill(info["pid"], 0)
        return info["url"].rstrip("/"), False
    except ProcessLookupError:
        paths.SERVER_FILE.unlink(missing_ok=True)   # 服务没正常退出留下的
    except (OSError, ValueError, KeyError):
        pass
    return "http://127.0.0.1:8765", False


SERVER, _EXPLICIT = _find_server()
_SAME_HOME = None   # 第一次调用服务时核对：服务用的数据目录必须和本进程一致，否则改的是别人的数据
GEN = ("temperature", "top_p", "top_k", "repetition_penalty")


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


def _out(a, data, human):
    """--json 时输出 JSON，否则调用 human() 打印给人看的格式。"""
    if getattr(a, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=1))
    else:
        human()


def _server(path, body=None, timeout=600):
    """调用正在运行的 vox 服务；没在运行返回 None。"""
    global _SAME_HOME
    if os.environ.get("VOX_NO_SERVER"):
        return None
    if _SAME_HOME is None:
        _SAME_HOME = _EXPLICIT or _check_home()
    if not _SAME_HOME:
        return None
    try:
        req = urllib.request.Request(SERVER + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        msg = json.loads(e.read() or b"{}").get("error", str(e))
        raise SystemExit(f"✗ {msg}")
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return None


def _check_home():
    try:
        with urllib.request.urlopen(SERVER + "/api/status", timeout=3) as r:
            home = json.loads(r.read()).get("home")
    except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError):
        return False   # 没有服务在跑
    if home and Path(home).expanduser().resolve() == paths.HOME.resolve():
        return True
    _log(f"注意：{SERVER} 上的 vox 服务用的是另一个数据目录（{home}），本次不经过它，直接在本进程里处理（{paths.HOME}）。"
         "确实要用那个服务，请设置 VOX_URL。")
    return False


def _hub():
    from . import hub

    return hub


def _fmt_size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e8 else f"{n / 1e6:.0f} MB"


STATUS_LABEL = {"loaded": "已加载", "ready": "可用", "not_downloaded": "未下载", "downloading": "下载中", "needs_key": "未连接"}


# ---------- 模型 ----------
def cmd_models(a):
    hub = _hub()
    act, tgt = a.action or "list", a.target
    if act in ("fetch", "add", "rm") and not tgt:
        raise SystemExit(f"vox models {act} 缺少参数，例如 " + {"fetch": "vox models fetch openrouter", "add": "vox models add qwen3", "rm": "vox models rm openai/gpt-4o-mini-tts"}[act])
    if act == "fetch":
        r = _server("/api/providers/discover", {"provider": tgt}) or _call(hub.discover, tgt)
        return _out(a, r, lambda: [print(f"✓ 查询到 {r['found']} 个模型"), _print_models(r["models"])])
    if act == "add":
        m = hub.catalog.find_model(tgt)
        if m and m["provider"] == "local" and _server("/api/status") is None:   # 没有服务在跑：本进程前台下载
            return _out(a, _call(hub.pull, tgt, False), lambda: None)
        task = a.task or "tts"   # 只在手动添加未登记的云端模型时有意义：说明它是合成还是识别模型
        r = _server("/api/models/add", {"model": tgt, "name": a.name, "task": task}) or _call(hub.add_model, tgt, name=a.name, task=task)
        if r.get("state"):   # 本地模型：开始下载
            return _out(a, r, lambda: print(f"↓ 开始下载 {r['model']}。查看进度：vox status，或网页「模型」页"))
        return _out(a, r, lambda: print(f"✓ 已添加：{r['model']}"))
    if act == "rm":
        r = _server("/api/models/remove", {"model": tgt, "delete_files": a.delete_files}) or _call(hub.remove_model, tgt, a.delete_files)
        return _out(a, r, lambda: print(f"✓ 已移除：{r['model']}" + (f"（已删除 {r['deleted']}）" if r.get("deleted") else "")))
    if act == "update":
        r = _server("/api/registry/update", {"url": tgt}) or _call(hub.registry_update, tgt)
        return _out(a, r, lambda: print(f"{'✓ 已更新' if r['changed'] else '已是最新'}：注册表 {r['updated']}（{r['providers']} 家 Provider，{r['models']} 个登记模型）"))
    qs = "&".join(x for x in (f"provider={a.provider}" if a.provider else "", "" if a.all else "mine=1", f"task={a.task}" if a.task else "") if x)
    ms = _server("/api/models?" + qs) or hub.models(a.provider, None if a.all else True, a.task)
    _out(a, ms, lambda: _print_models(ms) if ms else print("尚未添加模型。查看可下载或添加的模型：vox models --all"))


def _call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except ValueError as e:
        raise SystemExit(f"✗ {e}")


CAP_LABEL = {"tts": {"voices": "音色", "clone": "克隆", "instructions": "指令", "design": "设计", "seed": "种子"},
             "stt": {"segments": "分句", "words": "逐词", "diarize": "说话人", "hotwords": "热词", "prompt": "提示"},
             "sv": {"embed": "声纹"}}


def _print_models(ms):
    both = len({m.get("task", "tts") for m in ms}) > 1
    kind_map = {"tts": "合成 ", "stt": "识别 ", "sv": "声纹 "}
    for m in ms:
        task = m.get("task", "tts")
        caps = "、".join(t for k, t in CAP_LABEL.get(task, {}).items() if m["caps"].get(k))
        mark = "●" if m["mine"] else "○"
        kind = kind_map.get(task, "") if both else ""
        print(f"{mark} {kind}{m['id']:<44} {STATUS_LABEL.get(m['status'], m['status']):<5} {m['name']}  [{caps}]")


def cmd_pull(a):
    r = _call(_hub().pull, a.model, False, a.source)   # 前台下载，进度打到 stderr
    _out(a, r, lambda: None)


def cmd_load(a, unload=False):
    r = _server("/api/models/" + ("unload" if unload else "load"), {"model": a.model})
    if r is None:
        raise SystemExit("load / unload 作用于正在运行的 vox 服务，请先运行 vox serve")
    _out(a, r, lambda: print(f"✓ {r['model']} {STATUS_LABEL.get(r['status'], r['status'])}" + (f"（{r['seconds']}s）" if r.get("seconds") else "")))


# ---------- 音色 ----------
def cmd_voices(a):
    qs = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in {"model": a.model, "lang": a.lang, "gender": a.gender, "q": a.query}.items() if v)
    vs = _server("/api/voices?" + qs) or _hub().voices(model=a.model, lang=a.lang, gender=a.gender, q=a.query)
    _out(a, vs, lambda: [print(f"{v['ref']:<22} {v['name']:<10} {v['gender'] or '-'} {v['lang'] or '-':<4} {v['description']}") for v in vs])


def cmd_sample(a):
    r = _server("/api/voices/sample", {"ref": a.ref})
    if r:
        r["file"] = str(_hub().SAMPLES / Path(r["url"]).name)
    else:
        r = _hub().sample(a.ref)
    _out(a, r, lambda: print(f"✓ {r['ref']}  {r['dur']}s  {r['file']}"))
    if a.play:
        subprocess.run(["afplay", r["file"]])


# ---------- 合成 ----------
def _request(a):
    req = {"model": a.model, "voice": a.voice, "instructions": a.instructions, "speed": a.speed, "seed": a.seed, "lang": a.lang,
           **{k: getattr(a, k) for k in GEN}}
    return {k: v for k, v in req.items() if v is not None}


def cmd_say(a):
    text = sys.stdin.read().strip() if a.text == "-" else a.text
    req = {**_request(a), "input": text, **({"cache": False} if a.no_cache else {}), **({"accept_fee": True} if a.accept_fee else {})}
    t = time.time()
    rec = None if a.local else _server("/api/speech", {**req, "source": "cli"})
    hub = _hub()
    rec = rec or hub.speak(req, source="cli")
    src = hub.clip_path(rec["id"])
    out = Path(a.output) if a.output else None
    if out:
        from . import audio

        shutil.copy2(audio.convert(src, out.suffix.lstrip(".").lower() or "wav"), out)
    rec = {**{k: v for k, v in rec.items() if k not in ("file", "url")}, "file": str(out or src)}
    _out(a, rec, lambda: _log(f"✓ {rec['file']}  {rec['dur']:.2f}s 音频，用时 {time.time() - t:.1f}s" + (f"，种子 {rec['request']['seed']}" if "seed" in rec["request"] else "")))
    if not a.json:
        print(rec["file"])
    if a.play:
        subprocess.run(["afplay", rec["file"]])


def _server_upload(path, file: Path, fields: dict, more: dict | None = None):
    """把本地文件以 multipart 上传给运行中的服务（和别的客户端走同一个接口）；没有服务在跑返回 None。more = {字段名: 文件} 是附带的其他文件。"""
    if os.environ.get("VOX_NO_SERVER") or not _server("/api/status"):
        return None
    from .providers.base import multipart

    body, ctype = multipart([(k, "true" if v is True else str(v)) for k, v in fields.items() if v not in (None, False, "", [])],
                            [("file", file)] + [(k, f) for k, f in (more or {}).items() if f])
    req = urllib.request.Request(SERVER + path, data=body, headers={"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"✗ {json.loads(e.read() or b'{}').get('error', str(e))}")


def cmd_transcribe(a):
    from . import stt

    fmt = a.format or (Path(a.output).suffix.lstrip(".").lower() if a.output and not Path(a.output).is_dir() else "") or "txt"
    if fmt not in stt.FORMATS:
        raise SystemExit(f"✗ 不支持的格式 {fmt}。可选格式：{', '.join(stt.FORMATS)}")
    files = [Path(f).expanduser() for f in a.files]
    many = len(files) > 1
    if many and a.output and not Path(a.output).is_dir():
        raise SystemExit("✗ 处理多个文件时，-o 须指定一个目录")
    if many and a.export_speaker_vectors and not Path(a.export_speaker_vectors).expanduser().is_dir():
        raise SystemExit("✗ 处理多个文件时，--export-speaker-vectors 须指定一个已存在的目录")
    req = {"model": a.model, "language": a.language, "prompt": a.prompt, "hotwords": a.hotwords, "words": a.words, "diarize": a.diarize}
    results = []
    for f in files:
        if not f.is_file():
            raise SystemExit(f"✗ 找不到文件：{f}")
        t = time.time()
        vec_dest = None
        if a.export_speaker_vectors:
            vp = Path(a.export_speaker_vectors).expanduser()
            vec_dest = (vp / f"{f.stem}.speakers.json") if (many or vp.is_dir()) else vp
        spk_req = {
            **({"identify": True} if a.identify else {}),
            **({"identify_threshold": a.identify_threshold} if a.identify_threshold is not None else {}),
            **({"export_speaker_vectors": str(vec_dest)} if vec_dest is not None else {}),
        }
        use_local = a.local or bool(spk_req)
        rec = None if use_local else _server_upload("/api/transcribe", f, {**req, "source": "cli", **({"cache": "false"} if a.no_cache else {})})
        rec = rec or _call(stt.transcribe, f, {**req, **spk_req, **({"cache": False} if a.no_cache else {})}, source="cli")
        text = _call(stt.render, rec, fmt)
        dest = (Path(a.output) / f"{f.stem}.{fmt}") if a.output and Path(a.output).is_dir() else Path(a.output) if a.output else None
        if dest:
            dest.write_text(text)
        results.append({**rec, **({"output": str(dest)} if dest else {}), **({"speaker_vectors_file": str(vec_dest)} if vec_dest else {})})
        if not a.json:
            _log(f"✓ {f.name}：{rec['duration']:.1f}s 音频，{rec['request']['model']}，用时 {time.time() - t:.1f}s{'（缓存）' if rec.get('cached') else ''}"
                 + (f"，{rec['cost']['text']}" if rec.get("cost") else "") + (f" → {dest}" if dest else ""))
            if not dest:
                print((f"== {f.name}\n" if many else "") + text, end="" if text.endswith("\n") else "\n")
    if a.json:
        print(json.dumps(results if many else results[0], ensure_ascii=False, indent=1))


def cmd_transcripts(a):
    from . import stt

    if a.action == "show":
        rec = _server(f"/api/transcripts/{a.id}") or _call(stt.get, a.id or "")
        return print(_call(stt.render, rec, a.format or "txt"), end="")
    if a.action == "rm":
        r = _server("/api/transcripts/delete", {"id": a.id}) or _call(stt.delete, a.id or "")
        return _out(a, r, lambda: print(f"✓ 已删除 {r['id']}"))
    rs = _server(f"/api/transcripts?limit={a.limit}") or stt.records(a.limit)
    _out(a, rs, lambda: [print(f"{r['id']}  {_pad(r['request']['model'], 32)} {r['duration'] or 0:7.1f}s  {_pad(r['file'][:20], 22)}  {r['preview'][:40]}") for r in rs]
         if rs else print("暂无转写记录。开始转写：vox transcribe <音频文件>"))


def _split_audio_and_segments(rest: list[str], initial_segments: list[str] | None) -> tuple[Path | None, list[str]]:
    segs = list(initial_segments or [])
    audio_candidates: list[str] = []
    seg_re = re.compile(r"^\d+(?:\.\d+)?:\d+(?:\.\d+)?(?:,\d+(?:\.\d+)?:\d+(?:\.\d+)?)*$")
    for tok in rest or []:
        p = Path(tok).expanduser()
        if segs and seg_re.fullmatch(tok) and not p.exists():
            segs.append(tok)
        else:
            audio_candidates.append(tok)
    if len(audio_candidates) > 1:
        raise ValueError(f"多余的参数：{', '.join(audio_candidates[1:])}（多个时间片段请写成 --segment s1:e1 --segment s2:e2）")
    return (Path(audio_candidates[0]).expanduser() if audio_candidates else None), segs


def cmd_speakers(a):
    from . import speakers

    act = a.action or "list"
    try:
        if act == "list":
            rs = speakers.list_speakers()
            return _out(
                a,
                rs,
                lambda: [print(f"{_pad(r['name'], 16)} {_pad(r['id'], 18)} {r['sample_count']:2d} 条样本  {r['total_duration_sec']:6.1f}s  {r['model']}") for r in rs]
                if rs else print("暂无已注册说话人。创建：vox speakers add <名称> <音频文件>"),
            )
        if not a.name:
            usage = {
                "show": "vox speakers show <名称>",
                "add": "vox speakers add <名称> <音频文件> [--segment start:end ...]",
                "enroll": "vox speakers enroll <名称> (<音频文件> | --from-vector <向量文件.json>) [--force]",
                "rollback": "vox speakers rollback <名称> [--sample-id <样本ID>]",
                "rm": "vox speakers rm <名称>",
            }[act]
            raise speakers.SpeakerError("missing_argument", f"缺少说话人名称。用法：{usage}")

        if act == "show":
            rec = speakers.show_speaker(a.name)
            return _out(
                a,
                rec,
                lambda: [
                    print(f"{rec['name']}（ID：{rec['id']}）  模型：{rec['model']}（{rec['dim']} 维）  共 {rec['sample_count']} 条样本，累计 {rec['total_duration_sec']:.1f}s"),
                    *[print(f"  {s['sample_id']}  {s['duration_sec']:5.1f}s  来源：{s['source']:<6}  "
                            f"入库前相似度：{s['similarity_to_prior'] if s.get('similarity_to_prior') is not None else '初始'}  {s['created_at']}")
                      for s in rec.get("samples", [])],
                ],
            )
        if act == "add":
            audio_p, segs = _split_audio_and_segments(a.rest, a.segment)
            vfile = Path(a.from_vector).expanduser() if a.from_vector else None
            r = speakers.add_speaker(a.name, audio_p, segments=segs or None, from_vector=vfile, speaker_label=a.speaker, model=a.model)
            return _out(a, r, lambda: print(f"✓ 已创建说话人「{r['name']}」（ID：{r['id']}，样本 {r['added_sample_id']}，有效人声 {r['total_duration_sec']:.1f}s，未留存原始音频）"))
        if act == "enroll":
            audio_p, segs = _split_audio_and_segments(a.rest, a.segment)
            vfile = Path(a.from_vector).expanduser() if a.from_vector else None
            r = speakers.enroll_speaker(
                a.name,
                audio_p,
                segments=segs or None,
                from_vector=vfile,
                speaker_label=a.speaker,
                force=a.force,
                min_similarity=a.min_similarity,
                create=a.create,
            )
            sim_txt = f"，与原质心相似度 {r['similarity_to_prior']:.3f}" if "similarity_to_prior" in r else ""
            return _out(a, r, lambda: print(f"✓ 已更新说话人「{r['name']}」声纹：现共 {r['sample_count']} 条样本（累计 {r['total_duration_sec']:.1f}s{sim_txt}）"))
        if act == "rollback":
            r = speakers.rollback_speaker(a.name, sample_id=a.sample_id)
            return _out(a, r, lambda: print(f"✓ 已从「{r['name']}」回滚样本 {r['removed_sample_id']}，现剩 {r['sample_count']} 条样本（已重算质心）"))
        if act == "rm":
            r = speakers.remove_speaker(a.name)
            return _out(a, r, lambda: print(f"✓ 已删除说话人「{r['name']}」"))
    except speakers.SpeakerError as e:
        if getattr(a, "json", False):
            print(json.dumps({"ok": False, "error": e.to_dict()}, ensure_ascii=False, indent=1))
            raise SystemExit(1)
        raise SystemExit(f"✗ [{e.code}] {e}")


def cmd_clones(a):
    hub = _hub()
    if a.action == "add":
        if not a.target:
            raise SystemExit("✗ 用法：vox clones add <录音文件> -n 名称 [-m 首选模型] [--text 文字稿] [--consent 同意声明录音]")
        f = Path(a.target).expanduser()
        if not f.is_file():
            raise SystemExit(f"✗ 找不到文件：{f}")
        consent = Path(a.consent).expanduser() if a.consent else None
        fields = {"name": a.name, "text": a.text, "lang": a.lang, "model": a.model}
        r = _server_upload("/api/clones", f, fields, {"consent": consent}) or _call(hub.create_clone, f, a.name or "", text=a.text, lang=a.lang, consent=consent,
                                                                                   filename=f.name, model=a.model)
        return _out(a, r, lambda: print(f"✓ clone:{r['id']}  {r['name']}  {r['duration']}s\n  文字稿{'（自动识别生成，可通过 vox clones edit 修改）' if r.get('text_auto') else ''}：{r['text'] or '（空：未安装本地识别模型。建议通过 --text 提供文字稿以提升克隆效果）'}\n"
                                         f"  用法：vox say \"你好\" -v clone:{r['id']}"))
    if a.action == "edit":
        consent = Path(a.consent).expanduser() if a.consent else None
        if consent and not consent.is_file():
            raise SystemExit(f"✗ 找不到文件：{consent}")
        r = (_server_upload("/api/clones/consent", consent, {"id": a.target}) or _call(hub.update_clone, a.target or "", consent=consent)) if consent else None
        if a.name or a.text is not None or a.model or not consent:
            r = _server("/api/clones/update", {"id": a.target, "name": a.name, "text": a.text, "model": a.model}) or _call(hub.update_clone, a.target or "", a.name, a.text, model=a.model)
        return _out(a, r, lambda: print(f"✓ clone:{r['id']}  {r['name']}：{r['text']}"))
    if a.action == "rm":
        r = _server("/api/clones/delete", {"id": a.target}) or _call(hub.delete_clone, a.target or "")
        return _out(a, r, lambda: print(f"✓ 已删除 clone:{r['id']}" + "".join(f"\n  ⚠ 云端音色未能删除：{x}" for x in r.get("remote_failed", []))))
    from . import clones

    rs = _server("/api/clones") or clones.records()
    _out(a, rs, lambda: [print(f"clone:{_pad(r['id'], 16)} {_pad(r['name'], 12)} {r['duration']:5.1f}s  {(r.get('text') or '（无文字稿）')[:36]}"
                               + (f"  已上传：{'、'.join(r['remote'])}" if r.get("remote") else "")) for r in rs]
         if rs else print("暂无克隆音色。创建：vox clones add 录音.m4a -n 名称（建议使用 10–20 秒、无背景音乐的单人人声）"))


def cmd_presets(a):
    hub = _hub()
    if a.action == "rm":
        r = _server("/api/presets/delete", {"id": a.id}) or (hub.delete_preset(a.id or ""), {"ok": True})[1]
        return _out(a, r, lambda: print(f"✓ 已删除 preset:{a.id}"))
    rs = _server("/api/presets") or hub.presets()
    _out(a, rs, lambda: [print(f"preset:{_pad(r['id'], 16)} {_pad(r['name'], 12)} {r.get('model')}  {r.get('voice') or '-'}  {r.get('instructions') or ''}") for r in rs]
         if rs else print("暂无预设。可在网页试音台中选择「存为预设」创建"))


def cmd_history(a):
    h = _hub().history(a.limit, True if a.star else None)
    _out(a, h, lambda: [print(f"{x['id']}  {'★' if x.get('star') else ' '} {x['request']['model']:<18} {x['request'].get('voice') or '-':<10} {x['dur']:5.1f}s  {x['request']['input'][:30]}") for x in h])


def cmd_status(a):
    s = _server("/api/status")
    running = s is not None
    s = s or _hub().status()
    _out(a, {**s, "server": SERVER if running else None},
         lambda: print(f"服务：{SERVER if running else '未运行（启动：vox serve）'}\n已加载：{', '.join(s['loaded']) or '无'}\n内存：{_fmt_size(s['memory_bytes'])}\n读音校对：{'可用' if s['asr'] else '不可用（需要本地识别模型）'}\n数据目录：{s['home']}"))


# ---------- 批量 ----------
def _items(script: dict):
    if "scenes" in script:
        for si, sc in enumerate(script["scenes"]):
            for li, ln in enumerate(sc["lines"]):
                yield f"s{si:02d}_{li:02d}", ln
    else:
        for i, ln in enumerate(script["lines"]):
            yield ln.get("id", f"{i:03d}"), ln


def cmd_batch(a):
    hub = _hub()
    from . import audio

    path = Path(a.script)
    script = json.loads(path.read_text())
    outdir = Path(a.output or path.parent / "vo")
    outdir.mkdir(parents=True, exist_ok=True)
    mpath = outdir / "manifest.json"
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
    roles, defaults = script.get("voices", {}), script.get("defaults", {})
    only = set(a.only.split(",")) if a.only else None
    keys = ("model", "voice", "instructions", "speed", "lang", "seed", *GEN)
    jobs = []
    for name, ln in _items(script):
        cfg = {**defaults, **roles.get(ln.get("who", ""), {}), **{k: ln[k] for k in keys if k in ln}}
        if a.model:
            cfg["model"] = a.model
        if a.seed is not None:
            cfg.setdefault("seed", a.seed)
        req = hub.normalize({**{k: cfg[k] for k in keys if k in cfg}, "input": ln.get("v", ln["s"])})
        key = hashlib.sha1(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        fresh = manifest.get(name, {}).get("key") == key and (outdir / f"{name}.{a.format}").exists()
        if (only and name not in only) or (fresh and not a.force):
            continue
        jobs.append((name, req, key))
    _log(f"{sum(1 for _ in _items(script))} 句，本次合成 {len(jobs)} 句 → {outdir}")
    t0 = time.time()
    for n, (name, req, key) in enumerate(jobs, 1):
        t = time.time()
        rec = hub.speak(req, source="batch", record=False)
        shutil.copy2(audio.convert(Path(rec["file"]), a.format), outdir / f"{name}.{a.format}")
        manifest[name] = {"key": key, "dur": rec["dur"], "request": rec["request"]}
        mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
        _log(f"[{n}/{len(jobs)}] {name} {rec['dur']:5.2f}s ({time.time() - t:4.1f}s)  {req['input'][:28]}")
    if "scenes" in script:
        durs = [[manifest.get(f"s{si:02d}_{li:02d}", {}).get("dur") for li in range(len(sc["lines"]))] for si, sc in enumerate(script["scenes"])]
        (outdir / "timing.js").write_text("window.VO=" + json.dumps({"durs": durs, "format": a.format}) + ";\n")
    else:
        durs = {name: manifest.get(name, {}).get("dur") for name, _ in _items(script)}
    (outdir / "timing.json").write_text(json.dumps(durs, ensure_ascii=False))
    _out(a, {"outdir": str(outdir), "synthesized": len(jobs), "seconds": round(time.time() - t0)}, lambda: _log(f"✓ 完成，用时 {time.time() - t0:.0f}s"))


def cmd_keys(a):
    hub = _hub()
    if a.action == "list":
        ps = hub.provider_list()

        ps = [p for p in ps if p["kind"] == "cloud"]

        def human():
            for p in ps:
                for c in p["credentials"] + p["optional"]:
                    st = f"已配置（{'环境变量' if c['source'] == 'env' else '配置文件'}{'，…' + c['last4'] if c['last4'] else ''}）" if c["configured"] else ("未配置" if c in p["credentials"] else "—")
                    print(f"{p['name']:<12} {c['env']:<24} {st}")
                if not p["connected"]:
                    print(f"{'':<12} 申请：{p['console']}")
        return _out(a, ps, human)
    if not a.env:
        raise SystemExit("缺少凭证名，例如 vox keys set OPENAI_API_KEY（查看全部：vox keys list）")
    if a.action == "set":
        value = a.value
        if value is None:
            if sys.stdin.isatty():
                import getpass

                value = getpass.getpass(f"{a.env}（输入不回显）：")
            else:
                value = sys.stdin.read().strip()
        r = hub.set_key(a.env, value)
        return _out(a, r, lambda: print(f"✓ 已保存到 {__import__('vox.credentials', fromlist=['PATH']).PATH}（权限 600）" + ("；注意：已设置同名环境变量，将优先生效" if r["source"] == "env" else "")))
    r = hub.delete_key(a.env)
    _out(a, r, lambda: print(f"✓ 已从配置文件删除 {a.env}" + ("（环境变量中仍有值）" if r["configured"] else "")))


def cmd_providers(a):
    hub = _hub()
    act = a.action or "list"
    if act == "list":
        ps = _server("/api/providers") or hub.provider_list()

        def human():
            for p in ps:
                where = p.get("base_url") or ("本机" if p["kind"] == "local" else p.get("region", ""))
                state = "本机" if p["kind"] == "local" else "已连接" if p["connected"] else "未连接"
                print(f"{_pad(p['id'], 14)} {_pad(p['name'], 16)} {_pad(state, 7)} 已添加 {_pad(f"{p['mine']}/{p['count']}", 6)} {'自定义 · ' if p.get('custom') else ''}{where}")
        return _out(a, ps, human)
    if not a.id:
        raise SystemExit(f"vox providers {act} 缺少 Provider ID，例如 vox providers {act} my-kokoro")
    if act == "rm":
        r = _server("/api/providers/remove", {"id": a.id}) or _call(hub.provider_remove, a.id)
        return _out(a, r, lambda: print(f"✓ 已删除自定义 Provider {a.id}，其已添加的模型和保存的 Key 已一并删除"))
    if act == "test" and not a.base_url:
        r = _server("/api/providers/test", {"id": a.id}) or _call(hub.provider_test, None, a.id)
        return _out(a, r, lambda: _print_test(r))
    # add / edit：edit 在原配置上改；没给的选项保持不变
    cur = {} if act == "add" else ((hub.catalog.PROVIDERS.get(a.id) or {}).get("config") or {})
    if act == "edit" and not cur:
        raise SystemExit(f"自定义 Provider {a.id} 不存在")
    cfg = {**cur, **{k: v for k, v in {"name": a.name, "base_url": a.base_url, "instructions": a.instructions, "voices": a.voices,
                                        "model_filter": a.model_filter}.items() if v is not None}}
    for flag, key in (("no_key", "auth"), ("no_native_speed", "native_speed"), ("no_fetch_voices", "fetch_voices")):
        if getattr(a, flag):
            cfg[key] = False
    cfg.setdefault("auth", True)
    key = None
    if cfg.get("auth") and act == "add":
        if sys.stdin.isatty():
            import getpass

            key = getpass.getpass("API Key（输入不回显；回车跳过，之后用 vox keys set 补）：") or None
        else:
            key = sys.stdin.read().strip() or None
    if act == "test":
        r = _server("/api/providers/test", {"config": cfg, "key": key}) or _call(hub.provider_test, cfg, None, key)
        return _out(a, r, lambda: _print_test(r))
    r = _server("/api/providers/add", {"id": a.id, "config": cfg, "key": key, "overwrite": act == "edit"}) or _call(hub.provider_save, a.id, cfg, key, act == "edit")

    def human():
        print(f"✓ 已{'保存' if act == 'edit' else '添加'}自定义 Provider {r['provider']}")
        if r.get("key_env") and not r["connected"]:
            print(f"  尚未配置 Key：vox keys set {r['key_env']}")
        if r.get("found") is not None:
            print(f"  查询到 {r['found']} 个模型。查看：vox models -p {r['provider']} --all；添加：vox models add {r['provider']}/<模型>")
        if r.get("error"):
            print(f"  模型列表查询失败：{r['error']}。可手动添加：vox models add {r['provider']}/<模型>")
    _out(a, r, human)


def _pad(s, w):
    """按显示宽度补空格（中文占两格），让中英混排的列对齐。"""
    import unicodedata

    n = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(s))
    return str(s) + " " * max(0, w - n)


def _print_test(r):
    if r["ok"]:
        print(f"✓ 已连接 {r['base_url']}：{len(r['models'])} 个模型" + (f"，{r['voices']} 个音色" if r.get("voices") is not None else "，未提供音色列表接口（可手动填写音色）"))
        for m in r["models"][:20]:
            print(f"  {m}")
    else:
        print(f"✗ {r['error']}")


def cmd_serve(a):
    from .server import serve

    serve(a.host, a.port, a.open)


# ---------- 参数 ----------
def main(argv=None):
    p = argparse.ArgumentParser(prog="vox", description="本地 TTS：统一接口调用多个模型。WebUI / HTTP API / CLI 共用同一套模型、音色与参数。",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    sub = p.add_subparsers(dest="cmd", required=True, metavar="命令")

    def J(sp):
        sp.add_argument("--json", action="store_true", help="输出 JSON（给脚本和 Agent）")
        return sp

    s = J(sub.add_parser("models", help="模型：list / fetch <provider> / add <模型> / rm <模型> / update"))
    s.add_argument("action", nargs="?", choices=["list", "fetch", "add", "rm", "update"])
    s.add_argument("target", nargs="?", help="Provider（fetch）、模型 ID（add / rm）或注册表地址（update）")
    s.add_argument("-p", "--provider", help="仅显示指定 Provider")
    s.add_argument("--all", action="store_true", help="同时列出不可用的模型（未下载、未连接、未添加）")
    s.add_argument("--name", help="手动添加时的显示名称")
    s.add_argument("--delete-files", action="store_true", help="rm 本地模型时确认删除已下载的文件")
    s.add_argument("--task", choices=["tts", "stt", "sv"], help="仅显示合成（tts）、识别（stt）或声纹（sv）模型；add 未登记的云端模型时用于指定类型")
    s.set_defaults(fn=cmd_models)
    s = J(sub.add_parser("pull", help="下载模型（ModelScope，按 HuggingFace 哈希校验）"))
    s.add_argument("model", help="模型 ID，如 qwen3、qwen3-design")
    s.add_argument("--source", default="modelscope", choices=["modelscope", "hf"])
    s.set_defaults(fn=cmd_pull)
    for name, un in (("load", False), ("unload", True)):
        s = J(sub.add_parser(name, help=("卸载" if un else "预加载") + "模型（作用于运行中的服务）"))
        s.add_argument("model")
        s.set_defaults(fn=lambda a, un=un: cmd_load(a, un))

    s = J(sub.add_parser("voices", help="音色库"))
    s.add_argument("-m", "--model")
    s.add_argument("--lang", help="如 中文、英语、北京话")
    s.add_argument("--gender", choices=["男", "女"])
    s.add_argument("-q", "--query", help="关键词")
    s.set_defaults(fn=cmd_voices)

    s = J(sub.add_parser("sample", help="试听音色样本（统一样本文本）"))
    s.add_argument("ref", help="音色引用，如 qwen3:serena、kokoro:zf_003、preset:<id>、clone:<id>")
    s.add_argument("--play", action="store_true")
    s.set_defaults(fn=cmd_sample)

    s = J(sub.add_parser("say", help="合成一句话"))
    s.add_argument("text", help="文本；- 表示从标准输入读取")
    s.add_argument("-m", "--model", dest="model", help="模型 ID，默认 local/qwen3（环境变量 VOX_MODEL 可改）")
    s.add_argument("-v", "--voice", help="音色，如 serena；也可写引用 qwen3:serena / preset:<id> / clone:<id>（克隆音色，不写 -m 时用默认的克隆模型）")
    s.add_argument("-i", "--instructions", dest="instructions", help="情绪 / 语气；声音设计模型里是声音描述")
    s.add_argument("-s", "--speed", type=float, help="语速 0.25–4")
    s.add_argument("--seed", type=int, help="随机种子（Qwen3 支持复现）；不填时随机生成并记录")
    s.add_argument("--no-cache", action="store_true", help="跳过缓存重新合成（适用于不支持种子的云端模型）")
    s.add_argument("--accept-fee", action="store_true", help="同意收费：首次在收费的云端服务（如 MiniMax）使用克隆音色时需要")
    s.add_argument("-l", "--lang", help="语言，如 chinese、english、auto")
    for k, t in (("temperature", float), ("top_p", float), ("top_k", int), ("repetition_penalty", float)):
        s.add_argument("--" + k.replace("_", "-"), dest=k, type=t)
    s.add_argument("-o", "--output", help="输出文件（.wav / .mp3 / .flac / .opus / .aac）；不填时保存在 vox 数据目录")
    s.add_argument("--play", action="store_true", help="合成后播放")
    s.add_argument("--local", action="store_true", help="不经过运行中的服务，在当前进程合成")
    s.set_defaults(fn=cmd_say)

    s = J(sub.add_parser("history", help="合成历史（与 WebUI 共享）"))
    s.add_argument("-n", "--limit", type=int, default=20)
    s.add_argument("--star", action="store_true", help="仅显示收藏")
    s.set_defaults(fn=cmd_history)

    s = J(sub.add_parser("transcribe", help="语音识别：音频 / 视频 → 文字或字幕"))
    s.add_argument("files", nargs="+", help="音频或视频文件（支持 ffmpeg 可读取的格式）")
    s.add_argument("-m", "--model", help="识别模型，如 qwen3-asr、whisper-turbo、openai/gpt-transcribe；不填时使用默认模型")
    s.add_argument("-l", "--language", help="语种提示，如 zh、en；不填自动识别")
    s.add_argument("--prompt", help="上下文提示（专有名词、前文），仅在模型支持时传递")
    s.add_argument("--hotwords", help="热词，以逗号分隔，仅在模型支持时传递")
    s.add_argument("--words", action="store_true", help="输出逐词时间戳（需模型支持）")
    s.add_argument("--diarize", action="store_true", help="区分说话人（需模型支持）")
    s.add_argument("--identify", action="store_true", help="将识别出的说话人与本地声纹库（~/.vox/speakers/）匹配")
    s.add_argument("--identify-threshold", type=float, default=None, metavar="FLOAT", help="说话人匹配最小余弦相似度阈值（默认 0.65，低置信不猜测）")
    s.add_argument("--export-speaker-vectors", metavar="PATH", help="以 0600 权限落盘各说话人聚合后的 192 维候选声纹向量 JSON")
    s.add_argument("-f", "--format", choices=["txt", "srt", "vtt", "json"], help="输出格式；不填时按 -o 的扩展名判断，默认 txt")
    s.add_argument("-o", "--output", help="输出文件；多个输入时须指定目录")
    s.add_argument("--no-cache", action="store_true", help="跳过缓存重新识别")
    s.add_argument("--local", action="store_true", help="不经过运行中的服务，在当前进程识别")
    s.set_defaults(fn=cmd_transcribe)
    s = J(sub.add_parser("transcripts", help="转写记录：list / show <id> / rm <id>"))
    s.add_argument("action", nargs="?", choices=["list", "show", "rm"], default="list")
    s.add_argument("id", nargs="?")
    s.add_argument("-f", "--format", choices=["txt", "srt", "vtt", "json"], help="show 的输出格式")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.set_defaults(fn=cmd_transcripts)

    s = J(sub.add_parser("speakers", help="本地说话人声纹（仅存不可逆向量）：list / show / add / enroll / rollback / rm"))
    s.add_argument("action", nargs="?", choices=["list", "show", "add", "enroll", "rollback", "rm"], default="list")
    s.add_argument("name", nargs="?", help="说话人名称或 ID")
    s.add_argument("rest", nargs="*", help="音频文件路径（add / enroll），可后接 start:end 时间片段")
    s.add_argument("--segment", action="append", metavar="START:END", help="截取音频起止秒数（如 1.5:8.0，可重复指定或以逗号分隔）")
    s.add_argument("--from-vector", metavar="JSON", help="从预提取的特征向量 JSON 文件注册或增量入库")
    s.add_argument("--speaker", metavar="LABEL", help="当向量文件包含多个说话人（如 S01、S02）时指定目标编号")
    s.add_argument("--force", action="store_true", help="enroll 时跳过防污染相似度阈值拦截，强制合并")
    s.add_argument("--min-similarity", type=float, default=0.45, metavar="FLOAT", help="enroll 防污染最小余弦相似度（默认 0.45）")
    s.add_argument("--create", action="store_true", help="enroll 目标说话人不存在时自动新建")
    s.add_argument("--sample-id", metavar="ID", help="rollback 时指定要移除的样本 ID；不填默认回滚最新一条")
    s.add_argument("-m", "--model", help="指定本地声纹模型 ID（默认 local/campplus）")
    s.set_defaults(fn=cmd_speakers)

    s = J(sub.add_parser("clones", help="克隆音色：list / add <录音> / edit <id> / rm <id>"))
    s.add_argument("action", nargs="?", choices=["list", "add", "edit", "rm"], default="list")
    s.add_argument("target", nargs="?", help="add 时为录音文件，edit / rm 时为克隆音色 ID")
    s.add_argument("-n", "--name", help="名称")
    s.add_argument("--text", help="录音的文字稿；add 时不填则由本地识别模型自动生成")
    s.add_argument("--lang", help="录音的语种，如 zh、en")
    s.add_argument("-m", "--model", help="首选模型（用于试听及未指定 -m 时），如 qwen3-clone、gemini/gemini-3.8-flash-tts；不填时使用默认克隆模型")
    s.add_argument("--consent", help="同意声明录音（Gemini 等云端克隆服务要求本人朗读指定内容）")
    s.set_defaults(fn=cmd_clones)
    s = J(sub.add_parser("presets", help="预设（音色 + 语气 + 语速 + 种子）：list / rm <id>"))
    s.add_argument("action", nargs="?", choices=["list", "rm"], default="list")
    s.add_argument("id", nargs="?")
    s.set_defaults(fn=cmd_presets)

    J(sub.add_parser("status", help="服务与模型状态")).set_defaults(fn=cmd_status)

    s = J(sub.add_parser("batch", help="按脚本 JSON 批量合成（只重做改动过的句子）"))
    s.add_argument("script")
    s.add_argument("-o", "--output", help="输出目录，默认脚本旁的 vo/")
    s.add_argument("-f", "--format", default="mp3", choices=["mp3", "wav", "flac"])
    s.add_argument("-m", "--model", help="所有台词统一使用该模型")
    s.add_argument("--only", help="仅合成指定条目，以逗号分隔")
    s.add_argument("--seed", type=int, help="为未指定种子的台词使用该种子")
    s.add_argument("--force", action="store_true", help="忽略缓存全部重做")
    s.set_defaults(fn=cmd_batch)

    s = J(sub.add_parser("keys", help="云端 Provider 的凭证：list / set / rm（环境变量优先，其次 ~/.config/vox/credentials.json）"))
    s.add_argument("action", choices=["list", "set", "rm"])
    s.add_argument("env", nargs="?", help="凭证名，如 OPENAI_API_KEY")
    s.add_argument("--value", help="直接提供值（会保留在 shell 历史中；建议改用交互输入或管道）")
    s.set_defaults(fn=cmd_keys)

    s = J(sub.add_parser("providers", help="Provider：list / add / edit / rm / test（自定义 Provider 用 OpenAI 兼容接口接入）"))
    s.add_argument("action", nargs="?", choices=["list", "add", "edit", "rm", "test"])
    s.add_argument("id", nargs="?", help="Provider ID，如 my-kokoro")
    s.add_argument("--base-url", help="如 http://127.0.0.1:8880/v1（POST {base}/audio/speech）")
    s.add_argument("--name", help="显示名")
    s.add_argument("--no-key", action="store_true", help="该服务无需 Key（常见于本机自建服务）")
    s.add_argument("--instructions", choices=["instructions", "instruction", "prefix", "none"], help="情绪指令的传递方式，默认 instructions")
    s.add_argument("--no-native-speed", action="store_true", help="服务不支持 speed，改由 ffmpeg 变速")
    s.add_argument("--voices", help="手动指定音色，逗号分隔")
    s.add_argument("--no-fetch-voices", action="store_true", help="不从 {base}/audio/voices 获取音色列表")
    s.add_argument("--model-filter", help="在线模型列表仅保留名称包含该关键词的模型")
    s.set_defaults(fn=cmd_providers)

    s = sub.add_parser("serve", help="启动本地服务：WebUI + OpenAI 兼容 API")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--host", default="127.0.0.1", help="默认只允许本机访问")
    s.add_argument("--open", action="store_true", help="启动后打开浏览器")
    s.set_defaults(fn=cmd_serve)

    a = p.parse_args(argv)
    try:
        a.fn(a)
    except ValueError as e:  # hub.VoxError
        raise SystemExit(f"✗ {e}")


if __name__ == "__main__":
    main()
