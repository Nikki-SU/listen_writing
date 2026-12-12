"""模型状态：全项目唯一的「下载到了什么程度」判定。

为什么需要这个模块
==================
修复前，五个模型各用各的判定方式，同一个 `downloaded` 字段在不同模型上含义不同：

    模型          原判定                          问题
    ----------    ----------------------------    ----------------------------
    Whisper       os.path.isdir(目录)             空目录 / 只有 .part 残包也算「已下载」
    SenseVoice    某个文件 is_file()              不校验大小，截断文件也算「已下载」
    Qwen3-ASR     某个文件 is_file()              同上，且只检查一个文件
    LLM           *.gguf + 60% 大小阈值          阈值靠猜；两个 gguf 时取错文件
    BGE-M3        某个文件 is_file()              不校验大小

后果是真实事故：Whisper 下载失败过一次（目录已建、文件没下全），之后永远显示
「已下载」，前端不给重试按钮，用户被卡死，只能手动删目录。

本模块把判定收敛成一套：
- 每个模型声明自己的「完整性清单」（文件 → 期望字节数 + 可选 SHA256）；
- 统一返回四种状态，前端只认这四种；
- 状态落盘到 data/models/state.json，重启后仍能知道「上次下载失败了」；
- 所有判定只读文件系统，不 import 各引擎，避免循环依赖。

状态定义
========
    ABSENT   从没下过（无目录 / 无任何文件）
    PARTIAL  下过但不完整（空目录、.part 残包、部分文件）→ 可断点续传
    READY    全部文件齐全且校验通过 → 真正可用
    CORRUPT  校验失败（大小或哈希不对）→ 必须删掉重下
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Callable

import storage

# ---------------------------------------------------------------------------
# 状态枚举
# ---------------------------------------------------------------------------


class ModelState(str, Enum):
    ABSENT = "absent"
    PARTIAL = "partial"
    READY = "ready"
    CORRUPT = "corrupt"

    @property
    def label(self) -> str:
        return {
            ModelState.ABSENT: "未下载",
            ModelState.PARTIAL: "未下完（可续传）",
            ModelState.READY: "已下载",
            ModelState.CORRUPT: "文件损坏（需重下）",
        }[self]

    @property
    def retryable(self) -> bool:
        """是否应该给用户「下载 / 重试」按钮。"""
        return self is not ModelState.READY


class FileSpec:
    """一个模型文件应当满足的条件。"""

    __slots__ = ("name", "size", "sha256")

    def __init__(self, name: str, size: int, sha256: str = "") -> None:
        self.name = name
        self.size = size
        self.sha256 = sha256.lower()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"FileSpec({self.name!r}, {self.size}, {self.sha256[:8]!r})"


# ---------------------------------------------------------------------------
# 完整性校验
# ---------------------------------------------------------------------------

_HASH_CHUNK = 1024 * 1024

# SHA256 很贵：1.28GB 的 GGUF 实测要 1.5 秒。前端每 1.5 秒轮询一次 /api/models，
# 如果每次都重算，模型就绪后磁盘会被持续读满、界面明显卡顿。
# 用 (路径, mtime_ns, size) 做缓存键：文件没被改动就复用上次结果。
# 下载完成后文件会被 replace()，mtime 与 size 都会变，缓存自然失效，不会读到旧结论。
_hash_cache: dict[tuple[str, int, int], str] = {}
_hash_cache_lock = threading.Lock()
_HASH_CACHE_MAX = 64


def _sha256_cached(path: Path) -> str:
    try:
        st = path.stat()
    except OSError:
        raise
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _hash_cache_lock:
        hit = _hash_cache.get(key)
    if hit is not None:
        return hit
    value = sha256_of(path)
    with _hash_cache_lock:
        if len(_hash_cache) >= _HASH_CACHE_MAX:
            # 简单淘汰：清掉最早的一半，避免无限增长。
            for old in list(_hash_cache)[: _HASH_CACHE_MAX // 2]:
                _hash_cache.pop(old, None)
        _hash_cache[key] = value
    return value


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _check_dir(base: Path, specs: list[FileSpec]) -> ModelState:
    """按清单检查一个模型目录。

    判定顺序有意如此：
    1. 目录不存在或为空 → ABSENT（从没下过）
    2. 有 .part / *.tmp / 缺文件 → PARTIAL（可续传）
    3. 文件大小不对 → CORRUPT（坏包，续传没意义）
    4. 哈希不对 → CORRUPT
    5. 全对 → READY
    """
    if not base.is_dir():
        return ModelState.ABSENT

    entries = list(base.iterdir())
    if not entries:
        # 空目录：下载刚开始就失败，或被清理过。当作没下过，允许重新开始。
        return ModelState.ABSENT

    # 任何未完成的临时文件都说明「下过但没下完」。
    for p in entries:
        name = p.name
        if name.endswith(".part") or name.endswith(".tmp") or name.endswith(".incomplete"):
            return ModelState.PARTIAL

    if not specs:
        # 没有清单（例如用户自己塞进来的模型目录）：只能按「有没有文件」判断。
        return ModelState.READY

    sizes_ok = True
    too_big = False
    for spec in specs:
        target = base / spec.name
        if not target.is_file():
            return ModelState.PARTIAL  # 缺文件：可能还没下到那一步
        try:
            actual = target.stat().st_size
        except OSError:
            return ModelState.PARTIAL
        if spec.size and actual != spec.size:
            sizes_ok = False
            # 偏大 = 被污染（续传没意义，必须重下）；偏小 = 没下完（可续传）。
            if actual > spec.size:
                too_big = True

    if too_big:
        return ModelState.CORRUPT
    if not sizes_ok:
        return ModelState.PARTIAL

    # 大小全对才做哈希（哈希很贵，几 GB 要读盘，不能每次轮询都算）。
    for spec in specs:
        if not spec.sha256:
            continue
        target = base / spec.name
        try:
            if _sha256_cached(target) != spec.sha256:
                return ModelState.CORRUPT
        except OSError:
            return ModelState.PARTIAL
    return ModelState.READY


def _check_single_file(path: Path, size: int = 0, sha256: str = "") -> ModelState:
    """单文件模型（GGUF / safetensors）的检查。"""
    parent = path.parent
    if not parent.is_dir():
        return ModelState.ABSENT
    # 残包优先：有 .part 就说明下过没下完。
    for p in parent.iterdir():
        if p.name.endswith(".part") or p.name.endswith(".tmp"):
            return ModelState.PARTIAL
    if not path.is_file():
        # 目录在但目标文件不在：可能还没开始，也可能是别的残渣。
        return ModelState.PARTIAL if any(parent.iterdir()) else ModelState.ABSENT
    try:
        actual = path.stat().st_size
    except OSError:
        return ModelState.PARTIAL
    if size and actual != size:
        # 偏大=污染必须重下；偏小=没下完，可续传。
        return ModelState.CORRUPT if actual > size else ModelState.PARTIAL
    if sha256:
        try:
            if _sha256_cached(path) != sha256.lower():
                return ModelState.CORRUPT
        except OSError:
            return ModelState.PARTIAL
    return ModelState.READY


# ---------------------------------------------------------------------------
# 失败记录持久化
# ---------------------------------------------------------------------------
#
# 内存里的 job 状态重启即失，用户回来只看到「未下载」，不知道上次是失败了还是
# 从没下过。把每次下载结果落盘，界面就能显示「上次下载失败：<原因>」。

STATE_FILE = storage.DATA_ROOT / "models" / "state.json"
_state_lock = threading.Lock()


def _load_records() -> dict:
    try:
        if STATE_FILE.is_file():
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 状态文件坏了不该影响主流程
        pass
    return {}


def _save_records(records: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_name(f".{STATE_FILE.name}.tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception as exc:  # noqa: BLE001 - 落盘失败只影响提示，不影响下载
        print(f"[模型状态] 保存失败：{exc}", flush=True)


def _key(kind: str, key: str) -> str:
    return f"{kind}:{key}"


def record_result(kind: str, key: str, ok: bool, error: str = "") -> None:
    """记录一次下载结果，供界面显示「上次失败原因」。"""
    with _state_lock:
        records = _load_records()
        records[_key(kind, key)] = {
            "ok": bool(ok),
            "error": (error or "")[:500],
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _save_records(records)


def last_failure(kind: str, key: str) -> str:
    """上次失败原因；没有失败记录时返回空串。"""
    with _state_lock:
        rec = _load_records().get(_key(kind, key)) or {}
    if rec.get("ok") is False:
        return str(rec.get("error") or "上次下载失败")
    return ""


def clear_failure(kind: str, key: str) -> None:
    """下载成功后清掉失败记录（避免成功后还显示旧错误）。"""
    with _state_lock:
        records = _load_records()
        if _key(kind, key) in records:
            records.pop(_key(kind, key), None)
            _save_records(records)


# ---------------------------------------------------------------------------
# 各模型的清单：这是「唯一权威定义」，别处不要再手写路径判断
# ---------------------------------------------------------------------------

# Whisper 的清单来自 transcriber.WHISPER_FILES（那里已登记精确 size + SHA256）。
# SenseVoice / Qwen3-ASR / LLM / BGE-M3 的清单在各自模块里，这里只做调度。

WHISPER_OFFLINE_DIRNAME = "whisper-{size}"


def _whisper_dir(size: str) -> Path:
    return storage.DATA_ROOT / "models" / WHISPER_OFFLINE_DIRNAME.format(size=size)


def whisper_specs(size: str) -> list[FileSpec]:
    """Whisper 完整清单；未登记的档位（tiny/base 等）返回空清单（退化为存在性判断）。"""
    from transcriber import WHISPER_FILES

    files = WHISPER_FILES.get(size) or {}
    return [FileSpec(name, expected, sha) for name, (expected, sha) in files.items()]


def whisper_state(size: str) -> ModelState:
    return _check_dir(_whisper_dir(size), whisper_specs(size))


def whisper_hf_cache_state(size: str) -> ModelState:
    """huggingface_hub 缓存里的 Whisper（旧版本下载器留下的）。

    新版走 data/models/whisper-<size>/ 离线目录；但老用户机器上可能只有 HF 缓存，
    那种情况下模型其实可用，不能判成「未下载」。
    """
    cache_dir = os.environ.get("HF_HUB_CACHE") or os.path.join(
        os.environ.get("HF_HOME", str(storage.DATA_ROOT / "models" / "hf-cache")), "hub"
    )
    snapshots = Path(cache_dir) / f"models--Systran--faster-whisper-{size}" / "snapshots"
    if not snapshots.is_dir():
        return ModelState.ABSENT
    for snap in snapshots.iterdir():
        if not snap.is_dir():
            continue
        # model.bin 是体积大头；有它就认为 HF 缓存可用（旧逻辑如此，保留兼容）。
        if (snap / "model.bin").is_file():
            try:
                # HF 下载完成会写 refs；没有 refs 也可能是符号链接形式，直接认。
                if (snap / "model.bin").stat().st_size > 1024 * 1024:
                    return ModelState.READY
            except OSError:
                continue
        if any(snap.glob("*.gguf")):
            return ModelState.READY
        if any(p.is_symlink() and p.name.startswith("model") for p in snap.iterdir()):
            return ModelState.READY
    return ModelState.PARTIAL


def sensevoice_state() -> ModelState:
    from transcriber import SENSEVOICE_DIR

    return _check_dir(
        SENSEVOICE_DIR,
        [
            FileSpec("model.int8.onnx", 0),  # 发布包解压后大小随版本变，只校验存在
            FileSpec("tokens.txt", 0),
        ],
    )


def qwen_asr_state(size: str = "0.6b") -> ModelState:
    """Qwen3-ASR 权重状态。

    0.6B 是单个 model.safetensors；1.7B 分两片 + index.json。
    分片情况必须逐个校验：只看目录存在会重演「显示已下载但用不了」的 bug。
    """
    import transcriber as tr

    _, dest = tr._qwen_target(size)
    single = dest / "model.safetensors"
    if single.is_file() and single.stat().st_size > 0:
        return _check_dir(dest, [FileSpec("model.safetensors", 0), FileSpec("config.json", 0)])

    index = dest / "model.safetensors.index.json"
    if not index.is_file():
        # 目录不存在 → ABSENT；存在但没权重 → PARTIAL（可续传）
        if not dest.exists():
            return ModelState.ABSENT
        has_any = any(dest.glob("*.safetensors*")) or any(dest.glob("*.json"))
        return ModelState.PARTIAL if has_any else ModelState.ABSENT

    # 分片模式：index 里列出的每个分片都必须在且非空
    try:
        import json as _json

        meta = _json.loads(index.read_text(encoding="utf-8"))
        shards = sorted(set((meta.get("weight_map") or {}).values()))
    except Exception:  # noqa: BLE001 - index 坏了视为未下完
        return ModelState.PARTIAL
    if not shards:
        return ModelState.PARTIAL
    for shard in shards:
        p = dest / shard
        if not p.is_file():
            return ModelState.PARTIAL
        if p.stat().st_size <= 0:
            return ModelState.CORRUPT
    if not (dest / "config.json").is_file():
        return ModelState.PARTIAL
    return ModelState.READY


def llm_state(key: str) -> ModelState:
    import llm

    spec = llm.MODEL_FILES.get(key)
    if not spec:
        return ModelState.ABSENT
    filename, size, sha = spec
    return _check_single_file(llm.model_dir(key) / filename, size, sha)


def embed_state(key: str) -> ModelState:
    import kb_embed

    canonical = kb_embed._canonical(key)
    spec = kb_embed.EMBED_MODELS.get(canonical)
    if not spec:
        return ModelState.ABSENT
    return _check_single_file(
        kb_embed.model_dir(canonical) / spec["file"],
        int(spec.get("expected") or 0),
        spec.get("sha256", ""),
    )


# ---------------------------------------------------------------------------
# 统一入口：按 (kind, key) 返回状态
# ---------------------------------------------------------------------------

ASR_ENGINE_STATE: dict[str, Callable[[], ModelState]] = {
    "sensevoice": sensevoice_state,
    "qwen3-asr": qwen_asr_state,
}


def asr_state(key: str) -> ModelState:
    """ASR 档位状态。Whisper 要同时看离线目录和 HF 缓存。"""
    from transcriber import ASR_MODELS

    spec = ASR_MODELS.get(key)
    if spec is None:
        return ModelState.ABSENT
    engine = spec.get("engine")
    if engine == "faster-whisper":
        size = str(spec.get("size") or "")
        offline = whisper_state(size)
        if offline is ModelState.READY:
            return ModelState.READY
        cached = whisper_hf_cache_state(size)
        if cached is ModelState.READY:
            return ModelState.READY
        # 离线目录有残渣优先报残渣（那才是用户刚失败的现场）。
        if offline is not ModelState.ABSENT:
            return offline
        return cached
    # qwen3-asr 有多个档位（0.6B / 1.7B），要按 spec 里的 size 分发，
    # 不能像 sensevoice 那样用无参函数。
    if engine == "qwen3-asr":
        return qwen_asr_state(str(spec.get("size") or "0.6b"))
    checker = ASR_ENGINE_STATE.get(str(engine))
    return checker() if checker else ModelState.ABSENT


def speaker_state() -> ModelState:
    """说话人声纹模型（CAM++）的状态。

    只有一个文件，但要校验大小：下载中断会留下一个几 MB 的残包，
    只判 is_file() 会显示「已下载」却加载失败——这正是 model_state 要
    根治的老问题。
    """
    import diarize

    return _check_dir(
        diarize.model_dir(),
        [FileSpec(
            diarize.CAMPP_PLUS_FILE,
            diarize.CAMPP_PLUS_SIZE,
            diarize.CAMPP_PLUS_SHA256,
        )],
    )


def state_of(kind: str, key: str) -> ModelState:
    if kind == "asr":
        return asr_state(key)
    if kind == "llm":
        return llm_state(key)
    if kind == "embed":
        return embed_state(key)
    if kind == "speaker":
        return speaker_state()
    return ModelState.ABSENT


def describe(kind: str, key: str) -> dict:
    """给接口用的完整描述：状态 + 能否重试 + 上次失败原因。

    前端只需读 `state`，不要再用 `downloaded` 布尔（那个字段已废弃）。

    关键：`last_error` 只在**真的没就绪**时才返回。
    磁盘校验已经 READY 却还带着一条「下载失败」，前端就会同时渲染
    「已下载」和「上次失败：…」，用户看着一个失败的模型被标成已下载、
    还显示为使用中——这正是把「代码 bug 报错」当成「文件坏了」的后果。
    文件是事实，失败记录只是历史；事实为就绪时，历史不该再吓人。
    """
    state = state_of(kind, key)
    ready = state is ModelState.READY
    return {
        "state": state.value,
        "state_label": state.label,
        "retryable": state.retryable,
        "last_error": "" if ready else last_failure(kind, key),
    }


def cleanup_partial(kind: str, key: str) -> list[str]:
    """删掉未完成的残包（.part / .tmp），保留已下好的完整文件以便续传。"""
    removed: list[str] = []
    for base in _targets(kind, key):
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file() and (p.name.endswith(".part") or p.name.endswith(".tmp")):
                try:
                    p.unlink()
                    removed.append(str(p))
                except OSError:
                    pass
    return removed


def _targets(kind: str, key: str) -> list[Path]:
    """某模型在磁盘上的根目录（用于清理）。"""
    targets: list[Path] = []
    if kind == "asr":
        from transcriber import ASR_MODELS, SENSEVOICE_DIR, QWEN_ASR_DIR

        spec = ASR_MODELS.get(key) or {}
        engine = spec.get("engine")
        if engine == "faster-whisper":
            targets.append(_whisper_dir(str(spec.get("size") or "")))
        elif engine == "sensevoice":
            targets.append(SENSEVOICE_DIR)
        elif engine == "qwen3-asr":
            import transcriber as tr

            _, dest = tr._qwen_target(str(spec.get("size") or "0.6b"))
            targets.append(dest)
    elif kind == "llm":
        import llm

        targets.append(llm.model_dir(key))
    elif kind == "embed":
        import kb_embed

        targets.append(kb_embed.model_dir(kb_embed._canonical(key)))
    elif kind == "speaker":
        import diarize

        targets.append(diarize.model_dir())
    return targets


def remove_model(kind: str, key: str) -> list[str]:
    """删掉整个模型目录（用户明确要求重新下载时用）。"""
    import shutil

    removed: list[str] = []
    for base in _targets(kind, key):
        if not base.is_dir():
            continue
        try:
            for p in base.rglob("*"):
                if p.is_file():
                    removed.append(str(p))
            shutil.rmtree(base)
            removed.append(str(base))
        except OSError as exc:
            print(f"[模型状态] 删除 {base} 失败：{exc}", flush=True)
    return removed
