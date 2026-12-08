"""后台预下载服务：把首次所需模型/组件放到后端线程里逐项下载。

设计约束（用户明确要求）：
- 不阻塞启动器黑窗口：后端起来后由主程序在后台线程拉起本服务，网页立刻可用；
- 步骤级续跑：每个模型/组件是独立步骤，完成状态写入 data/preflight.json；
  版本签名（模型清单哈希）不变时，已完成的步骤直接跳过；只有签名变化
  （模型版本更新）才重下——正好对应用户说的「不是版本号更新就接着跑」；
- 单步下载用 fetch.py 断点续传，中断后重跑从 .part 接着下；
- 全程中文进度（步骤名、字节进度、速度、剩余时间），前端轮询展示，不出现代码/黑框；
- 失败只记录该步骤错误，继续后面的步骤，不影响转写主流程。

本模块只依赖兄弟模块，不 import main，避免循环依赖。
"""

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import storage

STATE_PATH = storage.DATA_ROOT / "preflight.json"
_lock = threading.Lock()
_thread_running = False   # 进程内是否有线程在跑（不能用持久化 status 判断：崩溃后会残留 running）
_state: dict = {
    "version": 0,
    "signature": "",
    "status": "idle",           # idle | running | done | error
    "message": "准备中…",
    "steps": [],                # [{id,label,status,message,progress,received,total,speed}]
    "current": "",
    "updated_at": "",
    "started_at": "",
    "finished_at": "",
}


def _signature() -> str:
    """模型清单签名：任一模型的文件名/大小/哈希变化都会变，触发对应步骤重下。"""
    try:
        import kb_embed, llm, transcriber
        parts = [
            f"{k}:{v[0]}:{v[1]}:{v[2]}"
            for k, v in llm.MODEL_FILES.items()
        ]
        parts += [
            f"embed:{k}:{spec['file']}:{spec['expected']}:{spec.get('sha256', '')}"
            for k, spec in kb_embed.EMBED_MODELS.items()
        ]
        parts += [
            f"asr:{k}:{spec.get('size', '')}"
            for k, spec in transcriber.ASR_MODELS.items()
        ]
        parts.append(f"sensevoice:{transcriber.SENSEVOICE_SIZE}")
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return "unknown"


def _load_state() -> None:
    global _state
    try:
        if STATE_PATH.is_file():
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                _state.update({k: saved[k] for k in _state if k in saved})
    except Exception:
        pass


def _save_state() -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except Exception as exc:  # noqa: BLE001 - 状态落盘失败不应中断下载
        print(f"[预下载] 状态保存失败：{exc}", flush=True)


def snapshot() -> dict:
    with _lock:
        return json.loads(json.dumps(_state))


def _set(step_id: str | None, **fields) -> None:
    with _lock:
        if step_id:
            # 只更新指定步骤，绝不把 status/progress 写进顶层状态
            # （否则单个步骤 done 会让整个任务误判为已完成）。
            for step in _state["steps"]:
                if step["id"] == step_id:
                    step.update(fields)
                    break
        else:
            _state.update(fields)
        _state["updated_at"] = storage.now_iso()
        _save_state()


def _progress_text(done: int, total: int, speed: float) -> str:
    txt = f"已下载 {done / 1e6:.0f}MB"
    if total:
        txt += f" / {total / 1e6:.0f}MB（{done * 100 // max(total, 1)}%）"
    if speed > 0:
        txt += f" · {speed / 1e6:.1f}MB/s"
        if total and done < total:
            txt += f" · 剩余约 {max(1, int((total - done) / speed / 60))} 分钟"
    return txt


def _step_progress(step_id: str) -> Callable[[int, int, float], None]:
    def cb(done: int, total: int, speed: float) -> None:
        _set(step_id, message=_progress_text(done, total, speed),
             progress=min(99, int(done * 100 / max(total, 1))),
             received=done, total=total, speed=round(speed, 1))
    return cb


def _step_status(step_id: str) -> Callable[[str], None]:
    def cb(msg: str) -> None:
        _set(step_id, message=msg)
    return cb


def _done_key(sig: str, step_id: str) -> str:
    return f"{sig}:{step_id}"


def _steps() -> list[dict]:
    """按内存/设置构造当前应下载的步骤清单。"""
    import kb_embed, llm, preload, transcriber

    gb = preload.total_ram_gb()
    settings = storage.get_settings()
    asr = settings.get("asr_model") or preload.pick_asr(gb)
    llm_key = settings.get("llm_model") or preload.pick_llm(gb)
    steps: list[dict] = []
    for key in preload.asr_targets(gb, asr):
        steps.append({"id": f"asr:{key}", "label": f"转写模型 · {transcriber.ASR_MODELS[key]['label']}", "kind": "asr", "key": key})
    for key in reversed(preload.llm_targets(llm_key)):
        steps.append({"id": f"llm:{key}", "label": f"AI 模型 · {llm.LLM_MODELS[key]['label']}", "kind": "llm", "key": key})
    steps.append({"id": "embed:bge-m3", "label": "向量模型 · BGE-M3 中文向量", "kind": "embed", "key": "bge-m3"})
    if os.environ.get("LISTEN_WRITING_SKIP_MINERU") != "1":
        steps.append({"id": "mineru", "label": "PDF 转换组件（MinerU）", "kind": "mineru", "key": ""})
    return steps


def _ensure_step(step: dict, sig: str) -> None:
    """执行单个步骤；已完成的按签名跳过。"""
    import kb_embed, llm, transcriber

    sid = step["id"]
    kind, key = step["kind"], step["key"]
    if kind == "llm":
        if llm.model_file(key) is not None:
            _set(sid, status="done", message="已在本地，跳过", progress=100)
            return
        llm.ensure_model(key, on_status=_step_status(sid), on_progress=_step_progress(sid))
    elif kind == "embed":
        if kb_embed.model_file(key) is not None:
            _set(sid, status="done", message="已在本地，跳过", progress=100)
            return
        kb_embed.ensure_model(key, on_status=_step_status(sid), on_progress=_step_progress(sid))
    elif kind == "asr":
        spec = transcriber.ASR_MODELS[key]
        engine = spec.get("engine")
        t = transcriber.transcriber_for(key)
        if not t.needs_download():
            _set(sid, status="done", message="已在本地，跳过", progress=100)
            return
        if engine == "sensevoice":
            ok = transcriber._ensure_sensevoice(_step_status(sid))
        elif engine == "qwen3-asr":
            ok = transcriber._ensure_qwen_asr(_step_status(sid))
        else:
            _set(sid, message="正在下载（走国内镜像，可断点续传）…", progress=5)
            # 统一下载器：镜像优先 + 断点续传 + 逐文件 SHA256 校验。
            ok = transcriber.ensure_whisper_files(
                spec["size"], on_status=_step_status(sid), on_progress=_step_progress(sid)
            )
        if not ok:
            raise RuntimeError("下载失败，稍后可重试")
    elif kind == "mineru":
        import mineru
        info = mineru.probe()
        if info.get("available"):
            _set(sid, status="done", message="已安装，跳过", progress=100)
            return
        final = mineru.ensure_installed(on_status=_step_status(sid))
        if final.get("status") != "done":
            raise RuntimeError(final.get("error") or final.get("message") or "安装失败")
    _set(sid, status="done", message="已就绪", progress=100)


def run_preflight(force: bool = False) -> None:
    """后台线程入口：按步骤清单下载，已完成的按签名跳过。"""
    global _thread_running
    sig = _signature()
    _load_state()
    with _lock:
        if _thread_running:
            return
        _thread_running = True
        if not force and _state.get("signature") == sig and _state.get("status") == "done":
            # 版本签名未变且已全部完成 → 直接续跑（什么都不做）。
            return
        _state.update({
            "status": "running", "signature": sig, "message": "正在准备模型与组件…",
            "current": "", "started_at": storage.now_iso(), "finished_at": "",
        })
        try:
            steps = _steps()
        except Exception as e:  # noqa: BLE001
            _state.update({"status": "error", "message": f"读取配置失败：{e}"})
            _save_state()
            _thread_running = False
            return
        # 保留已完成步骤的状态，便于「接着跑」；签名变化时重置全部。
        if _state.get("signature") != sig or force:
            _state["steps"] = [
                {"id": s["id"], "label": s["label"], "status": "pending",
                 "message": "等待中", "progress": 0, "received": 0, "total": 0, "speed": 0}
                for s in steps
            ]
        else:
            existing = {s["id"]: s for s in _state.get("steps", [])}
            _state["steps"] = [
                existing.get(s["id"]) or {
                    "id": s["id"], "label": s["label"], "status": "pending",
                    "message": "等待中", "progress": 0, "received": 0, "total": 0, "speed": 0,
                }
                for s in steps
            ]
        _save_state()

    failed = []
    for step in steps:
        with _lock:
            done_ids = {s["id"] for s in _state["steps"] if s["status"] == "done"}
        if step["id"] in done_ids:
            continue
        _set(None, current=step["label"], message=f"正在准备：{step['label']}")
        _set(step["id"], status="running", message="开始下载…", progress=5)
        try:
            _ensure_step(step, sig)
        except Exception as e:  # noqa: BLE001 - 单步失败不阻断其它步骤
            failed.append(f"{step['label']}：{e}")
            _set(step["id"], status="error", message=f"失败：{e}")
    final = "全部就绪，可以开始使用了" if not failed else f"完成（{len(failed)} 项失败，可在设置页重试）"
    _set(None, status="done" if not failed else "error", message=final,
         current="", finished_at=storage.now_iso())
    with _lock:
        _thread_running = False


def start(force: bool = False) -> None:
    """供 main.py 在启动时调用：拉起后台线程，立即返回。"""
    t = threading.Thread(target=run_preflight, args=(force,), daemon=True,
                         name="preflight-download")
    t.start()
