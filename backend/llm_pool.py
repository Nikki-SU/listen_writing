"""LLM 子进程推理池：让多个 AI 任务真正并发，同时隔离 llama.cpp 原生崩溃。

为什么放子进程而不是放开线程锁
================================
本机 llama-cpp-python 0.3.36 实测：同进程两个 Llama 实例并发装载/推理会触发
`access violation reading 0x...`。所以主进程不再装载 LLM，而是维护 N 个常驻
worker 子进程：

- 每个 worker 进程内**同一时刻只持有一个 Llama 实例、只跑一个请求**；
- 不同任务派到不同 worker（不同进程，地址空间独立），天然并发、互不污染；
- 取消：主进程检测到 `should_stop()` 立即终止对应 worker 并原地补一个新 worker，
  停止延迟 < 0.2 秒，不用等当前批跑完；
- 崩溃：worker 若被系统/OOM 杀掉，只影响当前这一个任务，其它任务照常运行。

本模块顶层只 import 标准库：spawn 子进程时 import 本文件不会连带加载 storage/llm。
"""

from __future__ import annotations

import multiprocessing
import os
import threading
import time

IDLE_UNLOAD_SEC = 600

_SLOTS = []
_COND = threading.Condition()
_INITED = False


def pool_size() -> int:
    """并发 worker 数：同时受物理内存与 CPU 核数约束，避免开一堆只有 2 线程的慢 worker。"""
    try:
        import preload
        gb = preload.total_ram_gb()
    except Exception:
        gb = 16.0
    env = os.environ.get("LISTEN_WRITING_LLM_WORKERS")
    if env and env.isdigit():
        return max(1, int(env))
    cpus = os.cpu_count() or 4
    by_ram = 2 if gb < 24 else (3 if gb < 48 else 4)
    by_cpu = max(1, min(4, cpus // 4))
    return max(1, min(by_ram, by_cpu))


def worker_threads(n_workers: int) -> int:
    """每个 worker 的 CPU 线程数：每 worker 至少 4 线程保证单任务速度，多 worker 平分核心。"""
    cpus = os.cpu_count() or 4
    return max(4, cpus // max(1, n_workers))


# ---------------------------------------------------------------------------
# worker 子进程内部（在子进程里执行）
# ---------------------------------------------------------------------------

def _parent_alive(pid: int) -> bool:
    """跨平台判断父进程是否还在（Windows 不能用 os.kill(pid, 0)）。"""
    try:
        if os.name == "nt":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return False
            try:
                return kernel32.WaitForSingleObject(handle, 0) != 0  # 0=WAIT_OBJECT_0 已退出
            finally:
                kernel32.CloseHandle(handle)
        else:
            os.kill(pid, 0)
            return True
    except Exception:
        return False


def _worker_main(conn, n_threads: int, data_root: str, parent_pid: int) -> None:
    os.environ["LISTEN_WRITING_DATA"] = data_root
    # 确保只 import 本进程目录里的 backend 模块
    import sys
    from pathlib import Path
    backend_dir = str(Path(__file__).resolve().parent)
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from llama_cpp import Llama
    import llm

    cur_key = None
    engine = None
    last_active = time.time()

    def release_engine():
        nonlocal cur_key, engine
        if engine is not None:
            try:
                engine.close()
            except Exception:
                pass
            engine = None
            cur_key = None

    try:
        while True:
            if not conn.poll(0.5):
                if not _parent_alive(parent_pid):
                    break
                if engine is not None and time.time() - last_active > IDLE_UNLOAD_SEC:
                    release_engine()
                continue
            msg = conn.recv()
            cmd = msg.get("cmd")
            if cmd == "shutdown":
                break
            if cmd != "complete":
                continue
            req_id = msg["req_id"]
            last_active = time.time()
            try:
                key = msg["model_key"]
                if engine is None or cur_key != key:
                    # 切换档位时先卸载旧模型：保证本进程内任何时候只有一个 Llama 实例
                    release_engine()
                    conn.send({"type": "status", "req_id": req_id, "text": "正在检查本地模型文件…"})
                    path = llm.ensure_model(
                        key,
                        lambda t: conn.send({"type": "status", "req_id": req_id, "text": str(t)}),
                        None,
                    )
                    conn.send({"type": "status", "req_id": req_id, "text": "正在装载模型到内存（首次较慢，之后会复用）…"})
                    eng = Llama(
                        model_path=str(path),
                        n_ctx=4096,
                        n_threads=n_threads,
                        verbose=False,
                    )
                    cur_key = key
                    engine = eng
                last_parent_check = time.time()
                for piece in engine.create_chat_completion(
                    messages=msg["messages"], stream=True, **(msg.get("kwargs") or {}),
                ):
                    now = time.time()
                    if now - last_parent_check >= 1.0:
                        last_parent_check = now
                        if not _parent_alive(parent_pid):
                            return
                    try:
                        delta = piece["choices"][0].get("delta") or {}
                    except (KeyError, IndexError, TypeError):
                        continue
                    text = delta.get("content") or ""
                    if text:
                        conn.send({"type": "delta", "req_id": req_id, "text": text})
                last_active = time.time()
                conn.send({"type": "done", "req_id": req_id})
            except Exception as e:  # noqa: BLE001 - 把错误原样回传主进程
                last_active = time.time()
                try:
                    conn.send({"type": "error", "req_id": req_id, "error": str(e)})
                except Exception:
                    break
    finally:
        release_engine()
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 主进程侧池管理
# ---------------------------------------------------------------------------

def _spawn_slot(slot: dict, n_threads: int) -> None:
    """为一个槽位启动全新子进程（旧进程必须已终止并关闭旧管道）。"""
    ctx = multiprocessing.get_context("spawn")
    import storage
    parent_conn, child_conn = ctx.Pipe(duplex=True)
    proc = ctx.Process(
        target=_worker_main,
        args=(child_conn, n_threads, str(storage.DATA_ROOT), os.getpid()),
        daemon=True,
        name=f"llm-worker-{slot['idx']}",
    )
    proc.start()
    try:
        child_conn.close()
    except Exception:
        pass
    slot["proc"] = proc
    slot["conn"] = parent_conn


def _kill_slot_process(slot: dict) -> None:
    proc = slot.get("proc")
    conn = slot.get("conn")
    if proc is not None:
        try:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)
        except Exception:
            pass
        if proc.is_alive():
            try:
                proc.kill()
            except Exception:
                pass
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    slot["proc"] = None
    slot["conn"] = None


def _ensure_pool() -> None:
    global _INITED
    with _COND:
        if _INITED:
            return
        n = pool_size()
        nt = worker_threads(n)
        for i in range(n):
            slot = {"idx": i, "busy": False}
            _spawn_slot(slot, nt)
            _SLOTS.append(slot)
        _INITED = True


def shutdown_pool() -> None:
    """后端退出时清理所有 worker。"""
    global _INITED
    with _COND:
        for slot in _SLOTS:
            _kill_slot_process(slot)
        _SLOTS.clear()
        _INITED = False
        _COND.notify_all()


def complete(
    model_key: str,
    messages: list[dict],
    on_status=None,
    should_stop=None,
    on_delta=None,
    **kwargs,
) -> str:
    """把一次推理派给一个空闲 worker，流式接收文本增量并拼成完整输出。

    - 多个线程同时调用会被分配到不同 worker 并发执行；worker 全忙时才排队等待；
    - `should_stop()` 返回 True 时立即终止该 worker，抛 `Cancelled`；
    - 任何非正常结束都会原地补一个新 worker，保证下一个请求拿到干净的状态。
    """
    from fetch import Cancelled

    _ensure_pool()
    slot = None
    with _COND:
        while True:
            for s in _SLOTS:
                if not s["busy"]:
                    if s["conn"] is None:
                        try:
                            _spawn_slot(s, worker_threads(len(_SLOTS)))
                        except Exception:
                            continue
                    s["busy"] = True
                    slot = s
                    break
            if slot is not None:
                break
            _COND.wait(timeout=0.5)

    parts: list[str] = []
    clean_done = False
    try:
        req_id = f"{slot['idx']}-{int(time.time() * 1000)}"
        try:
            slot["conn"].send({
                "cmd": "complete",
                "req_id": req_id,
                "model_key": model_key,
                "messages": messages,
                "kwargs": kwargs,
            })
        except (BrokenPipeError, OSError) as e:
            raise RuntimeError("AI 推理进程不可用，请重试") from e

        while True:
            try:
                while slot["conn"].poll(0.1):
                    m = slot["conn"].recv()
                    if m.get("req_id") != req_id:
                        continue
                    kind = m.get("type")
                    if kind == "status":
                        if on_status:
                            on_status(m.get("text") or "")
                    elif kind == "delta":
                        text = m.get("text") or ""
                        parts.append(text)
                        if on_delta:
                            on_delta(text)
                    elif kind == "done":
                        clean_done = True
                        return "".join(parts)
                    elif kind == "error":
                        raise RuntimeError(m.get("error") or "AI 推理失败")
            except (EOFError, BrokenPipeError, OSError) as e:
                raise RuntimeError("AI 推理进程异常退出（可能被系统内存回收），已重启，请重试") from e

            if not slot["proc"] or not slot["proc"].is_alive():
                raise RuntimeError("AI 推理进程异常退出（可能被系统内存回收），已重启，请重试")

            if should_stop is not None and should_stop():
                raise Cancelled()
    finally:
        if not clean_done:
            # 取消/报错：杀掉当前 worker 并原地补一个新的，不带任何残余生成状态。
            try:
                _kill_slot_process(slot)
                _spawn_slot(slot, worker_threads(len(_SLOTS)))
            except Exception:
                _kill_slot_process(slot)
        with _COND:
            slot["busy"] = False
            _COND.notify()
