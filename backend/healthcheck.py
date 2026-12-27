"""组件健康检测：后端真实探测，前端轮询亮灯。

分层（用户明确要求）：
- 主页未打开设置时，只检测「当前正在使用的组件」：后端、当前 ASR、当前 LLM，
  以及已经安装/在用的 MinerU、向量库、声纹模型；
- 设置页每个分区各有按钮，检测该分区的全部模型；另有一键检测全部组件。

检测不是看文件在不在：模型会真正装载并跑一次最小推理（ASR 静音试转、
LLM 1 token 生成、Embedding 向量化、声纹特征提取、MinerU 隔离环境 import），
所以模型挂了、环境缺依赖、文件损坏都会在界面上立刻变红并给出原因。
"""

from __future__ import annotations

import importlib.util
import struct
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from pathlib import Path

import diarize
import kb_embed
import llm
import mineru
import model_state
import storage
import transcriber

_LOCK = threading.Lock()
_STATE: dict = {
    "scope": "active",
    "running": False,
    "updated_at": "",
    "items": {},
}
_THREAD: threading.Thread | None = None
_GEN = 0


def catalog() -> list[dict]:
    """所有受检组件清单。id 用 `kind:key`，group 对应设置页分区。"""
    out: list[dict] = [{
        "id": "backend", "group": "backend", "group_label": "后端服务",
        "label": "本地后端", "kind": "backend",
    }]
    for key, spec in transcriber.ASR_MODELS.items():
        out.append({
            "id": f"asr:{key}", "group": "asr", "group_label": "ASR 模型",
            "label": spec.get("label") or key, "kind": "asr", "key": key,
        })
    for key, spec in llm.LLM_MODELS.items():
        out.append({
            "id": f"llm:{key}", "group": "llm", "group_label": "AI 模型",
            "label": spec.get("label") or key, "kind": "llm", "key": key,
        })
    out.append({
        "id": "mineru", "group": "mineru", "group_label": "MinerU",
        "label": "MinerU 文档解析", "kind": "mineru",
    })
    for key, spec in kb_embed.EMBED_MODELS.items():
        out.append({
            "id": f"embed:{key}", "group": "embed", "group_label": "Embedding 向量库",
            "label": spec.get("label") or key, "kind": "embed", "key": key,
        })
    out.append({
        "id": "speaker:campplus", "group": "speaker", "group_label": "声纹模型",
        "label": "CAM++ 声纹", "kind": "speaker", "key": "campplus",
    })
    return out


def _by_id() -> dict[str, dict]:
    return {item["id"]: item for item in catalog()}


def active_ids() -> list[str]:
    """主页只测当前正在使用的组件。"""
    settings = storage.get_settings()
    ids = ["backend"]
    asr_key = settings.get("asr_model") or transcriber.DEFAULT_ASR_MODEL
    if f"asr:{asr_key}" in _by_id():
        ids.append(f"asr:{asr_key}")
    llm_key = settings.get("llm_model") or llm.DEFAULT_LLM_MODEL
    if f"llm:{llm_key}" in _by_id():
        ids.append(f"llm:{llm_key}")
    # 已安装 MinerU 说明用户在用文档解析；没装就不占主页检测点。
    if mineru.probe().get("installed"):
        ids.append("mineru")
    embed_key = settings.get("embed_model") or kb_embed.DEFAULT_EMBED_MODEL
    if model_state.state_of("embed", embed_key) is model_state.ModelState.READY:
        ids.append(f"embed:{embed_key}")
    if model_state.state_of("speaker", "campplus") is model_state.ModelState.READY:
        ids.append("speaker:campplus")
    return ids


def _resolve_ids(scope: str) -> tuple[list[str], str]:
    """scope: active | all | 分区名(asr/llm/mineru/embed/speaker/backend)。"""
    cat = _by_id()
    if scope == "all":
        return [item["id"] for item in catalog()], "all"
    if scope == "active":
        return active_ids(), "active"
    matched = [item["id"] for item in catalog() if item["group"] == scope]
    if matched:
        return matched, scope
    return active_ids(), "active"


def snapshot() -> dict:
    with _LOCK:
        items = list(_STATE["items"].values())
        items.sort(key=lambda x: x["order"])
        running = any(i["status"] == "checking" for i in items)
        return {
            "scope": _STATE["scope"],
            "running": running,
            "updated_at": _STATE["updated_at"],
            "items": items,
        }


def start(scope: str = "active") -> dict:
    """启动一次真实检测；已测过的结果保留，本次范围内的项复位为 checking。"""
    global _THREAD, _GEN
    ids, resolved = _resolve_ids(scope)
    cat = _by_id()
    with _LOCK:
        _GEN += 1
        gen = _GEN
        _STATE["scope"] = resolved
        _STATE["updated_at"] = storage.now_iso()
        for order, item in enumerate(catalog()):
            iid = item["id"]
            cur = _STATE["items"].get(iid)
            if cur is None:
                cur = {
                    **item,
                    "order": order,
                    "status": "idle",
                    "reason": "尚未检测",
                    "ms": 0,
                    "checked_at": "",
                }
                _STATE["items"][iid] = cur
            if iid in ids:
                cur.update(status="checking", reason="正在检测…", ms=0, checked_at="")
        _STATE["running"] = True
    # 每次 start 都起新线程：旧线程在下一个检查点发现 _GEN 变化会自行退出，
    # 不能因为「已有线程在跑」就只重置状态而不重跑，否则检测点会一直蓝闪。
    _THREAD = threading.Thread(target=_run, args=(gen, ids), daemon=True)
    _THREAD.start()
    return {"started": True, "scope": resolved, "ids": ids}


def _set(iid: str, **fields) -> None:
    with _LOCK:
        item = _STATE["items"].get(iid)
        if item is None:
            return
        item.update(fields)
        _STATE["updated_at"] = storage.now_iso()


def _check_ready(kind: str, key: str) -> str | None:
    state = model_state.state_of(kind, key)
    if state is not model_state.ModelState.READY:
        return f"模型文件{state.label}，不可用"
    return None


def _probe_wav() -> Path:
    """1 秒静音 WAV，仅用于验证 ASR 引擎能装载并解码一次。"""
    path = storage.DATA_ROOT / "healthcheck_probe.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<h", 0) * 16000)
    return path


def _check_asr(key: str) -> tuple[bool, str]:
    bad = _check_ready("asr", key)
    if bad:
        return False, bad
    eng = transcriber.transcriber_for(key)
    wav = _probe_wav()
    try:
        eng.transcribe(str(wav))
    finally:
        wav.unlink(missing_ok=True)
    return True, "模型已装载，静音试转通过"


def _check_llm(key: str) -> tuple[bool, str]:
    if not llm.runtime_available():
        return False, "本地 AI 运行时（llama-cpp-python）未安装"
    bad = _check_ready("llm", key)
    if bad:
        return False, bad
    # 装载 + 推理都在同一把 llama.cpp 锁内，避免与 Embedding 检查并发崩溃。
    with llm._infer_lock:
        eng = llm._engine(key)
        eng.create_chat_completion(
            messages=[{"role": "user", "content": "回复 OK"}],
            max_tokens=1,
            temperature=0,
        )
    return True, "模型已装载，推理测试通过"


def _check_embed(key: str) -> tuple[bool, str]:
    if importlib.util.find_spec("llama_cpp") is None:
        return False, "本地向量运行时（llama-cpp-python）未安装"
    bad = _check_ready("embed", key)
    if bad:
        return False, bad
    with llm._infer_lock:
        vec = kb_embed.embed_texts(["连通性检测"], key)
    if not vec or not vec[0]:
        return False, "向量模型没有返回向量"
    return True, f"向量化通过（{len(vec[0])} 维）"


def _check_mineru() -> tuple[bool, str]:
    info = mineru.probe()
    if not info.get("installed"):
        return False, "MinerU 独立环境未安装"
    if not info.get("available"):
        return False, "MinerU 无法导入（安装损坏或正在安装）"
    inst = info.get("install") or {}
    need = int(inst.get("models_required_bytes") or 0)
    got = int(inst.get("models_bytes") or 0)
    if need and got < need:
        return False, f"MinerU 模型未下完（{got // 1000000}MB / {need // 1000000}MB）"
    return True, f"MinerU {info.get('version') or 'ok'} 可用"


def _check_speaker() -> tuple[bool, str]:
    bad = _check_ready("speaker", "campplus")
    if bad:
        return False, bad
    ext = diarize._get_extractor()
    if ext is None:
        return False, "声纹特征提取器无法装载"
    return True, "声纹模型已装载"


def _check_one(iid: str) -> tuple[bool, str]:
    item = _by_id()[iid]
    kind = item["kind"]
    if kind == "backend":
        return True, "本地后端运行中"
    if kind == "asr":
        return _check_asr(item["key"])
    if kind == "llm":
        return _check_llm(item["key"])
    if kind == "embed":
        return _check_embed(item["key"])
    if kind == "mineru":
        return _check_mineru()
    if kind == "speaker":
        return _check_speaker()
    return False, "未知检测项"


CHECK_TIMEOUT_SEC = 75


def _timed_check(iid: str) -> tuple[bool, str, int]:
    t0 = time.monotonic()
    try:
        ok, reason = _check_one(iid)
    except Exception as e:  # noqa: BLE001 - 任何异常都要变成该组件的红灯
        ok, reason = False, str(e).strip()[:240] or e.__class__.__name__
    return ok, reason, int((time.monotonic() - t0) * 1000)


def _run(gen: int, ids: list[str]) -> None:
    global _THREAD
    try:
        with _LOCK:
            _STATE["running"] = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(_timed_check, iid): iid for iid in ids}
            for fut in as_completed(futures):
                iid = futures[fut]
                with _LOCK:
                    if _GEN != gen:
                        return
                try:
                    ok, reason, ms = fut.result(timeout=CHECK_TIMEOUT_SEC)
                except FutureTimeout:
                    ok, reason, ms = False, f"检测超时（超过 {CHECK_TIMEOUT_SEC} 秒，模型装载过慢）", CHECK_TIMEOUT_SEC * 1000
                if _GEN != gen:
                    return
                _set(iid, status="ok" if ok else "fail", reason=reason,
                     ms=ms, checked_at=storage.now_iso())
                print(f"[健康检测] {iid}: {'ok' if ok else 'fail'} · {reason}", flush=True)
    finally:
        with _LOCK:
            if _GEN == gen:
                _STATE["running"] = False
            _STATE["updated_at"] = storage.now_iso()
