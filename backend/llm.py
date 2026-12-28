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
    "你是语音识别（ASR）校对员，负责改正访谈句子里听错、听漏、重复识别错的局部字词。"
    "输入每行是「编号\\t原句」，编号从 0 开始。"
    "只报告需要改动的局部片段，用 old（原句中逐字存在的片段）和 new（改对后的片段）表示，不要复述整句。"
    "规则："
    "1. 优先改结合上下文能确定的原音近音错字、串字乱码、多字叠字（如「只只」→「只」）、明显错误的虚词（它/他、在/再、的/地/得）。"
    "2. 不确定的专业术语、人名、软件名不要瞎猜改字，放进 flagged 并写清怀疑点。"
    "3. 保留说话人的口语和语气词，不做书面语润色。"
    "4. 严禁输出 old 与 new 相同的项目！没改的句子绝对不要放进 changes；宁可 changes 为空数组，也不要把原句照抄进 old 和 new。"
    '只输出 JSON 对象：{"changes":[{"id":"0","old":"原文片段","new":"改后片段"}],"flagged":[{"id":"2","reason":"怀疑点"}]}。'
    "示例：输入 0\t我们明天在见个面 / 1\t这个模型只只出现在本地 / 2\t用那个OBCD软件画图 → "
    '{"changes":[{"id":"0","old":"在见","new":"再见"},{"id":"1","old":"只只","new":"只"}],"flagged":[{"id":"2","reason":"OBCD可能是软件名误识别，不确定原名"}]}'
    "没有问题就输出 {\"changes\":[],\"flagged\":[]}。不要解释、不要代码块。"
)


def _polish_messages(batch: list[dict]) -> list[dict]:
    lines = "\n".join(f"{i}\t{str(s.get('text', '')).strip()}" for i, s in enumerate(batch))
    return [
        {"role": "system", "content": _POLISH_SYSTEM},
        {"role": "user", "content": f"句子列表（编号 0–{len(batch)-1}）：\n" + lines},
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


# 第一步只做「找片段 + 分类」，用已实测高召回的 3 字段结构，不把模糊改写混进同一轮（实测 4 字段会让 1.7B 只标第一句）。
_REDACT_SYSTEM = (
    "你是访谈稿隐私审查员，逐句找出属于给定敏感类别的原文片段。"
    "输入类别表每行是「类别id 类别名称 范围说明」，句子列表每行是「编号\\t原句」，编号从 0 开始。"
    "规则："
    "1. quote 必须从该句原文逐字摘出，只框敏感词本身（如具体人名、11位电话、具体年月日、学校医院机构名、详细街道住址、明确职业岗位、政治暗语代号绰号），"
    "不要包整句或半个长句、不要改写或加省略号。"
    "2. 按类别名称与范围说明归类：人名、电话日期、学校医院地点、职业分别对应表中对应类别；"
    "如果表中有「政治黑话」类：带引号的代号/绰号、特殊指代（如用河、桥、门、文件号、称呼代指敏感人物或事件）必须优先归政治黑话，不要按字面误归普通地名或人名；"
    "category 只能填表中给出的类别 id，表里没有的类别不要输出。"
    "3. 「今天」「活动」「政策」「超市」「我家」「交通」这类泛化普通词不是敏感信息，不要标。同一句可有多条，没敏感的句子不出现。"
    '只输出 JSON 对象：{"items":[{"id":0,"quote":"原文片段","category":"类别id"}]}。'
    "__EXAMPLE__"
    "不要解释、不要代码块。"
)

# 第二步短 prompt：每次只改写一处片段，让模型按上下文自行判断最贴合的模糊说法，不套固定词表。
_VAGUE_SYSTEM = (
    "你是访谈稿脱敏改写员。根据原句语境，自行判断最贴切的自然模糊说法来替换给定敏感片段，替换后整句要通顺。"
    "原则：① 只保留这句话里必要的泛化属性（国别、身份、机构类型、时间粒度、指代性质等），"
    "删掉一切能定位到具体人/事/物的专名、数字、门牌、代号；"
    "② 不得回显原敏感片段或能反推原名/原事件的具体字眼，不用方括号，不加引号或解释，不超过 20 字；"
    "③ 说法必须贴合这句话的具体语境，不同句子用不同说法，不要套同一个词。"
    '只输出 {"replacement":"模糊说法"}。'
    "示例：原句「特朗普在任内发表讲话」/ 片段「特朗普」/ 类别「人名」 → {\"replacement\":\"美国某政治人物\"}；"
    "原句「我原来在协和医院当护士」/ 片段「协和医院」/ 类别「地点/机构」 → {\"replacement\":\"某医院\"}。"
)

_VAGUE_SCHEMA = {
    "type": "object",
    "properties": {"replacement": {"type": "string"}},
    "required": ["replacement"],
}

# 内置类别的默认模糊代称（手动划词或模型输出不合格时兜底，保证语句通顺且绝不回显原词）。
_REDACT_DEFAULT_REPLACEMENTS = {
    "person": "某人",
    "place": "某地",
    "date_contact": "某时间或联系方式",
    "job": "某职业身份",
    "politics": "某敏感指代",
}

_REDACT_PUNCT_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()【】\[\]《》]")

# 通用类别词：这些字眼本身不指向具体人/事/物，允许出现在模糊说法里（如「协和医院」→「某医院」）。
# 原片段里任何非通用两字片段（如「协和」「清华」「朝阳」）或任意三字连续片段仍一律拦截。
_REDACT_GENERIC_OVERLAP = frozenset({
    "医院", "学校", "中学", "大学", "学院", "高校", "机构", "单位", "公司", "组织", "部门", "协会", "中心",
    "市", "省", "区", "县", "镇", "村", "街", "路", "巷", "号", "楼", "栋", "单元", "地址", "地点", "地方",
    "年", "月", "日", "时间", "日期", "电话", "手机", "微信", "联系", "方式", "号码", "账号", "邮箱",
    "人士", "人物", "先生", "女士", "老师", "医生", "护士", "教授", "主任", "领导", "总统", "部长", "官员",
    "政治", "事件", "议题", "话题", "历史", "会议", "文件", "报告", "备忘录", "说法", "代称", "指代", "内部",
    "敏感", "特定", "某位", "某国", "某人", "某地", "某处", "某年", "某月", "某日", "某校", "某院",
})


def safe_redaction_replacement(quote: str, replacement: str, fallback: str) -> str:
    """防泄漏硬守卫：只挡真正会回显原词的说法，允许保留「医院/学校/某年」等通用类别字眼。"""
    r = str(replacement or "").strip().strip("\"'“”‘’[]【】 ")
    q = _REDACT_PUNCT_RE.sub("", str(quote or ""))
    r_clean = _REDACT_PUNCT_RE.sub("", r)
    if not r_clean or len(r_clean) > 26 or not fallback:
        return fallback
    if not q or q in r_clean:
        return fallback
    for n in range(2, len(q) + 1):
        for i in range(len(q) - n + 1):
            sub = q[i:i + n]
            if sub in r_clean and (n >= 3 or sub not in _REDACT_GENERIC_OVERLAP):
                return fallback
    return r


def default_redaction_replacement(category: dict, quote: str = "") -> str:
    """类别默认模糊代称：用户自定义过非方括号代称时优先用用户的，否则按内置表/类别名生成。"""
    cid = str(category.get("id") or "")
    name = str(category.get("name") or category.get("label") or cid)
    ph = str(category.get("placeholder") or "").strip()
    if ph and not (ph.startswith("[") and ph.endswith("]")):
        return ph
    if cid == "date_contact" and re.search(r"\d{7,}", quote or ""):
        return "某联系方式"
    if cid == "date_contact" and re.search(r"\d{1,4}\s*[年月日号]", quote or ""):
        return "某时间"
    return _REDACT_DEFAULT_REPLACEMENTS.get(cid) or (f"某{name}" if name else "某处内容")

# 模型偶发把泛化普通词标为敏感词时的硬过滤（只挡完全相等的短词，不误伤真实名称）。
_REDACT_GENERIC_QUOTES = frozenset({
    "今天", "明天", "昨天", "现在", "活动", "政策", "超市", "公园", "项目",
    "这条路", "那条路", "这种情况", "这些情况", "这个地方", "那个地方",
    "这件事", "那件事", "这个事", "那个事", "这事", "那事", "那些事", "这些问题", "那个问题",
    "我家", "交通", "出行", "方便", "家里", "家里人", "那个地方", "某些人",
    "我", "你", "您", "他", "她", "我们", "你们", "大家", "自己",
})

# 严格 JSON Schema 转 GBNF：强制必须带 items 字段且每项带 id/quote/category，
# 物理禁止小模型偷懒输出 {} 或 {"items":[]} 之外的残缺结构（实测裸 json_object 会回 {} 导致 0 结果）。
_REDACT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "quote": {"type": "string"},
                        "category": {"type": "string"},
                    },
                    "required": ["id", "quote", "category"],
            },
        },
    },
    "required": ["items"],
}

# 内置类别的识别范围提示（自定义类别用「名称 + 占位符」说明），避免把「政策」误标为职业、漏标手机号。
_REDACT_CAT_HINTS = {
    "person": "人名、姓名、怎么称呼",
    "place": "地名、学校、医院、单位、机构、街道小区地址",
    "date_contact": "具体日期、电话、手机号、微信等联系方式",
    "job": "职业、岗位、职务身份（如教师、医生、主管）",
    "politics": "政治黑话、政治暗语/隐语/代号、人物代称或绰号、敏感历史事件或政治议题的隐晦指代与说法",
}


def _redact_messages(batch: list[dict], categories: list[dict]) -> list[dict]:
    # 类别字段在 storage/main 里叫 name（早期这里误读 label 导致只把 id 发给模型）。
    cat_lines = []
    for c in categories:
        cid = str(c.get("id"))
        name = c.get("name") or c.get("label") or cid
        hint = _REDACT_CAT_HINTS.get(cid) or f"{name}相关的具体内容"
        cat_lines.append(f"{cid}\t{name}\t{hint}")

    # system 内联多片段示例（比多轮重复类别表省 prefill，且比把示例塞句尾更稳——塞句尾实测模型回空）。
    # 输出项只保留当前启用类别，防止停用某类后模型照示例输出该类（服务端也会再过滤一次）。
    enabled_ids = {str(c.get("id")) for c in categories}
    _ex_lines = ["0\\t我叫李华电话13900001111", "1\\t2020年6月从北大毕业当医生"]
    _ex_items = [
        (0, "李华", "person"), (0, "13900001111", "date_contact"),
        (1, "2020年6月", "date_contact"), (1, "北大", "place"), (1, "医生", "job"),
    ]
    if "politics" in enabled_ids:
        _ex_lines.append("2\\t大家说的「那条河」其实指那件事")
        _ex_items.append((2, "那条河", "politics"))
        _ex_lines.append("3\\t今天天气好")
    else:
        _ex_lines.append("2\\t今天天气好")
    kept_ex = [x for x in _ex_items if x[2] in enabled_ids]
    if not kept_ex:
        kept_ex = [(0, "李华", str(categories[0].get("id")))]
    ex_json = "{" + '"items":[' + ",".join(
        f'{{"id":{i},"quote":"{q}","category":"{c}"}}' for i, q, c in kept_ex
    ) + "]}"
    example = "示例：输入 " + " / ".join(_ex_lines) + " → " + ex_json + "。"
    system = _REDACT_SYSTEM.replace("__EXAMPLE__", example)

    lines = "\n".join(f"{i}\t{str(s.get('text', '')).strip()}" for i, s in enumerate(batch))
    user = (
        "敏感类别（每行：类别 id + 制表符 + 名称 + 范围说明）：\n" + "\n".join(cat_lines)
        + "\n\n句子列表（每行：数字编号 + 制表符 + 原文）：\n" + lines
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _parse_redact_items(raw: str) -> list[dict]:
    """解析脱敏输出：主格式 {"items":[...]}，兼容裸数组与截断抢救。"""
    text = (raw or "").strip()
    if not text:
        return []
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
        for k in ("items", "changes", "sentences", "results", "result"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
        else:
            found_list = next((v for v in data.values() if isinstance(v, list)), None)
            data = found_list if found_list is not None else []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    salvaged = []
    for chunk in _iter_json_objects(text):
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "quote" in obj and ("id" in obj or "ids" in obj):
            salvaged.append(obj)
    if salvaged:
        return salvaged
    raise _BatchParseError(f"脱敏返回内容不是可解析的 JSON：{text[:100]}")


def _dedup_redact_suggestions(suggestions: list[dict]) -> list[dict]:
    """同一句内重叠建议只保留最长的一条，按句序与位置排序。"""
    by_sentence: dict[str, list[dict]] = {}
    for s in suggestions:
        by_sentence.setdefault(str(s["sentence_id"]), []).append(s)
    out: list[dict] = []
    for group in by_sentence.values():
        group.sort(key=lambda x: (x["start"], -(x["end"] - x["start"])))
        kept: list[dict] = []
        for item in group:
            if any(item["start"] < k["end"] and k["start"] < item["end"] for k in kept):
                continue
            kept.append(item)
        out.extend(kept)
    out.sort(key=lambda x: (x["index"], x["start"]))
    return out


def _vague_messages(s: dict, originals: dict[str, dict], cat_names: dict[str, str]) -> list[dict]:
    text = str(originals.get(str(s["sentence_id"]), {}).get("text") or "")
    return [
        {"role": "system", "content": _VAGUE_SYSTEM},
        {"role": "user", "content": f"原句：{text}\n敏感片段：{s['quote']}\n类别：{cat_names.get(str(s['category_id']), '')}"},
    ]


def _fill_vague_replacements(
    suggestions: list[dict],
    batch: list[dict],
    cats: list[dict],
    model_key: str,
    should_stop: Callable[[], bool] | None = None,
) -> list[dict]:
    """第二步：逐条并发生成上下文贴合的模糊说法；失败/回显原词一律回退类别默认代称。"""
    if not suggestions:
        return suggestions
    import llm_pool

    originals = {str(s["id"]): s for s in batch}
    cat_names = {str(c["id"]): str(c.get("name") or c.get("label") or c.get("id")) for c in cats}
    cat_defaults = {str(c["id"]): default_redaction_replacement(c) for c in cats}
    window = max(1, llm_pool.pool_size())

    def _one(s: dict, _st: int) -> str:
        default = cat_defaults.get(str(s["category_id"]), "某处内容")
        msgs = _vague_messages(s, originals, cat_names)
        kwargs = {
            "temperature": 0.1, "top_p": 0.9,
            "response_format": {"type": "json_object", "schema": _VAGUE_SCHEMA},
            "max_tokens": 80,
        }
        try:
            raw = split_think(complete(model_key, msgs, should_stop, **kwargs))
            data = json.loads(raw) if raw else {}
            first = str(data.get("replacement") or "")
            ok = safe_redaction_replacement(s["quote"], first, "")
            if ok:
                return ok
            # 首次说法回显了原词或过长：明确告知模型换一个说法再试一次，仍不合格才回退默认代称。
            msgs = msgs + [
                {"role": "assistant", "content": json.dumps({"replacement": first}, ensure_ascii=False)},
                {"role": "user", "content": "这个说法回显了敏感原词或不合适，请结合原句换一个不含原词、自然通顺的模糊说法。"},
            ]
            raw2 = split_think(complete(model_key, msgs, should_stop, **kwargs))
            data2 = json.loads(raw2) if raw2 else {}
            return safe_redaction_replacement(s["quote"], str(data2.get("replacement") or ""), default)
        except Exception as e:  # noqa: BLE001 - 改写失败不影响脱敏定位，安全回退默认模糊代称
            logger.warning("模糊说法生成失败，回退类别默认代称：%s", e)
            return default

    batches = [(i, [s]) for i, s in enumerate(suggestions)]
    for idx, _b, repl in _map_batches_ordered(batches, window, lambda b, st: _one(b[0], st), should_stop):
        suggestions[idx]["placeholder"] = repl
        suggestions[idx]["replacement"] = repl
    return suggestions


def redact_batch(
    batch: list[dict],
    categories: list[dict],
    model_key: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    start: int = 0,
) -> list[dict]:
    """单批脱敏扫描（供多批并发调用）：模型给短编号 + 原文片段 + 模糊说法，服务端精确定位字符偏移并校验不泄密。"""
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    cats = [c for c in categories if c.get("id")]
    if not cats or not batch:
        return []
    meta = {
        str(c.get("id")): (
            default_redaction_replacement(c),
            str(c.get("name") or c.get("label") or c.get("id")),
            str(c.get("color") or "#e5484d"),
        )
        for c in cats
    }
    if should_stop is not None and should_stop():
        raise Cancelled()
    if on_status:
        on_status(f"正在扫描第 {start + 1}–{start + len(batch)} 句…")
    raw = split_think(complete(
        key,
        _redact_messages(batch, cats),
        should_stop,
        on_status=on_status,
        temperature=0.1,
        top_p=0.9,
        response_format={"type": "json_object", "schema": _REDACT_SCHEMA},
        max_tokens=min(1600, max(400, len(batch) * 45)),
    ))
    suggestions: list[dict] = []
    known = {str(i): s for i, s in enumerate(batch)}
    for s in batch:
        known[str(s["id"])] = s  # 兼容偶发回传原句 hex id
    for item in _parse_redact_items(raw):
        raw_id = item.get("id")
        if raw_id is None and isinstance(item.get("ids"), list) and item["ids"]:
            raw_id = item["ids"][0]
        sid_key = str(raw_id if raw_id is not None else "")
        if sid_key.endswith(".0") and sid_key[:-2].isdigit():
            sid_key = sid_key[:-2]
        quote = str(item.get("quote") or "").strip()
        category = str(item.get("category") or item.get("category_id") or "")
        original = known.get(sid_key)
        if original is None or not quote or category not in meta:
            continue
        # 先剥掉首尾标点再逐字定位（模型常把句末「。」一起抄进 quote）。
        stripped = quote.strip("，。！？、；：,.!?;:\"'“”‘’（）()【】[]《》 \t")
        if stripped:
            quote = stripped
        text = str(original.get("text") or "")
        # 硬守卫 1：拦截整句/大半个长句照抄（否则导出会把整句话替换成 [人名]，毁掉数据）。
        core_text = text.strip()
        if len(quote) < 2 or quote in _REDACT_GENERIC_QUOTES:
            continue
        if len(quote) > 32 or (len(quote) >= 12 and len(quote) > len(core_text) * 0.6):
            continue
        start_at = text.find(quote)
        if start_at < 0:
            # 逐字定位失败就跳过，绝不猜下标。
            continue
        default_repl, cat_name, color = meta[category]
        suggestions.append({
            "sentence_id": str(original["id"]),
            "index": int(original.get("index", start + int(sid_key) if sid_key.isdigit() else 0)),
            "start": start_at,
            "end": start_at + len(quote),
            "quote": quote,
            "category_id": category,
            "placeholder": default_repl,
            "replacement": default_repl,
            "category_name": cat_name,
            "color": color,
        })
    suggestions = _dedup_redact_suggestions(suggestions)
    return _fill_vague_replacements(suggestions, batch, cats, key, should_stop)


def redact(
    sentences: list[dict],
    categories: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_batch: Callable[[list[dict], int], None] | None = None,
    start_index: int = 0,
    max_workers: int | None = None,
) -> list[dict]:
    """AI 智能脱敏：多批并发推理、按序回调累计建议（不直接改正文/落盘）。

    - 默认并发度 = 推理池 worker 数，on_batch(本次累计建议, 相对本列表已扫描句数) 严格按序回调；
    - 单批解析失败记警告并跳过该批继续后面批次，只有全部批次失败才抛错，避免一批卡死整篇；
    - 返回按原句顺序排好的带偏移建议。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    cats = [c for c in categories if c.get("id")]
    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if not cats or not items:
        return []

    import llm_pool
    window = max(1, int(max_workers)) if max_workers else llm_pool.pool_size()
    # 实测 qwen3-1.7b：12 句一批会漏中间句，4 句一批各句覆盖最均匀（代价是略多 prefill）。
    batch_size = 4
    start_offset = max(0, min(int(start_index or 0), len(items)))
    batches = [
        (start_offset + off, items[start_offset + off:start_offset + off + batch_size])
        for off in range(0, len(items) - start_offset, batch_size)
    ]

    suggestions: list[dict] = []
    failed_batches = 0
    batch_count = 0
    last_error = ""

    def _run_one(b: list[dict], st: int):
        try:
            return redact_batch(b, cats, key, should_stop=should_stop, on_status=None, start=st)
        except _BatchParseError as e:
            return e

    for start, batch, res in _map_batches_ordered(batches, window, _run_one, should_stop):
        batch_count += 1
        if isinstance(res, _BatchParseError):
            failed_batches += 1
            last_error = str(res)
            logger.warning("脱敏批次解析失败（第 %s 句起）：%s", start, res)
            batch_sugs: list[dict] = []
        else:
            batch_sugs = res
        suggestions.extend(batch_sugs)
        if on_batch:
            processed = min(start + len(batch), len(items))
            on_batch(_dedup_redact_suggestions(list(suggestions)), processed)

    if batch_count and failed_batches == batch_count:
        raise RuntimeError(last_error or "AI 脱敏失败：模型输出无法解析")
    return _dedup_redact_suggestions(suggestions)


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




_RESEGMENT_SYSTEM = (
    "你是中文访谈转写稿的断句编辑。输入是按停顿切开的碎片列表，每行是「编号\\t原文」，编号从 0 开始。"
    "你的唯一任务：判断哪些连续编号的碎片属于同一句话，输出分组后的编号数组。"
    "规则："
    "1. 同一句话被从中间切开的碎片合并为一组；语义已完整说完、换了话题或换人说话则另起一组。"
    "2. 只按语义完整性判断，不要按字数切；语气词与口语重复是数据，不因此拆组。"
    "3. 每组编号必须连续（如 [0,1,2]），组与组按编号从小到大排列，不重叠、不遗漏，"
    "合起来恰好覆盖 0 到最大编号的所有编号。"
    "4. 不需要你写出合并后的句子文字，程序会按编号拼接原文。"
    '只输出一个 JSON 对象 {"groups": [[0,1,2],[3,4,5],[6]]}；不要解释、不要代码块。'
)


def _resegment_messages(batch: list[dict]) -> list[dict]:
    lines = "\n".join(f"{i}\t{str(s.get('text', '')).strip()}" for i, s in enumerate(batch))
    return [
        {"role": "system", "content": _RESEGMENT_SYSTEM},
        {"role": "user", "content": f"碎片列表（共 {len(batch)} 条，编号 0–{len(batch)-1}）：\n" + lines},
    ]


def _parse_reseg_groups(raw: str, n: int) -> list[list[int]]:
    """解析分组的编号数组输出（主格式 [[0,1],[2,3]]，兼容 {"ids":[...]} 或 {"groups":[...]}）。"""
    text = (raw or "").strip()
    if not text or n <= 0:
        return []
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
        data = data.get("groups") or data.get("result") or data.get("changes")
    if not isinstance(data, list):
        return []
    out: list[list[int]] = []
    for item in data:
        ids = item if isinstance(item, list) else (item.get("ids") if isinstance(item, dict) else None)
        if not isinstance(ids, list) or not ids:
            continue
        grp: list[int] = []
        ok = True
        for v in ids:
            try:
                iv = int(v)
            except (TypeError, ValueError):
                ok = False
                break
            if not (0 <= iv < n):
                ok = False
                break
            grp.append(iv)
        if ok:
            out.append(grp)
    return out


def _norm_text(text: str) -> str:
    """只保留文字与数字，用于校验 AI 没有增删事实。"""
    return re.sub(r"[\s\W_]+", "", text or "")


_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:]")
# 已经带句末标点的碎片就是一句完整的话，绝不能再和下一句合并。
_STRONG_END = re.compile(r"[。！？!?…]+$")


_SENTENCE_END = "。！？!?…"
_ANY_END = "，。！？；：、,.!?;:…"


def join_sentences(parts: list[str]) -> str:
    """按中文书写习惯拼接碎片成一句完整的话。

    - 转写阶段给每个碎片机械补了句号「。」：合并成一句时中间碎片的机械句号必须去掉换成逗号，
      否则会出现「就等一下。O我等他的画出来。」这种一句话里好几个句号的假合并；
    - 已有逗号/分号的碎片原样保留标点，无标点补「，」；
    - 末片保证以句末标点（。！？）收尾。
    """
    texts = [str(p or "").strip() for p in parts]
    texts = [t for t in texts if t]
    if not texts:
        return ""
    last = len(texts) - 1
    joined: list[str] = []
    for i, text in enumerate(texts):
        if i < last:
            if text[-1] == "。":
                text = text[:-1].rstrip() + "，"
            elif text[-1] in "、":
                text = text[:-1].rstrip() + "，"
            elif text[-1] in "，；：,;":
                text = text[:-1].rstrip() + "，"
            elif text[-1] not in _SENTENCE_END:
                text += "，"
        else:
            if text[-1] in "，、；：,;:":
                text = text[:-1].rstrip() + "。"
            elif text[-1] not in _SENTENCE_END:
                text += "。"
        joined.append(text)
    out = "".join(joined)
    # 清理衔接处可能出现的连续标点（如「，。」或「。，」）
    out = re.sub(r"[，、]\s*[。]", "。", out)
    out = re.sub(r"[。]\s*[，]", "。", out)
    out = re.sub(r"[，]{2,}", "，", out)
    return out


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
        # 注意：转写规则给每个碎片机械补了「。」，绝不能以句末句号作为切断信号，
        # 否则模型未合并时规则兜底也会一句都并不了（16 进 16 出）。只看真实停顿/跨度/说话人切换。
        close = (
            gap > _RULE_MAX_GAP_MS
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


def resegment_batch(
    batch: list[dict],
    model_key: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    start: int = 0,
) -> list[dict]:
    """整理单批断句（手动「AI 整理断句」与自动转写后合并共用同一引擎，保证效果一致）。

    返回本批整理后的句子列表（每项含 source_ids 原始碎片 id 列表与保留的 speaker）。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    if not batch:
        return []
    result: list[dict] = []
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
        response_format={"type": "json_object"},
        max_tokens=min(1024, max(200, len(batch) * 16)),
    ))
    parsed_groups = _parse_reseg_groups(raw, len(batch)) if raw else []
    groups = [{"ids": [batch[i]["id"] for i in grp]} for grp in parsed_groups]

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
        # 严格尊重模型的分组边界，不再程序自作主张向后吃碎片（那会把相邻组拉长串成一团）。
        # 拼接文字由 join_sentences 负责（去掉片尾机械句号换成逗号，末句补句号）。
        if first > cursor:
            for rg in _rule_groups(batch[cursor:first]):
                result.append(_merge_group(rg, ""))
        result.append(_merge_group(group, ""))
        cursor = first + len(group)
    if cursor < len(batch):
        result.extend(_rule_merge_run(batch[cursor:]))
    return result


def resegment(
    sentences: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    on_batch: Callable[[list[dict], int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    max_workers: int | None = None,
) -> list[dict]:
    """AI 断句整理：多批并发推理、按序拼接并回调预览，返回整份新句子列表。

    手动「AI 整理断句」与协作断句统一从这里走并发引擎：多个批次同时送进不同推理 worker，
    结果严格按原顺序拼接、on_batch(累计预览句, 已处理片段数) 按序回调，顺序与内容均不跳跃。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")

    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if len(items) <= 1:
        return sentences

    import llm_pool
    window = max(1, int(max_workers)) if max_workers else llm_pool.pool_size()
    # 并发模式用适中批大小（16 句），避免单批 60 句生成过慢拖累并行节奏
    batch_size = min(16, RESEGMENT_BATCH) if window > 1 else RESEGMENT_BATCH
    batches = [(off, items[off:off + batch_size]) for off in range(0, len(items), batch_size)]

    def _run_one(b: list[dict], st: int):
        return resegment_batch(b, key, should_stop=should_stop, on_status=None, start=st)

    result: list[dict] = []
    for start, batch, batch_out in _map_batches_ordered(batches, window, _run_one, should_stop):
        result.extend(batch_out)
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
    """纠错安全守卫：允许同音错字替换与小幅增删（如修叠词/漏字），拦截整句重写与大段删改。"""
    a = _norm_text(before)
    b = _norm_text(after)
    if not a or not b:
        return False
    if a == b:
        return len(_PUNCT_RE.findall(after)) >= len(_PUNCT_RE.findall(before)) and len(after) > 0
    fa = _FILLER_CHARS.findall(a)
    fb = _FILLER_CHARS.findall(b)
    if len(fa) >= 4 and len(fb) < len(fa) // 2:
        return False
    matcher = difflib.SequenceMatcher(None, a, b)
    len_diff = abs(len(a) - len(b))
    if len_diff > max(4, len(a) // 4):
        return False
    return matcher.ratio() >= 0.68


class _BatchParseError(Exception):
    pass


def _map_batches_ordered(
    batches: list[tuple[int, list[dict]]],
    window: int,
    fn: Callable[[list[dict], int], object],
    should_stop: Callable[[], bool] | None = None,
):
    """滚动窗口并发执行多批任务，但严格按批次顺序 yield (start, batch, result)。

    - fn 在各线程中调用 llm.complete（阻塞读子进程管道时释放 GIL，绑定不同推理子进程真并发）；
    - 消费端按批次序号 0,1,2… 顺序取结果，因此回调、预览拼接、断点游标永远连续不乱序；
    - 停止时未开始的 future 直接取消，已在跑的批次靠共同 should_stop 立即终止对应推理 worker。
    """
    from concurrent.futures import ThreadPoolExecutor

    if window <= 1 or len(batches) <= 1:
        for st, b in batches:
            if should_stop and should_stop():
                raise Cancelled()
            yield st, b, fn(b, st)
        return

    ex = ThreadPoolExecutor(max_workers=window)
    futs: dict[int, object] = {}
    sub = 0
    com = 0
    n = len(batches)
    try:
        while com < n:
            while sub < n and (sub - com) < window:
                st, b = batches[sub]
                futs[sub] = ex.submit(fn, b, st)
                sub += 1
            if should_stop and should_stop() and com not in futs:
                return
            res = futs[com].result()
            del futs[com]
            st, b = batches[com]
            com += 1
            yield st, b, res
            if should_stop and should_stop():
                return
    finally:
        for f in futs.values():
            try:
                f.cancel()
            except Exception:
                pass
        ex.shutdown(wait=False, cancel_futures=True)


def polish_batch(
    batch: list[dict],
    model_key: str | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_status: Callable[[str], None] | None = None,
    start: int = 0,
) -> list[dict]:
    """对单批句子跑一次 AI 纠错，返回本批建议列表（模型只给 old→new 局部替换）。

    手动 polish 循环与自动后处理的多批并发都调用它，保证引擎一致、支持并发。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    if not batch:
        return []
    if should_stop is not None and should_stop():
        raise Cancelled()
    if on_status:
        on_status(f"正在校对第 {start + 1}–{start + len(batch)} 句…")
    out_sugs: list[dict] = []
    raw = split_think(complete(
        key,
        _polish_messages(batch),
        should_stop,
        on_status=on_status,
        temperature=0.1,
        top_p=0.9,
        response_format={"type": "json_object"},
        max_tokens=min(1024, max(240, len(batch) * 64)),
    ))
    if not raw:
        return []
    # 短编号为主键，同时兼容模型偶发回传原 hex id
    known: dict[str, dict] = {str(i): s for i, s in enumerate(batch)}
    for s in batch:
        known[str(s["id"])] = s
    try:
        changes, flagged = _parse_polish_output(raw)
    except RuntimeError as e:
        failed_batches += 1
        last_error = str(e)
        logger.warning("纠错批次解析失败（%s）：%s", start, e)
        raise _BatchParseError(str(e))

    # 同一句可能有多处局部替换：基于原句累积替换后再统一过守卫，生成一条完整句子建议
    accumulated: dict[str, str] = {}
    touched_order: list[str] = []
    for ch in changes:
        sid = str(ch.get("id") or "").strip()
        original = known.get(sid)
        if original is None:
            continue
        sid = str(original["id"])  # 归一为原句 id
        before_base = str(original.get("text") or "")
        cur_text = accumulated.get(sid, before_base)
        old_s = ch.get("old")
        new_s = ch.get("new")
        if isinstance(old_s, str) and old_s and isinstance(new_s, str) and old_s != new_s:
            # 仅接受能在原句中精确定位的局部替换；找不到位置宁可不改
            if old_s not in cur_text:
                if old_s not in before_base:
                    continue
                cur_text = cur_text.replace(old_s, new_s, 1) if old_s in cur_text else cur_text
            else:
                cur_text = cur_text.replace(old_s, new_s, 1)
            if sid not in accumulated:
                touched_order.append(sid)
            accumulated[sid] = cur_text
        else:
            # 兼容模型仍返回整句 text 的情况
            after_full = str(ch.get("text") or "").strip()
            if after_full and after_full != cur_text:
                if sid not in accumulated:
                    touched_order.append(sid)
                accumulated[sid] = after_full

    batch_start_idx = len(out_sugs)
    for sid in touched_order:
        original = next((s for s in batch if str(s["id"]) == sid), None)
        if original is None:
            continue
        before = str(original.get("text") or "")
        after = accumulated[sid].strip()
        if after == before or not _safe_polish(before, after):
            continue
        out_sugs.append({
            "sentence_id": sid,
            "index": int(original.get("index", 0)),
            "before": before,
            "after": after,
            "kind": "change",
        })

    changed_ids = {s["sentence_id"] for s in out_sugs[batch_start_idx:]}
    for item in flagged:
        sid = str(item.get("id") or "").strip()
        original = known.get(sid)
        if original is None:
            continue
        sid = str(original["id"])
        if sid in changed_ids:
            continue
        before = str(original.get("text") or "")
        if not before.strip():
            continue
        out_sugs.append({
            "sentence_id": sid,
            "index": int(original.get("index", 0)),
            "before": before,
            "after": before,
            "kind": "flag",
            "reason": str(item.get("reason") or "").strip() or "AI 认为这句可能有听错但不确定，请人工核对",
        })
    return out_sugs


def polish(
    sentences: list[dict],
    model_key: str | None = None,
    on_status: Callable[[str], None] | None = None,
    on_batch: Callable[[list[dict], int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    start_index: int = 0,
    max_workers: int | None = None,
) -> list[dict]:
    """AI 语义纠错：多批并发推理、按序回调累计建议（不直接改正文）。

    默认并发度 = 推理池 worker 数（多个批次同时在不同子进程里推理，大幅缩短等待时间），
    但 `on_batch(累计建议, 已处理句数)` 严格按顺序递增回调，断点续跑进度不会跳号。
    支持 `start_index` 断点续跑、`max_workers` 覆盖并发窗口。
    """
    if not runtime_available():
        raise RuntimeError(RUNTIME_MISSING_MSG)
    key = model_key or DEFAULT_LLM_MODEL
    if key not in LLM_MODELS:
        raise ValueError(f"未知的 AI 模型：{key}")
    items = [s for s in sentences if str(s.get("text") or "").strip()]
    if not items:
        return []

    import llm_pool
    window = max(1, int(max_workers)) if max_workers else llm_pool.pool_size()
    batch_size = 10 if window > 1 else POLISH_BATCH  # 并发模式用均匀小批，结果更快一批批冒出来
    start_offset = max(0, min(int(start_index or 0), len(items)))
    batches = [
        (start_offset + off, items[start_offset + off:start_offset + off + batch_size])
        for off in range(0, len(items) - start_offset, batch_size)
    ]

    suggestions: list[dict] = []
    failed_batches = 0
    batch_count = 0
    last_error = ""

    def _run_one(b: list[dict], st: int):
        try:
            return polish_batch(b, key, should_stop=should_stop, on_status=None, start=st)
        except _BatchParseError as e:
            return e

    for start, batch, _res in _map_batches_ordered(batches, window, _run_one, should_stop):
        batch_count += 1
        if isinstance(_res, _BatchParseError):
            failed_batches += 1
            last_error = str(_res)
            logger.warning("纠错批次解析失败（%s）：%s", start, _res)
            batch_sugs = []
        else:
            batch_sugs = _res
        suggestions.extend(batch_sugs)
        if on_batch:
            on_batch(list(suggestions), min(start + len(batch), len(items)))

    if batch_count and failed_batches == batch_count:
        raise RuntimeError(last_error or "AI 纠错失败：模型输出无法解析")
    return suggestions


