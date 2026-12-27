"""本地 LLM：AI 语义纠错与脱敏标记的推理引擎。

与 `transcriber.py` 同构的分层：
- 设置只存模型 key（`data/settings.json` 的 `llm_model`），这里负责把 key 翻成 GGUF 文件；
- 模型是量化后的 GGUF，首次使用时下载到 `data/models/llm/<key>/`，随项目文件夹走；
- 推理走 `llama-cpp-python`（CPU），不联网、不依赖任何外部服务；
- 运行时未安装时明确报错，由接口把原因原样返回给界面，不伪造结果。

下载源复用 `transcriber.py` 在进程启动时做出的判断（官方 HuggingFace 不通时已切到
hf-mirror.com），且 `HF_HOME` 同样落在项目文件夹。
"""

import difflib
import importlib.util
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

from storage import DATA_ROOT

# 所有模型缓存都落项目文件夹：卸载时删掉这个文件夹即可，不在用户主目录留痕。
os.environ.setdefault("HF_HOME", str(DATA_ROOT / "models" / "hf-cache"))

logger = logging.getLogger(__name__)

# 三个选项与 PRD 第 9 节一致；这里是唯一权威定义，S-1 直接把它返回给前端。
LLM_MODELS: dict[str, dict] = {
    "qwen3-1.7b": {
        "id": "qwen3-1.7b",
        "label": "Qwen3-1.7B Q4",
        "min_ram": "8GB",
        "speed": "速度较快",
        "note": "最低配置默认回退档",
        "repo": "bartowski/Qwen_Qwen3-1.7B-GGUF",
    },
    "qwen3-4b": {
        "id": "qwen3-4b",
        "label": "Qwen3-4B Q4",
        "min_ram": "16GB",
        "speed": "精度与速度折中",
        "note": "中间平衡档；默认",
        "repo": "bartowski/Qwen_Qwen3-4B-GGUF",
    },
    "qwen2.5-7b": {
        "id": "qwen2.5-7b",
        "label": "Qwen2.5-7B Q4",
        "min_ram": "16GB",
        "speed": "约 1–5 tok/s，较慢",
        "note": "精度优先档",
        "repo": "bartowski/Qwen2.5-7B-Instruct-GGUF",
    },
}

DEFAULT_LLM_MODEL = "qwen3-4b"

RUNTIME_MISSING_MSG = (
    "本地 AI 运行时（llama-cpp-python）尚未安装，无法调用语义纠错/脱敏。"
    "请重新运行启动器，它会自动安装缺失组件。"
)

# 推理引擎按模型档位缓存：一次装载后复用，避免每次纠错都重新读几 GB 的 GGUF。
_engine_lock = threading.Lock()
_engines: dict[str, object] = {}

# 主进程内只保留 Embedding 推理：LLM 已改由 llm_pool 的子进程 worker 并发执行，
# 主进程不再需要与 LLM 抢同一把 llama.cpp 锁。此锁仅保护主进程 Embedding 自身。
_infer_lock = threading.RLock()

# 一次提示词塞多少句：太多会超出上下文、也更容易让模型漏句；16 句实测较稳。
POLISH_BATCH = 16
# 断句整理要看到上下文才判断得出“哪些碎片属于同一句”，一次给 60 句。
RESEGMENT_BATCH = 60

# 首批刻意少跑几句：长录音上「整批 16 句」要等 40 秒以上才出现第一条结果，
# 用户会以为软件卡死。首屏先出几条，之后恢复整批，总耗时几乎不变。
POLISH_FIRST_BATCH = 3
RESEGMENT_FIRST_BATCH = 6


def _batches(items: list[dict], size: int, first: int):
    """按批切分：首批更小，便于界面尽快看到第一条结果。"""
    start = 0
    while start < len(items):
        take = min(first if start == 0 else size, len(items) - start)
        yield start, items[start:start + take]
        start += take


def runtime_available() -> bool:
    """本地推理运行时是否可用（只看模块能否导入，不加载模型）。"""
    return importlib.util.find_spec("llama_cpp") is not None


def options() -> list[dict]:
    """带 `available` 的选项表：前端据此置灰未就绪的档位。"""
    ready = runtime_available()
    return [
        {**spec, "available": ready} for spec in LLM_MODELS.values()
    ]


def model_dir(model_key: str) -> Path:
    return DATA_ROOT / "models" / "llm" / model_key


def model_file(model_key: str) -> Path | None:
    """已下载好的 GGUF（优先 Q4_K_M 单文件）。

    额外校验文件大小：小于登记大小的 60% 视为「下载到一半的残包」，当作未下载，
    避免后端拿着残缺模型去加载、报出难以理解的错误。
    """
    d = model_dir(model_key)
    if not d.is_dir():
        return None
    files = sorted(d.rglob("*.gguf"))
    if not files:
        return None
    preferred = [f for f in files if "q4_k_m" in f.name.lower() and "mmproj" not in f.name.lower()]
    candidate = (preferred or files)[0]
    expected = (MODEL_FILES.get(model_key) or ("", 0))[1]
    try:
        if expected and candidate.stat().st_size < expected * 0.6:
            logger.warning("忽略不完整模型文件：%s（%d 字节 < 预期 %d）",
                           candidate, candidate.stat().st_size, expected)
            return None
    except OSError:
        return None
    return candidate


# 每个档位的精确文件名 / 字节数 / SHA256，取自 ModelScope 官方仓库 API。
# 写死而不是运行时查仓库：查仓库要额外发一次网络请求，国内网络下可能长时间
# 无响应，界面会一直停在「准备下载」像卡死（真实用户反馈过）。
# 下载统一走 fetch.py：ModelScope → hf-mirror → 官方，断点续传 + 大小/哈希双校验。
MODEL_FILES: dict[str, tuple[str, int, str]] = {
    "qwen3-1.7b": (
        "Qwen_Qwen3-1.7B-Q4_K_M.gguf", 1_282_439_584,
        "72c5c3cb38fa32d5256e2fe30d03e7a64c6c79e668ad84057e3bd66e250b24fb",
    ),
    "qwen3-4b": (
        "Qwen_Qwen3-4B-Q4_K_M.gguf", 2_497_280_960,
        "fbe1d5edd4ce802ae3ae7c7e4ab7d09789d697fdac1fc7929f8df4ca3c41bae3",
    ),
    "qwen2.5-7b": (
        "Qwen2.5-7B-Instruct-Q4_K_M.gguf", 4_683_074_240,
        "65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
    ),
}

HF_OFFICIAL = "https://huggingface.co"
HF_MIRROR = "https://hf-mirror.com"
# ModelScope（阿里，国内直连）：同一批 bartowski GGUF 仓库在它有完整镜像，
# 文件路径与 HF 相同，只是 resolve 分支叫 master。国内下载首选它。
MODELSCOPE = "https://modelscope.cn/models"


# 用户主动停止后台任务（下载 / 纠错 / 整理断句）。
# 直接复用 fetch.Cancelled，不再自己定义一份：
# 两个同名类会让 main.py 只能捕获其中一个，另一条路径的取消被当成失败。
from fetch import Cancelled  # noqa: E402  （放在这里是因为 import 顺序依赖）


def _endpoints(model_key: str | None = None) -> list[str]:
    """下载源：国内优先。

    顺序：ModelScope（仅生成式 LLM，有同名 GGUF 镜像）→ hf-mirror →
    用户显式设置的 HF_ENDPOINT → 官方 HuggingFace（仅兜底）。
    国内直连 huggingface.co 经常 30 秒无响应，官方源放在最后。
    """
    order: list[str] = []
    if model_key in LLM_MODELS:
        order.append(MODELSCOPE)
    order.append(HF_MIRROR)
    env = (os.environ.get("HF_ENDPOINT") or "").rstrip("/")
    if env:
        order.append(env)
    order.append(HF_OFFICIAL)
    seen: set[str] = set()
    unique: list[str] = []
    for url in order:
        if url and url not in seen:
            seen.add(url)
            unique.append(url)
    # 本进程内已失败的源不再重复等超时；全部挂掉时仍返回完整列表供报错。
    now = time.monotonic()
    alive = [u for u in unique if not (_dead_endpoints.get(_host_of(u), 0) > now)]
    return alive or unique


# 本进程内已失败的源（按 host 记，URL 各源不同但 host 相同）：
# 重试时不再重复等它超时，但要能自动复活，避免夜间网络恢复后仍死等。
# 值 = 拉黑到期的 monotonic 时间；清空表示从未拉黑。
_dead_endpoints: dict[str, float] = {}
_DEAD_TTL_SEC = 180.0


def _host_of(url: str) -> str:
    return url.split("://", 1)[-1].split("/")[0]


def _is_dead(url: str) -> bool:
    until = _dead_endpoints.get(_host_of(url))
    return until is not None and until > time.monotonic()


def _download(
    url: str,
    part: Path,
    on_progress: Callable[[int, int, float], None] | None,
    should_stop: Callable[[], bool] | None,
    expected: int,
) -> None:
    """断点续传到 `part`；每 0.5 秒回调（已下字节、总字节、速度 B/s）。"""
    import urllib.request

    offset = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": "listen-writing"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    req = urllib.request.Request(url, headers=headers)
    # socket 超时同时充当「卡住检测」：连续 30 秒收不到数据就换源重试。
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status == 200 and offset:
            # 有的 CDN 不认 Range，回 200 表示从头开始。此前这里直接以 ab 追加，
            # 结果文件里前半段被重复写、总长度超标却永远等不到 expected，
            # 界面表现就是「进度条到一半不动」的假死。从头写并重置计数。
            offset = 0
        if resp.status == 206:
            content_range = resp.headers.get("Content-Range") or ""
            total = int(content_range.rsplit("/", 1)[-1]) if "/" in content_range else expected
            mode = "ab"
        else:
            offset = 0
            total = int(resp.headers.get("Content-Length") or expected)
            mode = "wb"
        done = offset
        last_t = last_b = None
        last_data_t = time.monotonic()  # 看门狗：最近一次真正拿到数据的时间
        speed = 0.0
        with open(part, mode) as fh:
            while True:
                if should_stop is not None and should_stop():
                    raise Cancelled()
                chunk = resp.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                # 看门狗：用「上一块数据到现在」的间隔判断，必须先判断再刷新，
                # 否则 last_data_t=now 会让差值恒为 0、永远不触发。
                if now - last_data_t > 60:
                    raise RuntimeError(f"下载源 60 秒无数据（{done}/{total} 字节），换源重试")
                last_data_t = now  # 有数据进来就刷新，慢速流不会误触发
                if last_t is None:
                    last_t, last_b = now, done
                elif now - last_t >= 0.5:
                    speed = (done - last_b) / (now - last_t)
                    last_t, last_b = now, done
                    if on_progress:
                        on_progress(done, total, speed)
        if on_progress:
            on_progress(done, total, speed)
        if total and done < total:
            raise RuntimeError(f"下载中断：{done}/{total} 字节")


def _download_url(model_key: str, base: str) -> str:
    spec = LLM_MODELS[model_key]
    name = MODEL_FILES[model_key][0]
    if base == MODELSCOPE:
        # ModelScope 的分支叫 master，文件名与 HF 完全相同。
        return f"{MODELSCOPE}/{spec['repo']}/resolve/master/{name}"
    return f"{base}/{spec['repo']}/resolve/main/{name}"


def ensure_model(
    model_key: str,
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Path:
    """确保选中档位的 GGUF 在本地；必要时联网下载（支持进度、续传、停止）。"""
    spec = LLM_MODELS.get(model_key)
    if spec is None:
        raise ValueError(f"未知的 AI 模型：{model_key}")
    existing = model_file(model_key)
    if existing is not None:
        return existing
    if model_key not in MODEL_FILES:
        raise RuntimeError(f"模型 {model_key} 没有登记下载文件名")

    name, expected, sha = MODEL_FILES[model_key]
    dest = model_dir(model_key) / name

    def status(msg: str) -> None:
        if on_status:
            on_status(msg)

    # 统一下载器：ModelScope → hf-mirror → 官方；断点续传 + 大小/SHA256 双校验。
    import fetch as fetch_mod
    try:
        return fetch_mod.fetch(
            fetch_mod.RemoteFile(
                name=spec["label"], repo=spec["repo"], filename=name,
                size=expected, sha256=sha, dest=dest,
            ),
            on_status=status, on_progress=on_progress, should_stop=should_stop,
        )
    except fetch_mod.Cancelled:
        raise Cancelled() from None


def split_think(text: str) -> str:
    """去掉 Qwen3 的思考段，只留最终答案。

    GGUF 模板下思考段可能是 ` thinking… response`，也可能带 Qwen 的私有结束标记
    `<｜end▁of▁thinking｜>`（两种都兼容）。
    """
    text = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", text, flags=re.S)
    text = re.sub(r"<think(?:ing)?>.*?<｜end▁of▁thinking｜>", "", text, flags=re.S)
    text = re.sub(r"^.*?<｜end▁of▁thinking｜>", "", text, flags=re.S)
    return text.strip()


_POLISH_SYSTEM = (
    "你是中文访谈转写稿的语音识别校对员。任务：找出语音识别（ASR）听错、听漏造成的文字错误，把错的字改对。"
    "不做文字润色，不把口语改成书面语，不改写句子。"
    "\n\n【第一类：确定听错的，改】"
    "\n- 同音/近音字误识别。但**只在上下文能确定正确写法时**才改："
    "「原话」被听成「原画」、「胶头滴管」被听成「浇头地管」这类，必须结合上下文判断，"
    "上下文不足以确定时不要猜——猜错比不改更糟。"
    "\n- 指代错乱：指人用他/她，指物或事情用「它」。"
    "\n- 常见虚词混淆：在/再、的/地/得、做/作、那/哪、以/已、即/既、被/把 等。"
    "\n- 明显的术语、人名、地名、机构名听错——但专业术语必须格外小心，见下面【第二类】。"
    "\n- 混进来的乱码、外文符号、明显不是中文的错误字符。"
    "\n- 缺标点导致断句错乱，可以补标点。"
    "\n\n【第二类：专业术语与专名——不确定就标黄，不要硬改】"
    "\n实验术语、化学/生物/医学术语、人名、机构名、方言专名，ASR 经常听成音近的常见词。"
    "\n- 你能**确定**正确写法（如上下文明确、术语很常见）→ 直接改。"
    "\n- 你**不确定**是什么术语，但能看出这里不像正常表达（比如「浇头地管」这种不成词的组合）→ "
    "把整句放进 flagged，写清你怀疑哪里有问题、可能是什么，**不要**在 text 里瞎填一个猜测。"
    "\n- 绝不为了「让句子读起来通顺」而替换术语。读不通顺但可能是原话的，标黄而不是改。"
    "\n\n【第三类：整句存疑——标黄，不改】"
    "\n有些句子你读不懂、明显莫名其妙、逻辑断裂、像是一串不相关的词拼起来的，"
    "你也不知道该怎么改。这种情况**不要硬改、不要猜**，把整句标出来让人自己看。"
    "\n判断信号：句子读起来不像中文、词与词接不上、突然出现的陌生词、"
    "语义与上下文完全不搭、术语密集但无法判断对错。"
    "\n要假设数据并不干净：访谈里有口音、有专业术语、有方言、有背景噪音，"
    "ASR 出错是常态。宁可多标几条让人看，也不要放过一句看不懂的。"
    "\n\n【绝对不许动的】这些是访谈数据本身，改了就是毁证据："
    "\n- 语气词与口头语：嗯、呃、啊、哦、唉、那个、就是说、然后、就是——一个都不许删，也不许挪位置。"
    "\n- 停顿、重复、口吃、自我更正。"
    "\n- 方言词、说话人的个人用词习惯、口语顺序。"
    "\n- 不许增字、不许删字、不许调换语序、不许把半句话补成完整句。"
    "\n\n【判断标准】只问一件事：这个字是不是被 ASR 听错了？是就改，不是就别碰。"
    "「我觉得」改成「我认为」不是听错，是润色，不许改。"
    "\n\n输出格式：只输出一个 JSON 对象，形如 "
    '{"changes": [{"id": "句子id", "text": "改好后的完整句子"}], '
    '"flagged": [{"id": "句子id", "reason": "为什么这句看不懂/怀疑哪里错"}]}。'
    "\n- changes 只放真正改了字的句子；没改的不要出现。"
    "\n- flagged 放你看不懂、不确定、怀疑术语听错但不该硬改的句子，reason 要说清怀疑点。"
    "\n- 同一句可以同时出现在 changes（改确定的部分）和 flagged（标出仍存疑的部分）。"
    "\n- 两个都为空就输出 {\"changes\": [], \"flagged\": []}。"
    "\n示例：输入 \"a\\t非连续性，他每个星期一次\" → "
    '{"changes":[{"id":"a","text":"非连续性，它每个星期一次"}],"flagged":[]}'
    "（「他」指实验安排，该用「它」）"
    "\n示例：输入 \"b\\t呃我觉得嗯这个问题啊\" → "
    '{"changes":[],"flagged":[]}'
    "（语气词和停顿是数据，没有听错的字）"
    "\n示例：输入 \"c\\t然后你就拿那个浇头地管滴两滴\" → "
    '{"changes":[],"flagged":[{"id":"c","reason":"「浇头地管」不像正常词，怀疑是实验器材术语（如「胶头滴管」）听错，但不确定，不敢改"}]}'
    "\n不要输出解释，不要包代码块。 /no_think"
)


def _engine(
    model_key: str,
    on_status: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
):
    """按档位装载 llama.cpp 引擎（首次会触发 GGUF 下载）。

    装载 4B 要在磁盘上读 2GB 以上并把权重放进内存，慢机器上要几十秒；
    这里把「下载 / 装载」分阶段报给界面，避免用户只看到一条不动的进度。
    """
    with _engine_lock:
        if model_key not in _engines:
            from llama_cpp import Llama

            if on_status:
                on_status("正在检查本地模型文件…")
            path = ensure_model(model_key, on_status, should_stop=should_stop)
            if should_stop is not None and should_stop():
                raise Cancelled()
            if on_status:
                on_status("正在装载模型到内存（首次较慢，之后会复用）…")
            _engines[model_key] = Llama(
                model_path=str(path),
                n_ctx=4096,
                n_threads=max(1, (os.cpu_count() or 4) // 2),
                verbose=False,
            )
        return _engines[model_key]


def _complete(
    engine,
    messages: list[dict],
    should_stop: Callable[[], bool] | None = None,
    **kwargs,
) -> str:
    """流式生成并拼接文本；每个 chunk 检查停止标记，停止能在一秒内生效。

    非流式调用要等整批生成完（长录音一批可达 40 秒），用户点了「停止」也要干等；
    这里改成边生成边检查，停止几乎立刻生效。
    """
    parts: list[str] = []
    for piece in engine.create_chat_completion(messages=messages, stream=True, **kwargs):
        if should_stop is not None and should_stop():
            raise Cancelled()
        try:
            delta = piece["choices"][0].get("delta") or {}
        except (KeyError, IndexError, TypeError):
            continue
        text = delta.get("content") or ""
        if text:
            parts.append(text)
    return "".join(parts)


def complete(
    model_key: str,
    messages: list[dict],
    should_stop: Callable[[], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    **kwargs,
) -> str:
    """在推理子进程池里执行一次对话生成，返回完整文本（多个任务并发执行）。"""
    import llm_pool

    return llm_pool.complete(
        model_key, messages, on_status=on_status, should_stop=should_stop, **kwargs
    )


def stream(
    model_key: str,
    messages: list[dict],
    should_stop: Callable[[], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    **kwargs,
):
    """在推理子进程池里执行流式生成，逐段 yield 文本增量。"""
    import llm_pool
    import queue

    q: "queue.Queue[str | None]" = queue.Queue()
    box: dict = {}

    def worker() -> None:
        try:
            box["text"] = llm_pool.complete(
                model_key,
                messages,
                on_status=on_status,
                should_stop=should_stop,
                on_delta=lambda t: q.put(t),
                **kwargs,
            )
        except Exception as e:  # noqa: BLE001 - 回传给调用方统一处理
            box["error"] = e
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        piece = q.get()
        if piece is None:
            break
        yield piece
    if "error" in box:
        raise box["error"]


def _polish_messages(batch: list[dict]) -> list[dict]:
    lines = "\n".join(f"{s['id']}\t{s.get('text', '')}" for s in batch)
    return [
        {"role": "system", "content": _POLISH_SYSTEM},
        {"role": "user", "content": "句子列表（每行：id + 制表符 + 原文）：\n" + lines},
    ]


def _iter_json_objects(text: str):
    """从可能被截断/带废话的文本里逐个抠出顶层对象。

    小模型经常在 max_tokens 处被硬截断，最后一个对象不完整；此时整段 json.loads
    必然失败，但前面完整的对象都是可用的，逐条解析能救回大部分建议。
    """
    i = 0
    while True:
        start = text.find("{", i)
        if start < 0:
            return
        depth = 0
        in_str = False
        escaped = False
        end = -1
        for j in range(start, len(text)):
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end < 0:
            return
        yield text[start:end + 1]
        i = end + 1


def _parse_polish_output(raw: str) -> tuple[list[dict], list[dict]]:
    """解析纠错输出，返回 (changes, flagged)。

    新格式是 {"changes": [...], "flagged": [...]}。老模型可能只回一个数组，
    这时 flagged 为空、数组当 changes——保持向后兼容，不因为格式变化就丢结果。
    """
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = None

    if isinstance(data, dict):
        changes = data.get("changes")
        flagged = data.get("flagged")
        out_c = [x for x in (changes or []) if isinstance(x, dict)]
        out_f = [x for x in (flagged or []) if isinstance(x, dict)]
        # 有的模型会把 changes 也塞进别的键名，兜一层
        if not out_c and isinstance(data.get("sentences"), list):
            out_c = [x for x in data["sentences"] if isinstance(x, dict)]
        return out_c, out_f

    # 老格式：纯数组，当 changes
    try:
        arr = _parse_changes(raw)
    except RuntimeError:
        arr = []
    return [x for x in arr if isinstance(x, dict)], []


def _parse_changes(raw: str) -> list[dict]:
    """解析模型输出。容忍代码块、前后废话、{"changes":[...]} 包裹与输出被截断。"""
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", text, flags=re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = None
    if isinstance(data, dict):
        data = data.get("changes") or data.get("sentences") or data.get("result")
    if not isinstance(data, list):
        # 逐对象抢救：只保留模型要求的结构（id/ids + text），乱码对象自然被丢弃。
        salvaged = []
        for chunk in _iter_json_objects(text):
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and ("id" in obj or "ids" in obj):
                salvaged.append(obj)
        if salvaged:
            return salvaged
        raise RuntimeError(
            "AI 返回的内容不是可解析的 JSON（可能被截断）。请重试一次；"
            f"若反复出现，请在设置里换更大的模型。原始输出：{text[:120]}"
        )
    return [item for item in data if isinstance(item, dict)]


_REDACT_SYSTEM = (
    "你是中文访谈转写稿的隐私审查员。根据给定的敏感类别，逐句找出需要脱敏的原文片段。"
    "只标记真正属于该类别的连续原文（人名、电话、地址、单位、病情等），不要改写句子、不要合并片段、"
    "不要标记普通词语。只输出一个 JSON 数组，元素形如 "
    '{"id": "句子 id", "quote": "原文中连续出现的敏感片段", "category": "类别 id"}；'
    "quote 必须与原文逐字一致（不要加省略号或空格）；没有敏感内容就输出 []。"
    "不要输出解释，也不要包代码块。 /no_think"
)


def _redact_messages(batch: list[dict], categories: list[dict]) -> list[dict]:
    cat_lines = "\n".join(
        f"{c.get('id')}\t{c.get('label') or c.get('id')}" for c in categories
    )
    lines = "\n".join(f"{s['id']}\t{s.get('text', '')}" for s in batch)
    return [
        {"role": "system", "content": _REDACT_SYSTEM},
        {
            "role": "user",
            "content": (
                "敏感类别（每行：类别 id + 制表符 + 说明）：\n" + cat_lines
                + "\n\n句子列表（每行：id + 制表符 + 原文）：\n" + lines
            ),
        },
    ]


def redact(
    sentences: list[dict],
    categories: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """AI 智能脱敏：返回带字符偏移的标记建议，不直接改正文。

    模型只负责指出「哪段原文属于哪个类别」，字符偏移由服务端在原文里定位，
    避免模型给出错误下标把无关文字涂掉。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    cats = [c for c in categories if c.get("id")]
    if not cats:
        return []
    placeholders = {
        str(c.get("id")): (c.get("placeholder") or f"[{c.get('label') or c.get('id')}]")
        for c in cats
    }
    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if not items:
        return []

    suggestions: list[dict] = []
    for start in range(0, len(items), POLISH_BATCH):
        if should_stop is not None and should_stop():
            raise Cancelled()
        batch = items[start:start + POLISH_BATCH]
        if on_status:
            on_status(f"正在扫描第 {start + 1}–{start + len(batch)} 句…")
        raw = split_think(complete(
            key,
            _redact_messages(batch, cats),
            should_stop,
            on_status=on_status,
            temperature=0.1,
            top_p=0.9,
            max_tokens=min(2048, max(256, len(batch) * 120)),
        ))
        if not raw:
            continue
        known = {s["id"]: s for s in batch}
        for item in _parse_changes(raw):
            sid = str(item.get("id") or "")
            quote = str(item.get("quote") or "").strip()
            category = str(item.get("category") or "")
            original = known.get(sid)
            if original is None or not quote or category not in placeholders:
                continue
            text = str(original.get("text") or "")
            start_at = text.find(quote)
            if start_at < 0:
                # 模型偶尔会补标点或截断，逐字定位失败就跳过，绝不猜下标。
                continue
            suggestions.append({
                "sentence_id": sid,
                "index": int(original.get("index", 0)),
                "start": start_at,
                "end": start_at + len(quote),
                "quote": quote,
                "category_id": category,
                "placeholder": placeholders[category],
            })
    # 同一句里重叠的建议只保留最长的那条，避免前端生成嵌套标记。
    by_sentence: dict[str, list[dict]] = {}
    for s in suggestions:
        by_sentence.setdefault(s["sentence_id"], []).append(s)
    result: list[dict] = []
    for items in by_sentence.values():
        items.sort(key=lambda x: (x["start"], -(x["end"] - x["start"])))
        kept: list[dict] = []
        for item in items:
            if any(item["start"] < k["end"] and k["start"] < item["end"] for k in kept):
                continue
            kept.append(item)
        result.extend(kept)
    result.sort(key=lambda x: (x["index"], x["start"]))
    return result


_RESEGMENT_SYSTEM = (
    "你是中文访谈转写稿的断句编辑。输入是按说话停顿切开的碎片，一个碎片往往只是半句话。"
    "任务：把属于同一句话的连续碎片合并成完整句子；最终每一条都必须能独立成句，"
    "以句号/问号/感叹号结尾，绝不能把逗号留在句末。"
    "判断边界只看语义是否说完：碎片已带句末标点、语义明显完整、或说话人/停顿明显切换时才另起一句；"
    "否则继续往下合并，不要保留「一个碎片就是一句」的原始切分。"
    # 刻意不给字数标准。访谈里一句话说三五十字是常态，说上百字也不稀奇
    # （受访者讲一段经历就是一长句）。按字数断句会把一句完整的话从中间劈开，
    # 那是比不合并更严重的错误——用户明确要求不要这种形式化标准。
    "不要按字数判断：说话人一口气说很长是正常的，只要语义没说完就不要断。"
    "原文的语气词（嗯、呃、啊、那个）与重复一律保留，不改写、不删词、不增加原文没有的信息。"
    '只输出一个 JSON 数组，元素形如 {"ids": ["id1", "id2"], "text": "合并后的完整句子"}；'
    "从第一组到最后一组必须按输入顺序覆盖所有 id，每个 id 恰好出现一次，不能漏句、不能改顺序；"
    '示例：输入 a\\t呃那个 / b\\t我们明天 / c\\t早上九点开会 / d\\t你觉得呢 / e\\t可以'
    '输出 [{"ids":["a","b","c"],"text":"呃那个，我们明天早上九点开会。"},{"ids":["d","e"],"text":"你觉得呢？可以。"}]'
    "不要输出解释，也不要包代码块。 /no_think"
)


def _resegment_messages(batch: list[dict]) -> list[dict]:
    lines = "\n".join(f"{s['id']}\t{s.get('text', '')}" for s in batch)
    return [
        {"role": "system", "content": _RESEGMENT_SYSTEM},
        {"role": "user", "content": "碎片列表（每行：id + 制表符 + 原文）：\n" + lines},
    ]


def _norm_text(text: str) -> str:
    """只保留文字与数字，用于校验 AI 没有增删事实。"""
    return re.sub(r"[\s\W_]+", "", text or "")


_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:]")
# 已经带句末标点的碎片就是一句完整的话，绝不能再和下一句合并。
_STRONG_END = re.compile(r"[。！？!?…]+$")


_SENTENCE_END = "。！？!?…"
_ANY_END = "，。！？；：、,.!?;:…"


def join_sentences(parts: list[str]) -> str:
    """按中文书写习惯拼接碎片，而不是把字硬粘在一起。

    - 中间碎片没有标点 → 补「，」；已有标点（ASR 常给逗号）→ 原样保留；
    - 最后一片没有句末标点 → 补「。」；以逗号/分号收尾 → 换成「。」。
    """
    texts = [str(p or "").strip() for p in parts]
    texts = [t for t in texts if t]
    if not texts:
        return ""
    last = len(texts) - 1
    joined: list[str] = []
    for i, text in enumerate(texts):
        if i < last:
            if text[-1] not in _ANY_END:
                text += "，"
        else:
            if text[-1] in "，、；：,;:":
                text = text[:-1].rstrip() + "。"
            elif text[-1] not in _SENTENCE_END:
                text += "。"
        joined.append(text)
    return "".join(joined)


def _merge_group(group: list[dict], text: str) -> dict:
    base = join_sentences([str(s.get("text") or "") for s in group])
    candidate = (text or "").strip()
    # 只接受“只动标点”的改写；一旦与原文实体不一致就退回逐字拼接，
    # 宁可句子不好读，也不能让 AI 悄悄改掉访谈内容。
    # 语气词是访谈数据，即使整条碎片只是「呃那个」也保留，不做清理。
    merged_text = candidate if candidate and _norm_text(candidate) == _norm_text(base) else base
    if merged_text and merged_text[-1] in "，、；：,;:":
        merged_text = merged_text[:-1].rstrip()
    if merged_text and merged_text[-1] not in _SENTENCE_END:
        merged_text += "。"
    speaker = next((s.get("speaker") for s in group if s.get("speaker")), "")
    return {
        "id": group[0]["id"],
        "recording_id": group[0].get("recording_id", ""),
        "text": merged_text,
        "start_ms": group[0].get("start_ms", 0),
        "end_ms": group[-1].get("end_ms", 0),
        "speaker": speaker,
        # 给预览界面做「原文碎片 → 新句子」左右对照；落盘前会剔除。
        "source_ids": [s["id"] for s in group],
    }


# 规则兜底合并的判据。
#
# 这里**刻意不设字数上限**。原来的 _RULE_MAX_CHARS = 48 会在 48 字处硬性切断，
# 于是「受访者讲了一段三分钟的完整经历」会被切成十几截——这是最糟糕的断句错误，
# 比不合并严重得多。用户明确指出：「我不要这个 80 字必须断开，也不要说每条
# 10 字到 60 字，这不是一个形式化的标准。他可能一下子说了很多，不是这样的。」
#
# 现在只保留「物理上确实是停顿」的信号：停顿时长、时间跨度、碎片数量。
# 这些是录音里真实发生的事，不是编出来的形式标准。
_RULE_MAX_SPAN_MS = 30000     # 一句跨 30 秒还没停：通常是真的换话题了
_RULE_MAX_GAP_MS = 1200       # 停顿超过 1.2 秒：说话人确实停下来了
_RULE_MAX_FRAGMENTS = 20      # 碎片数量兜底，防病态输入（正常一句话不会 20 片）


def _rule_groups(items: list[dict]) -> list[list[dict]]:
    """不依赖模型的合并：按句末标点与真实停顿把碎片并成句子。

    ASR 因为换气把一句话切成三五片是常态。模型没给出任何合并时，
    界面不能左右完全一样（那看起来像功能坏了），所以留一条确定性的兜底规则。

    判据全部来自录音里真实发生的事（停顿时长、时间跨度），**不含字数**。
    一句话说很长是正常的，按字数切会把完整的话劈开。
    """
    groups: list[list[dict]] = []
    current: list[dict] = []
    for s in items:
        text = str(s.get("text") or "").strip()
        if not current:
            current = [s]
            continue
        prev = current[-1]
        gap = int(s.get("start_ms") or 0) - int(prev.get("end_ms") or 0)
        span = int(s.get("end_ms") or 0) - int(current[0].get("start_ms") or 0)
        speaker_changed = bool(s.get("speaker")) and bool(prev.get("speaker")) and s["speaker"] != prev["speaker"]
        close = (
            _STRONG_END.search(str(prev.get("text") or "").strip()) is not None
            or gap > _RULE_MAX_GAP_MS
            or span > _RULE_MAX_SPAN_MS
            or len(current) >= _RULE_MAX_FRAGMENTS
            or speaker_changed
        )
        if close:
            groups.append(current)
            current = [s]
        else:
            current.append(s)
    if current:
        groups.append(current)
    return groups


def _rule_merge_run(run: list[dict]) -> list[dict]:
    """把一段没被模型合并的碎片按停顿/长度规则并成句子。"""
    return [_merge_group(group, "") for group in _rule_groups(run)]


def resegment(
    sentences: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    on_batch: Callable[[list[dict], int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """AI 断句整理：把 ASR 的碎片合并成可读句子，返回整份新句子列表。

    服务端校验每个 id 恰好用一次且顺序不变；模型只提议分组与标点，
    文字内容仍以原文为准，避免长文整理时悄悄改写事实。
    模型只肯给「一个碎片一组」时视为没合并，剩下的碎片按停顿/长度规则继续并，
    保证最终每句都以句末标点结束（不会把逗号留在句尾）。
    `on_batch(已整理的句子, 已处理片段数)` 每批回调，供接口边跑边吐预览。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")

    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if len(items) <= 1:
        return sentences

    result: list[dict] = []
    for start, batch in _batches(items, RESEGMENT_BATCH, RESEGMENT_FIRST_BATCH):
        if should_stop is not None and should_stop():
            raise Cancelled()
        if on_status:
            on_status(f"正在整理第 {start + 1}–{start + len(batch)} 句…")
        raw = split_think(complete(
            key,
            _resegment_messages(batch),
            should_stop,
            on_status=on_status,
            temperature=0.1,
            top_p=0.9,
            max_tokens=min(2048, max(256, len(batch) * 48)),
        ))
        groups = _parse_changes(raw) if raw else []

        pos = {s["id"]: i for i, s in enumerate(batch)}
        cursor = 0
        for g in groups:
            ids = [str(x) for x in (g.get("ids") or []) if str(x) in pos]
            # 只接受连续片段；超过 8 条的分组视为模型“整段硬并”，跳过。
            if not ids or len(ids) > 8:
                continue
            # 单碎片分组等于「没合并」：不直接采用，交给规则合并，
            # 否则模型逐句返回原样时，界面看起来和整理前完全一样。
            if len(ids) == 1:
                continue
            first = pos[ids[0]]
            if first < cursor:
                continue
            valid = True
            for offset, sid in enumerate(ids):
                if pos[sid] != first + offset:
                    valid = False
                    break
            if not valid:
                continue
            group = batch[first:first + len(ids)]

            # 这里原来有一条「不跨过已经带句末标点的碎片」的硬规则：只要组内
            # 某一句以句号结尾，就把分组砍到那里。它的本意是防止把两句完整的
            # 话硬并成一句。
            #
            # 但实测（真实 1173 句访谈）这条规则让 AI 合并彻底失效：
            # 转写阶段的规则合并会把**每一个碎片**都封上「。」（哪怕语义
            # 明显没说完），于是 1173 句 100% 都以句号结尾，模型给出 6 句
            # 一组、第一句就命中，cut 立刻变成 1，整组被砍成一句——等于
            # 一条都没合并，用户看到的就是「AI 合并完全不起作用」。
            #
            # 关键区别：转写阶段加的句号是**机械补的**，不代表语义结束；
            # 模型是在读过整组语义之后才决定合并的，它的判断比「末字是不是
            # 句号」可靠得多。所以这里改成：模型说并，就并。真正防止
            # 并错句的约束交给 _merge_group 的「只动标点、不改字」校验，
            # 以及下面按停顿/发言人/跨度的边界检查。
            text = str(g.get("text") or "")

            # 模型这一组若仍以逗号/无标点收尾，说明还是半句：继续向后吃碎片，
            # 直到遇到句末标点（或停顿/长度/发言人边界），不能把半句硬封成句号。
            guess = (text or join_sentences([str(s.get("text") or "") for s in group])).strip()
            if not _STRONG_END.search(guess):
                chars = len(_norm_text(guess))
                while first + len(group) < len(batch):
                    nxt = batch[first + len(group)]
                    prev = group[-1]
                    gap = int(nxt.get("start_ms") or 0) - int(prev.get("end_ms") or 0)
                    span = int(nxt.get("end_ms") or 0) - int(group[0].get("start_ms") or 0)
                    speaker_changed = (
                        bool(nxt.get("speaker"))
                        and bool(prev.get("speaker"))
                        and nxt["speaker"] != prev["speaker"]
                    )
                    add = len(_norm_text(str(nxt.get("text") or "")))
                    if (
                        gap > _RULE_MAX_GAP_MS
                        or span > _RULE_MAX_SPAN_MS
                        or chars + add > 60
                        or speaker_changed
                    ):
                        break
                    group.append(nxt)
                    chars += add
                    text = ""
                    if _STRONG_END.search(str(nxt.get("text") or "").strip()):
                        break

            # 模型分组之前没覆盖的碎片：按停顿/长度规则合并。
            # 若最后一段还是半句（末尾没有句末标点），把它接到本组前面，
            # 避免在同一句话中间硬断成「……，」+「下一句。」。
            consumed = len(group)
            if first > cursor:
                rule_groups = _rule_groups(batch[cursor:first])
                tail: list[dict] = []
                if rule_groups and not _STRONG_END.search(
                    str(rule_groups[-1][-1].get("text") or "").strip()
                ):
                    tail = rule_groups.pop()
                for rg in rule_groups:
                    result.append(_merge_group(rg, ""))
                if tail:
                    group = tail + group
                    text = ""
            result.append(_merge_group(group, text))
            cursor = first + consumed
        if cursor < len(batch):
            result.extend(_rule_merge_run(batch[cursor:]))
        if on_batch:
            partial = [{**s, "index": i} for i, s in enumerate(result)]
            on_batch(partial, min(start + len(batch), len(items)))

    for i, s in enumerate(result):
        s["index"] = i
    return result


# 语气词是访谈数据本身，纠错可以改错字但不能把它们删掉。
# 小模型即使收到「保留语气词」的指令，仍常顺手把口语清理掉，这里做硬性拦截。
_FILLER_CHARS = re.compile(r"[嗯呃额啊哦噢欸诶]")


def _safe_polish(before: str, after: str) -> bool:
    """纠错建议的改动幅度守卫。

    允许同音字、错别字的修正与补标点；不允许删语气词、增删字、把半句补成另一句，
    也不允许整句改写。用语气词守恒 + 等长替换 + 字符相似度三重约束，宁可少给建议。
    """
    a = _norm_text(before)
    b = _norm_text(after)
    if not a or not b:
        return False
    # 语气词不只要保留，位置也不能挪（删字/插字会让它们整体位移）。
    if [(m.start(), m.group()) for m in _FILLER_CHARS.finditer(a)] != [
        (m.start(), m.group()) for m in _FILLER_CHARS.finditer(b)
    ]:
        return False
    if a == b:
        # 只动了标点：允许补标点，不允许把句末标点删掉（会把稿子越改越难读）。
        return len(_PUNCT_RE.findall(after)) > len(_PUNCT_RE.findall(before))
    if len(a) != len(b):
        # 只接受等长替换（同音字/错字）；增字、删字都可能改掉访谈内容，宁可不给建议。
        return False
    matcher = difflib.SequenceMatcher(None, a, b)
    # 只允许「原地替换」；出现 delete/insert 说明语序或字数被动过，一律丢弃。
    if any(op not in ("equal", "replace") for op, _, _, _, _ in matcher.get_opcodes()):
        return False
    return matcher.ratio() >= 0.5


def polish(
    sentences: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    on_batch: Callable[[list[dict], int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """AI 语义纠错：只返回建议，不改正文。

    返回 [{sentence_id, index, before, after}]；调用方负责让用户逐条接受。
    `on_batch(累计建议, 已处理句数)` 每批结束回调一次，供接口边跑边吐进度。
    运行时未安装时抛 `RuntimeError(RUNTIME_MISSING_MSG)`，接口原样转给界面。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")

    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if not items:
        return []

    suggestions: list[dict] = []
    failed_batches = 0
    batch_count = 0
    last_error = ""
    for start, batch in _batches(items, POLISH_BATCH, POLISH_FIRST_BATCH):
        if should_stop is not None and should_stop():
            raise Cancelled()
        batch_count += 1
        if on_status:
            on_status(f"正在校对第 {start + 1}–{start + len(batch)} 句…")
        raw = split_think(complete(
            key,
            _polish_messages(batch),
            should_stop,
            on_status=on_status,
            temperature=0.2,
            top_p=0.9,
            # 中文 + JSON 包装下 160 tokens/句偏紧，长句会在数组中间被硬截断。
            max_tokens=min(1536, max(256, len(batch) * 96)),
        ))
        if not raw:
            if on_batch:
                on_batch(list(suggestions), min(start + len(batch), len(items)))
            continue
        known = {s["id"]: s for s in batch}
        try:
            changes, flagged = _parse_polish_output(raw)
        except RuntimeError as e:
            # 单批输出坏了不该拖垮整段稿子：记下来继续后面的批次。
            failed_batches += 1
            last_error = str(e)
            logger.warning("纠错批次解析失败（%s）：%s", start, e)
            if on_batch:
                on_batch(list(suggestions), min(start + len(batch), len(items)))
            continue
        for change in changes:
            sid = str(change.get("id") or "")
            after = str(change.get("text") or "").strip()
            original = known.get(sid)
            if original is None or not after:
                continue
            before = str(original.get("text") or "")
            if after == before:
                continue
            if not _safe_polish(before, after):
                # 模型偶尔会把「呃那个」补成一句完整的话（凭空加事实）。
                # 纠错只允许改错别字/标点/语气词，改动幅度异常的一律丢弃。
                logger.warning("丢弃疑似改写的纠错建议：%r -> %r", before, after)
                continue
            suggestions.append({
                "sentence_id": sid,
                "index": int(original.get("index", 0)),
                "before": before,
                "after": after,
                "kind": "change",
            })
        # 存疑句：不改字，只标黄让人自己看。
        # 这类句子模型读不懂或怀疑术语听错，硬改会毁掉原始数据。
        changed_ids = {s["sentence_id"] for s in suggestions if s.get("kind") == "change"}
        for item in flagged:
            sid = str(item.get("id") or "")
            reason = str(item.get("reason") or "").strip()
            original = known.get(sid)
            if original is None:
                continue
            before = str(original.get("text") or "")
            if not before.strip():
                continue
            # 已经有改动建议的句子不再单独标黄：改动本身就在右栏可见，
            # 再叠一条只会让人点两遍。除非这条存疑理由说明了别的问题。
            if sid in changed_ids:
                continue
            suggestions.append({
                "sentence_id": sid,
                "index": int(original.get("index", 0)),
                "before": before,
                "after": before,
                "kind": "flag",
                "reason": reason or "AI 认为这句可能有问题，但不确定该怎么改",
            })
        if on_batch:
            on_batch(list(suggestions), min(start + len(batch), len(items)))
    if batch_count and failed_batches == batch_count:
        # 全部批次都解析失败才报错；部分失败时把已成功的建议照常返回。
        raise RuntimeError(last_error or "AI 纠错失败：模型输出无法解析")
    return suggestions


# ---------------------------------------------------------------------------
# AI 断句复查：判断规则合并的结果对不对（转写完成后可选跑一次）
# ---------------------------------------------------------------------------

# 一次给模型多少句：太多会让它漏看边界，太少看不到上下文。30 句实测够判断。
REVIEW_BATCH = 30

_REVIEW_SYSTEM = (
    "你是中文访谈转写稿的断句校对员。输入是已经按停顿合并好的句子，"
    "每条带编号和起止毫秒。你的任务只有一个：找出断错的地方。"
    "断错包括两种：①一句话被从中间切断，前后两半语法不完整、语义连贯却被拆开；"
    "②两句不相关的话被错误粘成一条，语义明显跳跃或发言人不同。"
    "不要改写文字，不要润色，不要动标点；只报告需要调整的边界。"
    "语气词（嗯、呃、啊、那个）是访谈数据，本身不构成断句错误。"
    # 不给字数标准：访谈里长句很正常，按字数判「粘连」会把完整的话判错。
    "判断粘连只看语义是否跳跃、是否换了话题或发言人，不要看句子长短。"
    '只输出 JSON 数组：合并相邻两条用 {"merge":[i,j]}（j 必须是 i+1）；'
    '某条应拆开用 {"split":[i]}。没有问题就输出 []。'
    "不要输出解释，不要包代码块。 /no_think"
)


def _review_messages(batch: list[dict]) -> list[dict]:
    lines = "\n".join(
        f"{i}\t{int(s.get('start_ms') or 0)}-{int(s.get('end_ms') or 0)}\t"
        f"{str(s.get('text') or '').strip()}"
        for i, s in enumerate(batch)
    )
    return [
        {"role": "system", "content": _REVIEW_SYSTEM},
        {"role": "user", "content": "句子列表（编号 + 起止毫秒 + 原文）：\n" + lines},
    ]


def _parse_review(raw: str, count: int, sentences: list[dict] | None = None) -> list[dict]:
    """解析复查输出。只接受相邻合并与单条拆分，越界/跳号/重复/短句乱拆一律丢弃。"""
    import sentence_merge

    return sentence_merge.parse_ai_review(raw, count, sentences)


def review_segmentation(
    sentences: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_batch: Callable[[list[dict], int, int, dict[str, str]], None] | None = None,
    start_index: int = 0,
) -> list[dict]:
    """AI 判断断句是否正确，逐批立即应用调整并回调（不攒到最后一次性改）。

    返回应用了全部实时调整后的完整句子列表（含未参与复查的原样句）。
    `on_batch(current_sentences, cursor, total_before, notes)` 每批结束调用一次：
    - `current_sentences` 是截至当前的完整句子列表（前面批次已拆/并好的就在里面）；
    - `cursor` 是已处理到的当前位置，`total_before` 是开始时总句数；
    - `notes` 是 `{句子id: 调整说明}`，供界面在正文对应句子上标记。
    每批局部建议只作用于本批切片再拼回，不会破坏后续批次的索引。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")

    items = [dict(s) for s in sentences if str(s.get("text") or "").strip()]
    if len(items) < 2:
        return sentences

    from sentence_merge import apply_ai_review as _apply_ai_review

    current = list(items)
    # 断点续跑：跳过 [0, start_index) 已复查过的句子，直接从游标继续。
    cursor = max(0, min(int(start_index or 0), len(current)))
    total_before = len(current)
    applied_count = 0
    while cursor < len(current):
        if should_stop is not None and should_stop():
            raise Cancelled()
        batch = [dict(s) for s in current[cursor:cursor + REVIEW_BATCH]]
        if on_status:
            on_status(f"正在复查第 {cursor + 1}–{cursor + len(batch)} 句断句（累计调整 {applied_count} 处）…")
        raw = split_think(complete(
            key,
            _review_messages(batch),
            should_stop,
            on_status=on_status,
            temperature=0.1,
            top_p=0.9,
            max_tokens=min(1024, max(128, len(batch) * 40)),
        ))
        local_changes = _parse_review(raw, len(batch), batch) if raw else []
        new_batch = _apply_ai_review(batch, local_changes) if local_changes else batch
        notes: dict[str, str] = {}
        if local_changes:
            old_id_set = {s["id"] for s in batch}
            old_text_set = {s.get("text") for s in batch}
            for s in new_batch:
                if s["id"] not in old_id_set:
                    notes[s["id"]] = "AI 断句复查：这一句原本粘连了别的话，已在此拆开"
            for s in new_batch:
                if s["id"] not in notes and s.get("text") not in old_text_set:
                    notes[s["id"]] = "AI 断句复查：这几句原本被切断，已合并成完整句"
            applied_count += len(local_changes)
            current = current[:cursor] + new_batch + current[cursor + len(batch):]
        cursor += len(new_batch)
        if on_batch:
            on_batch(list(current), cursor, total_before, notes)
    return current

