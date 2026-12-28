"""listen_writing 本地后端。

产品本体：本地后端承载模型、推理、文件读写、局域网协作。
职责分层：models（类型定义）· storage（人可读文本落盘）· transcriber（可插拔 ASR）· main（HTTP 路由 + 转写调度）。

阶段 0 初始转写已实现：创建项目 → 上传录音 → 后台转写 → 分句落盘 → 生成版本引用。
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import av
import numpy as np

import audio
import transcriber
import model_state
import netenv
import collab
import codebook_md
import diarize
import leaf
import llm
import llm_pool
import peers
import storage
import zh_table
import kb
import kb_docs
import kb_search
import kb_chat
import kb_embed
import mineru
import healthcheck
import preflight
from models import APP_VERSION
from sentence_merge import RuleMerger, merge_static
from transcriber import ASR_MODELS, asr_options, transcriber_for

PORT = int(os.environ.get("LISTEN_WRITING_PORT") or 7850)
HOST = "0.0.0.0"  # 局域网节点需要被其他机器访问；非局域网接口在 Handler 里限制本机回环
# 本进程实际运行的项目根目录：页面对比「用户选择写入的文件夹」与它是否一致，
# 用于诊断「文件写到了另一个文件夹，所以怎么更新都不生效」。
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _self_update_target(rel: str) -> Path | None:
    """把页面给出的相对路径翻译成 PROJECT_ROOT 内的安全目标；越界返回 None。

    更新内容来自页面（可能来自任意来源的构建产物），绝不允许借此写进 data/、
    .runtime/ 或项目目录之外的任何位置。只放行嵌入清单会用到的几类路径。
    """
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    if parts[0] == "backend":
        if len(parts) != 2 or not parts[1].endswith(".py"):
            return None
    else:
        if len(parts) != 1 or not (
            rel in ("requirements.txt", "README.md")
            # .ps1 是 Windows 解压运行时用的脚本，属于引导文件的一部分。
            # 漏掉它会让自动更新整个失败：只要 payload 里带一个不允许的路径，
            # 后端就 400 拒绝全部文件，用户点更新永远不生效。
            or rel.endswith((".bat", ".sh", ".command", ".b64", ".ps1"))
        ):
            return None
    target = (PROJECT_ROOT / rel).resolve()
    try:
        target.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        return None
    return target


# 上传格式白名单：由 PyAV（faster-whisper 内部解码层）原生解码，用户无需自己转格式。
# 改这里必须同步：前端 api.formatOf、App.tsx 的 input accept、API_CONTRACT.md R-1。
# 上传格式不再用白名单限制。
#
# 解码走 PyAV（底层就是 FFmpeg），能解的容器有四百多种，MP4 / MOV / MKV /
# AVI / WebM / TS 全都能直接解出音轨。原来这里写死九个音频扩展名，把视频
# 容器全挡在外面——可它们本来就能正常转，转出来的逐字稿跟录音容器毫无关系
# （后面所有环节都只吃文字，不吃原始文件）。这种限制没有任何收益，只是让
# 用户对着「不支持该格式」发愁，还得先自己抽音频。
#
# 现在的策略：扩展名只要是正常的字母数字就收下，能不能解交给解码器判断。
# 真解不出来时由 _run_transcribe 报一条清楚的错，而不是在门口瞎拦。
AUDIO_FORMATS = None  # 保留名字兼容旧引用，不再用于判断


def _looks_like_media_filename(filename: str) -> str | None:
    """从文件名取扩展名。只要像正常扩展名就返回，不做格式白名单判断。"""
    name = (filename or "").strip()
    if "." not in name:
        return None
    ext = name.rsplit(".", 1)[-1].strip().lower()
    # 只做最基本的合法性检查：1–8 位字母数字（覆盖 mp4/m4a/webm/mkv/aiff/opus…）
    if not ext or len(ext) > 8 or not ext.isalnum():
        return None
    return ext

# ── 转写进度条的阶段切分 ─────────────────────────────────────────
# 一次转写其实有四步：转写 → 说话人聚类 → AI 复查断句 → 繁简统一。
# 原来只把 ASR 的 0–100 原样当进度，于是转写一结束就显示 100%，而后面三步
# 还要跑几十秒到几分钟，用户看到「100% 却还在转」自然会以为要自己点停止。
# 现在按实测耗时把整条进度条切开：
#   · 转写占绝大部分（SenseVoice 17x 实时也要 4 分钟，Qwen 更慢）→ 0–70
#   · CAM++ 声纹聚类约 12 秒                                        → 70–80
#   · AI 复查取决于 LLM，几百句要跑几十秒到几分钟                    → 80–98
#   · 繁简统一是纯字符串，毫秒级                                     → 98–100
P_TRANSCRIBE_END = 70
P_SPEAKER_END = 80
P_REVIEW_END = 98

# <audio> 需要的 MIME；不在表里的用二进制流，浏览器仍能靠扩展名/内容嗅探播放。
AUDIO_MIME = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "wma": "audio/x-ms-wma",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "aac": "audio/aac",
    "aiff": "audio/aiff",
}

# 转写是长任务，用后台线程执行；同一录音不会并发转写两次（上传即单次触发）。
_transcribe_lock = threading.Lock()
_transcribing: set[str] = set()  # "project_id/recording_id"
# 用户点了「停止」的转写：转写循环每段检查一次，看到就提前收尾。
# 用 set 而不是 Event，是为了让转写线程和 HTTP 线程都不必持有额外对象。
_cancel_requested: set[str] = set()
_stopping_since: dict[str, float] = {}  # 首次点停止的时刻，用于二次点击强制结束界面等待
_review_notes: dict[str, dict[str, str]] = {}     # 句 id -> AI 复查断句调整说明（内存，详情接口附加给前端）
_review_checking: dict[str, tuple[int, int, str]] = {} # 当前正在后处理某批的 (lo, hi, kind)
_live_speakers: dict[str, dict] = {}            # 声纹增量归组实时标签 {labels:{sid:label}, active:[sid], done, total}
_deleted_sentence_ids: dict[str, set[str]] = {}   # 本次进程内已被用户删掉的句子 id，防后处理落盘把删句写回

# 转写线程与用户编辑都会读改写 sentences.csv：串行化，避免边出边改时互相覆盖。
_sentence_io_lock = threading.Lock()

# AI 长任务（纠错）：后台线程跑，每批把结果写进 job，前端轮询即可逐批看到。
# 不落盘：进程重启后任务丢失，前端看到 idle 重跑即可（模型结果本身没有持久价值）。
_ai_jobs: dict[str, dict] = {}
_ai_jobs_lock = threading.Lock()


def _now_iso() -> str:
    """UTC ISO 时间串。和 storage 里其他时间戳保持同一格式。"""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _ai_job_key(project_id: str, recording_id: str, kind: str) -> str:
    return f"{kind}:{project_id}/{recording_id}"


def _ai_job_get(key: str) -> dict:
    with _ai_jobs_lock:
        job = _ai_jobs.get(key)
        if job is None:
            return {"status": "idle", "processed": 0, "total": 0, "message": "", "model": "", "error": ""}
        # 拷一份再返回：后台线程还在改同一个 dict，序列化时不能拿引用。
        return {
            "status": job["status"],
            "processed": job["processed"],
            "total": job["total"],
            "message": job["message"],
            "model": job["model"],
            "error": job["error"],
            "suggestions": list(job.get("suggestions") or []),
            # 整理断句用：边跑边追加的句子预览
            "sentences": list(job.get("sentences") or []),
            "before": job.get("before", 0),
            "after": job.get("after", 0),
        }


def _ai_jobs_overview() -> dict:
    """汇总本进程内所有后台 AI 任务（各录音纠错/断句）与正在转写的录音，供前端全局后台任务面板轮询。

    目的：用户不必进入某条录音才知道它在后台跑任务，切到别处也能看到全部正在进行的任务并一键跳回。
    """
    ai_jobs: list[dict] = []
    with _ai_jobs_lock:
        items = list(_ai_jobs.items())
        snapshots = []
        for key, job in items:
            snapshots.append((key, {
                "status": job.get("status", "idle"),
                "processed": job.get("processed", 0),
                "total": job.get("total", 0),
                "message": job.get("message", ""),
                "error": job.get("error", ""),
                "count": len(job.get("suggestions") or []) if not key.startswith("resegment:") else len(job.get("sentences") or []),
                # kind 由 key 前缀决定：polish / resegment / redact
            }))
    for key, snap in snapshots:
        if snap["status"] == "idle" or ":" not in key:
            continue
        kind, rest = key.split(":", 1)
        if "/" not in rest:
            continue
        pid, rid = rest.split("/", 1)
        rec = None
        try:
            rec = storage.get_recording(pid, rid)
        except Exception:
            rec = None
        ai_jobs.append({
            "kind": kind,  # polish=AI 纠错 / resegment=合并断句
            "project_id": pid,
            "recording_id": rid,
            "recording_name": (rec or {}).get("name") or "录音",
            **snap,
        })

    transcribes: list[dict] = []
    try:
        for p in storage.list_projects():
            pid = p["id"]
            for r in storage.list_recordings(pid):
                tr = r.get("transcribe") or {}
                if tr.get("status") in ("loading", "transcribing", "postprocessing"):
                    transcribes.append({
                        "project_id": pid,
                        "recording_id": r["id"],
                        "recording_name": r.get("name") or "录音",
                        "status": tr.get("status"),
                        "progress": int(tr.get("progress") or 0),
                        "message": tr.get("message") or "",
                    })
    except Exception:
        pass
    return {"ai_jobs": ai_jobs, "transcribes": transcribes}


def _ai_jobs_running(key: str) -> bool:
    with _ai_jobs_lock:
        job = _ai_jobs.get(key)
        return bool(job and job["status"] == "running")


def _ai_job_cancel(key: str) -> dict:
    """请求停止任务：只置标记，后台线程在下一个 token 处退出，不会硬杀进程。"""
    with _ai_jobs_lock:
        job = _ai_jobs.get(key)
        if job is not None and job["status"] == "running":
            job["cancel"] = True
            job["message"] = "正在停止…"
    return _ai_job_get(key)


def _ai_job_decide(key: str, sentence_id: str) -> dict:
    """用户已接受/忽略某条建议：从任务里删掉它，后续轮询不再重新出现。

    纠错是边跑边出建议的。用户在前端采纳后，任务里还留着同一条建议，
    下一次轮询（700ms 后）又把它塞回列表，界面看起来就是「点了没反应」。
    同时在 job 里记住这个句 id，任务跑完时也不会再把这条建议写回去。
    """
    with _ai_jobs_lock:
        job = _ai_jobs.get(key)
        if job is not None and sentence_id:
            job.setdefault("decided", set()).add(sentence_id)
            job["suggestions"] = [
                s for s in (job.get("suggestions") or [])
                if s.get("sentence_id") != sentence_id
            ]
    return _ai_job_get(key)


def _redact_sug_key(s: dict) -> str:
    return f"{s.get('sentence_id')}:{int(s.get('start') or 0)}:{int(s.get('end') or 0)}"


def _redact_job_dismiss(key: str, keys: list, all_items: bool = False) -> dict:
    """脱敏建议被采纳/忽略后同步从后台任务里移除，防止下一次轮询又把它们塞回列表。"""
    with _ai_jobs_lock:
        job = _ai_jobs.get(key)
        if job is not None:
            decided = job.setdefault("decided_keys", set())
            current = job.get("suggestions") or []
            if all_items:
                decided.update(_redact_sug_key(s) for s in current)
                job["suggestions"] = []
            else:
                wanted = {str(k) for k in (keys or []) if k}
                decided.update(wanted)
                job["suggestions"] = [s for s in current if _redact_sug_key(s) not in wanted]
    return _ai_job_get(key)


# 引擎按设置里的模型档位缓存：换档才重建，重复转写不必反复加载模型。
_engine_lock = threading.Lock()
_engines: dict[str, object] = {}


def _get_transcriber(model_key: str):
    with _engine_lock:
        if model_key not in _engines:
            _engines[model_key] = transcriber_for(model_key)
        return _engines[model_key]


# ---------- 实时录音（边说边转写） ----------
#
# 浏览器用 getUserMedia 采集 16kHz/mono/s16le PCM，按约 1 秒一批 POST 过来；
# 后端把 PCM 追加到 live.pcm，够 2 秒就切一次静音并只识别新增片段，界面因此
# 能边录边看到句子，而不是录完再干等整段转写。
_live_lock = threading.Lock()
_live_sessions: dict[str, dict] = {}

# 精转档位排序：实时为了低延迟只能落在轻量档；停止后只有设置里选了更高档才重转，
# 避免把 SenseVoice 的实时草稿反而覆盖成 Whisper small。
_ASR_RANK = {"whisper-small": 1, "sensevoice-small": 2, "qwen3-asr-0.6b": 3, "whisper-medium": 3}


def _live_asr_key() -> str:
    """实时优先 SenseVoice（轻、快），其次 Whisper small。

    必须选“模型已下载”的档位：否则第一块 PCM 会在请求线程里同步下载
    几百 MB 模型，浏览器看起来就是一直转圈，正是要避免的“干等”。
    """
    for key in ("sensevoice-small", "whisper-small"):
        if not _asr_downloaded(key):
            continue
        try:
            transcriber_for(key)
            return key
        except Exception:
            continue
    raise RuntimeError(
        "实时转写模型还没下载完：请等首启引导/设置页下载 SenseVoice 或 Whisper small 后再录"
    )


def _live_flush(session: dict, force: bool = False) -> list[dict]:
    with session["lock"]:
        path: Path = session["pcm_path"]
        if not path.is_file():
            return []
        raw = path.read_bytes()
        total = len(raw) // 2
        start = int(session.get("processed") or 0)
        if total <= start:
            return []
        if not force and total - start < 16000 * 2:
            return []

        samples = np.frombuffer(raw[start * 2:], dtype="<i2").astype(np.float32) / 32768.0
        engine = _get_transcriber(session["engine"])
        regions = audio.split_speech(samples)
        added: list[dict] = []
        consumed = 0
        for idx, (begin, end) in enumerate(regions):
            last = idx == len(regions) - 1
            # 最后一段可能还在说话，留 0.6 秒尾巴到下一批，避免把词切成两半。
            if last and not force and len(samples) - end < int(16000 * 0.6):
                break
            seg = samples[begin:end]
            if seg.size < 1600:
                consumed = end
                continue
            fd, tmp_name = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                tmp.write_bytes(audio.wav_bytes(seg))
                parts = engine.transcribe(str(tmp))
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            text = " ".join(str(p.get("text") or "").strip() for p in parts).strip()
            if text:
                sentence = {
                    "id": storage.new_id(),
                    "recording_id": session["recording_id"],
                    "index": len(session["sentences"]),
                    "text": text,
                    "start_ms": int((start + begin) / 16000 * 1000),
                    "end_ms": int((start + end) / 16000 * 1000),
                    "speaker": "",
                }
                session["sentences"].append(sentence)
                added.append(sentence)
                # 句级声纹特征：实时界面同样要区分说话人，不能等整段结束才算。
                try:
                    feature = diarize._sentence_feature(seg, 0, len(seg))
                except Exception:
                    feature = np.zeros(diarize.N_MFCC * 2 + 2)
                session.setdefault("features", []).append(feature)
            consumed = end

        if consumed:
            session["processed"] = start + consumed
        # 每次有新增句子就重算一次说话人：句子越多越准，界面拿到的始终是同一套标签。
        features = session.get("features") or []
        if added and len(features) >= 3:
            try:
                labels = diarize.assign_from_features(features)
                for sentence, label in zip(session["sentences"], labels):
                    sentence["speaker"] = label
            except Exception:
                pass
        if added:
            pid, rid = session["project_id"], session["recording_id"]
            storage.save_sentences(pid, rid, session["sentences"])
            storage.update_recording(pid, rid, duration_sec=round(session["processed"] / 16000, 2))
        # 返回整份列表而不是只返回新增：说话人标签会随后续句子重算，前端整体替换。
        return list(session["sentences"])


# ---------- 模型管理器（引导配置里自动下载千问等模型） ----------

_model_jobs: dict[str, dict] = {}
_model_jobs_lock = threading.Lock()


def _asr_downloaded(key: str) -> bool:
    """ASR 档位是否真正可用。

    统一走 model_state（逐文件大小 + SHA256 校验），不再手写路径判断——
    旧实现里 Whisper 只看目录存在，下载失败一次就永远显示「已下载」。
    """
    return model_state.state_of("asr", key) is model_state.ModelState.READY


def models_state() -> dict:
    """设置 / 首启引导用的模型清单：是否已下载、运行时是否可用、下载任务进度。

    `state` 是唯一可信的状态字段（absent / partial / ready / corrupt），
    `downloaded` 仅为兼容旧前端保留，等价于 `state == "ready"`。
    """
    asr = []
    for key, spec in ASR_MODELS.items():
        try:
            transcriber_for(key)
            available = True
        except Exception:
            available = False
        desc = model_state.describe("asr", key)
        item = {
            **spec,
            "kind": "asr",
            "available": available,
            **desc,
            "downloaded": desc["state"] == model_state.ModelState.READY.value,
        }
        # SenseVoice 在国内源很慢，给「即点即下」的官方页面 + 导入入口。
        # 不是让用户自己去搜：点开就是文件列表，下完拖回来导入即可。
        if key == "sensevoice-small":
            item["manual"] = {
                "pages": transcriber.SENSEVOICE_DOWNLOAD_PAGES,
                "files": [
                    {"name": name, "size": size, "sha256": sha}
                    for name, (size, sha) in transcriber.SENSEVOICE_FILES.items()
                ],
                "importable": True,
                "hint": (
                    "如果下载一直很慢或中断，说明是你的网络到境外服务器不通畅（不是软件故障）。"
                    "点下面的链接可直接下载这两个文件，下好后用「导入」选文件即可。"
                ),
            }
        asr.append(item)
    llm_ready = llm.runtime_available()
    llm_items = []
    for key, spec in llm.LLM_MODELS.items():
        desc = model_state.describe("llm", key)
        llm_items.append({
            **spec,
            "kind": "llm",
            "available": llm_ready,
            **desc,
            "downloaded": desc["state"] == model_state.ModelState.READY.value,
        })
    embed_items = []
    for key, spec in kb_embed.EMBED_MODELS.items():
        desc = model_state.describe("embed", key)
        embed_items.append({
            # asr 的 spec 里带 id，llm/embed 的没有——补上让三类结构一致，
            # 前端才能用同一套逻辑遍历（缺 id 会让通用代码 KeyError）。
            "id": key,
            **spec,
            "kind": "embed",
            **desc,
            "downloaded": desc["state"] == model_state.ModelState.READY.value,
        })
    with _model_jobs_lock:
        jobs = sorted(
            _model_jobs.values(), key=lambda j: j.get("started_at", ""), reverse=True
        )[:20]
    desc = model_state.describe("speaker", "campplus")
    speaker_items = [{
        "id": "campplus",
        "kind": "speaker",
        "label": "说话人声纹（CAM++）",
        "note": "识别访谈里有几个说话人、每句是谁说的。192 维声纹，同性别也能分开。",
        "size": "27 MB",
        "min_ram": "4GB",
        "available": True,
        **desc,
        "downloaded": desc["state"] == model_state.ModelState.READY.value,
    }]
    return {
        "asr": asr,
        "llm": llm_items,
        "embed": embed_items,
        "speaker": speaker_items,
        "jobs": jobs,
        "runtime": {"llm": llm_ready},
        # 当前网络环境与生效的源顺序：国内/国外走不同链路，界面可据此说明
        # 「正在从 ModelScope 下载」而不是让用户猜为什么慢。
        "network": netenv.describe(),
    }


def _set_job(job: dict, **fields) -> None:
    with _model_jobs_lock:
        job.update(fields)


def _progress_pct(done: int, total: int) -> int:
    if not total:
        return 5
    return min(95, 5 + int(90 * done / total))


def _download_progress_text(done: int, total: int, speed: float) -> str:
    text = f"已下载 {done / 1e6:.0f}MB"
    if total:
        text += f" / {total / 1e6:.0f}MB"
    if speed > 0:
        text += f" · {speed / 1e6:.1f}MB/s"
        if total and done < total:
            text += f" · 剩余约 {max(1, int((total - done) / speed / 60))} 分钟"
    return text


def _reject_unusable(kind: str, key: str, label: str) -> str:
    """选模型前的可用性校验；可用返回空串，不可用返回给用户看的原因。

    为什么必须在服务端拦：模型目录里同时存在「已下载好」「下载失败」
    「下到一半」的档位，光凭 key 在目录里就放行，等于允许用户把转写引擎
    指到一个残缺文件上，之后每次转写都失败，而且报错发生在录音处理阶段，
    和「选模型」这个动作隔了很远，用户根本联想不到是模型没下完。

    判定以磁盘实际校验为准（model_state），不信下载任务的历史状态：
    任务可能因为代码 bug 报 error，而文件其实是完整的。
    """
    state = model_state.state_of(kind, key)
    if state is model_state.ModelState.READY:
        return ""
    reason = {
        model_state.ModelState.ABSENT: "还没有下载",
        model_state.ModelState.PARTIAL: "没有下载完",
        model_state.ModelState.CORRUPT: "文件损坏",
    }.get(state, state.label)
    return f"「{label}」{reason}，不能选用。请先把它下载完整，再切换到它。"


def import_model_file(
    kind: str, key: str, path: str, filename: str, data_b64: str
) -> str:
    """导入用户手动下载的模型文件。

    两种来源，都支持：
      1. path    —— 本机路径（用户在网页里选了文件，后端直接读；同机场景最省）
      2. data_b64 —— 上传的字节（浏览器把文件读成 base64 发上来）

    目前只有 SenseVoice 需要这条路：它在国内的官方源都很慢，
    用户可能从浏览器直接下好，再导进来。其它模型走正常下载即可。
    """
    import base64
    import tempfile as _tempfile
    from pathlib import Path as _Path

    if kind != "asr" or key != "sensevoice-small":
        raise ValueError("目前只支持导入 SenseVoice Small；其它模型请直接用下载按钮")

    tmp_path: _Path | None = None
    try:
        if path:
            src = _Path(path)
            if not src.exists():
                raise ValueError(f"路径不存在：{path}")
            return transcriber.import_sensevoice_file(src, original_name=src.name)

        if not data_b64:
            raise ValueError("没有收到文件内容")
        raw = base64.b64decode(data_b64)
        if not raw:
            raise ValueError("文件是空的")
        name = filename or "upload.bin"
        # 保留原始后缀，导入逻辑靠后缀区分 tar.bz2；但类型判定靠 original_name，
        # 因为 mkstemp 生成的是随机名（踩过这个坑）。
        suffix = "".join(_Path(name).suffixes) or ".bin"
        fd, tmp_name = _tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        tmp_path = _Path(tmp_name)
        tmp_path.write_bytes(raw)
        return transcriber.import_sensevoice_file(tmp_path, original_name=name)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _run_model_job(job: dict) -> None:
    """跑一次模型下载。

    所有模型必须支持暂停——这是同一个功能，不能因为底层下载器不同就有特例。
    统一约定：每个下载函数都接受 should_stop，且在每个文件/分片边界检查它。
    """
    # 三条路径共用的回调，避免各写一份导致行为不一致（历史上 Whisper 漏传
    # should_stop，结果只有它不能暂停，用户一眼就看出来了）。
    stop = lambda: job.get("cancel", False)  # noqa: E731
    status = lambda msg: _set_job(job, message=msg)  # noqa: E731
    progress = lambda done, total, speed: _set_job(  # noqa: E731
        job,
        message=_download_progress_text(done, total, speed),
        progress=_progress_pct(done, total),
        received=done,
        total=total,
    )
    try:
        key = job["key"]
        if job["kind"] == "speaker":
            diarize.ensure_model(
                on_status=status, on_progress=progress, should_stop=stop
            )
        elif job["kind"] == "embed":
            kb_embed.ensure_model(
                key, on_status=status, on_progress=progress, should_stop=stop
            )
        elif job["kind"] == "asr":
            spec = ASR_MODELS[key]
            engine = spec.get("engine")
            if engine == "sensevoice":
                ok = transcriber._ensure_sensevoice(
                    on_status=status, on_progress=progress, should_stop=stop
                )
            elif engine == "qwen3-asr":
                ok = transcriber._ensure_qwen_asr(
                    spec.get("size") or "0.6b",
                    on_status=status, on_progress=progress, should_stop=stop
                )
            else:
                ok = transcriber.ensure_whisper_files(
                    spec.get("size"),
                    on_status=status,
                    on_progress=progress,
                    should_stop=stop,
                )
            if not ok:
                raise RuntimeError("下载失败，请检查网络后重试")
        else:
            llm.ensure_model(
                key, on_status=status, on_progress=progress, should_stop=stop
            )
        if job.get("cancel"):
            _set_job(job, status="cancelled", message="已停止")
        else:
            # 下载流程返回成功不代表文件真的完整（历史 bug：目录建好就报成功）。
            # 以磁盘实际校验结果为准，避免「显示已下载但用不了」。
            state = model_state.state_of(job["kind"], key)
            if state is model_state.ModelState.READY:
                model_state.clear_failure(job["kind"], key)
                _set_job(job, status="done", progress=100, message="已就绪")
            else:
                msg = f"下载不完整（{state.label}），请重试"
                model_state.record_result(job["kind"], key, False, msg)
                _set_job(job, status="error", error=msg, message=f"下载失败：{msg}")
    except llm.Cancelled:
        _set_job(
            job, status="cancelled", message="已停止下载（已下载部分保留，再点下载会续传）"
        )
    except Exception as e:  # noqa: BLE001 - 下载失败原因要原样告诉用户
        model_state.record_result(job.get("kind", ""), job.get("key", ""), False, str(e))
        _set_job(job, status="error", error=str(e), message=f"下载失败：{e}")


def start_model_job(kind: str, key: str, force: bool = False) -> dict:
    if kind == "embed":
        key = kb_embed._canonical(key)
    if kind == "speaker":
        # 声纹模型只有一个，用固定 key
        catalog = {"campplus": {"label": "说话人声纹模型（CAM++）"}}
        key = "campplus"
    else:
        catalog = (
            ASR_MODELS if kind == "asr"
            else llm.LLM_MODELS if kind == "llm"
            else kb_embed.EMBED_MODELS if kind == "embed"
            else None
        )
    if catalog is None:
        raise ValueError("kind 只能是 asr / llm / embed / speaker")
    if key not in catalog:
        raise ValueError(f"未知模型：{key}")

    # 校验失败（坏包）或用户要求重下时，先删掉残包：坏文件留着会让续传
    # 永远无法完成（大小/哈希对不上，而下载器以为已经下过了）。
    state = model_state.state_of(kind, key)
    if force or state is model_state.ModelState.CORRUPT:
        removed = model_state.cleanup_partial(kind, key)
        if force and state is model_state.ModelState.READY:
            # 明确要求重下且当前是好的：把整个模型文件删掉再下，否则下载器会跳过。
            removed += model_state.remove_model(kind, key)
        if removed:
            print(f"[模型] 重新下载前清理 {len(removed)} 个文件", flush=True)

    with _model_jobs_lock:
        for job in _model_jobs.values():
            if job.get("kind") == kind and job.get("key") == key and job.get("status") == "running":
                return job
        job = {
            "id": storage.new_id(),
            "kind": kind,
            "key": key,
            "label": catalog[key].get("label", key),
            "status": "running",
            "message": "准备下载…",
            "progress": 5,
            "error": "",
            "started_at": storage.now_iso(),
            "cancel": False,
            "received": 0,
            "total": 0,
        }
        _model_jobs[job["id"]] = job
    threading.Thread(target=_run_model_job, args=(job,), daemon=True).start()
    return job


def _probe_duration_sec(audio_path: str) -> float:
    """用 PyAV 探测音频时长（秒），失败返回 0.0 不阻塞主流程。"""
    try:
        with av.open(audio_path) as container:
            if container.duration:
                return float(container.duration / av.time_base)
            stream = container.streams.audio[0]
            return float(stream.duration * stream.time_base) if stream.duration else 0.0
    except Exception:
        return 0.0


def _run_transcribe(
    project_id: str, recording_id: str, replace_existing: bool = False
) -> None:
    """首次转写 / 续传。

    `replace_existing=True` 时清空旧句子从头转（换模型、用户明确要求重来）；
    默认是续传：保留已有句子，从最后一句结束的位置接着转。
    """
    key = f"{project_id}/{recording_id}"
    _deleted_sentence_ids[key] = set()
    with _transcribe_lock:
        if key in _transcribing:
            return
        _transcribing.add(key)

    try:
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            return
        audio_path = recording["audio_path"]
        storage.set_transcribe(
            project_id, recording_id, "transcribing", 0, message="正在准备转写引擎…"
        )

        # 转写引擎按设置里选中的档位构建；未内置运行时的档位会在这里明确报错，
        # 错误原样写进转写状态，界面能直接看到原因。
        asr_key = storage.get_settings().get("asr_model") or "whisper-small"
        # 选中的档位可能没下载完（历史版本允许把失败的模型写进设置）。
        # 在这里拦住并说清楚，比让模型加载阶段抛一个底层异常好得多：
        # 后者会显示成「转写失败：No such file or directory」，
        # 用户根本不知道是「模型没下完」，也不知道去哪修。
        if model_state.state_of("asr", asr_key) is not model_state.ModelState.READY:
            label = ASR_MODELS.get(asr_key, {}).get("label", asr_key)
            reason = (
                f"转写模型「{label}」没有下载完整，无法开始转写。"
                f"请在「设置 → 转写模型」里把它下载完，或换成别的已就绪模型。"
            )
            storage.set_transcribe(
                project_id, recording_id, "error", 0,
                error=reason, message=reason,
            )
            return
        engine = _get_transcriber(asr_key)
        storage.update_recording(project_id, recording_id, asr_model=asr_key)
        # 加载模型（几十秒到几分钟）和真正转写是两件完全不同的事，
        # 必须用不同的状态显示：混在一起用户只看到一个不动的 0%，
        # 完全不知道是在加载、卡死了、还是已经开始转了。
        storage.set_transcribe(
            project_id, recording_id, "loading", 0,
            message="正在加载语音模型…",
        )

        # 已经出过句子之后就不能再退回 loading：进度可能还是 0（按段计进度
        # 时前面几段占比很小），但界面必须已经切到「正在转写」，
        # 否则用户会看到「加载中」却有几十句内容的矛盾状态。
        started = [False]

        def on_progress(p: int) -> None:
            if key in _cancel_requested:
                return  # 已请求停止：不再用进度回调覆盖「正在停止…」提示
            if p > 0:
                started[0] = True
            if started[0]:
                # ASR 的 0–100 映射到整条进度条的 0–70，剩下的留给整理阶段。
                # 显示的是整条流程的百分比，不是「转写进度」——用户关心的是
                # 这件事还要多久做完，不是转写这一步做到哪了。
                overall = int(max(0, min(100, p)) * P_TRANSCRIBE_END / 100)
                storage.set_transcribe(
                    project_id, recording_id, "transcribing", overall,
                    message=f"转写中（第 1 步 / 共 4 步）",
                )
                return
            storage.set_transcribe(
                project_id, recording_id, "loading", 0,
                message="正在解码音频…",
            )

        # 边转边出：**每成一句就立刻落盘**。
        #
        # 原来的策略是攒 3 句或等 2 秒再写，理由是少做几次 IO。但对用户来说
        # 那 2 秒是纯等待——Qwen 1.7B 一段要 9 秒，攒 3 句就是将近半分钟
        # 什么都看不到，用户会以为卡死了（这已经被当成 bug 报过一次）。
        # 一次 save_sentences 写的是几十 KB 的 CSV，配合路径锁与重试，
        # 开销完全可以忽略；用户能立刻看到句子，比省那点 IO 重要得多。
        #
        # 关键：ASR 给的是「碎片」（换气就断），这里先用 RuleMerger 边转边并成
        # 可读的整句再落盘——否则用户看到的就是一堆「嗯。」「对。」，还得事后
        # 手动点 AI 整理断句。规则合并不依赖 LLM 运行时，永远可用。
        pending: list[dict] = []
        merger = RuleMerger()

        def flush(force: bool = False) -> None:
            if not pending:
                return
            batch = list(pending)
            pending.clear()
            with _sentence_io_lock:
                merged = storage.load_sentences(project_id, recording_id)
                for seg in batch:
                    merged.append({
                        "id": storage.new_id(),
                        "recording_id": recording_id,
                        "index": len(merged),
                        "text": seg["text"],
                        "start_ms": seg["start_ms"],
                        "end_ms": seg["end_ms"],
                        "speaker": seg.get("speaker", ""),
                    })
                storage.save_sentences(project_id, recording_id, merged)
                storage.save_transcript_md(
                    project_id, recording_id, _sentences_to_markdown(merged)
                )

        def on_sentence(seg: dict) -> None:
            if key in _cancel_requested:
                return  # 停止后不再往正文里追加句子、不再覆盖停止状态
            # 碎片先进合并器；只有「确定成句」的才进落盘队列。
            # 尚未成句的碎片留在 merger 里，等后续碎片或 flush 时吐出。
            newly = merger.push(seg)
            if newly and not started[0]:
                # 第一句出来了：立刻切到「正在转写」，不再显示「加载中」
                started[0] = True
                storage.set_transcribe(
                    project_id, recording_id, "transcribing", 0,
                    message="正在转写 0%",
                )
            pending.extend(newly)
            # 每句都立刻落盘，让用户边转边看。
            flush()

        def should_stop() -> bool:
            return key in _cancel_requested

        # 上传时探测时长可能失败（文件刚写完、PyAV 还没就绪），存成 0.0。
        # 转写前再补一次：时长只用于界面显示和进度估算，补上能让体验正常。
        if not recording.get("duration_sec"):
            dur = _probe_duration_sec(audio_path)
            if dur > 0:
                storage.update_recording(project_id, recording_id, duration_sec=round(dur, 2))

        # 断点续传：这份录音之前停止/失败过，磁盘上已有句子。
        # 从最后一句的结束时间接着转，已经转过的部分不再重复识别。
        # 不这么做的话，「继续」会把整篇从头再转一遍并追加，句子全部重复。
        resume_from_ms = 0
        if not replace_existing:
            with _sentence_io_lock:
                existing = storage.load_sentences(project_id, recording_id)
            if existing:
                resume_from_ms = max(int(s.get("end_ms") or 0) for s in existing)
                print(
                    f"[转写] 断点续传：已有 {len(existing)} 句，"
                    f"从 {resume_from_ms / 1000:.1f}s 继续",
                    flush=True,
                )

        engine.transcribe(
            audio_path, on_progress, on_sentence,
            should_stop=should_stop, start_ms=resume_from_ms,
        )
        # 转写结束（或用户点了停止）：把合并器里悬着的最后一句也吐出来，再强制落盘。
        # 停止时已经转出来的句子必须保留——用户停是为了省时间，不是为了丢成果。
        pending.extend(merger.flush())
        flush(force=True)

        with _sentence_io_lock:
            sentences = storage.load_sentences(project_id, recording_id)

        # 用户主动停止：保留已转出的句子，状态标成 stopped，不再做聚类/AI 复查。
        # 那些步骤要再花几分钟，而用户点停止就是为了马上停。
        if key in _cancel_requested:
            storage.set_transcribe(
                project_id, recording_id, "stopped", 0,
                message=f"已停止，保留已转出的 {len(sentences)} 句。可以随时继续转写。",
            )
            return

        # ── 后处理第 2–5 步：声纹 / AI 合并断句 / AI 纠错 / 繁简（支持断点续跑）──
        _save_pipeline(
            project_id, recording_id,
            stage="speaker", speaker_done=False,
            reseg_done=False, reseg_init_total=len(sentences), reseg_pending_ids=[s["id"] for s in sentences],
            polish_done=False, polish_cursor=0,
        )
        _review_notes.pop(key, None)
        storage._write_json(_review_notes_path(project_id, recording_id), {})
        try:
            _run_postprocessing(
                project_id, recording_id, sentences,
                audio_path=audio_path, resume_mode=False,
            )
        except _CancelledStage:
            storage.set_transcribe(
                project_id, recording_id, "stopped", 80,
                message="后处理已停止，已完成的部分已保存；点「继续转写」接着做。",
            )
    except Exception as e:  # noqa: BLE001 - 转写失败要如实落盘
        storage.set_transcribe(project_id, recording_id, "error", 0, str(e))
    finally:
        with _transcribe_lock:
            _transcribing.discard(key)
            _cancel_requested.discard(key)
            _stopping_since.pop(key, None)



def _pipeline_path(project_id: str, recording_id: str) -> Path:
    return storage.recording_dir(project_id, recording_id) / "pipeline.json"


def _review_notes_path(project_id: str, recording_id: str) -> Path:
    return storage.recording_dir(project_id, recording_id) / "review_notes.json"


def _load_pipeline(project_id: str, recording_id: str) -> dict:
    path = _pipeline_path(project_id, recording_id)
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _save_pipeline(project_id: str, recording_id: str, **fields) -> None:
    data = _load_pipeline(project_id, recording_id)
    data.update(fields)
    data["updated_at"] = storage.now_iso()
    storage._write_json(_pipeline_path(project_id, recording_id), data)


def _load_review_notes(project_id: str, recording_id: str) -> dict[str, dict]:
    """读取句子后处理标记：{sentence_id: {"kind": merge|polish|flag|zh|note, "note": 说明文字}}。

    兼容旧版纯字符串格式。
    """
    key = f"{project_id}/{recording_id}"
    if key in _review_notes:
        return _review_notes[key]
    notes: dict[str, dict] = {}
    try:
        path = _review_notes_path(project_id, recording_id)
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        notes[str(k)] = {"kind": str(v.get("kind") or "note"), "note": str(v.get("note") or "")}
                    else:
                        notes[str(k)] = {"kind": "note", "note": str(v or "")}
    except Exception:
        pass
    _review_notes[key] = notes
    return notes


def _assign_speakers_live(project_id: str, recording_id: str, audio_path: str, sentences: list[dict], **kw) -> bool:
    """diarize.assign_speakers 的统一包装：自动把逐句实时增量声纹标签写入 _live_speakers 供详情接口下发。

    全局聚类完成后由调用方落盘精确 speaker，详情接口不再下发临时标签。
    """
    key = f"{project_id}/{recording_id}"

    def _on_live(labels_by_id: dict, active_ids: list, done: int, total: int) -> None:
        _live_speakers[key] = {"labels": labels_by_id, "active": active_ids, "done": done, "total": total}

    kw["on_live"] = _on_live
    try:
        return diarize.assign_speakers(audio_path, sentences, **kw)
    finally:
        _live_speakers.pop(key, None)


class _CancelledStage(Exception):
    pass


def _write_notes_file(project_id: str, recording_id: str, notes_map: dict) -> None:
    storage._write_json(_review_notes_path(project_id, recording_id), notes_map)


def _persist_sentences(project_id: str, recording_id: str, items: list[dict]) -> None:
    for i, s in enumerate(items):
        s["index"] = i
    with _sentence_io_lock:
        storage.save_sentences(project_id, recording_id, items)
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(items))


def _run_postprocessing(
    project_id: str,
    recording_id: str,
    sentences: list[dict],
    *,
    audio_path: str,
    resume_mode: bool = False,
) -> bool:
    """转写后处理：声纹 → AI 合并断句 → AI 纠错 → 按需繁简统一。

    原则（2026-12-28 用户明确）：
    - 每一步都真实执行且在正文立即可见效果，不许让用户对着进度条干等；
    - 合并断句直接复用手动「AI 整理断句」的同一引擎 llm.resegment_batch（已验证有效）；
    - 自动纠错直接应用到正文并标出「已纠/存疑」，每批落盘，所有原始稿与中间稿各自独立成版本可恢复；
    - 每步/每批游标写入 pipeline.json，中断/更新后点「继续转写」只续跑未完成部分。
    返回 True 表示全部完成；False 表示中途停止或跳过（状态已写好）。
    """
    key = f"{project_id}/{recording_id}"
    settings = storage.get_settings()
    model = settings.get("llm_model") or llm.DEFAULT_LLM_MODEL
    auto_reseg = settings.get("auto_resegment", True) is not False
    auto_polish = settings.get("auto_polish", True) is not False
    nick = settings["identity"]["nick"]
    pl = _load_pipeline(project_id, recording_id) if resume_mode else {}
    notes_map = _load_review_notes(project_id, recording_id) if resume_mode else {}
    if not resume_mode:
        _write_notes_file(project_id, recording_id, {})
        # 先把未整理的原始转写稿独立存成一个版本，后续声纹/合并/纠错各自再提交新版本，绝不覆盖原稿。
        storage.commit_version(
            project_id, recording_id, sentences, [],
            message="初始转写（未整理原稿）",
            author_nick=nick, redactions=storage.get_redactions(project_id, recording_id),
        )

    summary_parts: list[str] = []

    # ── 第 2 步 / 共 5 步：说话人识别（70–76）──
    speaker_done = bool(pl.get("speaker_done")) if resume_mode else False
    if not speaker_done:
        if key in _cancel_requested:
            storage.set_transcribe(project_id, recording_id, "stopped", P_TRANSCRIBE_END,
                                   message=f"已在说话人识别前停止，保留已转出的 {len(sentences)} 句。")
            return False
        storage.set_transcribe(project_id, recording_id, "postprocessing", P_TRANSCRIBE_END,
                               message="第 2 步 / 共 5 步：识别说话人（逐句提取声纹并归组）…")
        last_diar = [-1, 0.0]

        def _diar_progress(frac: float, text: str) -> None:
            overall = int(70 + 6 * frac)
            now = time.monotonic()
            if overall != last_diar[0] or now - last_diar[1] >= 0.4:
                last_diar[0], last_diar[1] = overall, now
                storage.set_transcribe(project_id, recording_id, "postprocessing", overall,
                                       message=f"第 2 步 / 共 5 步：{text}")

        _assign_speakers_live(
            project_id, recording_id, audio_path, sentences,
            on_progress=_diar_progress,
            should_stop=lambda: key in _cancel_requested,
        )

        if key in _cancel_requested:
            storage.set_transcribe(project_id, recording_id, "stopped", 72,
                                   message=f"已在说话人识别阶段停止，保留已转出的 {len(sentences)} 句。")
            return False
        spk_names = sorted({str(s.get("speaker")) for s in sentences if s.get("speaker")})
        if spk_names:
            _persist_sentences(project_id, recording_id, sentences)
            diff_spk = [{"sentence_id": s["id"], "index": i, "op": "update",
                         "before": {**_sentence_snapshot(s), "speaker": ""}, "after": _sentence_snapshot(s)}
                        for i, s in enumerate(sentences) if s.get("speaker")]
            storage.commit_version(project_id, recording_id, sentences, diff_spk,
                                   message=f"说话人识别完成（{len(spk_names)} 人）", author_nick=nick,
                                   redactions=storage.get_redactions(project_id, recording_id))
            summary_parts.append(f"识别出 {len(spk_names)} 位说话人")
        _save_pipeline(project_id, recording_id, speaker_done=True, stage="reseg")
    else:
        summary_parts.append(f"保留已有说话人标签（{len({s.get('speaker') for s in sentences if s.get('speaker')})} 位）")

    # ── 第 3 步 / 共 5 步：AI 合并断句（76–86，与手动同一引擎）──
    reseg_done = bool(pl.get("reseg_done")) if resume_mode else False
    total_orig = int(pl.get("reseg_total") or len(sentences)) if resume_mode else len(sentences)
    merged_saved = 0

    if not reseg_done and auto_reseg and len(sentences) >= 4 and llm.runtime_available():
        # 恢复时从磁盘句子中切出「已整理好的前缀 done_out」与「尚未送模型的 pending」
        if resume_mode and pl.get("reseg_pending_ids"):
            pending_ids = {str(x) for x in pl["reseg_pending_ids"]}
            pos = next((i for i, s in enumerate(sentences) if str(s.get("id")) in pending_ids), len(sentences))
            done_out = [dict(s) for s in sentences[:pos]]
            pending = [s for s in sentences[pos:] if str(s.get("id")) in pending_ids]
            done_out_all = done_out
        else:
            done_out = []
            pending = [dict(s) for s in sentences]
        done_out_all = done_out

        reseg_batch_size = max(10, min(16, int(getattr(llm, "RESEGMENT_BATCH", 60) // 4) or 12))
        # 用原始 fragment 数衡量已消费量：初始片段总数 - 剩余未处理碎片数
        # 初始片段总数 = reseg_total（记录初始碎片总数，不用合并后的句数）
        init_frag_total = int(pl.get("reseg_init_total") or total_orig) if resume_mode else total_orig
        _save_pipeline(project_id, recording_id, reseg_init_total=init_frag_total)

        # 多批并发（推理池所有 worker 同时各跑一批），但严格按批次顺序落盘与推进游标：
        # 既不串行干等浪费 CPU，又保证断点游标永远对应连续已完成的前缀。
        from concurrent.futures import ThreadPoolExecutor
        import llm_pool
        window = max(1, llm_pool.pool_size())
        batch_list = [pending[i:i + reseg_batch_size] for i in range(0, len(pending), reseg_batch_size)]
        already_consumed_base = init_frag_total - sum(len(b) for b in batch_list)
        futures: dict = {}
        next_submit = 0
        next_commit = 0
        consumed_acc = already_consumed_base
        executor = ThreadPoolExecutor(max_workers=window)
        stopped_mid = False
        try:
            while next_commit < len(batch_list):
                if key in _cancel_requested:
                    stopped_mid = True
                    break
                while next_submit < len(batch_list) and (next_submit - next_commit) < window:
                    b = batch_list[next_submit]
                    futures[next_submit] = executor.submit(
                        llm.resegment_batch, b, model,
                        should_stop=lambda: key in _cancel_requested,
                        start=already_consumed_base + sum(len(batch_list[j]) for j in range(next_submit)),
                    )
                    next_submit += 1
                win_items_est = sum(len(batch_list[j]) for j in range(next_commit, min(next_submit, next_commit + window)))
                lo_now = len(done_out)
                _review_checking[key] = (lo_now, lo_now + max(1, min(win_items_est, reseg_batch_size * window)), "reseg")

                fut = futures.pop(next_commit)
                try:
                    out_batch = fut.result()
                except Exception as e:  # noqa: BLE001
                    if key in _cancel_requested:
                        stopped_mid = True
                        break
                    # 单批异常（含模型解析异常）走规则兜底合并该批，不让整步崩掉
                    print(f"[后处理] 第 {next_commit + 1} 批合并断句异常，启用规则合并兜底：{e}", flush=True)
                    out_batch = llm._rule_merge_run(batch_list[next_commit])
                batch = batch_list[next_commit]
                for item in out_batch:
                    srcs = item.get("source_ids") or []
                    if len(srcs) > 1:
                        src_set = set(srcs)
                        orig_concat = "".join(str(x.get("text") or "") for x in batch if str(x.get("id")) in src_set)
                        notes_map[str(item["id"])] = {
                            "kind": "merge",
                            "note": f"AI 合并了 {len(srcs)} 句碎片。合并前：{orig_concat}",
                        }
                done_out.extend(out_batch)
                pending = pending[len(batch):]
                consumed_acc += len(batch)
                current = done_out + pending
                _persist_sentences(project_id, recording_id, current)
                valid_ids_now = {s["id"] for s in current}
                notes_map = {k: v for k, v in notes_map.items() if k in valid_ids_now}
                _write_notes_file(project_id, recording_id, notes_map)
                _save_pipeline(project_id, recording_id, reseg_pending_ids=[s["id"] for s in pending])
                overall = int(76 + 10 * (consumed_acc / max(1, init_frag_total)))
                storage.set_transcribe(
                    project_id, recording_id, "postprocessing", overall,
                    message=(f"第 3 步 / 共 5 步：AI 合并断句（已处理 {consumed_acc}/{init_frag_total} 句"
                             f" · 已合并减少 {init_frag_total - (len(done_out) + len(pending))} 句）"),
                )
                next_commit += 1
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if key in _cancel_requested:
            stopped_mid = True

        current = done_out + pending
        _persist_sentences(project_id, recording_id, current)
        if stopped_mid:
            storage.set_transcribe(
                project_id, recording_id, "stopped", 82,
                message="已在合并断句阶段停止，已整理的部分已保存；点「继续转写」从这里接着整理。",
            )
            _review_checking.pop(key, None)
            _save_pipeline(project_id, recording_id, reseg_pending_ids=[s["id"] for s in pending])
            return False

        after_count = len(current)
        if after_count < init_frag_total:
            diff_m = []
            for i, s in enumerate(current):
                note_info = notes_map.get(str(s["id"]))
                if note_info and note_info.get("kind") == "merge":
                    raw_before = note_info["note"].split("合并前：", 1)[-1]
                    diff_m.append({
                        "sentence_id": s["id"], "index": i, "op": "merge",
                        "before": {**_sentence_snapshot(s), "text": raw_before},
                        "after": _sentence_snapshot(s),
                    })
            if diff_m:
                storage.commit_version(
                    project_id, recording_id, current, diff_m,
                    message=f"AI 合并断句：{init_frag_total} 句 → {after_count} 句", author_nick=nick,
                    redactions=storage.get_redactions(project_id, recording_id),
                )
            summary_parts.append(f"断句合并 {init_frag_total}→{after_count} 句")
        else:
            summary_parts.append(f"断句已检查（{init_frag_total} 句无需再并）")
        _persist_sentences(project_id, recording_id, current)
        sentences = current
        _save_pipeline(project_id, recording_id, reseg_done=True, reseg_pending_ids=[], stage="polish")
        _review_checking.pop(key, None)
        if key in _cancel_requested:
            storage.set_transcribe(project_id, recording_id, "stopped", 86,
                                   message="已在合并断句阶段停止，已整理的部分已保存；点「继续转写」接着做后面的步骤。")
            return False
    elif not reseg_done:
        reason = "设置中已关闭自动整理断句" if not auto_reseg else "本地 AI 运行时不可用，已跳过 AI 合并断句"
        summary_parts.append(reason)
        _save_pipeline(project_id, recording_id, reseg_done=True, stage="polish")

    # ── 第 4 步 / 共 5 步：AI 纠错（86–97，高置信修改直接写入正文并标注）──
    polish_done = bool(pl.get("polish_done")) if resume_mode else False
    if not polish_done and auto_polish and len(sentences) >= 2 and llm.runtime_available():
        # 保证每句 text 非空，polish 内部切片下标与 current 一致
        non_empty_all = [s for s in sentences if str(s.get("text") or "").strip()]
        by_id = {str(s["id"]): s for s in non_empty_all}
        resume_cur = max(0, min(int(pl.get("polish_cursor") or 0), len(non_empty_all))) if resume_mode else 0
        state = {"handled": 0, "applied": 0, "flagged": 0, "cursor": resume_cur}
        polish_diff: list[dict] = []

        _review_checking[key] = (resume_cur, min(resume_cur + llm.POLISH_BATCH, len(non_empty_all)), "polish")
        storage.set_transcribe(
            project_id, recording_id, "postprocessing", int(86 + 11 * resume_cur / max(1, len(non_empty_all))),
            message=f"第 4 步 / 共 5 步：AI 纠错（正在并行检查第 {resume_cur + 1} 句起…）",
        )
        from concurrent.futures import ThreadPoolExecutor
        import llm_pool
        p_window = max(1, llm_pool.pool_size())
        polish_bs = 10  # 10 句/批：首批约 20–40s 即可在正文看到第一批纠错改动
        p_batches = [non_empty_all[i:i + polish_bs] for i in range(resume_cur, len(non_empty_all), polish_bs)]
        p_futures: dict = {}
        p_submit = 0
        p_commit = 0
        cur_pos = resume_cur
        p_exec = ThreadPoolExecutor(max_workers=p_window)
        try:
            while p_commit < len(p_batches):
                if key in _cancel_requested:
                    break
                while p_submit < len(p_batches) and (p_submit - p_commit) < p_window:
                    b = p_batches[p_submit]
                    b_start = cur_pos + (p_submit - p_commit) * polish_bs
                    p_futures[p_submit] = p_exec.submit(
                        llm.polish_batch, b, model,
                        should_stop=lambda: key in _cancel_requested,
                        start=b_start,
                    )
                    p_submit += 1
                try:
                    sugs = p_futures.pop(p_commit).result()
                except Exception as e:  # noqa: BLE001
                    if key in _cancel_requested:
                        break
                    print(f"[后处理] 第 {p_commit + 1} 批纠错跳过：{e}", flush=True)
                    sugs = []
                batch_items = p_batches[p_commit]
                batch_id_set = {str(s["id"]) for s in batch_items}
                changed_here: set[str] = set()
                for sug in sugs:
                    sid = str(sug.get("sentence_id") or "")
                    if sid not in batch_id_set:
                        continue
                    target = by_id.get(sid)
                    if target is None:
                        continue
                    if sug.get("kind") == "change":
                        before_t, after_t = str(sug.get("before") or ""), str(sug.get("after") or "")
                        if after_t and after_t != target.get("text"):
                            old_snap = _sentence_snapshot(target)
                            target["text"] = after_t
                            notes_map[sid] = {"kind": "polish", "note": f"AI 自动纠错（已写入正文）。原文：{before_t}"}
                            polish_diff.append({
                                "sentence_id": sid, "index": int(target.get("index", 0)), "op": "polish",
                                "before": old_snap, "after": _sentence_snapshot(target),
                            })
                            state["applied"] += 1
                            changed_here.add(sid)
                    if sug.get("kind") == "flag" and sid not in changed_here:
                        existing = notes_map.get(sid)
                        reason_t = str(sug.get("reason") or "AI 认为这句可能有听错但不确定，请人工核对")
                        if existing and existing.get("kind") == "polish":
                            notes_map[sid] = {"kind": "polish", "note": existing["note"] + "；另存疑：" + reason_t}
                        else:
                            notes_map[sid] = {"kind": "flag", "note": reason_t}
                            state["flagged"] += 1

                cur_pos = min(cur_pos + len(batch_items), len(non_empty_all))
                _review_checking[key] = (cur_pos, min(cur_pos + polish_bs * p_window, len(non_empty_all)), "polish")
                storage.set_transcribe(
                    project_id, recording_id, "postprocessing", int(86 + 11 * (cur_pos / max(1, len(non_empty_all)))),
                    message=(f"第 4 步 / 共 5 步：AI 纠错（已检查 {cur_pos}/{len(non_empty_all)} 句"
                             f" · 已自动改正 {state['applied']} 句 · 标存疑 {state['flagged']} 句）"),
                )
                _write_notes_file(project_id, recording_id, notes_map)
                _persist_sentences(project_id, recording_id, non_empty_all)
                _save_pipeline(project_id, recording_id, polish_cursor=cur_pos)
                p_commit += 1
        finally:
            p_exec.shutdown(wait=False, cancel_futures=True)
        _review_checking.pop(key, None)
        if polish_diff:
            storage.commit_version(
                project_id, recording_id, non_empty_all, polish_diff,
                message=f"AI 纠错：自动改正 {state['applied']} 句，标出存疑 {state['flagged']} 句",
                author_nick=nick, redactions=storage.get_redactions(project_id, recording_id),
            )
        sentences = non_empty_all
        if key in _cancel_requested:
            storage.set_transcribe(project_id, recording_id, "stopped", 97,
                                   message=f"已在 AI 纠错阶段停止（已自动改正 {state['applied']} 句已保存）；点「继续转写」接着做。")
            return False
        summary_parts.append(f"纠错自动改 {state['applied']} 句" + (f"、标存疑 {state['flagged']} 句" if state['flagged'] else ""))
        _save_pipeline(project_id, recording_id, polish_done=True, stage="zh")
    elif not polish_done:
        summary_parts.append("设置已关闭自动纠错" if not auto_polish else "本地 AI 运行时不可用，跳过 AI 纠错")
        _save_pipeline(project_id, recording_id, polish_done=True, stage="zh")

    # ── 第 5 步 / 共 5 步：繁简统一（97–100，按需执行，无需转换则明说）──
    zh_style = str(settings.get("zh_style") or "simplified").lower()
    need_zh = (
        any(zh_table.has_simplified_only(s.get("text") or "") for s in sentences)
        if zh_style == "traditional" else
        any(zh_table.has_traditional(s.get("text") or "") for s in sentences)
    )
    storage.set_transcribe(project_id, recording_id, "postprocessing", 98,
                           message="第 5 步 / 共 5 步：检查并统一繁简字形…")
    if need_zh:
        converted = _apply_zh_style(sentences)
        diff_zh = []
        for i, (old_s, new_s) in enumerate(zip(sentences, converted)):
            if old_s.get("text") != new_s.get("text"):
                notes_map[str(new_s["id"])] = {"kind": "zh", "note": f"繁简转换前：{old_s.get('text')}"}
                diff_zh.append({"sentence_id": new_s["id"], "index": i, "op": "zh",
                                "before": _sentence_snapshot(old_s), "after": _sentence_snapshot(new_s)})
        sentences = converted
        _write_notes_file(project_id, recording_id, notes_map)
        _persist_sentences(project_id, recording_id, sentences)
        if diff_zh:
            storage.commit_version(
                project_id, recording_id, sentences, diff_zh,
                message=f"统一繁简：修正 {len(diff_zh)} 句", author_nick=nick,
                redactions=storage.get_redactions(project_id, recording_id),
            )
        summary_parts.append(f"繁简修正 {len(diff_zh)} 句")
    else:
        storage.set_transcribe(project_id, recording_id, "postprocessing", 99,
                               message="第 5 步 / 共 5 步：全文已是目标用字，无需繁简转换")
        time.sleep(0.4)
        summary_parts.append("字形无需转换")

    _review_checking.pop(key, None)
    _save_pipeline(project_id, recording_id, stage="done", speaker_done=True, reseg_done=True, polish_done=True)
    final_msg = "全部完成：" + " · ".join(summary_parts) if summary_parts else "转写完成"
    storage.set_transcribe(project_id, recording_id, "done", 100, message=final_msg)
    return True


def _run_postprocess_resume(project_id: str, recording_id: str) -> None:
    """后处理断点续跑：绝不重载 ASR、不重转音频，只从未完成的步骤和游标继续。"""
    key = f"{project_id}/{recording_id}"
    with _transcribe_lock:
        if key in _transcribing:
            return
        _transcribing.add(key)
        _cancel_requested.discard(key)
    try:
        recording = storage.get_recording(project_id, recording_id) or {}
        audio_path = recording.get("audio_path") or ""
        with _sentence_io_lock:
            sentences = storage.load_sentences(project_id, recording_id)
        _run_postprocessing(project_id, recording_id, sentences, audio_path=audio_path, resume_mode=True)
    except Exception as e:  # noqa: BLE001
        storage.set_transcribe(project_id, recording_id, "error", 0, str(e))
    finally:
        with _transcribe_lock:
            _transcribing.discard(key)
            _cancel_requested.discard(key)
            _stopping_since.pop(key, None)


def _replace_transcript(
    project_id: str,
    recording_id: str,
    engine_key: str,
    base_version: str | None = None,
    message: str = "",
    keep_draft_on_error: bool = False,
) -> None:
    """用指定模型整段重转并覆盖现有句子（实时草稿 / 旧模型的转写）。

    `base_version` 非空时只在“用户还没改过这一版”时覆盖，避免吞掉停止后已经
    做出的编辑。精转失败保留实时草稿（keep_draft_on_error），重试失败则如实报错。
    """
    key = f"{project_id}/{recording_id}"
    _deleted_sentence_ids[key] = set()
    with _transcribe_lock:
        if key in _transcribing:
            return
        _transcribing.add(key)

    try:
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            return
        audio_path = recording["audio_path"]
        engine = _get_transcriber(engine_key)
        collected: list[dict] = []
        # 重新转写同样先过规则合并：与首次转写保持一致的句子粒度，
        # 否则「重新转写」会把已经可读的句子又变回碎片。
        merger = RuleMerger()

        # 这条路径原来只把句子攒在内存里、转完才一次性落盘，于是「重新转写」
        # 全程 0 句，用户以为坏了。现在和 _run_transcribe 用同一套策略：
        # 每成一句立刻落盘，边转边看。
        def emit(sentences: list[dict]) -> None:
            if not sentences:
                return
            for sentence in sentences:
                collected.append({
                    "id": storage.new_id(),
                    "recording_id": recording_id,
                    "index": len(collected),
                    "text": sentence["text"],
                    "start_ms": sentence["start_ms"],
                    "end_ms": sentence["end_ms"],
                    "speaker": sentence.get("speaker", ""),
                })
            with _sentence_io_lock:
                storage.save_sentences(project_id, recording_id, list(collected))
                storage.save_transcript_md(
                    project_id, recording_id, _sentences_to_markdown(collected)
                )

        started = [False]

        def on_progress(p: int) -> None:
            if p > 0:
                started[0] = True
            if started[0]:
                overall = int(max(0, min(100, p)) * 85 / 100)
                storage.set_transcribe(
                    project_id, recording_id, "transcribing", overall,
                    message=f"正在转写（ASR {p}%）",
                )
                return
            storage.set_transcribe(
                project_id, recording_id, "loading", 0, message="正在解码音频…"
            )

        def on_sentence(seg: dict) -> None:
            if key in _cancel_requested:
                return
            newly = merger.push(seg)
            if newly and not started[0]:
                started[0] = True
                storage.set_transcribe(
                    project_id, recording_id, "transcribing", 0,
                    message="正在转写 0%",
                )
            emit(newly)

        def should_stop() -> bool:
            return key in _cancel_requested

        storage.set_transcribe(
            project_id, recording_id, "loading", 0, message="正在加载语音模型…"
        )
        engine.transcribe(audio_path, on_progress, on_sentence, should_stop=should_stop)
        emit(merger.flush())

        # 用户主动停止：保留已转出的句子，状态标成 stopped，不再做聚类与版本提交。
        if key in _cancel_requested:
            storage.set_transcribe(
                project_id, recording_id, "stopped", 0,
                message=f"已停止，保留已转出的 {len(collected)} 句。可以随时继续转写。",
            )
            return

        current = (storage.get_recording(project_id, recording_id) or {}).get("version") or {}
        if base_version and current.get("current") != base_version:
            storage.set_transcribe(project_id, recording_id, "done", 100)
            return
        if not collected:
            storage.set_transcribe(project_id, recording_id, "done", 100)
            return

        last_diar2 = [-1, 0.0]

        def _diar_progress2(frac: float, text: str) -> None:
            overall = int(85 + (97 - 85) * frac)
            now = time.monotonic()
            if overall != last_diar2[0] or now - last_diar2[1] >= 0.5:
                last_diar2[0] = overall
                last_diar2[1] = now
                storage.set_transcribe(
                    project_id, recording_id, "postprocessing", overall,
                    message=f"重新转写 · {text}",
                )

        _assign_speakers_live(
            project_id, recording_id, audio_path, collected,
            on_progress=_diar_progress2,
            should_stop=lambda: key in _cancel_requested,
        )
        if key in _cancel_requested:
            storage.set_transcribe(
                project_id, recording_id, "stopped", 97,
                message=f"已在说话人识别阶段停止，保留已转出的 {len(collected)} 句。",
            )
            return
        storage.set_transcribe(
            project_id, recording_id, "postprocessing", 98,
            message="正在统一繁简…",
        )
        # 繁简统一（设置项，默认简体）——重新转写走同一套规则
        collected = _apply_zh_style(collected)
        with _sentence_io_lock:
            storage.save_sentences(project_id, recording_id, collected)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(collected))
        # 重转后旧句子 id 全变，原脱敏标记的坐标不再对应任何句子。
        # 只给新版本写 redactions=[] 不够，磁盘上的 redactions.json 也必须清空，
        # 否则详情与导出仍会读到旧标记，按错位坐标替换新稿。
        old_marks = storage.get_redactions(project_id, recording_id)
        if old_marks:
            storage.save_redactions(project_id, recording_id, [])
        version_message = message or f"重新转写（{ASR_MODELS[engine_key]['label']}）"
        if old_marks:
            version_message += f"；清除 {len(old_marks)} 处失效脱敏标记"
        storage.commit_version(
            project_id,
            recording_id,
            collected,
            [],
            version_message,
            author_nick=storage.get_settings()["identity"]["nick"],
        )
        storage.update_recording(project_id, recording_id, asr_model=engine_key)
        storage.set_transcribe(project_id, recording_id, "done", 100)
    except Exception as e:  # noqa: BLE001 - 失败原因要如实落盘
        if keep_draft_on_error:
            storage.set_transcribe(project_id, recording_id, "done", 100)
        else:
            storage.set_transcribe(project_id, recording_id, "error", 0, str(e))
    finally:
        with _transcribe_lock:
            _transcribing.discard(key)
            _cancel_requested.discard(key)
            _stopping_since.pop(key, None)


def _apply_zh_style(sentences: list[dict]) -> list[dict]:
    """按设置把转写结果统一成简体或繁体。

    ASR 有时会输出繁体（Whisper 尤其明显：它训练数据里繁体语料不少，
    中文识别结果经常整段繁体）。中国大陆用户默认简体；港澳台用户
    或要引用繁体原文的人可以选繁体。

    **两个方向都做转换，不是只做繁→简。**
    选了「繁体」却原样返回，等于这个开关什么都没做——用户会以为坏了。
    简体稿选繁体时，也要真的转成繁体。

    明确不做的事：**不翻译成英文**。这是字形转换，不是翻译。
    「今天天气很好」转繁体是「今天天氣很好」，不会变成任何英文。
    要英文得走翻译模型，那是完全不同的问题。

    在「说话人聚类之后、落盘之前」调用：转换只改 text，不动时间轴与发言人，
    这样一句话的身份（id / 起止时间 / 说话人）都不受影响。

    返回新的 list（不改入参），方便调用方替换。
    """
    if not sentences:
        return sentences
    try:
        style = (storage.get_settings().get("zh_style") or "simplified").lower()
    except Exception:  # noqa: BLE001 - 设置读不到就按默认简体走
        style = "simplified"

    if style == "traditional":
        # 已经是繁体就跳过：整篇没有可转的简体字时，遍历是白花的
        # （长录音几万句，这个快路径有意义）。
        if not any(zh_table.has_simplified_only(s.get("text") or "") for s in sentences):
            return sentences
        return [
            {**s, "text": zh_table.to_traditional(s.get("text") or "")}
            if zh_table.has_simplified_only(s.get("text") or "")
            else s
            for s in sentences
        ]

    if not any(zh_table.has_traditional(s.get("text") or "") for s in sentences):
        # 整篇没有繁体字，直接返回，避免无谓遍历
        return sentences
    out = []
    for s in sentences:
        text = s.get("text") or ""
        if text and zh_table.has_traditional(text):
            out.append({**s, "text": zh_table.to_simplified(text)})
        else:
            out.append(s)
    return out


def _sentence_snapshot(s: dict) -> dict:
    """版本快照：文字 + 发言人 + 时间戳，保证任意版本都能独立复刻与导出。"""
    return {
        "id": s["id"],
        "index": s["index"],
        "text": s["text"],
        "speaker": s.get("speaker", ""),
        "start_ms": s.get("start_ms", 0),
        "end_ms": s.get("end_ms", 0),
    }


def _speaker_roster(recording: dict, sentences: list[dict]) -> list[str]:
    """发言人花名册：已登记的名字 + 句子里实际用到的名字，去重保序。

    花名册单独存在 recording.json 的 `speakers` 字段里，这样即使一条录音只有
    一个发言人，用户也能先新增“发言人2”，再逐句指派。
    """
    roster: list[str] = []
    for name in list(recording.get("speakers") or []):
        name = str(name or "").strip()
        if name and name not in roster:
            roster.append(name)
    for s in sentences:
        name = str(s.get("speaker") or "").strip()
        if name and name not in roster:
            roster.append(name)
    return roster


def _apply_redactions(sentences: list[dict], marks: list[dict]) -> list[dict]:
    """把敏感原文替换成自然通顺的模糊说法（从后往前替换，避免坐标偏移）。"""
    grouped: dict[str, list[dict]] = {}
    for m in marks:
        grouped.setdefault(m.get("sentence_id", ""), []).append(m)
    out = []
    for s in sentences:
        text = s.get("text", "")
        for m in sorted(grouped.get(s.get("id", ""), []), key=lambda x: x.get("start", 0), reverse=True):
            start, end = int(m.get("start", 0)), int(m.get("end", 0))
            if 0 <= start < end <= len(text):
                text = text[:start] + storage.normalize_replacement(m) + text[end:]
        out.append({**s, "text": text})
    return out


def _sentences_to_markdown(sentences: list[dict]) -> str:
    lines = ["# 转写稿", ""]
    for s in sentences:
        start = int(s.get("start_ms", 0))
        stamp = f"[{start // 60000:02d}:{start // 1000 % 60:02d}]"
        speaker = f"**{s.get('speaker')}** " if s.get("speaker") else ""
        lines.append(f"{stamp} {speaker}{s.get('text', '')}")
    lines.append("")
    return "\n".join(lines)


def _without_sources(sentences: list[dict]) -> list[dict]:
    """剔除只供预览对照的 source_ids，CSV 只有固定列，不能把它带进落盘/版本。"""
    return [{k: v for k, v in s.items() if k != "source_ids"} for s in sentences]


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Filename, X-Format, Range, X-Leaf-Token")
        # Chrome 私有网络访问（PNA）：https 的 Pages 页面请求 http://127.0.0.1 时，
        # 预检要求后端显式允许；本地回环地址本身可信，放开不影响安全边界。
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        peers.after_request(self)

    def _send_html(self, html: str, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        peers.after_request(self)

    def _leaf_token(self) -> str:
        token = self.headers.get("X-Leaf-Token") or ""
        if token:
            return token
        return (parse_qs(urlparse(self.path).query).get("leaf_token") or [""])[0]

    def _guard_lan(self, path: str) -> bool:
        """非回环地址只开放 P2P 面、群组接口和已配对的手机叶子节点。

        数据不出局域网，但也不等于把整台机器的项目文件暴露给同网段任意设备。
        """
        client = (self.client_address or ("",))[0]
        if client in ("127.0.0.1", "::1", "localhost"):
            return True
        if path == "/m" or path == "/api/leaf/verify":
            return True
        # 只放行节点间同步（/api/peer/*）与健康检查；/api/groups 必须留在本机：
        # 群组摘要里含配对码，放给同网段等于把「只有本机可见」的配对码公开。
        if path.startswith("/api/peer/") or path in ("/api/health", "/api/version"):
            return True
        # 手机配对后带 token：只放开项目/录音的读写，不放开本机专属的设置与模型管理。
        if leaf.token_ok(self._leaf_token()) and path.startswith("/api/projects"):
            return True
        self._send_json({"error": "该接口仅允许本机访问", "code": "local_only"}, status=403)
        return False

    def _peer_identity_ok(self, query: dict) -> bool:
        """项目 / 录音同步只对「昵称 + 设备码一致」的同人设备开放。"""
        mine = storage.get_settings()["identity"]
        device = (query.get("device_code") or [""])[0]
        nick = (query.get("nick") or [""])[0]
        return device == mine.get("device_code") and nick == mine.get("nick")

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # ---- 协作路由的小工具：设备身份默认取本机设置，也允许跨设备请求显式带入 ----

    def _collab_device(self, data: dict | None = None) -> str:
        if isinstance(data, dict) and data.get("device_code"):
            return str(data["device_code"])
        q = parse_qs(urlparse(self.path).query)
        if q.get("device_code"):
            return q["device_code"][0]
        return storage.get_settings()["identity"]["device_code"]

    def _collab_nick(self, data: dict | None = None) -> str:
        if isinstance(data, dict) and data.get("nick"):
            return str(data["nick"])
        return storage.get_settings()["identity"]["nick"]

    def _collab_call(self, fn):
        try:
            self._send_json(fn())
        except collab.CollabError as e:
            self._send_json({"error": str(e)}, status=e.status)

    def _kb_call(self, fn):
        try:
            self._send_json(fn())
        except kb.KbError as e:
            self._send_json({"error": str(e)}, status=e.status)
        except KeyError as e:
            self._send_json({"error": str(e)}, status=404)

    def _join_and_announce(self, code: str, device: str, nick: str, role: str) -> dict:
        """本机加入群组后，把成员身份告知群主节点，跨机才看得到这个成员。"""
        result = collab.join_group(code, device, nick, role)
        group = collab.try_load_group(result["id"])
        if group is not None:
            peers.push_join(group, device, nick, role)
        return result

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Filename, X-Format, Range, X-Leaf-Token")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._guard_lan(path):
            return
        if peers.maybe_forward(self):
            return

        if path == "/m":
            self._send_html(leaf.page())
            return
        if path == "/api/leaf/info":
            # 配对码只给本机看：同网段设备拿到码就能冒充手机，配对就失去意义。
            self._send_json({
                "code": leaf.state()["code"],
                "urls": leaf.urls(PORT),
                "port": PORT,
            })
            return
        if path == "/api/health":
            self._send_json({"status": "ok"})
            return
        if path == "/api/version":
            self._send_json({"version": APP_VERSION, "root": str(PROJECT_ROOT)})
            return
        if path == "/api/preflight":
            # 后台预下载进度：网页用它显示中文进度条，不让用户盯黑窗口。
            self._send_json(preflight.snapshot())
            return
        if path == "/api/peers":
            self._send_json(peers.snapshot())
            return
        if path == "/api/peer/info":
            self._send_json({
                "instance": peers.INSTANCE,
                "http_port": peers.HTTP_PORT,
                "identity": storage.get_settings()["identity"],
                "groups": [g.get("id") for g in collab.try_all_groups()],
            })
            return

        q = parse_qs(urlparse(self.path).query)

        m = _match(path, r"^/api/peer/groups/by-code/([^/]+)$")
        if m:
            group = next((g for g in collab.try_all_groups() if g.get("code") == m[0]), None)
            if group is None:
                self._send_json({"error": "配对码不存在或已失效"}, status=404)
                return
            if collab.code_expired(group):
                self._send_json({"error": "配对码已过期，请让群主重新生成"}, status=410)
                return
            device = (q.get("device_code") or [""])[0]
            # 加入前还不是成员：只返回群组预览，绝不把材料原文交给未加入的节点。
            self._send_json(collab.sanitized_group(group, device))
            return

        m = _match(path, r"^/api/peer/groups/([^/]+)/snapshot$")
        if m:
            device = (q.get("device_code") or [""])[0]
            try:
                self._send_json(peers.snapshot_group(m[0], device))
            except collab.CollabError as e:
                self._send_json({"error": str(e)}, status=e.status)
            return

        m = _match(path, r"^/api/peer/projects$")
        if m:
            if not self._peer_identity_ok(q):
                self._send_json({"error": "仅同人设备可同步"}, status=403)
                return
            projects = []
            for project in storage.list_projects():
                projects.append({**project, "recordings": storage.list_recordings(project["id"])})
            self._send_json({"projects": projects})
            return

        m = _match(path, r"^/api/peer/projects/([^/]+)/recordings/([^/]+)/bundle$")
        if m:
            if not self._peer_identity_ok(q):
                self._send_json({"error": "仅同人设备可同步"}, status=403)
                return
            project_id, recording_id = m
            project = storage.get_project(project_id)
            recording = storage.get_recording(project_id, recording_id)
            if project is None or recording is None:
                self._send_json({"error": "recording not found"}, status=404)
                return
            self._send_json({
                "project": project,
                "recording": recording,
                "sentences": storage.load_sentences(project_id, recording_id),
                "redactions": storage.get_redactions(project_id, recording_id),
                "categories": storage.get_redaction_categories(project_id),
                "versions": storage.list_versions(project_id, recording_id),
            })
            return

        m = _match(path, r"^/api/peer/projects/([^/]+)/recordings/([^/]+)/audio$")
        if m:
            if not self._peer_identity_ok(q):
                self._send_json({"error": "仅同人设备可同步"}, status=403)
                return
            recording = storage.get_recording(*m)
            if recording is None:
                self._send_json({"error": "recording not found"}, status=404)
                return
            audio = Path(recording.get("audio_path") or "")
            if not audio.is_file():
                self._send_json({"error": "audio file missing"}, status=404)
                return
            self._stream_file(audio, AUDIO_MIME.get(recording.get("format", ""), "application/octet-stream"))
            return

        if path == "/api/projects":
            for _p in storage.list_projects():
                for _r in storage.list_recordings(_p["id"]):
                    if (_r.get("transcribe") or {}).get("status") in _ACTIVE_TRANSCRIBE_STATUSES:
                        _reconcile_transcribe_state(_p["id"], _r["id"])
            self._send_json({"projects": storage.list_projects()})
            return
        if path == "/api/settings":
            self._send_json({
                "settings": storage.get_settings(),
                # 选项表由后端唯一定义（transcriber.ASR_MODELS / llm.LLM_MODELS），
                # 前端只负责渲染，避免两端各写一份标签后逐渐漂移。
                "options": {"asr": asr_options(), "llm": llm.options()},
            })
            return
        if path == "/api/ai-jobs":
            self._send_json(_ai_jobs_overview())
            return

        if path == "/api/models":
            self._send_json(models_state())
            return
        if path == "/api/diagnostics":
            self._send_json(healthcheck.snapshot())
            return

        q = parse_qs(urlparse(self.path).query)
        device = self._collab_device()

        if path == "/api/groups":
            self._collab_call(lambda: {
                "groups": collab.list_groups(device, self._collab_nick()),
                "identity": storage.get_settings()["identity"],
            })
            return

        # 审批门禁的音频流：没有批准（或烧毁/过期）一律 403，且不暴露可下载直链。
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/audio$")
        if m:
            approval_id = (q.get("approval_id") or [""])[0]
            try:
                audio_path, fmt, _approval = collab.playback_target(m[0], m[1], approval_id, device)
            except collab.CollabError as e:
                self._send_json({"error": str(e)}, status=e.status)
                return
            self._stream_file(audio_path, AUDIO_MIME.get(fmt, "application/octet-stream"))
            return

        for pattern, fn in (
            (r"^/api/groups/([^/]+)/messages$", lambda g: collab.list_messages(g, device)),
            (r"^/api/groups/([^/]+)/chat/([^/]+)$", lambda g, f: self._stream_file(
                collab.chat_file_path(g, device, f), "application/octet-stream",
                (parse_qs(urlparse(self.path).query).get("name") or [""])[0],
            )),
            (r"^/api/groups/([^/]+)/materials$", lambda g: collab.list_materials(g, device)),
            (r"^/api/groups/([^/]+)/redaction$", lambda g: {"categories": collab.get_redaction_categories(g, device)}),
            (r"^/api/groups/([^/]+)/materials/([^/]+)/versions/([^/]+)$", lambda g, mid, v: collab.get_material_version(g, mid, v, device)),
            (r"^/api/groups/([^/]+)/materials/([^/]+)/coding/coders$", lambda g, mid: collab.list_material_coders(g, mid, device)),
            (r"^/api/groups/([^/]+)/materials/([^/]+)/coding/compare$", lambda g, mid: collab.material_coding_compare(g, mid, device, str(parse_qs(urlparse(self.path).query).get('other', [''])[0]))),
            (r"^/api/groups/([^/]+)/materials/([^/]+)/coding$", lambda g, mid: collab.get_material_coding(g, mid, device)),
            (r"^/api/groups/([^/]+)/materials/([^/]+)$", lambda g, mid: collab.get_material(g, mid, device)),
            (r"^/api/groups/([^/]+)/members$", lambda g: collab.members(g, device)),
            (r"^/api/groups/([^/]+)/grants$", lambda g: collab.list_grants(g, device)),
            (r"^/api/groups/([^/]+)/proposals$", lambda g: collab.list_proposals(g, device)),
            (r"^/api/groups/([^/]+)/approvals$", lambda g: collab.list_approvals(g, device)),
            (r"^/api/groups/([^/]+)/access$", lambda g: collab.access_log(g, device)),
            (r"^/api/groups/([^/]+)$", lambda g: collab.get_group(g, device)),
        ):
            m = _match(path, pattern)
            if m:
                self._collab_call(lambda m=m, fn=fn: fn(*m))
                return

        m = _match(path, r"^/api/projects/([^/]+)/coding$")
        if m:
            if storage.get_project(m[0]) is None:
                self._send_json({"error": "project not found"}, status=404)
                return
            self._send_json({"store": storage.load_coding_store(m[0])})
            return

        m = _match(path, r"^/api/projects/([^/]+)/redaction$")
        if m:
            if storage.get_project(m[0]) is None:
                self._send_json({"error": "project not found"}, status=404)
                return
            self._send_json({"categories": storage.get_redaction_categories(m[0])})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions/suggest$")
        if m:
            self._send_json(_ai_job_get(_ai_job_key(m[0], m[1], "redact")))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions$")
        if m:
            if storage.get_recording(*m) is None:
                self._send_json({"error": "recording not found"}, status=404)
                return
            self._send_json({"marks": storage.get_redactions(*m)})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/audio$")
        if m:
            self._send_audio(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/export$")
        if m:
            self._export_transcript(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/versions$")
        if m:
            project_id, recording_id = m
            if storage.get_recording(project_id, recording_id) is None:
                self._send_json({"error": "recording not found"}, status=404)
                return
            current = (storage.get_recording(project_id, recording_id) or {}).get("version")
            versions = []
            for v in storage.list_versions(project_id, recording_id):
                versions.append({
                    "version": v.get("version") or f"{v.get('stage', 0)}.{v.get('seq', 1)}",
                    "stage": v.get("stage"),
                    "seq": v.get("seq"),
                    "parent": v.get("parent", ""),
                    "author_nick": v.get("author_nick", ""),
                    "timestamp": v.get("timestamp", ""),
                    "message": v.get("message", ""),
                    "changes": len(v.get("diff") or []),
                })
            self._send_json({"versions": versions, "current": current})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/versions/(\d+)\.(\d+)$")
        if m:
            project_id, recording_id, stage, seq = m
            version = storage.get_version(project_id, recording_id, int(stage), int(seq))
            if version is None:
                self._send_json({"error": "version not found"}, status=404)
                return
            # 旧数据兼容：早期版本文件只存了 sentence_ids，没有 diff / 快照
            version.setdefault("version", f"{stage}.{seq}")
            version.setdefault("diff", [])
            version.setdefault("sentences", [])
            version.setdefault("message", "")
            version.setdefault("author_nick", "")
            version.setdefault("timestamp", "")
            self._send_json({"version": version})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings$")
        if m:
            if storage.get_project(m[0]) is None:
                self._send_json({"error": "project not found"}, status=404)
                return
            self._send_json({"recordings": storage.list_recordings(m[0])})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)$")
        if m:
            project_id, recording_id = m
            _reconcile_transcribe_state(project_id, recording_id)
            recording = storage.get_recording(project_id, recording_id)
            if recording is None:
                self._send_json({"error": "recording not found"}, status=404)
                return
            current = storage.ensure_current_version(project_id, recording_id)
            if current and not recording.get("version"):
                recording["version"] = current
            sentences = storage.load_sentences(project_id, recording_id)
            rkey = f"{project_id}/{recording_id}"
            notes_map = _load_review_notes(project_id, recording_id)
            rng = _review_checking.get(rkey)
            live_spk = _live_speakers.get(rkey)
            if notes_map or rng or live_spk:
                lo, hi, ck_kind = rng if rng else (-1, -1, "")
                live_labels = (live_spk or {}).get("labels") or {}
                live_active = set((live_spk or {}).get("active") or [])
                enriched = []
                for idx, item in enumerate(sentences):
                    item2 = dict(item)
                    note_entry = notes_map.get(item["id"])
                    if note_entry:
                        item2["review_note"] = note_entry.get("note", "")
                        item2["review_kind"] = note_entry.get("kind", "note")
                    if lo <= idx < hi:
                        item2["review_checking"] = True
                        item2["review_checking_kind"] = ck_kind
                    if live_spk and not item.get("speaker") and item["id"] in live_labels:
                        item2["speaker"] = live_labels[item["id"]]
                        item2["speaker_live"] = True
                    if live_spk and item["id"] in live_active and not item.get("speaker"):
                        item2["speaker_checking"] = True
                    enriched.append(item2)
                sentences = enriched
            self._send_json({
                "recording": recording,
                "transcribe": recording.get("transcribe", {"status": "pending", "progress": 0, "error": ""}),
                "sentences": sentences,
                "redactions": storage.get_redactions(project_id, recording_id),
                "speakers": _speaker_roster(recording, sentences),
            })
            return

        # AI 纠错是后台长任务：前端轮询这个接口拿「已检查多少句 + 已出的建议」。
        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/polish$")
        if m:
            self._send_json(_ai_job_get(_ai_job_key(m[0], m[1], "polish")))
            return

        # 协作材料的 AI 纠错：复用同一套 job 轮询机制，只是 key 前缀不同。
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/polish$")
        if m:
            self._send_json(_ai_job_get(f"polish:group/{m[0]}/{m[1]}"))
            return

        # 协作材料的 AI 整理断句：只出预览，采纳在本地、提交走 PR。
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/resegment$")
        if m:
            self._send_json(_ai_job_get(f"resegment:group/{m[0]}/{m[1]}"))
            return

        # 断句整理同理：轮询拿「已整理多少片段 + 当前合并结果」。
        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/resegment$")
        if m:
            self._send_json(_ai_job_get(_ai_job_key(m[0], m[1], "resegment")))
            return

        # ---- 知识库 ----
        if path == "/api/kb/libraries":
            self._kb_call(lambda: {"libraries": kb.list_libraries()})
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)$")
        if m:
            self._kb_call(lambda: kb.get_library(m[0]))
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/docs$")
        if m:
            def _docs():
                kb.get_library(m[0])
                d = kb.kb_dir(m[0]) / "docs"
                out = []
                if d.exists():
                    for sub in d.iterdir():
                        if not sub.is_dir():
                            continue
                        meta = storage._read_json(kb.doc_meta_path(m[0], sub.name))
                        if meta:
                            out.append(meta)
                return {"docs": sorted(out, key=lambda x: x.get("created_at", ""), reverse=True)}
            self._kb_call(_docs)
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/docs/([^/]+)/markdown$")
        if m:
            def _md():
                p = kb.doc_markdown_path(m[0], m[1])
                if not p.exists():
                    raise kb.KbError("文档不存在", 404)
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(p.read_bytes())))
                self.end_headers()
                self.wfile.write(p.read_bytes())
                return None
            # markdown 走纯文本响应，不用 _send_json
            try:
                _md()
            except kb.KbError as e:
                self._send_json({"error": str(e)}, status=e.status)
            return
        m = _match(path, r"^/api/projects/([^/]+)/kb-refs$")
        if m:
            self._kb_call(lambda: {"kb_refs": kb.list_project_refs(m[0])})
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats$")
        if m:
            self._kb_call(lambda: {"chats": kb_chat.list_chats(m[0])})
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats/([^/]+)$")
        if m:
            self._kb_call(lambda: kb_chat.get_chat(m[0], m[1]))
            return
        if path == "/api/kb/mineru/status":
            self._send_json(mineru.status())
            return
        # 向量模型状态必须走 GET：前端每次打开设置/知识库都会读它。
        # 之前误放在 do_POST 里，前端 GET 一直 404，界面只能显示「读取失败」。
        if path == "/api/kb/embed/status":
            self._send_json(kb_embed.status())
            return
        # 群组材料作为个人对话上下文（按成员权限/脱敏，只返回数据不落群组）
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/chat-context$")
        if m:
            device = self._collab_device()
            self._collab_call(lambda: collab.material_chat_context(m[0], m[1], device))
            return

        self._send_json({"error": "not found"}, status=404)

    def do_PATCH(self):
        path = urlparse(self.path).path
        if not self._guard_lan(path):
            return
        if peers.maybe_forward(self):
            return

        if path == "/api/settings":
            self._update_settings()
            return

        m = _match(path, r"^/api/groups/([^/]+)/members/([^/]+)$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.update_member(
                m[0], m[1], str(data.get("role") or ""), device, str(data.get("nick") or "")
            ))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)$")
        if m:
            self._rename_recording(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/speakers$")
        if m:
            self._update_speakers(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/sentences/([^/]+)$")
        if m:
            self._update_sentence(*m)
            return

        self._send_json({"error": "not found"}, status=404)

    def _export_transcript(self, project_id: str, recording_id: str):
        """导出 Markdown / JSON；默认当前版本，可指定历史版本。"""
        from urllib.parse import quote

        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        query = parse_qs(urlparse(self.path).query)
        fmt = (query.get("format") or ["md"])[0]
        if fmt not in ("md", "json"):
            self._send_json({"error": "format must be md or json"}, status=400)
            return

        current = storage.ensure_current_version(project_id, recording_id) or {}
        wanted = (query.get("version") or [current.get("current", "")])[0]
        if wanted:
            try:
                stage, seq = wanted.split(".")
                version = storage.get_version(project_id, recording_id, int(stage), int(seq))
            except ValueError:
                version = None
            if version is None:
                self._send_json({"error": "version not found"}, status=404)
                return
            version.setdefault("version", wanted)
            version.setdefault("diff", [])
            version.setdefault("message", "")
            version.setdefault("author_nick", "")
            version.setdefault("timestamp", "")
            version.setdefault("redactions", [])
            sentences = version.get("sentences") or []
        else:
            sentences = storage.load_sentences(project_id, recording_id)
            version = {
                "version": current.get("current", ""),
                "stage": current.get("stage", 0),
                "seq": current.get("seq", 1),
                "message": "",
                "author_nick": "",
                "timestamp": "",
                "redactions": storage.get_redactions(project_id, recording_id),
            }

        if not sentences:
            self._send_json({"error": "该版本缺少句子快照，无法导出"}, status=409)
            return

        # 阶段 2 起导出物必须替换敏感信息；阶段 0/1 的版本保持原样（历史可复刻）。
        stage = int(version.get("stage") or 0)
        redactions = version.get("redactions") or []
        desensitized = stage >= 2 and bool(redactions)
        if desensitized:
            sentences = _apply_redactions(sentences, redactions)
        # 导出物绝不携带原文片段：标记里的 original 只用于界面回退。
        export_marks = [
            {
                "sentence_id": m.get("sentence_id"),
                "start": m.get("start"),
                "end": m.get("end"),
                "placeholder": storage.normalize_replacement(m),
                "category": m.get("category_name"),
            }
            for m in redactions
        ]

        name = str(recording.get("name") or "transcript").rsplit(".", 1)[0]
        safe = "".join(c for c in name if c.isalnum() or c in "-_") or "transcript"
        if fmt == "md":
            body = (
                f"# {name}\n\n"
                f"- 版本：{version.get('version', '')}\n"
                f"- 导出时间：{storage.now_iso()}\n"
                + ("- 已脱敏：敏感信息已替换为占位符\n" if desensitized else "")
                + "\n"
                + _sentences_to_markdown(sentences)
            ).encode("utf-8")
            ctype = "text/markdown; charset=utf-8"
        else:
            import json as _json

            speakers = []
            for s in sentences:
                if s.get("speaker") and s["speaker"] not in speakers:
                    speakers.append(s["speaker"])
            payload = {
                "recording": {"id": recording_id, "name": recording.get("name", "")},
                "version": {
                    "version": version.get("version", ""),
                    "stage": version.get("stage"),
                    "seq": version.get("seq"),
                    "message": version.get("message", ""),
                    "author_nick": version.get("author_nick", ""),
                    "timestamp": version.get("timestamp", ""),
                },
                "speakers": speakers,
                "desensitized": desensitized,
                "redactions": export_marks,
                "sentences": [
                    {
                        "id": s.get("id"),
                        "index": s.get("index"),
                        "text": s.get("text"),
                        "start_ms": s.get("start_ms"),
                        "end_ms": s.get("end_ms"),
                        "speaker": s.get("speaker", ""),
                    }
                    for s in sentences
                ],
                "exported_at": storage.now_iso(),
            }
            body = _json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            ctype = "application/json; charset=utf-8"

        display_name = f"{safe or 'transcript'}-{version.get('version', 'current')}.{fmt}"
        # HTTP 头只能是 latin-1：filename 用 ASCII 兜底，中文名放 filename*（RFC 5987）
        ascii_name = f"transcript-{version.get('version', 'current')}.{fmt}"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(display_name)}",
        )
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
        self.end_headers()
        self.wfile.write(body)

    def _update_settings(self):
        data = self._read_json_body()
        if data is None:
            return
        asr = data.get("asr_model")
        if asr is not None and asr not in ASR_MODELS:
            self._send_json({"error": f"未知的转写模型：{asr}"}, status=400)
            return
        # 只校验「目录里有没有这个名字」是不够的：没下载 / 下载失败 / 文件损坏
        # 的档位同样在目录里，于是可以被写进设置，之后每次转写都失败。
        # 选模型的前提是权重真的在磁盘上（以磁盘校验为准，不信任务状态）。
        if asr is not None:
            err = _reject_unusable("asr", asr, ASR_MODELS[asr].get("label", asr))
            if err:
                self._send_json({"error": err}, status=409)
                return
        llm_key = data.get("llm_model")
        if llm_key is not None and llm_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{llm_key}"}, status=400)
            return
        if llm_key is not None:
            err = _reject_unusable("llm", llm_key, llm.LLM_MODELS[llm_key].get("label", llm_key))
            if err:
                self._send_json({"error": err}, status=409)
                return
        zh_style = data.get("zh_style")
        if zh_style is not None and zh_style not in ("simplified", "traditional"):
            self._send_json(
                {"error": "zh_style 只能是 simplified（简体）或 traditional（繁体）"},
                status=400,
            )
            return
        identity = data.get("identity")
        if isinstance(identity, dict) and "device_code" in identity:
            code = str(identity.get("device_code") or "").strip()
            # 设备码会出现在配对与同步请求里：限制长度与字符，避免空码或 URL 特殊字符。
            if len(code) < 4 or len(code) > 64:
                self._send_json({"error": "设备码需为 4–64 个字符"}, status=400)
                return
            if not re.fullmatch(r"[A-Za-z0-9._:-]+", code):
                self._send_json({"error": "设备码只能包含字母、数字与 . _ : -"}, status=400)
                return
            data["identity"] = {**identity, "device_code": code}
        self._send_json({"settings": storage.update_settings(data)})

    def _live_start(self, project_id: str):
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        data = self._read_json_body() or {}
        name = str(data.get("name") or "").strip() or f"实时录音 {time.strftime('%m-%d %H:%M')}"
        # 先确认模型可用，避免失败时在列表里留下一条空录音。
        try:
            engine_key = _live_asr_key()
        except Exception as e:  # noqa: BLE001 - 运行时缺失要明确告知
            self._send_json({"error": str(e)}, status=503)
            return
        recording = storage.create_recording(project_id, name, "wav")
        rid = recording["id"]
        pcm_path = storage.recording_dir(project_id, rid) / "live.pcm"
        pcm_path.write_bytes(b"")
        storage.set_transcribe(project_id, rid, "transcribing", 0)
        session = {
            "project_id": project_id,
            "recording_id": rid,
            "pcm_path": pcm_path,
            "engine": engine_key,
            "sentences": [],
            "processed": 0,
            "lock": threading.RLock(),
        }
        with _live_lock:
            _live_sessions[f"{project_id}/{rid}"] = session
        self._send_json(
            {"recording": storage.get_recording(project_id, rid), "asr_model": engine_key},
            status=201,
        )

    def _live_chunk(self, project_id: str, recording_id: str):
        with _live_lock:
            session = _live_sessions.get(f"{project_id}/{recording_id}")
        if session is None:
            self._send_json({"error": "实时录音会话不存在或已结束"}, status=404)
            return
        body = self._read_body()
        if not body:
            self._send_json({"sentences": [], "duration_sec": 0})
            return
        if len(body) > 4 * 1024 * 1024:
            self._send_json({"error": "单个音频块过大"}, status=413)
            return
        with session["lock"]:
            with open(session["pcm_path"], "ab") as fh:
                fh.write(body)
        try:
            all_sentences = _live_flush(session)
        except Exception as e:  # noqa: BLE001 - 模型下载 / 推理失败返回给界面提示
            self._send_json({"sentences": [], "error": str(e)}, status=503)
            return
        duration = round(
            (session["pcm_path"].stat().st_size // 2) / 16000, 2
        )
        self._send_json({"sentences": all_sentences, "duration_sec": duration})

    def _live_stop(self, project_id: str, recording_id: str):
        with _live_lock:
            session = _live_sessions.pop(f"{project_id}/{recording_id}", None)
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        if session is None:
            self._send_json({"error": "实时录音会话不存在或已结束"}, status=404)
            return
        try:
            _live_flush(session, force=True)
        except Exception:
            pass
        raw = session["pcm_path"].read_bytes()
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        wav_path = storage.save_audio(project_id, recording_id, "wav", audio.wav_bytes(samples))
        duration = round(len(samples) / 16000, 2)
        sentences = session["sentences"]
        if not sentences:
            storage.update_recording(
                project_id, recording_id, audio_path=wav_path, duration_sec=duration
            )
            storage.set_transcribe(project_id, recording_id, "error", 0, "没有识别到语音，请检查麦克风音量")
            self._send_json({"recording": storage.get_recording(project_id, recording_id), "sentences": []})
            return
        # 整段音频到手后再跑一次全量聚类：实时阶段是边录边估的标签，
        # 到这里用完整音频复核，最终稿的说话人划分与「上传录音」走同一套算法。
        _assign_speakers_live(project_id, recording_id, wav_path, sentences)
        storage.save_sentences(project_id, recording_id, sentences)
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))
        storage.save_version(project_id, recording_id, 0, 1, {
            "recording_id": recording_id,
            "version": "0.1",
            "stage": 0,
            "seq": 1,
            "parent": "",
            "author_nick": storage.get_settings()["identity"]["nick"],
            "timestamp": storage.now_iso(),
            "message": "实时录音初始转写",
            "diff": [],
            "sentences": sentences,
            "redactions": [],
        })
        storage.update_recording(
            project_id,
            recording_id,
            audio_path=wav_path,
            duration_sec=duration,
            version={"stage": 0, "seq": 1, "current": "0.1"},
        )
        storage.set_transcribe(project_id, recording_id, "done", 100)
        # 实时只能用轻量档先出草稿；停止后按设置里的更高档模型整段精转一遍，
        # 慢一点没关系。用户若在精转完成前已编辑（版本号已变），则不覆盖。
        selected = storage.get_settings().get("asr_model") or ""
        if (
            selected
            and _ASR_RANK.get(selected, 0) > _ASR_RANK.get(session["engine"], 0)
            and _asr_downloaded(selected)
        ):
            message = f"精转写（{ASR_MODELS[selected]['label']}）"
            storage.set_transcribe(project_id, recording_id, "transcribing", 0)
            threading.Thread(
                target=_replace_transcript,
                args=(project_id, recording_id, selected, "0.1", message, True),
                daemon=True,
            ).start()
        try:
            session["pcm_path"].unlink()
        except OSError:
            pass
        self._send_json({
            "recording": storage.get_recording(project_id, recording_id),
            "sentences": sentences,
        })

    def _stop_transcribe(self, project_id: str, recording_id: str):
        """停止正在进行的转写：立即给出停止反馈；支持二次强制结束界面等待。"""
        data = self._read_json_body()
        force = bool(isinstance(data, dict) and data.get("force"))
        key = f"{project_id}/{recording_id}"
        with _transcribe_lock:
            running = key in _transcribing
            if running:
                _cancel_requested.add(key)
                now = time.monotonic()
                prev = _stopping_since.get(key)
                if prev is None:
                    _stopping_since[key] = now
                else:
                    # 已经点过一次停止，超过 8 秒还没退出（例如卡在 C++ 模型装载），第二次点直接结束界面等待
                    if now - prev > 8:
                        force = True

        if not running:
            # 后台线程已经不在跑，但 recording.json 残留 loading/transcribing/postprocessing：
            # 必须直接把状态复位成 stopped，不能返回 not_running 让界面永远卡在加载中。
            rec = storage.get_recording(project_id, recording_id) or {}
            tr = rec.get("transcribe") or {}
            if tr.get("status") in _ACTIVE_TRANSCRIBE_STATUSES:
                keep = int(tr.get("progress") or 0)
                with _sentence_io_lock:
                    cnt = len(storage.load_sentences(project_id, recording_id))
                storage.set_transcribe(
                    project_id, recording_id, "stopped", keep,
                    message=(
                        f"已停止（此前任务已中断，已转出 {cnt} 句保留），点「继续转写」继续。"
                        if cnt > 0 else
                        "已停止（此前任务未真正运行），点「继续转写」重新启动。"
                    ),
                )
                with _transcribe_lock:
                    _stopping_since.pop(key, None)
                self._send_json({"status": "stopped"})
                return
            self._send_json({"status": "not_running"})
            return

        rec = storage.get_recording(project_id, recording_id) or {}
        tr = rec.get("transcribe") or {}
        keep = int(tr.get("progress") or 0)
        if force:
            # 强制结束界面等待：落盘置 stopped，但保留 _cancel_requested 与 _transcribing，
            # 旧线程的 should_stop 仍为 True，退出循环后会立即 return 并清理集合，不会继续聚类或覆盖状态。
            with _sentence_io_lock:
                cnt = len(storage.load_sentences(project_id, recording_id))
            storage.set_transcribe(
                project_id, recording_id, "stopped", keep,
                message=f"已停止转写（已转出 {cnt} 句保留）。后台正在收尾，稍候片刻即可继续或重新转写。",
            )
            self._send_json({"status": "stopped", "forced": True})
            return

        # 正常停止：立刻把「正在停止…」写进状态，让前端马上看到反馈，不再显示旧的「正在加载/转写中」。
        storage.set_transcribe(
            project_id, recording_id, tr.get("status") or "transcribing", keep,
            message="正在停止…（当前计算返回后立即退出，已转出的句子都会保留）",
        )
        self._send_json({"status": "stopping"})

    def _resume_transcribe(self, project_id: str, recording_id: str):
        """从上次停下的位置继续转写，已转出的句子保留、不重复。

        和「重新转写」的区别：重来会清空旧句子从头跑（几小时的活白干），
        续传只跑剩下的部分。用户手动停止、或后端中途挂掉之后，
        都应该能点「继续」而不是被迫重来。
        """
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        if not Path(recording.get("audio_path") or "").is_file():
            self._send_json({"error": "音频文件不在本机，无法继续转写"}, status=409)
            return
        key = f"{project_id}/{recording_id}"
        with _transcribe_lock:
            if key in _transcribing:
                self._send_json({"error": "该录音仍在运行或正在停止，请稍候几秒再试"}, status=409)
                return
            _cancel_requested.discard(key)
        with _sentence_io_lock:
            existing = storage.load_sentences(project_id, recording_id)
        # 后处理阶段（声纹 / AI 复查断句）中断：绝不退回第 1 步重载 ASR 或从头重跑第 2 步，
        # 直接走断点续跑（按 pipeline.json 决定接着做哪一步、复查从哪个游标开始）。
        pl = _load_pipeline(project_id, recording_id)
        post_stage = pl.get("stage") in ("speaker", "reseg", "polish", "review", "zh") and pl.get("stage") != "done"
        cur_prog = int((recording.get("transcribe") or {}).get("progress") or 0)
        if existing and (post_stage or cur_prog >= P_TRANSCRIBE_END):
            storage.set_transcribe(
                project_id, recording_id, "postprocessing", min(max(cur_prog, P_TRANSCRIBE_END), P_REVIEW_END),
                message="正在从上次中断的位置继续整理（不会重跑已完成的转写与识别）…",
            )
            threading.Thread(
                target=_run_postprocess_resume, args=(project_id, recording_id), daemon=True
            ).start()
            self._send_json({
                "ok": True, "status": "postprocessing",
                "resumed_from": 0, "existing": len(existing), "postprocess": True,
            })
            return
        if not existing:
            # 一句都没有，续传等同于从头转写。
            storage.set_transcribe(project_id, recording_id, "transcribing", 0)
            threading.Thread(
                target=_run_transcribe, args=(project_id, recording_id), daemon=True
            ).start()
            self._send_json({"ok": True, "status": "transcribing", "resumed_from": 0})
            return
        resume_from = max(int(s.get("end_ms") or 0) for s in existing)
        storage.set_transcribe(
            project_id, recording_id, "loading", 0,
            message=f"正在继续转写（已有 {len(existing)} 句）…",
        )
        threading.Thread(
            target=_run_transcribe, args=(project_id, recording_id), daemon=True
        ).start()
        self._send_json({
            "ok": True,
            "status": "transcribing",
            "resumed_from": resume_from,
            "existing": len(existing),
        })

    def _retry_transcribe(self, project_id: str, recording_id: str):
        """转写失败 / 用户想重跑时手动重试；旧状态先复位，避免界面卡在 error。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        if not Path(recording.get("audio_path") or "").is_file():
            self._send_json({"error": "音频文件不在本机，无法重转写"}, status=409)
            return
        with _transcribe_lock:
            if f"{project_id}/{recording_id}" in _transcribing:
                self._send_json({"error": "该录音正在转写中"}, status=409)
                return
        asr_key = storage.get_settings().get("asr_model") or "whisper-small"
        if model_state.state_of("asr", asr_key) is not model_state.ModelState.READY:
            label = ASR_MODELS.get(asr_key, {}).get("label", asr_key)
            self._send_json({
                "error": (
                    f"转写模型「{label}」没有下载完整，无法重新转写。"
                    f"请在「设置 → 转写模型」里下载完，或换成别的已就绪模型。"
                ),
            }, status=409)
            return
        storage.set_transcribe(project_id, recording_id, "transcribing", 0)
        # 重试是重做整条录音，必须覆盖旧句子；原来的增量追加会把整篇复制一遍。
        threading.Thread(
            target=_replace_transcript, args=(project_id, recording_id, asr_key), daemon=True
        ).start()
        self._send_json({"ok": True, "status": "transcribing"})

    def _read_json_body(self):
        try:
            data = json.loads(self._read_body().decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send_json({"error": "invalid json"}, status=400)
            return None
        if not isinstance(data, dict):
            self._send_json({"error": "invalid json"}, status=400)
            return None
        return data

    # ------------------------------------------------------------------
    # 码本 Markdown 导入
    # ------------------------------------------------------------------

    def _codebook_import_preview(self, project_id: str):
        """解析 Markdown，返回将要发生的变化；不写盘。

        为什么要 preview 和 apply 两个接口：导入码本是破坏性操作，
        尤其是 replace 模式会清空用户手建的码。看不见结果就点确定是设计事故。
        """
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        data = self._read_json_body()
        if data is None:
            return

        md_text = str(data.get("markdown") or "")
        err = codebook_md.validate(md_text)
        if err:
            self._send_json({"error": err}, status=400)
            return

        mode = str(data.get("mode") or "merge")
        if mode not in ("merge", "replace"):
            self._send_json({"error": f"未知的导入模式：{mode}"}, status=400)
            return

        nodes = codebook_md.parse(md_text)
        store = storage.load_coding_store(project_id) or {}
        codebook = store.get("codebook") or {}
        codebook_id = str(codebook.get("id") or "codebook-default")
        existing = list(store.get("codes") or [])

        result = codebook_md.to_codes(nodes, codebook_id, existing, mode)

        # 给前端一棵可直接渲染的树，免得前端再写一遍解析。
        def tree(ns):
            return [
                {
                    "name": n.name,
                    "definition": n.definition,
                    "children": tree(n.children),
                }
                for n in ns
            ]

        self._send_json({
            "tree": tree(nodes),
            "total": codebook_md.count_nodes(nodes),
            "added": result["added"],
            "added_count": len(result["added"]),
            "skipped": result["skipped"],
            "skipped_count": len(result["skipped"]),
            "conflicts": result["conflicts"],
            "conflict_count": len(result["conflicts"]),
            "existing_count": len(existing),
            "mode": mode,
        })

    def _codebook_import_apply(self, project_id: str):
        """按 preview 的同一份 Markdown 落盘。

        重新解析一遍而不是接收前端传来的树：前端可能改过，而落盘必须
        以原始 Markdown 为唯一真相，避免「预览看到的」和「实际写进去的」不一致。
        """
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        data = self._read_json_body()
        if data is None:
            return

        md_text = str(data.get("markdown") or "")
        err = codebook_md.validate(md_text)
        if err:
            self._send_json({"error": err}, status=400)
            return

        mode = str(data.get("mode") or "merge")
        if mode not in ("merge", "replace"):
            self._send_json({"error": f"未知的导入模式：{mode}"}, status=400)
            return

        # replace 是破坏性的，必须二次确认
        if mode == "replace" and not data.get("confirm_replace"):
            self._send_json({
                "error": "替换模式会清空现有码本，需要 confirm_replace=true 才执行",
                "need_confirm": True,
            }, status=409)
            return

        nodes = codebook_md.parse(md_text)
        store = storage.load_coding_store(project_id)
        if store is None:
            # 项目还没有编码库：建一个空的再导入
            store = {
                "schema": 1,
                "project_id": project_id,
                "codebook": {
                    "id": "codebook-default",
                    "name": "码本",
                    "updated_at": _now_iso(),
                },
                "documents": [],
                "cases": [],
                "codes": [],
                "codings": [],
                "resolutions": [],
            }
        codebook = store.get("codebook") or {}
        codebook_id = str(codebook.get("id") or "codebook-default")
        existing = list(store.get("codes") or [])

        result = codebook_md.to_codes(nodes, codebook_id, existing, mode)
        store["codes"] = result["codes"]
        # 编码片段可能引用了被删掉的码：replace 模式下要清掉悬空引用。
        if mode == "replace":
            keep = {str(c.get("id")) for c in result["codes"]}
            store["codings"] = [
                e for e in (store.get("codings") or [])
                if str(e.get("code_id")) in keep
            ]
        store["saved_at"] = _now_iso()
        storage.save_coding_store(project_id, store)

        self._send_json({
            "store": store,
            "added_count": len(result["added"]),
            "skipped_count": len(result["skipped"]),
            "conflict_count": len(result["conflicts"]),
            "total_codes": len(result["codes"]),
            "mode": mode,
        })

    def _rename_recording(self, project_id: str, recording_id: str):
        """只改任务名（录音显示名），不动音频、转写与版本。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        data = self._read_json_body()
        if data is None:
            return
        name = str(data.get("name") or "").strip()
        if not name:
            self._send_json({"error": "name 不能为空"}, status=400)
            return
        if len(name) > 120:
            self._send_json({"error": "任务名称最多 120 个字"}, status=400)
            return
        updated = storage.update_recording(project_id, recording_id, name=name)
        self._send_json({"recording": updated})

    def _update_sentence(self, project_id: str, recording_id: str, sentence_id: str):
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        status = (recording.get("transcribe") or {}).get("status")
        # 边出边改：转写中就允许改已出现的句子，不必等整段跑完。
        # stopped 同理——用户主动停下，句子还在，改句更不能被挡。
        if status not in ("done", "transcribing", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未开始，暂不能修改"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            self._send_json({"error": "text is required"}, status=400)
            return
        text = text.strip()
        raw_speaker = data.get("speaker")
        if raw_speaker is not None and not isinstance(raw_speaker, str):
            self._send_json({"error": "speaker must be a string"}, status=400)
            return
        # 采纳 AI 纠错时把版本推进到阶段 1（文字润色）；普通修改不带这两个字段。
        advance_to = data.get("advance_to")
        if advance_to is not None:
            if isinstance(advance_to, bool) or not isinstance(advance_to, int) or advance_to < 0 or advance_to > 2:
                self._send_json({"error": "advance_to 必须是 0/1/2 的整数"}, status=400)
                return
        source = data.get("source")
        if source is not None and source != "ai_polish":
            self._send_json({"error": "source 仅支持 ai_polish"}, status=400)
            return
        new_speaker = target_speaker = None

        with _sentence_io_lock:
            sentences = storage.load_sentences(project_id, recording_id)
            target = next((s for s in sentences if s["id"] == sentence_id), None)
            if target is None:
                self._send_json({"error": "sentence not found"}, status=404)
                return
            target_speaker = target.get("speaker", "")
            new_speaker = target_speaker if raw_speaker is None else raw_speaker.strip()
            if target["text"] == text and target_speaker == new_speaker:
                current = storage.ensure_current_version(project_id, recording_id)
                self._send_json({"sentence": target, "version": current, "current": (current or {}).get("current", "")})
                return

            before = _sentence_snapshot(target)
            target["text"] = text
            target["speaker"] = new_speaker
            storage.save_sentences(project_id, recording_id, sentences)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))

        # 转写还没跑完：先落盘让用户改，等整段结束再统一生成 0.1 版本。
        if status == "transcribing":
            self._send_json({"sentence": target, "version": None, "current": ""})
            return

        parts = []
        if before["text"] != text:
            parts.append("文字")
        if before["speaker"] != new_speaker:
            parts.append("发言人")
        message = f"第 {target['index'] + 1} 句" + "、".join(parts) + "修改"
        if source == "ai_polish":
            message = "AI 纠错采纳：" + message

        # 阶段 2 之后改文字：旧标记的坐标随之失效，必须清掉这一句的标记并留下提示，
        # 否则导出会把错误位置的文字替换成占位符。
        marks = storage.get_redactions(project_id, recording_id)
        if before["text"] != text and marks:
            current_stage = (storage.ensure_current_version(project_id, recording_id) or {}).get("stage", 0)
            if current_stage >= 2:
                stale = [m for m in marks if m.get("sentence_id") == sentence_id]
                if stale:
                    marks = [m for m in marks if m.get("sentence_id") != sentence_id]
                    storage.save_redactions(project_id, recording_id, marks)
                    message += f"；清除该句 {len(stale)} 处已失效的脱敏标记"

        diff = [{
            "sentence_id": target["id"],
            "index": target["index"],
            "op": "replace",
            "before": before,
            "after": _sentence_snapshot(target),
        }]
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id,
            recording_id,
            sentences,
            diff,
            message=message,
            author_nick=nick,
            advance_to=advance_to,
            redactions=marks,
        )
        self._send_json({"sentence": target, "version": version, "current": version["version"]})

    def _update_speakers(self, project_id: str, recording_id: str):
        """发言人改名 / 合并 / 单句拆分。任何一次操作都提交一个版本。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能修改"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        action = data.get("action")
        sentences = storage.load_sentences(project_id, recording_id)
        roster = _speaker_roster(recording, sentences)
        changed = []

        if action == "create":
            # 先登记名字，再逐句指派。否则一条录音只有 1 个发言人时，
            # 界面上没有第二个名字可选，用户就无法拆分说话人。
            name = str(data.get("name") or "").strip()
            if not name:
                self._send_json({"error": "name 不能为空"}, status=400)
                return
            if len(name) > 40:
                self._send_json({"error": "发言人名称最多 40 个字"}, status=400)
                return
            if name in roster:
                self._send_json({"error": "该发言人已存在"}, status=409)
                return
            roster.append(name)
            storage.update_recording(project_id, recording_id, speakers=roster)
            current = storage.ensure_current_version(project_id, recording_id) or {}
            self._send_json({
                "sentences": sentences,
                "speakers": roster,
                "version": None,
                "current": current.get("current", ""),
            })
            return
        if action == "rename":
            old = str(data.get("from") or "").strip()
            new = str(data.get("to") or "").strip()
            if not old or not new:
                self._send_json({"error": "from / to 不能为空"}, status=400)
                return
            if old == new:
                self._send_json({"error": "新旧名称相同"}, status=400)
                return
            if any(s.get("speaker") == new for s in sentences) or new in roster:
                self._send_json({"error": "该名称已存在，如需合并请使用 merge"}, status=409)
                return
            for s in sentences:
                if s.get("speaker") == old:
                    before = _sentence_snapshot(s)
                    s["speaker"] = new
                    changed.append((before, _sentence_snapshot(s)))
            roster = [new if x == old else x for x in roster]
            message = f"发言人「{old}」改名为「{new}」"
        elif action == "merge":
            source = str(data.get("from") or "").strip()
            into = str(data.get("into") or "").strip()
            if not source or not into or source == into:
                self._send_json({"error": "合并双方必须不同"}, status=400)
                return
            if not any(s.get("speaker") == source for s in sentences):
                self._send_json({"error": "要合并的发言人不存在"}, status=404)
                return
            for s in sentences:
                if s.get("speaker") == source:
                    before = _sentence_snapshot(s)
                    s["speaker"] = into
                    changed.append((before, _sentence_snapshot(s)))
            roster = [x for x in roster if x != source]
            if into not in roster:
                roster.append(into)
            message = f"发言人「{source}」并入「{into}」"
        elif action == "assign":
            # speaker 必须是真实发言人，不接受空值。
            # 用户明确要求「不要支持未知」：录音里每句话总得有人说，
            # 「未标注」不是一个有意义的终点状态；把它当成循环里的一站，
            # 会让用户点几下就莫名其妙把标注清空了。
            # （真要把误标清掉，走 rename/merge 把整类并走，而不是留空。）
            if "speaker" not in data:
                self._send_json({"error": "speaker 不能缺失"}, status=400)
                return
            speaker = str(data.get("speaker") or "").strip()
            if not speaker:
                self._send_json({"error": "speaker 不能为空"}, status=400)
                return
            ids = data.get("sentence_ids")
            if not isinstance(ids, list) or not ids:
                self._send_json({"error": "sentence_ids 不能为空"}, status=400)
                return
            id_set = {str(x) for x in ids}
            for s in sentences:
                if s["id"] in id_set and s.get("speaker") != speaker:
                    before = _sentence_snapshot(s)
                    s["speaker"] = speaker
                    changed.append((before, _sentence_snapshot(s)))
            if not changed:
                self._send_json({"error": "所选句子已经是该发言人"}, status=409)
                return
            if speaker and speaker not in roster:
                roster.append(speaker)
            label = speaker
            message = f"第 {'、'.join(str(s['index'] + 1) for s in sentences if s['id'] in id_set)} 句改标为「{label}」"
        elif action == "delete":
            # 删除发言人：只从花名册移除，不动已经标了这个人的句子。
            #
            # 为什么不连带清空句子：删除通常是「我建错了名字」「这个人其实不存在」，
            # 用户想的是把名字从列表里拿掉，不是把已经分好的句子打回未标注。
            # 句子上的标注保留着，用户还能看到、还能再指派给别人；
            # 如果确实要合并到某人，用 merge 而不是 delete。
            name = str(data.get("name") or "").strip()
            if not name:
                self._send_json({"error": "name 不能为空"}, status=400)
                return
            if name not in roster:
                self._send_json({"error": "该发言人不存在"}, status=404)
                return
            roster = [x for x in roster if x != name]
            used = sum(1 for s in sentences if s.get("speaker") == name)
            storage.update_recording(project_id, recording_id, speakers=roster)
            current = storage.ensure_current_version(project_id, recording_id) or {}
            self._send_json({
                "sentences": sentences,
                "speakers": roster,
                "version": None,
                "current": current.get("current", ""),
                # 告诉前端还有多少句标着这个名字，界面可以提示「还有 N 句标着它」
                "still_used": used,
            })
            return
        else:
            self._send_json({"error": "action must be create / rename / merge / assign / delete"}, status=400)
            return

        if not changed:
            self._send_json({"error": "没有需要修改的句子"}, status=409)
            return

        storage.save_sentences(project_id, recording_id, sentences)
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))
        storage.update_recording(project_id, recording_id, speakers=roster)
        diff = [
            {
                "sentence_id": after["id"],
                "index": after["index"],
                "op": "replace",
                "before": before,
                "after": after,
            }
            for before, after in changed
        ]
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id, recording_id, sentences, diff, message=message, author_nick=nick,
            redactions=storage.get_redactions(project_id, recording_id),
        )
        self._send_json({
            "sentences": sentences,
            "speakers": roster,
            "version": version,
            "current": version["version"],
        })

    def _detect_speakers(self, project_id: str, recording_id: str):
        """对已有录音重新跑一次本地说话人聚类。

        历史录音转写时还没有自动分人（speaker 全是空），或者自动结果不准，
        都可以用这个接口按音频重新分一次，不必重新转写。
        """
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "请等转写完成后再识别发言人"}, status=409)
            return
        sentences = storage.load_sentences(project_id, recording_id)
        if len(sentences) < 3:
            self._send_json({"error": "句子太少（至少 3 句）才能识别发言人"}, status=409)
            return
        audio_path = str(recording.get("audio_path") or "")
        if not audio_path or not Path(audio_path).is_file():
            self._send_json({"error": "音频文件已丢失，无法识别发言人"}, status=409)
            return

        # 人数默认由声纹自动判定（用户不需要预先指定）；
        # 传了 num_speakers 才按指定值硬分——那是用户明确要求，要尊重。
        data = self._read_json_body() or {}
        raw_n = data.get("num_speakers")
        num_speakers = None
        if raw_n is not None:
            try:
                num_speakers = int(raw_n)
            except (TypeError, ValueError):
                self._send_json({"error": "num_speakers 必须是整数"}, status=400)
                return
            if not 1 <= num_speakers <= diarize.MAX_SPEAKERS:
                self._send_json(
                    {"error": f"说话人数只能是 1–{diarize.MAX_SPEAKERS}"}, status=400
                )
                return

        before = [_sentence_snapshot(s) for s in sentences]
        diar_info: dict = {}
        if not _assign_speakers_live(
            project_id, recording_id, audio_path, sentences, num_speakers=num_speakers, info=diar_info
        ):
            self._send_json({
                "error": "声纹模型还没下载，无法识别说话人。到设置里下载「说话人声纹（CAM++）」。"
            }, status=409)
            return

        roster: list[str] = []
        for s in sentences:
            sp = str(s.get("speaker") or "")
            if sp and sp not in roster:
                roster.append(sp)
        storage.save_sentences(project_id, recording_id, sentences)
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))
        storage.update_recording(project_id, recording_id, speakers=roster)

        changed = [
            (b, _sentence_snapshot(s))
            for b, s in zip(before, sentences)
            if b.get("speaker", "") != s.get("speaker", "")
        ]
        current = storage.ensure_current_version(project_id, recording_id) or {}
        if not changed:
            self._send_json({
                "sentences": sentences,
                "speakers": roster,
                "version": None,
                "current": current.get("current", ""),
                "detected": len(roster),
                "audio_speakers": int(diar_info.get("audio_speakers") or 0),
            })
            return

        diff = [
            {
                "sentence_id": after["id"],
                "index": after["index"],
                "op": "replace",
                "before": b,
                "after": after,
            }
            for b, after in changed
        ]
        message = f"自动识别发言人（{len(roster)} 人）"
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id, recording_id, sentences, diff, message=message, author_nick=nick,
            redactions=storage.get_redactions(project_id, recording_id),
        )
        self._send_json({
            "sentences": sentences,
            "speakers": roster,
            "version": version,
            "current": version["version"],
            "detected": len(roster),
            "audio_speakers": int(diar_info.get("audio_speakers") or 0),
        })

    def _merge_sentences(self, project_id: str, recording_id: str):
        """手动合并相邻句子：ASR 常按逗号/停顿切句，用户批量勾选后合成一句。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能合并句子"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        # 两种入参：sentence_ids（单组，旧接口）或 groups（一次多组，供「间隔上色」批量合并）。
        raw_groups = data.get("groups")
        if raw_groups is not None:
            if not isinstance(raw_groups, list) or not raw_groups:
                self._send_json({"error": "groups 必须是非空数组"}, status=400)
                return
            group_ids = []
            for raw in raw_groups:
                if not isinstance(raw, list):
                    self._send_json({"error": "groups 里每一项都必须是句子 id 数组"}, status=400)
                    return
                ids = [str(x) for x in raw]
                if len(ids) >= 2:
                    group_ids.append(ids)
            if not group_ids:
                self._send_json({"error": "每组至少两句"}, status=400)
                return
        else:
            ids = data.get("sentence_ids")
            if not isinstance(ids, list) or len(ids) < 2:
                self._send_json({"error": "请至少选择两句"}, status=400)
                return
            group_ids = [[str(x) for x in ids]]

        with _sentence_io_lock:
            sentences = storage.load_sentences(project_id, recording_id)
            pos = {s["id"]: i for i, s in enumerate(sentences)}
            ranges = []
            for ids in group_ids:
                if any(x not in pos for x in ids):
                    self._send_json({"error": "所选句子已不存在（可能被其他端修改），请刷新后重试"}, status=400)
                    return
                positions = sorted(pos[x] for x in ids)
                if len(set(positions)) != len(positions):
                    self._send_json({"error": "同一句不能重复出现在合并组里"}, status=400)
                    return
                first, last = positions[0], positions[-1]
                # 只能合并相邻句子：跳过中间句会让文字顺序错乱。
                if last - first + 1 != len(positions):
                    self._send_json({"error": "只能合并相邻的句子，请连续选择"}, status=400)
                    return
                ranges.append((first, last))
            ranges.sort()
            for a, b in zip(ranges, ranges[1:]):
                if a[1] >= b[0]:
                    self._send_json({"error": "合并组之间不能重叠"}, status=400)
                    return

            new_sentences = []
            cursor = 0
            removed_ids = set()
            pairs = []  # (合并前快照, 合并后的句子对象)
            merged_log = []
            for first, last in ranges:
                new_sentences.extend(sentences[cursor:first])
                group = sentences[first:last + 1]
                merged_text = llm.join_sentences([str(s.get("text") or "") for s in group])
                speaker = next((s.get("speaker") for s in group if s.get("speaker")), "")
                merged = {
                    **group[0],
                    "text": merged_text,
                    "speaker": speaker,
                    "end_ms": group[-1].get("end_ms", group[0].get("end_ms", 0)),
                }
                new_sentences.append(merged)
                pairs.append((_sentence_snapshot(group[0]), merged))
                removed_ids.update(s["id"] for s in group[1:])
                merged_log.append((first + 1, last + 1, len(group)))
                cursor = last + 1
            new_sentences.extend(sentences[cursor:])
            sentences = new_sentences
            for i, s in enumerate(sentences):
                s["index"] = i

            storage.save_sentences(project_id, recording_id, sentences)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))

            # 被合并掉的句子其脱敏坐标已无意义；首句只是追加文字，标记仍然有效。
            marks = storage.get_redactions(project_id, recording_id)
            kept_marks = []
            dropped = 0
            for m in marks:
                if str(m.get("sentence_id") or "") in removed_ids:
                    dropped += 1
                    continue
                kept_marks.append(m)
            if dropped:
                storage.save_redactions(project_id, recording_id, kept_marks)

        if len(merged_log) == 1:
            first_no, last_no, count = merged_log[0]
            message = f"合并第 {first_no}–{last_no} 句（{count} 句并 1 句）"
        else:
            total = sum(item[2] for item in merged_log)
            message = f"批量合并 {len(merged_log)} 组（{total} 句并 {len(merged_log)} 句）"
        if dropped:
            message += f"；清除被合并句的 {dropped} 处脱敏标记"
        diff = [{
            "sentence_id": merged["id"],
            "index": merged["index"],
            "op": "replace",
            "before": before,
            "after": _sentence_snapshot(merged),
        } for before, merged in pairs]
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id,
            recording_id,
            sentences,
            diff,
            message=message,
            author_nick=nick,
            redactions=kept_marks,
        )
        self._send_json({
            "sentences": sentences,
            "redactions": kept_marks,
            "version": version,
            "current": version["version"],
        })

    def _add_redactions(self, project_id: str, recording_id: str):
        """新增脱敏标记。坐标基于原句文字，提交版本并推进到阶段 2。

        标记快照类别名与占位符，之后改模板不会改变历史版本的语义。
        """
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能脱敏"}, status=409)
            return
        data = self._read_json_body()
        if data is None:
            return
        incoming = data.get("marks")
        if not isinstance(incoming, list) or not incoming:
            self._send_json({"error": "marks 必须是非空数组"}, status=400)
            return

        sentences = storage.load_sentences(project_id, recording_id)
        by_id = {s["id"]: s for s in sentences}
        categories = {c["id"]: c for c in storage.get_redaction_categories(project_id)}
        marks = storage.get_redactions(project_id, recording_id)
        added, diff = [], []

        for item in incoming:
            if not isinstance(item, dict):
                self._send_json({"error": "mark 项必须是对象"}, status=400)
                return
            sid = str(item.get("sentence_id") or "")
            target = by_id.get(sid)
            if target is None:
                self._send_json({"error": f"句子不存在：{sid}"}, status=400)
                return
            category = categories.get(str(item.get("category_id") or ""))
            if category is None:
                self._send_json({"error": "类别不存在，请先在类别管理里创建"}, status=400)
                return
            text = target.get("text", "")
            try:
                start, end = int(item.get("start")), int(item.get("end"))
            except (TypeError, ValueError):
                self._send_json({"error": "start / end 必须是整数"}, status=400)
                return
            while start < end and text[start].isspace():
                start += 1
            while end > start and text[end - 1].isspace():
                end -= 1
            if start < 0 or end > len(text) or start >= end:
                self._send_json({"error": "标记位置超出句子范围"}, status=400)
                return
            overlap = any(
                m.get("sentence_id") == sid and start < int(m.get("end", 0)) and end > int(m.get("start", 0))
                for m in marks
            )
            if overlap:
                # 批量采纳 AI 建议时允许跳过与已有标记重叠的项，不让一条重叠拖死整批采纳。
                if data.get("skip_overlap"):
                    continue
                self._send_json({"error": "与已有脱敏标记重叠"}, status=400)
                return

            original = text[start:end]
            # 模糊说法优先取请求里 AI 建议/用户改写的 replacement；含原词或不合格则回退类别默认模糊代称。
            default_repl = llm.default_redaction_replacement(category, original)
            repl = llm.safe_redaction_replacement(
                original, str(item.get("replacement") or item.get("placeholder") or ""), default_repl
            )
            mark = {
                "id": storage.new_id(),
                "sentence_id": sid,
                "start": start,
                "end": end,
                "original": original,
                "category_id": category["id"],
                "category_name": category["name"],
                "placeholder": repl,
                "color": category.get("color", "#e5484d"),
                "timestamp": storage.now_iso(),
            }
            marks.append(mark)
            added.append(mark)
            diff.append({
                "sentence_id": sid,
                "index": target["index"],
                "kind": "redaction",
                "category": category["name"],
                "before": original,
                "after": mark["placeholder"],
            })

        if not added and data.get("skip_overlap"):
            current_v = storage.ensure_current_version(project_id, recording_id) or {}
            self._send_json({"marks": marks, "version": None, "current": current_v.get("current", "")})
            return
        order = {s["id"]: s["index"] for s in sentences}
        marks.sort(key=lambda m: (order.get(m.get("sentence_id", ""), 0), int(m.get("start", 0))))
        storage.save_redactions(project_id, recording_id, marks)
        version = storage.commit_version(
            project_id,
            recording_id,
            [_sentence_snapshot(s) for s in sentences],
            diff,
            message=f"新增 {len(added)} 处脱敏标记",
            author_nick=storage.get_settings()["identity"]["nick"],
            advance_to=2,
            redactions=marks,
        )
        self._send_json({"marks": marks, "version": version, "current": version["version"]})

    def _delete_sentence(self, project_id: str, recording_id: str, sentence_id: str):
        """删除一句无意义句子（如逐字稿里的噪声行）。重排 index、清该句脱敏标记、提交版本。"""
        status, payload = self._delete_sentences_core(project_id, recording_id, [sentence_id])
        self._send_json(payload, status=status)

    def _delete_sentences_batch(self, project_id: str, recording_id: str):
        """批量删除多句：一次请求删完、清理关联标记，只提交一个版本。"""
        body = self._read_json_body() or {}
        raw_ids = body.get("ids") or []
        if not isinstance(raw_ids, list):
            self._send_json({"error": "ids 必须是句子 id 数组"}, status=400)
            return
        ids = list(dict.fromkeys(str(x) for x in raw_ids if str(x or "").strip()))
        status, payload = self._delete_sentences_core(project_id, recording_id, ids)
        self._send_json(payload, status=status)

    def _delete_sentences_core(self, project_id: str, recording_id: str, target_ids: list[str]):
        """删除句子的公共实现：返回 (http_status, payload)，单句/批量共用同一套清理与版本逻辑。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            return 404, {"error": "recording not found"}
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子；postprocessing=后处理中。三种都能删句。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            return 409, {"error": "转写尚未完成，暂不能删除"}
        if not target_ids:
            return 400, {"error": "没有要删除的句子"}

        target_set = set(target_ids)
        with _sentence_io_lock:
            sentences = storage.load_sentences(project_id, recording_id)
            removed = [s for s in sentences if str(s.get("id")) in target_set]
            removed.sort(key=lambda s: int(s.get("index", 0)))
            if not removed:
                return 404, {"error": "sentence not found"}
            if len(sentences) - len(removed) < 1:
                return 400, {"error": "至少保留一句，不能全部删除"}
            removed_ids = {str(s.get("id")) for s in removed}
            kept = [s for s in sentences if str(s.get("id")) not in removed_ids]
            for i, s in enumerate(kept):
                s["index"] = i
            storage.save_sentences(project_id, recording_id, kept)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(kept))
            marks = [m for m in storage.get_redactions(project_id, recording_id)
                     if str(m.get("sentence_id")) not in removed_ids]
            storage.save_redactions(project_id, recording_id, marks)

        diff = [{
            "sentence_id": str(s.get("id")),
            "index": int(s.get("index", 0)),
            "op": "delete",
            "before": _sentence_snapshot(s),
            "after": None,
        } for s in removed]
        indexes = [int(s.get("index", 0)) + 1 for s in removed]
        if len(removed) == 1:
            message = f"删除第 {indexes[0]} 句"
        else:
            shown = "、".join(str(i) for i in indexes[:5])
            suffix = " 等" if len(indexes) > 5 else ""
            message = f"删除 {len(removed)} 句（第 {shown}{suffix} 句）"

        # 清理与这些句子关联的派生数据，不留指向已删句的脏引用
        rkey = f"{project_id}/{recording_id}"
        _deleted_sentence_ids.setdefault(rkey, set()).update(removed_ids)
        notes = _load_review_notes(project_id, recording_id)
        if notes and any(sid in notes for sid in removed_ids):
            for sid in removed_ids:
                notes.pop(sid, None)
                _review_notes.get(rkey, {}).pop(sid, None)
            storage._write_json(_review_notes_path(project_id, recording_id), notes)
        with _ai_jobs_lock:
            pjob = _ai_jobs.get(_ai_job_key(project_id, recording_id, "polish"))
            if pjob and pjob.get("suggestions"):
                pjob["suggestions"] = [
                    sug for sug in pjob["suggestions"]
                    if str(sug.get("sentence_id")) not in removed_ids
                ]
            if pjob and isinstance(pjob.get("decided"), set):
                pjob["decided"].update(removed_ids)

        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id, recording_id, kept, diff,
            message=message, author_nick=nick, redactions=marks,
        )
        return 200, {
            "sentences": kept,
            "redactions": marks,
            "deleted_ids": sorted(removed_ids),
            "version": version,
            "current": version["version"],
        }

    def _restore_version(self, project_id: str, recording_id: str, stage: str, seq: str):
        """把指定历史版本的完整句子与脱敏快照写回正文，并提交一个新版本（可再次撤销，不篡改历史）。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        target_ver = storage.get_version(project_id, recording_id, int(stage), int(seq))
        if target_ver is None:
            self._send_json({"error": "version not found"}, status=404)
            return
        snap = target_ver.get("sentences")
        if not isinstance(snap, list) or not snap or not all(isinstance(x, dict) and x.get("id") for x in snap):
            self._send_json(
                {"error": "该历史版本没有完整句子快照，无法直接恢复；可用「导出此版」查看。"},
                status=400,
            )
            return

        restored = [dict(s, index=i) for i, s in enumerate(snap)]
        restored_ids = {str(s.get("id")) for s in restored}
        with _sentence_io_lock:
            current_list = storage.load_sentences(project_id, recording_id)
            current_by_id = {str(s.get("id")): s for s in current_list}
            marks = target_ver.get("redactions")
            if not isinstance(marks, list):
                marks = storage.get_redactions(project_id, recording_id)
            marks = [m for m in marks if str(m.get("sentence_id")) in restored_ids]
            storage.save_sentences(project_id, recording_id, restored)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(restored))
            storage.save_redactions(project_id, recording_id, marks)

        # 对比当前与恢复快照生成可读 diff
        diff = []
        seen: set[str] = set()
        for idx, s in enumerate(restored):
            sid = str(s.get("id"))
            seen.add(sid)
            old = current_by_id.get(sid)
            if old is None or old.get("text") != s.get("text") or old.get("speaker", "") != s.get("speaker", ""):
                diff.append({
                    "sentence_id": sid, "index": idx, "op": "restore",
                    "before": _sentence_snapshot(old) if old else None,
                    "after": _sentence_snapshot(s),
                })
        for old in current_list:
            oid = str(old.get("id"))
            if oid not in seen:
                diff.append({
                    "sentence_id": oid, "index": int(old.get("index", 0)), "op": "delete",
                    "before": _sentence_snapshot(old), "after": None,
                })

        target_label = target_ver.get("version") or f"{stage}.{seq}"
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id, recording_id, restored, diff,
            message=f"恢复到 v{target_label}", author_nick=nick, redactions=marks,
        )
        self._send_json({
            "sentences": restored,
            "redactions": marks,
            "version": version,
            "current": version["version"],
        })

    def _delete_redaction(self, project_id: str, recording_id: str, mark_id: str):
        """移除一处脱敏标记；同样提交版本，保证“撤掉”也留痕。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        marks = storage.get_redactions(project_id, recording_id)
        target = next((m for m in marks if m.get("id") == mark_id), None)
        if target is None:
            self._send_json({"error": "mark not found"}, status=404)
            return
        remaining = [m for m in marks if m.get("id") != mark_id]
        storage.save_redactions(project_id, recording_id, remaining)
        sentences = storage.load_sentences(project_id, recording_id)
        index = next((s["index"] for s in sentences if s["id"] == target.get("sentence_id")), 0)
        diff = [{
            "sentence_id": target.get("sentence_id"),
            "index": index,
            "kind": "redaction",
            "category": target.get("category_name", ""),
            "before": target.get("placeholder", ""),
            "after": target.get("original", ""),
        }]
        version = storage.commit_version(
            project_id,
            recording_id,
            [_sentence_snapshot(s) for s in sentences],
            diff,
            message="移除 1 处脱敏标记",
            author_nick=storage.get_settings()["identity"]["nick"],
            redactions=remaining,
        )
        self._send_json({"marks": remaining, "version": version, "current": version["version"]})

    def _delete_recording(self, project_id: str, recording_id: str):
        """删除录音：音频、转写句子、所有版本与脱敏标记一起删掉。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        # 只认本进程内真的在跑的转写。recording.json 里的 transcribing 可能是上次
        # 进程被杀/重启留下的孤儿状态，不能因为它就永久拒绝删除。
        key = f"{project_id}/{recording_id}"
        with _transcribe_lock:
            running = key in _transcribing
        if running:
            self._send_json({"error": "这条录音正在转写，等转写结束（或失败）后再删除"}, status=409)
            return
        with _ai_jobs_lock:
            for kind in ("polish", "resegment", "redact"):
                j = _ai_jobs.get(_ai_job_key(project_id, recording_id, kind))
                if j and j.get("status") == "running":
                    j["cancel"] = True
        if not storage.delete_recording(project_id, recording_id):
            self._send_json({"error": "recording not found"}, status=404)
            return
        self._send_json({"ok": True})

    def _polish_recording(self, project_id: str, recording_id: str):
        """AI 语义纠错：只给建议，不改正文；采纳由用户逐句 PATCH 完成。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能进行 AI 纠错"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        model_key = str(
            data.get("model")
            or storage.get_settings().get("llm_model")
            or llm.DEFAULT_LLM_MODEL
        )
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        # 运行时没装时明确拒绝，而不是返回空建议假装成功（工程纪律「不许 hack」）。
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        # 模型没下载时不能在这个请求线程里同步拉几 GB：界面会长时间无反馈、像卡死。
        # 明确让前端先走模型下载任务，下载完成后再点。
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型「{llm.LLM_MODELS[model_key]['label']}」尚未下载，请先在「设置 → AI 模型」下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return

        sentences = storage.load_sentences(project_id, recording_id)
        items = [s for s in sentences if str(s.get("text") or "").strip()]
        if not items:
            self._send_json({"error": "没有可校对的句子"}, status=409)
            return

        key = _ai_job_key(project_id, recording_id, "polish")
        if _ai_jobs_running(key):
            # 已经跑起来了：返回当前进度，前端继续轮询，不再起第二个线程。
            self._send_json(_ai_job_get(key), status=202)
            return

        total = len(items)
        # 上一次是「被用户停止」且已经跑过一部分：保留建议并从停下的位置继续，
        # 不把整篇重算一遍（用户明确要求停止后保留部分结果）。
        seed: list[dict] = []
        start = 0
        decided: set[str] = set()
        with _ai_jobs_lock:
            old = _ai_jobs.get(key)
            if old and old.get("status") == "cancelled" and 0 < int(old.get("processed") or 0) < total:
                start = int(old["processed"])
                seed = list(old.get("suggestions") or [])
                decided = set(old.get("decided") or set())
        remaining = items[start:]
        job = {
            "status": "running",
            "processed": start,
            "total": total,
            "message": f"从第 {start + 1} 句继续校对…" if start else "正在加载模型…",
            "model": model_key,
            "error": "",
            "suggestions": [s for s in seed if s.get("sentence_id") not in decided],
            "cancel": False,
            "decided": decided,
        }
        with _ai_jobs_lock:
            _ai_jobs[key] = job

        def on_status(message: str) -> None:
            with _ai_jobs_lock:
                job["message"] = message

        def on_batch(found: list[dict], processed: int) -> None:
            with _ai_jobs_lock:
                decided_now = job.get("decided") or set()
                kept_prev = [s for s in seed if s.get("sentence_id") not in decided_now]
                kept_new = [s for s in found if s.get("sentence_id") not in decided_now]
                job["suggestions"] = kept_prev + kept_new
                done = start + processed
                job["processed"] = done
                job["message"] = f"已检查 {done}/{total} 句，发现 {len(job['suggestions'])} 条建议"

        def run() -> None:
            try:
                result = llm.polish(
                    remaining, model_key, on_status, on_batch,
                    should_stop=lambda: job.get("cancel", False),
                )
            except llm.Cancelled:
                with _ai_jobs_lock:
                    job["status"] = "cancelled"
                    job["message"] = (
                        f"已停止，保留 {len(job.get('suggestions') or [])} 条建议；"
                        f"再点「AI 纠错」会从第 {job['processed'] + 1} 句继续"
                    )
                return
            except Exception as e:  # noqa: BLE001 - 下载/推理失败原因要原样告知用户
                with _ai_jobs_lock:
                    job["status"] = "error"
                    job["error"] = f"AI 纠错失败：{e}"
                return
            with _ai_jobs_lock:
                decided = job.get("decided") or set()
                kept_prev = [s for s in seed if s.get("sentence_id") not in decided]
                job["suggestions"] = kept_prev + [
                    s for s in result if s.get("sentence_id") not in decided
                ]
                job["status"] = "done"
                job["processed"] = total
                job["message"] = f"完成，共 {len(job['suggestions'])} 条建议"

        # 1 小时录音 4B CPU 上要 20 分钟以上：必须立即返回，让前端边跑边轮询。
        threading.Thread(target=run, daemon=True).start()
        self._send_json(_ai_job_get(key), status=202)

    def _polish_material(self, group_id: str, material_id: str):
        """协作材料的 AI 语义纠错：复用本地同一套 llm.polish + job 机制，只换句子来源。

        句子来自共享材料（需 view 权限且非审查只读）；建议只返回，采纳由前端写入本地草稿，
        提交合并仍走 PR 审批——AI 建议不直接改主分支。
        """
        data = self._read_json_body()
        if data is None:
            return
        device = self._collab_device(data)
        try:
            detail = collab.get_material(group_id, material_id, device)
        except collab.CollabError as e:
            self._send_json({"error": str(e)}, status=e.status)
            return
        sentences = detail.get("sentences") or []
        items = [s for s in sentences if str(s.get("text") or "").strip()]
        if not items:
            self._send_json({"error": "没有可校对的句子"}, status=409)
            return
        model_key = str(data.get("model") or storage.get_settings().get("llm_model") or llm.DEFAULT_LLM_MODEL)
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型「{llm.LLM_MODELS[model_key]['label']}」尚未下载，请先在设置里下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return

        key = f"polish:group/{group_id}/{material_id}"
        with _ai_jobs_lock:
            if _ai_jobs_running(key):
                self._send_json(_ai_job_get(key), status=202)
                return
        total = len(items)
        job = {
            "status": "running", "processed": 0, "total": total,
            "message": "正在加载模型…", "model": model_key, "error": "",
            "suggestions": [], "cancel": False, "decided": set(),
        }
        with _ai_jobs_lock:
            _ai_jobs[key] = job

        def on_status(message: str) -> None:
            with _ai_jobs_lock:
                job["message"] = message

        def on_batch(found: list[dict], processed: int) -> None:
            with _ai_jobs_lock:
                job["suggestions"] = list(found)
                job["processed"] = processed
                job["message"] = f"已检查 {processed}/{total} 句，发现 {len(found)} 条建议"

        def run() -> None:
            try:
                result = llm.polish(items, model_key, on_status, on_batch,
                                    should_stop=lambda: job.get("cancel", False))
            except llm.Cancelled:
                with _ai_jobs_lock:
                    job["status"] = "cancelled"
                    job["message"] = f"已停止，保留 {len(job.get('suggestions') or [])} 条建议"
                return
            except Exception as e:  # noqa: BLE001
                with _ai_jobs_lock:
                    job["status"] = "error"
                    job["error"] = f"AI 纠错失败：{e}"
                return
            with _ai_jobs_lock:
                job["suggestions"] = list(result)
                job["status"] = "done"
                job["processed"] = total
                job["message"] = f"完成，共 {len(result)} 条建议"

        threading.Thread(target=run, daemon=True).start()
        self._send_json(_ai_job_get(key), status=202)

    def _resegment_material(self, group_id: str, material_id: str):
        """协作材料的 AI 整理断句：只出预览，不写主分支。

        采纳时前端整段替换本地句子列表（本地分支可任意改）；提交公认版本必须走 PR。
        """
        data = self._read_json_body()
        if data is None:
            return
        device = self._collab_device(data)
        try:
            detail = collab.get_material(group_id, material_id, device)
        except collab.CollabError as e:
            self._send_json({"error": str(e)}, status=e.status)
            return
        sentences = detail.get("sentences") or []
        items = [s for s in sentences if str(s.get("text") or "").strip()]
        if not items:
            self._send_json({"error": "没有可整理的句子"}, status=409)
            return
        model_key = str(data.get("model") or storage.get_settings().get("llm_model") or llm.DEFAULT_LLM_MODEL)
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型「{llm.LLM_MODELS[model_key]['label']}」尚未下载，请先在设置里下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return

        key = f"resegment:group/{group_id}/{material_id}"
        with _ai_jobs_lock:
            if _ai_jobs_running(key):
                self._send_json(_ai_job_get(key), status=202)
                return
        total = len(items)
        job = {
            "status": "running", "processed": 0, "total": total,
            "message": "正在加载模型…", "model": model_key, "error": "",
            "suggestions": [], "sentences": [], "before": len(sentences), "after": 0,
            "cancel": False,
        }
        with _ai_jobs_lock:
            _ai_jobs[key] = job

        def on_status(message: str) -> None:
            with _ai_jobs_lock:
                job["message"] = message

        def on_batch(partial: list[dict], processed: int) -> None:
            with _ai_jobs_lock:
                job["sentences"] = list(partial)
                job["processed"] = processed
                job["after"] = len(partial)
                job["message"] = f"已整理 {processed}/{total} 个片段，{len(sentences)} 句 → {len(partial)} 句"

        def run() -> None:
            try:
                result = llm.resegment(items, model_key, on_status, on_batch,
                                       should_stop=lambda: job.get("cancel", False))
            except llm.Cancelled:
                with _ai_jobs_lock:
                    job["status"] = "cancelled"
                    job["message"] = f"已停止，保留已整理的 {job['after']} 句"
                return
            except Exception as e:  # noqa: BLE001
                with _ai_jobs_lock:
                    job["status"] = "error"
                    job["error"] = f"AI 整理断句失败：{e}"
                return
            with _ai_jobs_lock:
                job["sentences"] = list(result)
                job["after"] = len(result)
                job["status"] = "done"
                job["message"] = f"完成，{len(sentences)} 句 → {len(result)} 句"

        threading.Thread(target=run, daemon=True).start()
        self._send_json(_ai_job_get(key), status=202)

    def _detect_material_speakers(self, group_id: str, material_id: str):
        """协作材料按音色重新识别发言人：只返回新句子，不写主分支（采纳在本地、提交走 PR）。"""
        data = self._read_json_body()
        if data is None:
            return
        device = self._collab_device(data)
        try:
            detail = collab.get_material(group_id, material_id, device)
        except collab.CollabError as e:
            self._send_json({"error": str(e)}, status=e.status)
            return
        material = detail.get("material") or detail
        sentences = [dict(s) for s in (material.get("sentences") or [])]
        if len(sentences) < 3:
            self._send_json({"error": "句子太少（至少 3 句）才能识别发言人"}, status=409)
            return
        # 音频路径：材料自带，或回退到本机来源录音。
        audio_path = str(material.get("audio_path") or "")
        if not audio_path or not Path(audio_path).is_file():
            rid = str(material.get("recording_id") or "")
            pid = str(material.get("project_id") or "")
            rec = storage.get_recording(pid, rid) if pid and rid else None
            if rec and rec.get("audio_path") and Path(str(rec["audio_path"])).is_file():
                audio_path = str(rec["audio_path"])
        if not audio_path or not Path(audio_path).is_file():
            self._send_json({"error": "本机没有这份材料的音频，无法按音色识别；可改用手动改发言人"}, status=409)
            return
        if not diarize.assign_speakers(audio_path, sentences):
            self._send_json({"error": "未能识别出多个说话人（可能是单人录音或音频太短）"}, status=409)
            return
        speakers: list[str] = []
        for s in sentences:
            sp = str(s.get("speaker") or "")
            if sp and sp not in speakers:
                speakers.append(sp)
        self._send_json({"sentences": sentences, "speakers": speakers})

    def _suggest_material_redactions(self, group_id: str, material_id: str):
        """协作材料 AI 脱敏建议：复用 llm.redact + 群组类别模板，只返回建议不落盘。"""
        data = self._read_json_body()
        if data is None:
            return
        device = self._collab_device(data)
        try:
            detail = collab.get_material(group_id, material_id, device)
        except collab.CollabError as e:
            self._send_json({"error": str(e)}, status=e.status)
            return
        material = detail.get("material") or detail
        sentences = material.get("sentences") or []
        if not sentences:
            self._send_json({"error": "没有可检查的句子"}, status=409)
            return
        model_key = str(data.get("model") or storage.get_settings().get("llm_model") or llm.DEFAULT_LLM_MODEL)
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型尚未下载，请先在设置里下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return
        categories = [c for c in collab.get_redaction_categories(group_id, device) if c.get("enabled", True) is not False]
        if not categories:
            self._send_json({"error": "群组尚未启用任何脱敏类别"}, status=409)
            return
        asked = data.get("categories")
        if isinstance(asked, list) and asked:
            wanted = {str(c) for c in asked}
            categories = [c for c in categories if str(c.get("id")) in wanted]
        try:
            suggestions = llm.redact(sentences, categories, model_key)
        except Exception as e:  # noqa: BLE001
            self._send_json({"error": f"AI 脱敏失败：{e}"}, status=503)
            return
        self._send_json({"suggestions": suggestions, "model": model_key})

    def _resegment_recording(self, project_id: str, recording_id: str):
        """AI 整理断句：把按停顿切碎的片段合并成人类可读的句子。

        默认只返回预览；`apply=true` 才写入新版本（阶段 1）。已有脱敏标记时拒绝，
        因为合并会改变句 id 与字符坐标，旧标记会错位。
        """
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能整理断句"}, status=409)
            return
        if storage.get_redactions(project_id, recording_id):
            self._send_json({"error": "已有脱敏标记，整理断句会让标记错位；请先撤销标记再整理"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        model_key = str(
            data.get("model")
            or storage.get_settings().get("llm_model")
            or llm.DEFAULT_LLM_MODEL
        )
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型「{llm.LLM_MODELS[model_key]['label']}」尚未下载，请先在「设置 → AI 模型」下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return

        sentences = storage.load_sentences(project_id, recording_id)
        if not sentences:
            self._send_json({"error": "没有可整理的句子"}, status=409)
            return

        items = [s for s in sentences if str(s.get("text") or "").strip()]
        key = _ai_job_key(project_id, recording_id, "resegment")
        # 预览和「应用」之间稿子可能被改过：用签名确认预览结果仍然对应当前正文，
        # 对不上就重算，绝不把旧结果硬套到新稿子上（工程纪律「不许 hack」）。
        signature = "\n".join(f"{s['id']}:{s.get('text', '')}" for s in sentences)
        applied = bool(data.get("apply"))

        if applied:
            # 应用只接受「已完成且正文签名一致」的预览结果；绝不在 HTTP 请求线程里同步重算整篇（会干等几分钟且无进度/停止）。
            merged: list[dict] | None = None
            with _ai_jobs_lock:
                job = _ai_jobs.get(key)
                job_status = job.get("status") if job else None
                if job and job_status == "done" and job.get("signature") == signature:
                    merged = list(job["sentences"])
            if merged is None:
                if job_status == "running":
                    self._send_json(_ai_job_get(key), status=202)
                else:
                    self._send_json({
                        "error": "断句预览尚未完成、已中途停止或正文在预览后又有修改；请先点「AI 整理断句」生成新预览后再应用",
                        "job_status": job_status or "idle",
                    }, status=409)
                return
        else:
            if _ai_jobs_running(key):
                self._send_json(_ai_job_get(key), status=202)
                return
            total = len(items)
            # 停止后再次点「AI 整理断句」：从上次停下的片段继续，已整理好的部分保留。
            seed: list[dict] = []
            start = 0
            with _ai_jobs_lock:
                old = _ai_jobs.get(key)
                if old and old.get("status") == "cancelled" and 0 < int(old.get("processed") or 0) < total:
                    start = int(old["processed"])
                    seed = list(old.get("sentences") or [])
            remaining = items[start:]
            job = {
                "status": "running",
                "processed": start,
                "total": total,
                "message": f"从第 {start + 1} 个片段继续整理…" if start else "正在加载模型…",
                "model": model_key,
                "error": "",
                "suggestions": [],
                "sentences": list(seed),
                "before": len(sentences),
                "after": len(seed),
                "signature": signature,
                "cancel": False,
            }
            with _ai_jobs_lock:
                _ai_jobs[key] = job

            def on_status(message: str) -> None:
                with _ai_jobs_lock:
                    job["message"] = message

            def on_batch(partial: list[dict], processed: int) -> None:
                with _ai_jobs_lock:
                    combined = list(seed) + list(partial)
                    done = start + processed
                    job["sentences"] = combined
                    job["processed"] = done
                    job["after"] = len(combined)
                    job["message"] = (
                        f"已整理 {done}/{total} 个片段，{len(sentences)} 句 → {len(combined)} 句"
                    )

            def run() -> None:
                try:
                    result = llm.resegment(
                        remaining, model_key, on_status, on_batch,
                        should_stop=lambda: job.get("cancel", False),
                    )
                except llm.Cancelled:
                    with _ai_jobs_lock:
                        job["status"] = "cancelled"
                        job["message"] = (
                            f"已停止，保留已整理的 {job['after']} 句；"
                            f"再点「AI 整理断句」会从第 {job['processed'] + 1} 个片段继续"
                        )
                    return
                except Exception as e:  # noqa: BLE001 - 失败原因原样告知用户
                    with _ai_jobs_lock:
                        job["status"] = "error"
                        job["error"] = f"AI 整理断句失败：{e}"
                    return
                with _ai_jobs_lock:
                    final_sentences = list(seed) + list(result)
                    job["sentences"] = final_sentences
                    job["status"] = "done"
                    job["processed"] = total
                    job["after"] = len(final_sentences)
                    job["message"] = f"完成，{len(sentences)} 句 → {len(final_sentences)} 句"

            threading.Thread(target=run, daemon=True).start()
            self._send_json(_ai_job_get(key), status=202)
            return

        storage.save_sentences(project_id, recording_id, _without_sources(merged))
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(_without_sources(merged)))
        nick = storage.get_settings()["identity"]["nick"]
        version = storage.commit_version(
            project_id,
            recording_id,
            _without_sources(merged),
            [],
            message=f"AI 整理断句（{len(sentences)} 句 → {len(merged)} 句）",
            author_nick=nick,
            advance_to=1,
            redactions=[],
        )
        self._send_json({
            "sentences": merged,
            "before": len(sentences),
            "after": len(merged),
            "version": version,
            "current": (version or {}).get("version") or (version or {}).get("current", ""),
            "model": model_key,
        })

    def _suggest_redactions(self, project_id: str, recording_id: str):
        """AI 智能脱敏：后台并发任务，立即返回任务快照供前端轮询。

        - 边扫边把建议写进 job，前端逐批看到，不必干等整篇跑完；
        - 只出建议不落盘；用户确认后走 addRedactions 写入，并用 dismiss 接口把已处理项从任务里移除；
        - 切录音再切回可凭 GET 轮询恢复运行进度与已出建议；停止后保留部分结果，再点从断点续扫。
        """
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        _tr = recording.get("transcribe") or {}
        # done=跑完；stopped=用户中途停但已有句子。两种都能做后处理。
        if _tr.get("status") not in ("done", "stopped", "postprocessing"):
            self._send_json({"error": "转写尚未完成，暂不能进行 AI 脱敏"}, status=409)
            return

        data = self._read_json_body()
        if data is None:
            return
        model_key = str(
            data.get("model")
            or storage.get_settings().get("llm_model")
            or llm.DEFAULT_LLM_MODEL
        )
        if model_key not in llm.LLM_MODELS:
            self._send_json({"error": f"未知的 AI 模型：{model_key}"}, status=400)
            return
        if not llm.runtime_available():
            self._send_json({"error": llm.RUNTIME_MISSING_MSG}, status=503)
            return
        if llm.model_file(model_key) is None:
            self._send_json({
                "error": f"AI 模型「{llm.LLM_MODELS[model_key]['label']}」尚未下载，请先在「设置 → AI 模型」下载",
                "need_download": {"kind": "llm", "key": model_key},
            }, status=409)
            return

        categories = storage.get_redaction_categories(project_id)
        asked = data.get("categories")
        if isinstance(asked, list) and asked:
            wanted = {str(c) for c in asked}
            categories = [c for c in categories if str(c.get("id")) in wanted]
        categories = [c for c in categories if c.get("enabled", True) is not False]
        if not categories:
            self._send_json({"error": "请先在脱敏面板启用至少一个类别"}, status=409)
            return

        sentences = storage.load_sentences(project_id, recording_id)
        items = [s for s in sentences if str(s.get("text") or "").strip()]
        if not items:
            self._send_json({"error": "没有可检查的句子"}, status=409)
            return

        key = _ai_job_key(project_id, recording_id, "redact")
        if _ai_jobs_running(key):
            self._send_json(_ai_job_get(key), status=202)
            return

        cat_sig = ",".join(sorted(str(c["id"]) for c in categories))
        total = len(items)
        start = 0
        seed: list[dict] = []
        decided_keys: set[str] = set()
        with _ai_jobs_lock:
            old = _ai_jobs.get(key)
            if (
                old
                and old.get("status") == "cancelled"
                and 0 < int(old.get("processed") or 0) < total
                and old.get("cat_sig") == cat_sig
            ):
                start = int(old["processed"])
                seed = list(old.get("suggestions") or [])
                decided_keys = set(old.get("decided_keys") or set())
        remaining = items[start:]
        job = {
            "status": "running",
            "processed": start,
            "total": total,
            "message": f"从第 {start + 1} 句继续扫描…" if start else "正在准备脱敏扫描…",
            "model": model_key,
            "error": "",
            "suggestions": list(seed),
            "cancel": False,
            "decided_keys": decided_keys,
            "cat_sig": cat_sig,
        }
        with _ai_jobs_lock:
            _ai_jobs[key] = job

        def on_batch(found: list[dict], processed: int) -> None:
            with _ai_jobs_lock:
                decided_now = job.get("decided_keys") or set()
                merged = seed + list(found)
                job["suggestions"] = [s for s in merged if _redact_sug_key(s) not in decided_now]
                done = start + processed
                job["processed"] = done
                job["message"] = f"已扫描 {done}/{total} 句，找到 {len(job['suggestions'])} 处待确认敏感信息"

        def run() -> None:
            try:
                llm.redact(
                    remaining, categories, model_key, None,
                    should_stop=lambda: job.get("cancel", False),
                    on_batch=on_batch,
                )
            except llm.Cancelled:
                with _ai_jobs_lock:
                    job["status"] = "cancelled"
                    job["message"] = (
                        f"已停止，保留 {len(job.get('suggestions') or [])} 处待确认建议；"
                        f"再点「AI 识别敏感信息」从第 {job['processed'] + 1} 句继续"
                    )
                return
            except Exception as e:  # noqa: BLE001 - 推理失败原因原样告知用户
                with _ai_jobs_lock:
                    job["status"] = "error"
                    job["error"] = f"AI 脱敏失败：{e}"
                return
            with _ai_jobs_lock:
                decided_now = job.get("decided_keys") or set()
                # on_batch 最后一次回调已把 seed+found 写进 suggestions；再过滤一次已采纳/忽略项即可。
                job["suggestions"] = [
                    s for s in job.get("suggestions") or [] if _redact_sug_key(s) not in decided_now
                ]
                job["processed"] = total
                job["status"] = "done"
                job["message"] = (
                    f"扫描完成，找到 {len(job['suggestions'])} 处待确认敏感信息"
                    if job["suggestions"] else "扫描完成，没有发现匹配已启用类别的敏感片段"
                )

        threading.Thread(target=run, daemon=True).start()
        self._send_json(_ai_job_get(key), status=202)

    def _update_redaction_categories(self, project_id: str):
        """项目级脱敏类别模板：增删、改名、改占位符、启停。"""
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        data = self._read_json_body()
        if data is None:
            return
        categories = data.get("categories")
        if not isinstance(categories, list) or not categories:
            self._send_json({"error": "categories 必须是非空数组"}, status=400)
            return
        seen_ids = set()
        cleaned = []
        for c in categories:
            if not isinstance(c, dict):
                self._send_json({"error": "类别项必须是对象"}, status=400)
                return
            name = str(c.get("name") or "").strip()
            placeholder = str(c.get("placeholder") or "").strip()
            if not name:
                self._send_json({"error": "类别名不能为空"}, status=400)
                return
            cid = str(c.get("id") or "").strip() or storage.new_id()
            if cid in seen_ids:
                self._send_json({"error": f"类别 id 重复：{cid}"}, status=400)
                return
            seen_ids.add(cid)
            if not placeholder:
                placeholder = f"某{name}"
            cleaned.append({
                "id": cid,
                "name": name,
                "placeholder": placeholder,
                "color": str(c.get("color") or "#e5484d"),
                "enabled": bool(c.get("enabled", True)),
            })
        storage.save_redaction_categories(project_id, cleaned)
        self._send_json({"categories": cleaned})

    def _send_audio(self, project_id: str, recording_id: str):
        """音频流：支持 Range，浏览器 <audio> 才能精确跳转到任意句子。"""
        recording = storage.get_recording(project_id, recording_id)
        if recording is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        audio_path = Path(recording.get("audio_path") or "")
        if not audio_path.is_file():
            self._send_json({"error": "audio file missing"}, status=404)
            return
        self._stream_file(audio_path, AUDIO_MIME.get(recording.get("format", ""), "application/octet-stream"))

    def _stream_file(self, audio_path: Path, mime: str, download_name: str = ""):
        """支持 Range 的文件流；本地音频与协作材料播放共用。download_name 给定时作为附件下载。"""
        size = audio_path.stat().st_size
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range") or ""
        if range_header.startswith("bytes="):
            spec = range_header[len("bytes="):].split(",")[0].strip()
            first, _, last = spec.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                else:
                    length = int(last)
                    start = max(0, size - length)
                    end = size - 1
            except ValueError:
                start, end = 0, size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if download_name:
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(download_name)}")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        with audio_path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._guard_lan(path):
            return
        if peers.maybe_forward(self):
            return

        if path == "/api/leaf/verify":
            if leaf.too_many_attempts():
                self._send_json({"error": "配对码错误次数过多，请 10 分钟后再试"}, status=429)
                return
            data = self._read_json_body()
            if data is None:
                return
            token = leaf.verify(str(data.get("code") or ""))
            if not token:
                leaf.note_failure()
                self._send_json({"error": "配对码不正确"}, status=403)
                return
            self._send_json({"ok": True, "token": token})
            return
        m = _match(path, r"^/api/models/jobs/([^/]+)/cancel$")
        if m:
            with _model_jobs_lock:
                job = _model_jobs.get(m[0])
                if job is not None and job.get("status") == "running":
                    job["cancel"] = True
                    job["message"] = "正在停止…"
                snapshot = dict(job) if job else {"error": "任务不存在"}
            self._send_json({"job": snapshot})
            return

        if path == "/api/models/download":
            data = self._read_json_body()
            if data is None:
                return
            try:
                job = start_model_job(
                    str(data.get("kind") or "asr"),
                    str(data.get("key") or ""),
                    force=bool(data.get("force")),
                )
            except ValueError as e:
                self._send_json({"error": str(e)}, status=400)
                return
            self._send_json({"job": job}, status=202)
            return

        if path == "/api/models/import":
            # 导入用户手动下载的模型文件。
            # 请求体是二进制原始字节，文件名走 X-Filename 头（和音频上传一致）。
            # 为什么不做 multipart：本机回环、单文件、不需要表单字段，
            # 原始字节最省事，也不用引第三方解析器。
            data = self._read_json_body()
            if data is None:
                return
            try:
                result = import_model_file(
                    str(data.get("kind") or ""),
                    str(data.get("key") or ""),
                    str(data.get("path") or ""),
                    str(data.get("filename") or ""),
                    data.get("data") or "",
                )
            except ValueError as e:
                self._send_json({"error": str(e)}, status=400)
                return
            except Exception as e:  # noqa: BLE001 - 导入失败要给出可读原因
                print(f"[模型] 导入失败：{e}", flush=True)
                self._send_json({"error": f"导入失败：{e}"}, status=500)
                return
            self._send_json({"ok": True, "message": result})
            return

        if path == "/api/diagnostics/start":
            data = self._read_json_body() or {}
            result = healthcheck.start(str(data.get("scope") or "active"))
            self._send_json(result, status=202)
            return

        if path == "/api/preflight/start":
            data = self._read_json_body() or {}
            preflight.start(force=bool(data.get("force")))
            self._send_json({"started": True})
            return

        if path == "/api/peers":
            data = self._read_json_body()
            if data is None:
                return
            try:
                peer = peers.register_peer(
                    str(data.get("url") or ""),
                    str(data.get("device_code") or ""),
                    str(data.get("nick") or ""),
                )
            except Exception as e:
                self._send_json({"error": f"连接节点失败：{e}"}, status=502)
                return
            self._send_json({"peer": peer or {}, "peers": peers.peers()})
            return

        m = _match(path, r"^/api/peer/groups/([^/]+)/snapshot$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            q = parse_qs(urlparse(self.path).query)
            device = (q.get("device_code") or [""])[0]
            try:
                self._send_json(peers.merge_snapshot(m[0], data, device))
            except collab.CollabError as e:
                self._send_json({"error": str(e)}, status=e.status)
            return

        m = _match(path, r"^/api/peer/groups/([^/]+)/join$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            try:
                group = collab.load_group(m[0])
                if str(data.get("code") or "") != group.get("code"):
                    raise collab.CollabError("配对码不匹配", status=403)
                self._send_json(collab.join_group(
                    str(data.get("code") or ""),
                    str(data.get("device_code") or ""),
                    str(data.get("nick") or ""),
                    str(data.get("role") or "reader"),
                ))
            except collab.CollabError as e:
                self._send_json({"error": str(e)}, status=e.status)
            return

        if path == "/api/projects":
            self._create_project()
            return

        # ---- 局域网协作 ----
        if path == "/api/groups":
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            nick = self._collab_nick(data)
            self._collab_call(lambda: collab.create_group(
                str(data.get("name") or ""),
                str(data.get("mode") or "authoritative"),
                device,
                nick,
                data.get("code_days") or 30,
            ))
            return

        if path == "/api/groups/join":
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            nick = self._collab_nick(data)
            role = str(data.get("role") or "reader")
            code = str(data.get("code") or "")
            # 跨机协作：本机没有这个配对码时，先向发现到的节点要一份群组快照。
            peers.import_group_by_code(code)
            self._collab_call(lambda: self._join_and_announce(code, device, nick, role))
            return

        m = _match(path, r"^/api/groups/([^/]+)/grants$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.create_grant(
                m[0],
                device,
                str(data.get("target") or ""),
                data.get("caps") or [],
                str(data.get("scope") or "material"),
                data.get("material_ids") or [],
                data.get("uses"),
                data.get("days"),
                str(data.get("note") or ""),
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/messages$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.send_message(
                m[0], device,
                str(data.get("kind") or "text"),
                str(data.get("text") or ""),
                str(data.get("material_id") or ""),
                str(data.get("file_name") or ""),
                str(data.get("file_path") or ""),
                data.get("file_size") or 0,
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/chat/upload$")
        if m:
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("name") or ["file"])[0]
            device = self._collab_device()
            self._collab_call(lambda: collab.save_chat_file(m[0], device, name, self._read_body()))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            project_id = str(data.get("project_id") or "")
            recording_id = str(data.get("recording_id") or "")
            self._collab_call(lambda: collab.add_material(m[0], project_id, recording_id, device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/coding/resolutions$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.save_coding_resolution(m[0], m[1], device, data))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/coding/proposals/decide$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.decide_codebook_proposals(m[0], m[1], device, data))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/coding/proposals$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.propose_shared_codebook(m[0], m[1], device, data))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/coding$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.save_material_coding(m[0], m[1], device, data))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/rename$")
        if m:
            data = self._read_json_body() or {}
            device = self._collab_device(data)
            name = str(data.get("name") or "")
            self._collab_call(lambda: collab.rename_material(m[0], m[1], name, device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/cases$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.save_material_cases(m[0], m[1], device, data))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/sentences/([^/]+)/delete-proposal$")
        if m:
            data = self._read_json_body() or {}
            device = self._collab_device(data)
            self._collab_call(lambda: collab.create_delete_proposal(m[0], m[1], m[2], device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/proposals$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.create_proposal(
                m[0], m[1],
                str(data.get("sentence_id") or ""),
                str(data.get("after") or ""),
                device,
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/merge$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            sentences = data.get("sentences")
            if not isinstance(sentences, list):
                self._send_json({"error": "sentences 必须是数组"}, status=400)
                return
            self._collab_call(lambda: collab.merge_snapshot(
                m[0], m[1],
                str(data.get("parent") or ""),
                sentences,
                device,
                bool(data.get("force", False)),
                bool(data.get("replace", False)),
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/playback$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.request_playback(
                m[0], m[1],
                str(data.get("mode") or ""),
                data.get("days", 7),
                device,
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/proposals/merge$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            ids = data.get("proposal_ids")
            if ids is not None and not isinstance(ids, list):
                self._send_json({"error": "proposal_ids 必须是数组"}, status=400)
                return
            self._collab_call(lambda: collab.merge_proposals(
                m[0],
                [str(i) for i in ids] if isinstance(ids, list) else None,
                device,
                bool(data.get("mine_only", False)),
                bool(data.get("force", False)),
            ))
            return

        m = _match(path, r"^/api/groups/([^/]+)/proposals/([^/]+)/decide$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            accept = bool(data.get("accept", True))
            self._collab_call(lambda: collab.decide_proposal(m[0], m[1], accept, device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/approvals/([^/]+)/consume$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.consume_playback(m[0], m[1], device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/approvals/([^/]+)/decide$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            approve = bool(data.get("approve", True))
            self._collab_call(lambda: collab.decide_playback(m[0], m[1], approve, device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/member_requests/([^/]+)/decide$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            approve = bool(data.get("approve", True))
            self._collab_call(lambda: collab.decide_member_request(m[0], m[1], approve, device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/roles$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.update_roles(
                m[0],
                str(data.get("role") or ""),
                data.get("caps") or [],
                str(data.get("name") or ""),
                device,
            ))
            return

        if path == "/api/self-update":
            # 让正在运行的后端自己把新版本写到 PROJECT_ROOT：无论用户从哪个文件夹的
            # start-windows.bat 启动，更新都落在后端实际运行的目录，从根上消除
            # 「浏览器 FileSystemDirectoryHandle 指向新目录、后端却跑旧目录」的错位。
            # data/ 与 .runtime/ 不在放行清单里，用户录音和模型不受影响。
            # 旧版后端没有这个接口，会返回 404 —— 前端据此回退到浏览器写文件。
            try:
                data = self._read_json_body()
            except ValueError:
                self._send_json({"error": "invalid body"}, status=400)
                return
            if data is None:
                return
            files = data.get("files")
            if not isinstance(files, list) or len(files) > 200:
                self._send_json({"error": "files 必须是文件数组（最多 200 项）"}, status=400)
                return
            plan: list[tuple[Path, str, bool, bool]] = []
            seen: set[str] = set()
            for item in files:
                if not isinstance(item, dict):
                    self._send_json({"error": "文件项格式错误"}, status=400)
                    return
                rel, content = item.get("path"), item.get("content")
                if not isinstance(content, str):
                    self._send_json({"error": f"{rel} 缺少文本内容"}, status=400)
                    return
                target = _self_update_target(rel)
                if target is None:
                    self._send_json({"error": f"不允许写入的路径：{rel}"}, status=400)
                    return
                if rel in seen:
                    self._send_json({"error": f"重复的文件路径：{rel}"}, status=400)
                    return
                seen.add(rel)
                plan.append((target, content, bool(item.get("launcher")), bool(item.get("promote"))))
            written: list[str] = []
            launcher_stale: list[str] = []
            try:
                for target, content, launcher, promote in plan:
                    rel = target.relative_to(PROJECT_ROOT.resolve()).as_posix()
                    current = target.read_text(encoding="utf-8") if target.exists() else None
                    if launcher:
                        # 入口脚本不可热覆盖（cmd/bash 边读边执行），只登记。
                        if current != content:
                            launcher_stale.append(rel)
                        continue
                    out = Path(str(target) + ".new") if promote else target
                    if current == content and not (promote and Path(str(target) + ".new").exists()):
                        continue
                    out.parent.mkdir(parents=True, exist_ok=True)
                    # 先写同目录临时文件再原子替换，避免中途断电留下半截 Python 文件
                    # 让下次启动直接 SyntaxError。
                    tmp = Path(str(out) + ".tmp")
                    tmp.write_text(content, encoding="utf-8", newline="")
                    tmp.replace(out)
                    written.append(rel)
            except OSError as e:
                self._send_json({"error": f"写入失败：{e}"}, status=500)
                return
            self._send_json({"written": written, "launcherStale": launcher_stale, "root": str(PROJECT_ROOT)})
            return

        if path == "/api/restart":
            # 页面把新代码写回用户文件夹后调用；启动器约定退出码 86 = 重新读取文件并重启。
            # 先回包再退出，避免前端拿不到响应。os._exit 不走 atexit，必须先手动收掉推理子进程。
            self._send_json({"status": "restarting"})
            def _do_restart():
                try:
                    llm_pool.shutdown_pool()
                finally:
                    os._exit(86)
            threading.Timer(0.3, _do_restart).start()
            return

        m = _match(path, r"^/api/projects/([^/]+)/coding$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            if storage.get_project(m[0]) is None:
                self._send_json({"error": "project not found"}, status=404)
                return
            store = data.get("store")
            if not isinstance(store, dict) or store.get("schema") != 1:
                self._send_json({"error": "store 必须是本机编码库对象"}, status=400)
                return
            self._send_json({"store": storage.save_coding_store(m[0], store)})
            return

        # ---- 码本 Markdown 导入 ----
        # 两个接口分开：preview 不写盘，apply 才写。
        # 导入码本是破坏性操作（replace 会清空手建的码），必须先看见结果再落盘。
        m = _match(path, r"^/api/projects/([^/]+)/codebook/import/preview$")
        if m:
            self._codebook_import_preview(m[0])
            return

        m = _match(path, r"^/api/projects/([^/]+)/codebook/import/apply$")
        if m:
            self._codebook_import_apply(m[0])
            return

        m = _match(path, r"^/api/projects/([^/]+)/redaction$")
        if m:
            self._update_redaction_categories(m[0])
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions$")
        if m:
            self._add_redactions(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions/suggest/cancel$")
        if m:
            self._send_json(_ai_job_cancel(_ai_job_key(m[0], m[1], "redact")))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions/suggest/dismiss$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            self._send_json(_redact_job_dismiss(
                _ai_job_key(m[0], m[1], "redact"),
                data.get("keys") or [],
                bool(data.get("all")),
            ))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/polish/dismiss$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            self._send_json(_ai_job_decide(
                _ai_job_key(m[0], m[1], "polish"), str(data.get("sentence_id") or "")
            ))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/polish/cancel$")
        if m:
            self._send_json(_ai_job_cancel(_ai_job_key(m[0], m[1], "polish")))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/resegment/cancel$")
        if m:
            self._send_json(_ai_job_cancel(_ai_job_key(m[0], m[1], "resegment")))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/polish$")
        if m:
            self._polish_recording(*m)
            return

        # 协作材料 AI 纠错（更具体的 cancel 先匹配）。
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/polish/cancel$")
        if m:
            self._send_json(_ai_job_cancel(f"polish:group/{m[0]}/{m[1]}"))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/polish$")
        if m:
            self._polish_material(*m)
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/resegment/cancel$")
        if m:
            self._send_json(_ai_job_cancel(f"resegment:group/{m[0]}/{m[1]}"))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/resegment$")
        if m:
            self._resegment_material(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/resegment$")
        if m:
            self._resegment_recording(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/speakers/detect$")
        if m:
            self._detect_speakers(*m)
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/speakers/detect$")
        if m:
            self._detect_material_speakers(*m)
            return

        # 协作材料脱敏：新增标记 / AI 建议 / 群组类别模板。
        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/redactions/suggest$")
        if m:
            self._suggest_material_redactions(*m)
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/redactions$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            marks = data.get("marks")
            if not isinstance(marks, list) or not marks:
                self._send_json({"error": "marks 必须是非空数组"}, status=400)
                return
            device = self._collab_device(data)
            self._collab_call(lambda: collab.add_material_redactions(m[0], m[1], device, marks))
            return

        m = _match(path, r"^/api/groups/([^/]+)/redaction$")
        if m:
            data = self._read_json_body()
            if data is None:
                return
            device = self._collab_device(data)
            cats = data.get("categories")
            if not isinstance(cats, list):
                self._send_json({"error": "categories 必须是数组"}, status=400)
                return
            self._collab_call(lambda: collab.update_redaction_categories(m[0], device, cats))
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/sentences/merge$")
        if m:
            self._merge_sentences(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/sentences/delete-batch$")
        if m:
            self._delete_sentences_batch(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/versions/(\d+)\.(\d+)/restore$")
        if m:
            self._restore_version(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions/suggest$")
        if m:
            self._suggest_redactions(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/transcribe$")
        if m:
            self._retry_transcribe(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/transcribe/stop$")
        if m:
            self._stop_transcribe(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/transcribe/resume$")
        if m:
            self._resume_transcribe(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/live$")
        if m:
            self._live_start(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/live/chunk$")
        if m:
            self._live_chunk(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/live/stop$")
        if m:
            self._live_stop(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/import-transcript$")
        if m:
            self._import_transcript(m[0])
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/reparse$")
        if m:
            self._reparse_transcript(m[0], m[1])
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings$")
        if m:
            self._upload_recording(m[0])
            return

        # ---- 知识库 ----
        # PDF 转换组件（MinerU）安装：后台任务，前端轮询 /api/kb/mineru/status。
        if path == "/api/kb/mineru/install":
            # body 可省略；{"force": true} 表示重新安装（删除独立 venv，模型保留）。
            data = self._read_json_body()
            if data is None:
                return
            self._send_json(mineru.start_install(force=bool(data.get("force"))), status=202)
            return
        if path == "/api/kb/mineru/install/cancel":
            data = self._read_json_body() or {}
            self._send_json(mineru.cancel_install(clear=bool(data.get("clear"))))
            return
        if path == "/api/kb/libraries":
            data = self._read_json_body() or {}
            self._kb_call(lambda: kb.create_library(
                str(data.get("name") or ""), str(data.get("embedding_model") or "")))
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/update$")
        if m:
            data = self._read_json_body() or {}
            self._kb_call(lambda: kb.update_library(m[0], data))
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/docs$")
        if m:
            self._kb_add_document(m[0])
            return
        m = _match(path, r"^/api/projects/([^/]+)/kb-refs$")
        if m:
            data = self._read_json_body() or {}
            self._kb_call(lambda: kb.add_project_ref(m[0], str(data.get("kb_id") or "")))
            return
        if path == "/api/kb/search":
            data = self._read_json_body() or {}
            ids = data.get("library_ids") or []
            if not isinstance(ids, list):
                ids = []
            self._kb_call(lambda: kb_search.search(
                str(data.get("query") or ""), [str(x) for x in ids], int(data.get("top_k") or 8)))
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats$")
        if m:
            data = self._read_json_body() or {}
            self._kb_call(lambda: kb_chat.create_chat(m[0], str(data.get("title") or "")))
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats/([^/]+)/messages$")
        if m:
            data = self._read_json_body() or {}
            msgs = data.get("messages") or []
            self._kb_call(lambda: kb_chat.append_messages(m[0], m[1], msgs if isinstance(msgs, list) else []))
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats/([^/]+)/ask/stream$")
        if m:
            self._kb_ask_stream(m[0], m[1])
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats/([^/]+)/ask$")
        if m:
            self._kb_ask(m[0], m[1])
            return

        # 向量模型：下载（状态读取已移到 do_GET）
        m = _match(path, r"^/api/kb/embed/ensure$")
        if m:
            data = self._read_json_body() or {}
            key = str(data.get("model_key") or kb_embed.DEFAULT_EMBED_MODEL)
            try:
                p = kb_embed.ensure_model(key)
                self._send_json({"status": "ready", "path": str(p)})
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)}, status=500)
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/index$")
        if m:
            data = self._read_json_body() or {}
            key = str(data.get("model_key") or kb_embed.DEFAULT_EMBED_MODEL)
            try:
                self._send_json(kb_search.build_index(m[0], key))
            except Exception as e:  # noqa: BLE001
                self._send_json({"error": str(e)}, status=500)
            return

        self._send_json({"error": "not found"}, status=404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not self._guard_lan(path):
            return
        if peers.maybe_forward(self):
            return

        m = _match(path, r"^/api/groups/([^/]+)/grants/([^/]+)$")
        if m:
            # 跨机时请求由群主节点代执行，身份仍取请求里带的 device_code。
            data = self._read_json_body()
            if data is None:
                return
            self._collab_call(lambda: collab.revoke_grant(m[0], m[1], self._collab_device(data)))
            return

        m = _match(path, r"^/api/peers/([^/]+)$")
        if m:
            peers.remove_peer(unquote(m[0]))
            self._send_json({"peers": peers.peers()})
            return

        m = _match(path, r"^/api/projects/([^/]+)$")
        if m:
            pid = m[0]
            if storage.get_project(pid) is None:
                self._send_json({"error": "project not found"}, status=404)
                return
            # 先让这个项目里还在跑的 AI 任务停下，否则线程会在删除后把目录又写回来。
            with _ai_jobs_lock:
                for key, job in _ai_jobs.items():
                    if key.startswith((f"polish:{pid}/", f"resegment:{pid}/", f"redact:{pid}/")):
                        job["cancel"] = True
            storage.delete_project(pid)
            self._send_json({"status": "deleted"})
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/sentences/([^/]+)$")
        if m:
            self._delete_sentence(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)/redactions/([^/]+)$")
        if m:
            self._delete_redaction(*m)
            return

        m = _match(path, r"^/api/projects/([^/]+)/recordings/([^/]+)$")
        if m:
            self._delete_recording(*m)
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)$")
        if m:
            device = self._collab_device()
            self._collab_call(lambda: collab.remove_material(m[0], m[1], device))
            return

        m = _match(path, r"^/api/groups/([^/]+)/materials/([^/]+)/redactions/([^/]+)$")
        if m:
            self._collab_call(lambda: collab.delete_material_redaction(
                m[0], m[1], m[2], self._collab_device()))
            return

        m = _match(path, r"^/api/groups/([^/]+)/members/([^/]+)$")
        if m:
            self._collab_call(lambda: collab.remove_member(m[0], m[1], self._collab_device()))
            return

        m = _match(path, r"^/api/groups/([^/]+)$")
        if m:
            device = self._collab_device()
            try:
                collab.delete_group(m[0], device)
            except collab.CollabError as e:
                self._send_json({"error": str(e)}, status=e.status)
                return
            self._send_json({"status": "deleted"})
            return

        # ---- 知识库 ----
        m = _match(path, r"^/api/kb/libraries/([^/]+)$")
        if m:
            force = (parse_qs(urlparse(self.path).query).get("force") or ["0"])[0] in ("1", "true")
            self._kb_call(lambda: kb.delete_library(m[0], force))
            return
        m = _match(path, r"^/api/kb/libraries/([^/]+)/docs/([^/]+)$")
        if m:
            def _del_doc():
                import shutil
                kb.get_library(m[0])
                shutil.rmtree(kb.doc_dir(m[0], m[1]), ignore_errors=True)
                return {"status": "deleted", "id": m[1]}
            self._kb_call(_del_doc)
            return
        m = _match(path, r"^/api/projects/([^/]+)/kb-refs/([^/]+)$")
        if m:
            self._kb_call(lambda: kb.remove_project_ref(m[0], m[1]))
            return
        m = _match(path, r"^/api/projects/([^/]+)/chats/([^/]+)$")
        if m:
            self._kb_call(lambda: kb_chat.delete_chat(m[0], m[1]))
            return

        self._send_json({"error": "not found"}, status=404)

    def _create_project(self):
        try:
            data = json.loads(self._read_body().decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send_json({"error": "invalid json"}, status=400)
            return
        name = (data.get("name") or "").strip()
        if not name:
            self._send_json({"error": "name is required"}, status=400)
            return
        project = storage.create_project(name, data.get("description", ""))
        self._send_json({"project": project}, status=201)

    def _import_transcript(self, project_id: str):
        """从逐字稿 Markdown 建一个无音频条目，支持两种行格式：

        1) 腾讯会议带时间戳：姓名(00:00:04): 正文
        2) 纯访谈稿无时间戳：访谈者：正文 / 受访者: 正文
        没有音轨不影响后续流程：speaker、编码、矩阵、脱敏、PR 合并全部照常；
        只有播放器与音色识别需要音频，UI 会按 audio_path 为空自动降级。
        """
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        data = self._read_json_body() or {}
        text = str(data.get("text") or "")
        if not text.strip():
            self._send_json({"error": "逐字稿内容为空"}, status=400)
            return
        import transcript_parse

        # 逐字稿解析：支持「姓名(时:分:秒): 正文」「访谈者：正文」，以及腾讯会议导出的
        # markdown 分行格式（时间一行、发言人一行、正文一行，含 ** 加粗）。
        title, parsed, speakers_found = transcript_parse.parse_transcript(text)
        manual = str(data.get("name") or "").strip()
        name = manual or title or f"逐字稿 {time.strftime('%m-%d %H:%M')}"

        if not parsed:
            self._send_json({"error": "没识别出逐字稿行，格式应为：姓名(00:00:04): 内容 或 访谈者：内容"}, status=400)
            return

        has_real_time = any(ms is not None for _, ms, _ in parsed)
        if has_real_time:
            # 混合稿：孤立行用下一条真实时间（没有则用 0），保持顺序与跳转可用。
            for i, (who, ms, body) in enumerate(parsed):
                if ms is None:
                    nxt = next((parsed[j][1] for j in range(i + 1, len(parsed)) if parsed[j][1] is not None), None)
                    parsed[i] = (who, nxt if nxt is not None else 0, body)
        else:
            # 全无时间戳：按行序给占位时间，只为句子有序（无音轨，时间不参与播放）。
            parsed = [(who, i * 1000, body) for i, (who, _, body) in enumerate(parsed)]

        recording = storage.create_recording(project_id, name, "md")
        rid = recording["id"]
        sentences = []
        for i, (who, start, body) in enumerate(parsed):
            end = parsed[i + 1][1] if i + 1 < len(parsed) else start
            sentences.append({
                "id": storage.new_id(),
                "recording_id": rid,
                "index": i,
                "text": body,
                "start_ms": start,
                "end_ms": end,
                "speaker": who,
            })
        storage.save_sentences(project_id, rid, sentences)
        storage.save_source_text(project_id, rid, text)  # 留原文：解析规则以后可重放，不必让用户重导
        storage.save_transcript_md(project_id, rid, _sentences_to_markdown(sentences))
        speakers = speakers_found
        storage.update_recording(
            project_id, rid,
            source="transcript",
            audio_path="",
            duration_sec=(parsed[-1][1] or 0) / 1000,
            timestamps_real=has_real_time,
            speakers=speakers,
            transcribe={"status": "done", "progress": 100, "error": ""},
        )
        self._send_json({
            "recording": storage.get_recording(project_id, rid),
            "sentences": len(sentences),
            "speakers": speakers,
        }, status=201)

    def _reparse_transcript(self, project_id: str, recording_id: str):
        """按最新解析规则重新解析已导入的逐字稿。

        优先用留档的原文重放（最准确）；没有原文的老条目则做句子级修复。
        目的：解析规则修好了，不能让用户重新导一遍文件。
        """
        import transcript_parse
        rec = storage.get_recording(project_id, recording_id)
        if rec is None:
            self._send_json({"error": "recording not found"}, status=404)
            return
        if str(rec.get("source") or "") != "transcript":
            self._send_json({"error": "只有逐字稿条目可以重新解析"}, status=400)
            return
        src = storage.load_source_text(project_id, recording_id)
        old = storage.load_sentences(project_id, recording_id)
        if src:
            title, parsed, speakers_found = transcript_parse.parse_transcript(src)
            if not parsed:
                self._send_json({"error": "原文重新解析后没有句子"}, status=400)
                return
            has_time = any(ms is not None for _, ms, _ in parsed)
            if has_time:
                for i, (who, ms, body) in enumerate(parsed):
                    if ms is None:
                        nxt = next((parsed[j][1] for j in range(i + 1, len(parsed)) if parsed[j][1] is not None), None)
                        parsed[i] = (who, nxt if nxt is not None else 0, body)
            else:
                parsed = [(who, i * 1000, body) for i, (who, _, body) in enumerate(parsed)]
            sentences = []
            for i, (who, start, body) in enumerate(parsed):
                end = parsed[i + 1][1] if i + 1 < len(parsed) else start
                sentences.append({
                    "id": storage.new_id(), "recording_id": recording_id, "index": i,
                    "text": body, "start_ms": start, "end_ms": end, "speaker": who,
                })
            storage.save_sentences(project_id, recording_id, sentences)
            storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(sentences))
            storage.update_recording(
                project_id, recording_id,
                duration_sec=(parsed[-1][1] or 0) / 1000,
                timestamps_real=has_time,
                speakers=speakers_found,
            )
            self._send_json({
                "mode": "reparse", "sentences": len(sentences), "speakers": speakers_found,
            }, status=200)
            return
        # 没有原文：做句子级修复（删残片、拼回被劈开的发言人/时间）
        repaired, changed = transcript_parse.repair_broken_sentences(old)
        if not changed:
            self._send_json({"mode": "noop", "sentences": len(old),
                             "note": "这个条目没有留原文，且句子未发现可修复的问题"}, status=200)
            return
        for i, s in enumerate(repaired):
            s["index"] = i
        storage.save_sentences(project_id, recording_id, repaired)
        storage.save_transcript_md(project_id, recording_id, _sentences_to_markdown(repaired))
        storage.update_recording(
            project_id, recording_id,
            speakers=list(dict.fromkeys(s.get("speaker") for s in repaired if s.get("speaker"))),
        )
        self._send_json({"mode": "repaired", "sentences": len(repaired),
                         "before": len(old), "fixed": changed}, status=200)

    def _kb_add_document(self, kb_id: str):
        """文档入库：前端把文件内容以 base64 或纯文本传来，后端转 Markdown + 分块落盘。

        PDF 走 MinerU 子进程（必须已安装）；docx 用内置解析，md/txt 直读。
        PDF 转换在请求线程里同步跑：单机单用户，前端会显示「转换中」。
        """
        import base64
        data = self._read_json_body() or {}
        name = str(data.get("name") or "未命名文档")
        try:
            kb.get_library(kb_id)
            if data.get("content_base64"):
                raw = base64.b64decode(str(data["content_base64"]))
            elif data.get("text") is not None:
                raw = str(data["text"]).encode("utf-8")
            else:
                raise kb.KbError("缺少文档内容")
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            doc_id = storage.new_id()
            d = kb.doc_dir(kb_id, doc_id)
            d.mkdir(parents=True, exist_ok=True)
            # 原文先留档：转换失败也能在 doc 目录里找到源文件
            source = d / ("source" + ("." + ext if ext else ""))
            source.write_bytes(raw)

            if ext == "pdf":
                if not mineru.probe()["available"]:
                    raise kb.KbError(
                        "PDF 需要先安装文档转换组件（MinerU）。请在知识库页点击「安装 PDF 转换组件」。",
                        422,
                    )
                try:
                    md_path = mineru.convert_pdf(source, d / "mineru", method="auto")
                    markdown = md_path.read_text(encoding="utf-8", errors="replace")
                    how = "mineru"
                except RuntimeError as e:
                    raise kb.KbError(f"PDF 转换失败：{e}", 500)
            else:
                markdown, how = kb_docs.extract_markdown(name, raw)

            storage._atomic_write_text(kb.doc_markdown_path(kb_id, doc_id), markdown)
            chunks = kb.save_chunks(kb_id, doc_id, kb.chunk_text(markdown))
            meta = {
                "id": doc_id, "name": name, "kb_id": kb_id,
                "conversion": how, "chunk_count": len(chunks),
                "char_count": len(markdown), "status": "ready",
                "created_at": storage.now_iso(),
            }
            storage._write_json(kb.doc_meta_path(kb_id, doc_id), meta)
            self._send_json(meta, status=201)
        except kb.KbError as e:
            self._send_json({"error": str(e)}, status=e.status)

    def _kb_ask(self, project_id: str, chat_id: str):
        """证据优先问答：材料片段与知识库块由前端按权限装配传入，后端只做检索+生成+回查。"""
        data = self._read_json_body() or {}
        question = str(data.get("question") or "").strip()
        if not question:
            self._send_json({"error": "问题不能为空"}, status=400)
            return
        try:
            kb_chat.get_chat(project_id, chat_id)
            # 检索范围：显式给的 library_ids；否则用当前项目引用的库
            ids = data.get("library_ids")
            if not isinstance(ids, list) or not ids:
                ids = kb.list_project_refs(project_id)
            # 全库开关
            if data.get("all_libraries"):
                ids = [lib["id"] for lib in kb.list_libraries()]
            sr = kb_search.search(question, [str(x) for x in ids], int(data.get("top_k") or 8))
            hits = sr["hits"]
            mat = data.get("material_snippets") or []
            history = data.get("history") or []
            only = bool(data.get("only_evidence"))
            result = kb_chat.ask(
                project_id, question,
                history if isinstance(history, list) else [],
                mat if isinstance(mat, list) else [], hits, only,
                str(data.get("model_key") or storage.get_settings().get("llm_model", "qwen3-4b")),
            )
            result["channels"] = sr.get("channels", [])
            result["note"] = sr.get("note", "")
            self._send_json(result)
        except KeyError as e:
            self._send_json({"error": str(e)}, status=404)
        except Exception as e:  # noqa: BLE001 - 推理失败要给前端明确错误
            self._send_json({"error": f"回答失败：{e}"}, status=500)

    def _kb_ask_stream(self, project_id: str, chat_id: str):
        """SSE 流式问答：POST 直接返回 text/event-stream，前端用 fetch+ReadableStream 读。

        事件：sources(检索完成/引用清单) → delta(文本增量) → done(校验结果) / error。
        取消：客户端 AbortController.abort() 断开 socket，写事件抛异常即停（检查 should_stop）。
        """
        data = self._read_json_body() or {}
        question = str(data.get("question") or "").strip()
        if not question:
            self._send_json({"error": "问题不能为空"}, status=400)
            return
        cancelled = {"v": False}
        try:
            kb_chat.get_chat(project_id, chat_id)
            ids = data.get("library_ids")
            if not isinstance(ids, list) or not ids:
                ids = kb.list_project_refs(project_id)
            if data.get("all_libraries"):
                ids = [lib["id"] for lib in kb.list_libraries()]
            sr = kb_search.search(question, [str(x) for x in ids], int(data.get("top_k") or 8))
            hits = sr["hits"]
            mat = data.get("material_snippets") or []
            history = data.get("history") or []
            messages, refs, context = kb_chat.build_messages(
                question, history if isinstance(history, list) else [],
                mat if isinstance(mat, list) else [], hits, bool(data.get("only_evidence")),
            )
            model_key = str(data.get("model_key") or storage.get_settings().get("llm_model", "qwen3-4b"))

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()

            def emit(ev: dict) -> bool:
                try:
                    self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    cancelled["v"] = True
                    return False

            def client_disconnected() -> bool:
                """非阻塞探测浏览器是否已断开（点了停止或关页面），不等下一次写失败才发现。"""
                if cancelled["v"]:
                    return True
                import socket
                try:
                    sock = self.connection
                    prev_to = sock.gettimeout()
                    try:
                        sock.setblocking(False)
                        data = sock.recv(1, socket.MSG_PEEK)
                        if data == b"":
                            cancelled["v"] = True
                    except (BlockingIOError, InterruptedError):
                        pass
                    except OSError:
                        cancelled["v"] = True
                    finally:
                        sock.settimeout(prev_to)
                except Exception:
                    pass
                return cancelled["v"]

            emit({"type": "sources", "citations": refs, "note": sr.get("note", ""), "context_chars": len(context)})
            for chunk in kb_chat.stream_answer(messages, refs, model_key, should_stop=client_disconnected):
                if cancelled["v"]:
                    break
                if "__done__" in chunk:
                    emit({"type": "done", **{k: v for k, v in chunk.items() if k != "__done__"}})
                else:
                    emit({"type": "delta", "text": chunk.get("delta", "")})
                    if chunk.get("cancelled"):
                        emit({"type": "cancelled"})
        except KeyError as e:
            try:
                self._send_json({"error": str(e)}, status=404)
            except Exception:
                pass
        except Exception as e:  # noqa: BLE001
            try:
                self._send_json({"error": f"回答失败：{e}"}, status=500)
            except Exception:
                pass

    def _upload_recording(self, project_id: str):
        if storage.get_project(project_id) is None:
            self._send_json({"error": "project not found"}, status=404)
            return
        # 文件名/格式从 query 读（前端用 URLSearchParams 编码，支持中文名）；
        # 仍兼容旧的 X-Filename / X-Format 头，便于旧页面直接对上新后端。
        q = parse_qs(urlparse(self.path).query)
        filename = (q.get("name") or [self.headers.get("X-Filename") or "recording"])[0]
        fmt = (q.get("format") or [self.headers.get("X-Format") or ""])[0].strip().lower()
        if not fmt or not fmt.isalnum():
            # 前端没给格式时从文件名推。两者都拿不到才报错。
            fmt = _looks_like_media_filename(filename)
        if fmt is None:
            self._send_json(
                {"error": "无法确定文件格式，请确认文件有扩展名（如 .mp4 / .m4a / .wav）"},
                status=400,
            )
            return

        body = self._read_body()
        if not body:
            self._send_json({"error": "empty audio"}, status=400)
            return

        recording = storage.create_recording(project_id, filename, fmt)
        audio_path = storage.save_audio(project_id, recording["id"], fmt, body)
        storage.update_recording(project_id, recording["id"], audio_path=audio_path)
        recording = storage.get_recording(project_id, recording["id"])

        threading.Thread(
            target=_run_transcribe, args=(project_id, recording["id"]), daemon=True
        ).start()

        self._send_json({"recording": recording}, status=201)


def _format_from_filename(filename: str) -> str | None:
    """兼容旧调用点：等价于 _looks_like_media_filename。"""
    return _looks_like_media_filename(filename)


def _match(path: str, pattern: str):
    import re
    m = re.match(pattern, path)
    if m is None:
        return None
    # 无捕获组的正则只用于判存在；空元组是假值，必须返回真值，否则整条路由永远命中不了。
    return m.groups() if m.groups() else True


_ACTIVE_TRANSCRIBE_STATUSES = ("loading", "transcribing", "postprocessing")


def _reconcile_transcribe_state(project_id: str, recording_id: str, force: bool = False):
    """把「状态写着在跑、但实际没有运行线程」的孤儿转写状态恢复成可续传的 stopped。

    场景：进程重启留下的 loading / postprocessing（原恢复函数只处理 transcribing，
    漏掉这两个，导致界面永远卡在「正在加载语音模型…」且点停止无效）；或运行中线程
    异常退出、状态没复位。force=True 用于启动时（此刻不可能有运行线程）；
    force=False 用于接口轮询（留 15 秒宽限期，避免刚写完状态、线程还没进锁被误伤）。
    """
    key = f"{project_id}/{recording_id}"
    with _transcribe_lock:
        if key in _transcribing:
            return
    rec = storage.get_recording(project_id, recording_id)
    if not rec:
        return
    tr = rec.get("transcribe") or {}
    if tr.get("status") not in _ACTIVE_TRANSCRIBE_STATUSES:
        return
    if not force:
        updated_at = tr.get("updated_at") or ""
        if updated_at:
            try:
                from datetime import datetime, timezone
                ts = datetime.fromisoformat(updated_at).timestamp()
                if time.time() - ts <= 15:
                    return
            except Exception:
                pass
    keep = int(tr.get("progress") or 0)
    with _sentence_io_lock:
        count = len(storage.load_sentences(project_id, recording_id))
    msg = (
        f"任务已中断（已转出 {count} 句保留）。点「继续转写」从断点接着跑，或点「重新转写」从头重来。"
        if count > 0 else
        "上次任务在模型加载阶段中断，尚未转出句子。点「继续转写」重新启动，或点「重新转写」重来。"
    )
    storage.set_transcribe(project_id, recording_id, "stopped", keep, message=msg)


def _recover_interrupted_transcriptions() -> None:
    """启动时把上次进程被杀/重启留下的 loading/transcribing/postprocessing 全部改成可续传的 stopped。"""
    for project in storage.list_projects():
        for rec in storage.list_recordings(project["id"]):
            _reconcile_transcribe_state(project["id"], rec["id"], force=True)


if __name__ == "__main__":
    _recover_interrupted_transcriptions()
    peers.start()
    # 后台预下载：后端起来后立刻拉起，网页马上可用，模型/组件在后台逐项下载，
    # 前端用 /api/preflight 显示中文进度；不再让用户盯着启动器黑窗口干等。
    preflight.start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"listen_writing backend listening on http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        llm_pool.shutdown_pool()