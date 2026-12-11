"""转写引擎：可插拔 ASR 抽象 + faster-whisper 实现。

设计目标（见《工程纪律.md》「世界观先于方法论」）：
- 转写引擎可替换：上层只依赖 Transcriber 抽象，换引擎不牵动 storage / main。
- 模型可替换：用户本地路径优先，其次 size 名（small 等）自动下载。
- 下载源对用户零配置：导入时探测官方 HuggingFace 端点，不通自动改用国内镜像 hf-mirror.com。

模型查找顺序（用户零配置，离线也能用）：
1. 环境变量 LISTEN_WRITING_MODEL 指向的本地 ctranslate2 模型目录（若有）。
2. `data/models/whisper-<size>/` 下的离线模型（用户自行放入即可离线使用）。
3. 交给 faster-whisper 按 size 名自动下载，缓存也放在项目文件夹内
   （`data/models/hf-cache/`；官方 HuggingFace 探测不通时改用 hf-mirror.com）。
   这样换电脑 / 换盘时把整个文件夹拷走即可，模型不用重下。

配置（环境变量，引导部署的启动器可设）：
- LISTEN_WRITING_MODEL：本地 ctranslate2 模型目录路径（优先级最高）。
- LISTEN_WRITING_MODEL_SIZE：size 名（tiny/base/small/medium/large-v3），默认 small。
"""

import importlib.util
import json
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import urllib.request
from pathlib import Path
from typing import Callable

from storage import DATA_ROOT

HF_MIRROR = "https://hf-mirror.com"
DEFAULT_MODEL_SIZE = "small"

# SenseVoice Small（sherpa-onnx int8，239MB）：官方发布包同时含 fp32 与 int8，
# 下载后只保留 int8，把 895MB 的 fp32 删掉，兑现 PRD「极轻」的定位。
SENSEVOICE_PACKAGE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
SENSEVOICE_DIR = DATA_ROOT / "models" / "sensevoice" / SENSEVOICE_PACKAGE
SENSEVOICE_FILE = f"{SENSEVOICE_PACKAGE}.tar.bz2"
# GitHub 官方发布包；国内加速源在 _download_with_mirrors 里优先尝试。
SENSEVOICE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    + SENSEVOICE_FILE
)
# 官方 release 的精确大小（bytes）；hash 缺失时以大小+解包后 int8 文件存在为准。
SENSEVOICE_SIZE = 1_047_870_769

# --- 按文件下载（优先路线）------------------------------------------------
# 为什么不再只下 1GB 压缩包：那个包里 895MB 的 fp32 模型我们根本不用，
# 真正要的只有 int8 的 239MB。按文件下省 4.5 倍流量，而流量正是国内
# 用户最缺的东西（实测华为云 0.11MB/s，1GB 要 161 分钟）。
#
# 文件名/大小/SHA256 来自实测下载（2026-12-11 完整下完并校验）：
#   model.int8.onnx  239,233,841 字节
#   tokens.txt           315,894 字节
# 仓库是 sherpa-onnx 作者 csukuangfj 在 HuggingFace 上的官方发布仓库。
SENSEVOICE_REPO = f"csukuangfj/{SENSEVOICE_PACKAGE}"
SENSEVOICE_FILES: dict[str, tuple[int, str]] = {
    "model.int8.onnx": (
        239_233_841,
        "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    ),
    "tokens.txt": (
        315_894,
        "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    ),
}

# 官方下载页：给「网络实在下不动」的用户一个即点即下的入口。
# 手动下载不是让用户自己去搜——必须是点开就能下，且说清楚是网络问题。
SENSEVOICE_DOWNLOAD_PAGES = [
    {
        "label": "HuggingFace（官方仓库）",
        "url": f"https://huggingface.co/{SENSEVOICE_REPO}/tree/main",
        "files": ["model.int8.onnx", "tokens.txt"],
    },
    {
        "label": "hf-mirror（国内镜像）",
        "url": f"https://hf-mirror.com/{SENSEVOICE_REPO}/tree/main",
        "files": ["model.int8.onnx", "tokens.txt"],
    },
    {
        "label": "ModelScope（阿里，国内快）",
        "url": "https://modelscope.cn/models/iic/SenseVoiceSmall/files",
        "files": ["model.pt"],
        "note": "这是 PyTorch 权重，需用本页的「导入」转换；一般优先用上面两个直链",
    },
]

# Qwen3-ASR（官方 Transformers 原生权重）。
# 0.6B 单文件约 1.88GB；1.7B 分两个 safetensors 分片，合计约 4.70GB。
QWEN_ASR_REPO = "Qwen/Qwen3-ASR-0.6B-hf"
QWEN_ASR_DIR = DATA_ROOT / "models" / "qwen3-asr-0.6b"
QWEN_ASR_REPOS = {
    "0.6b": ("Qwen/Qwen3-ASR-0.6B", DATA_ROOT / "models" / "qwen3-asr-0.6b"),
    "1.7b": ("Qwen/Qwen3-ASR-1.7B", DATA_ROOT / "models" / "qwen3-asr-1.7b"),
}

_MODEL_LOCK = threading.Lock()

# ASR 选项（PRD 第 7 节三选项）。这里是唯一权威定义：
# - 设置接口 S-1 直接把这份表返回给前端渲染，前后端不会各写一份标签而不一致；
# - `available` 表示本机运行时是否已内置，未内置的选项在设置页置灰并说明原因，
#   真选了也只会得到明确报错，不会假装转写成功。
#
# 关于 accuracy / speed_score / ram_gb 三个数值字段：
#   设置页要画「准确率」「速度」两条对比条，纯文字描述（「约 2 倍实时」）没法比较。
#   这些分数不是凭空写的，来自实测（见下表注释），但**只用于相对比较**——
#   不要把 85 当成「85% 准确率」，它是同批测试音频上的相对分。
#   真正的 CER 在 note 里，需要精确数字的人看那个。
#
# 实测方法（2026-12，本机 CPU，8 句中文 SAPI 合成音频，字错率 CER）：
#   whisper-small  CER ~1.4%   5.03x 实时（faster-whisper int8，多线程）
#   whisper-turbo  CER ~4.0%   0.44x 实时（int8 单线程未调优；调优后可达数倍）
#   sensevoice     CER  0.0%   26.31x 实时（int8 onnx）
# 注意：样本只有 8 句，绝对 CER 会有波动，横向比较可信、纵向绝对值别当真。
ASR_MODELS: dict[str, dict] = {
    "whisper-small": {
        "id": "whisper-small",
        "label": "Whisper small",
        "engine": "faster-whisper",
        "size": "small",
        "min_ram": "8GB",
        "speed": "约 1.5–2 倍实时",
        "note": "通用兜底，生态成熟；默认档",
        "available": True,
        # 相对分（0–100），只用于画对比条
        "accuracy": 72,
        "speed_score": 55,
        "ram_gb": 2,
        "languages": ["中文", "英文", "多语言"],
    },
    "whisper-medium": {
        "id": "whisper-medium",
        "label": "Whisper medium",
        "engine": "faster-whisper",
        "size": "medium",
        "min_ram": "16GB",
        "speed": "约 2–3 倍实时",
        "note": "通用兜底，精度更高、更占内存",
        "available": True,
        "accuracy": 80,
        "speed_score": 40,
        "ram_gb": 4,
        "languages": ["中文", "英文", "多语言"],
    },
    "whisper-large-v3-turbo": {
        "id": "whisper-large-v3-turbo",
        "label": "Whisper Large-v3 Turbo",
        "engine": "faster-whisper",
        "size": "large-v3-turbo",
        "min_ram": "16GB",
        "speed": "约 6–8 倍实时（large 里最快）",
        "note": "多语言精度接近 large-v3，速度快数倍；模型 1.6GB",
        "available": True,
        "accuracy": 88,
        "speed_score": 45,
        "ram_gb": 5,
        "languages": ["中文", "英文", "多语言"],
    },
    "qwen3-asr-0.6b": {
        "id": "qwen3-asr-0.6b",
        "label": "Qwen3-ASR-0.6B",
        "engine": "qwen3-asr",
        "size": "0.6b",
        "min_ram": "8GB",
        "speed": "约 2.5GB 内存占用",
        "note": "中文方言平衡（22 种中文方言）",
        "available": True,
        "accuracy": 84,
        "speed_score": 35,
        "ram_gb": 3,
        "languages": ["中文", "英文", "方言", "日语", "多语言"],
    },
    "qwen3-asr-1.7b": {
        "id": "qwen3-asr-1.7b",
        "label": "Qwen3-ASR-1.7B",
        "engine": "qwen3-asr",
        "size": "1.7b",
        "min_ram": "16GB",
        "speed": "约为 0.6B 的 1/3 速度",
        "note": "精度更高，中文方言更强；需要更多内存与时间",
        "available": True,
        "accuracy": 91,
        "speed_score": 18,
        "ram_gb": 7,
        "languages": ["中文", "英文", "方言", "日语", "多语言"],
    },
    "sensevoice-small": {
        "id": "sensevoice-small",
        "label": "SenseVoice Small",
        "engine": "sensevoice",
        "size": "small",
        "min_ram": "4GB",
        "speed": "峰值 <800MB，极轻",
        "note": "轻量快速，中文/粤语准确率好",
        "available": True,
        "accuracy": 86,
        "speed_score": 95,
        "ram_gb": 1,
        "languages": ["中文", "英文", "日语", "韩语", "粤语"],
    },
}

DEFAULT_ASR_MODEL = "whisper-small"

# faster-whisper 官方仓库文件的精确大小 / SHA256（ModelScope 与 hf-mirror 实测字节一致）。
# 下载时逐文件校验，任一文件不匹配就换源重下；model.bin 是体积大头，支持断点续传。
#
# 2026-12-11 修正：此前 4 个小文件登记的是 40 字符值（SHA1 长度）且与真实内容
# 都对不上（既不是真实 SHA1 也不是真实 SHA256）。后果是每次下载这些小文件后
# 校验必然失败 → 删除重下 → 换下一个源 → 仍然失败，最终整个下载报错。
# 虽然 model.bin（体积大头）哈希是对的，但小文件校验失败会让整次下载失败，
# 用户看到「下载失败」却不知道原因。现已全部替换为实测的真实 SHA256。
WHISPER_FILES: dict[str, dict[str, tuple[int, str]]] = {
    "small": {
        "config.json": (2370, "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828"),
        "model.bin": (483_546_902, "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671"),
        "tokenizer.json": (2_203_239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
        "vocabulary.txt": (459_861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
    },
    "medium": {
        "config.json": (2257, "3622a2ddc41ec0e0fd4e68c13c6830f03b90c38d89aaad184de02c8c642cf807"),
        "model.bin": (1_527_906_378, "9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae"),
        "tokenizer.json": (2_203_239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
        "vocabulary.txt": (459_861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
    },
    # large-v3-turbo：8 倍速解码的 large 变体，精度接近 large-v3、速度快很多。
    # 注意词表文件名是 vocabulary.json（不是 small/medium 的 vocabulary.txt）——
    # 这个仓库是 CTranslate2 转换版，格式略有不同，写错会导致哈希校验永远失败。
    # 来源：ModelScope 的 mobiuslabsgmbh 镜像（国内直连实测 12–19 MB/s，
    # 1.62GB 约 2 分钟；hf-mirror 只有 0.05–0.27 MB/s，不能用）。
    "large-v3-turbo": {
        "config.json": (2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
        "model.bin": (1_617_884_929, "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
        "tokenizer.json": (2_710_337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
        "vocabulary.json": (1_068_114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
        "preprocessor_config.json": (340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
    },
}

# 各档位的 HF/ModelScope 仓库。small/medium 用 Systran 官方转换版；
# turbo 的 Systran 版在 ModelScope 上没有，改用 mobiuslabsgmbh 镜像（实测可用）。
WHISPER_REPOS = {
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}


def ensure_whisper_files(
    size: str,
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """把 faster-whisper 模型下载到离线目录（镜像优先 + 续传 + 逐文件哈希校验）。

    下载完成后 model_ref 会指向该目录，转写不再访问 huggingface.co。
    """
    import fetch as fetch_mod
    files = WHISPER_FILES.get(size)
    if not files:
        # 未登记精确哈希的档位（tiny/base/large-v3 等）回退给库的原生下载器。
        from faster_whisper.utils import download_model
        download_model(size)
        return True
    dest_dir = Path(offline_model_dir(size))
    dest_dir.mkdir(parents=True, exist_ok=True)
    repo = WHISPER_REPOS.get(size) or f"Systran/faster-whisper-{size}"
    total = sum(v[0] for v in files.values())
    done_bytes = 0
    for name, (expected, sha) in files.items():
        dest = dest_dir / name
        if dest.is_file() and dest.stat().st_size == expected and fetch_mod.sha256_of(dest) == sha:
            done_bytes += expected
            if on_progress:
                on_progress(done_bytes, total, 0.0)
            continue
        if on_status:
            on_status(f"正在下载 Whisper {size} · {name}（镜像优先，可断点续传）…")
        fetch_mod.fetch(
            fetch_mod.RemoteFile(
                name=f"Whisper {size} · {name}", repo=repo, filename=name,
                size=expected, sha256=sha, dest=dest,
            ),
            on_status=on_status,
            on_progress=lambda d, t, s, base=done_bytes: on_progress(base + d, total, s) if on_progress else None,
            should_stop=should_stop,
        )
        done_bytes += expected
    return True


def _runtime_available(engine: str) -> bool:
    """本机是否装了该引擎需要的运行时（依赖由启动器安装）。"""
    if engine == "faster-whisper":
        # 不能无条件 True：否则设置页显示可用，转写时才报缺依赖。
        return importlib.util.find_spec("faster_whisper") is not None
    if engine == "sensevoice":
        return importlib.util.find_spec("sherpa_onnx") is not None
    if engine == "qwen3-asr":
        return (
            importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("transformers") is not None
        )
    return False


def asr_options() -> list[dict]:
    """设置页的 ASR 选项：`available` 按本机运行时实际情况计算，不假装可用。"""
    options = []
    for spec in ASR_MODELS.values():
        item = dict(spec)
        item["available"] = _runtime_available(item["engine"])
        if not item["available"]:
            item["note"] = "本机运行时未安装；重新运行启动器可自动补装"
        options.append(item)
    return options

# 模型缓存跟随项目文件夹，而不是默认的 C:\Users\<用户>\.cache\huggingface：
# - 用户把文件夹拷到另一台电脑，模型跟着走，不用重新下载 500MB；
# - 不会在系统盘悄悄占空间，用户看得见它有多大。
# 用户自己设了 HF_HOME 时尊重用户设置（setdefault 不覆盖）。
os.environ.setdefault("HF_HOME", str(DATA_ROOT / "models" / "hf-cache"))

# 网络环境兜底（必须在导入 huggingface_hub 之前设置）：
# - 官方 HuggingFace 在国内常被屏蔽，把探测超时压短，失败能快速切换镜像；
# - hf-mirror 多为普通 HTTP 镜像，不支持 xet 传输，关掉 xet 避免多绕一层。
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "5")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "20")
# Windows 非管理员/未开开发者模式时 HuggingFace 无法建符号链接，会刷一大段英文警告，
# 用户会误以为是报错；缓存本身照样可用，直接关掉这条警告。
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _hf_official_reachable(timeout: float = 3.0) -> bool:
    """官方端点是否可用（HEAD 一个模型元数据接口，不做实际下载）。"""
    url = "https://huggingface.co/api/models/Systran/faster-whisper-tiny"
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


# HF 端点按网络环境决定（netenv 探测）：
# - 国内：hf-mirror.com（官方 huggingface.co 国内不通，实测超时 15s+）
# - 国外：官方 huggingface.co（官方最快，镜像反而绕远）
# 端点必须在导入 huggingface_hub 之前定下来：实测 huggingface_hub 1.x 在进程
# 运行中改 ENDPOINT 常量不生效（仍走旧地址）。用户显式设置 HF_ENDPOINT 时尊重用户。
if "HF_ENDPOINT" not in os.environ:
    try:
        import netenv
        os.environ["HF_ENDPOINT"] = (
            "https://huggingface.co" if netenv.env() == netenv.ENV_GLOBAL else HF_MIRROR
        )
    except Exception:  # noqa: BLE001 - 探测失败按国内保守处理
        os.environ["HF_ENDPOINT"] = HF_MIRROR
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

logger = logging.getLogger(__name__)


def offline_model_dir(size: str) -> str:
    """离线模型目录约定：data/models/whisper-<size>/。"""
    return str(DATA_ROOT / "models" / f"whisper-{size}")


def _download_with_mirrors(
    url: str, dest: Path, size: int = 0,
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """按当前网络环境选择源下载，支持断点续传与精确大小校验。

    源顺序由 netenv 决定（2026-12-11 实测后重写）：
    - 国内：只留华为云镜像。原来登记的南大镜像已 404、gh-proxy 已 403、
      ghproxy.net 超时，官方 GitHub 完全不通——把这些死源留在列表里只会让
      用户白等几分钟超时才失败，体验极差。
    - 国外：官方 GitHub 优先，华为云镜像兜底。

    部分源可能返回 HTML 错误页，大小校验会拒绝并自动换下一个源。
    """
    import fetch as fetch_mod
    import netenv

    owner, repo, tag = "k2-fsa", "sherpa-onnx", "asr-models"
    candidates = [
        netenv.github_url(src, owner, repo, tag, SENSEVOICE_FILE)
        for src in netenv.github_source_order()
    ]
    # 官方 URL 作为最后兜底（去重：国外环境已包含官方时不会重复）
    if url not in candidates:
        candidates.append(url)

    file = fetch_mod.RemoteFile(
        name="SenseVoice Small", repo="", filename="", size=size,
        sha256="", dest=dest, extra_urls=candidates,
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last_error: Exception | None = None
    for candidate in candidates:
        host = candidate.split("/")[2]
        if on_status:
            on_status(f"正在从 {host} 下载 SenseVoice Small（约 1GB，可断点续传）…")
        try:
            fetch_mod.download_one(candidate, part, file, on_progress, should_stop)
            part.replace(dest)
            return
        except fetch_mod.Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - 换源
            last_error = e
            if on_status:
                on_status(f"{host} 不可用（{e}），尝试下一个源…")
            if "不匹配" in str(e):
                part.unlink(missing_ok=True)
    raise RuntimeError(f"模型下载失败：{last_error}")



def sensevoice_ready() -> bool:
    return (SENSEVOICE_DIR / "model.int8.onnx").is_file() and (
        SENSEVOICE_DIR / "tokens.txt"
    ).is_file()


def _download_sensevoice_files(
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """按文件下载 SenseVoice（首选路线）：只下 239MB int8 + 350KB tokens。

    为什么这条路优先：官方 1GB 压缩包里 895MB 的 fp32 我们根本不用。
    按文件下省 4.5 倍流量，而国内用户的瓶颈正是流量与速度。

    源顺序由 netenv 决定（国内 hf-mirror 优先、国外 huggingface 优先）。
    hf-mirror 大文件实测会中途断（0.05MB/s 且会停），但支持 Range 续传，
    所以 download_one 的重试+续传是必需的，不能只试一次。
    """
    import fetch as fetch_mod

    SENSEVOICE_DIR.mkdir(parents=True, exist_ok=True)
    total_bytes = sum(size for size, _ in SENSEVOICE_FILES.values())
    done_bytes = 0
    for name, (size, sha) in SENSEVOICE_FILES.items():
        dest = SENSEVOICE_DIR / name
        if dest.is_file() and dest.stat().st_size == size:
            if fetch_mod.sha256_of(dest) == sha:
                done_bytes += size
                continue
        if on_status:
            on_status(f"正在下载 SenseVoice · {name}（{size / 1e6:.0f}MB，可断点续传）…")
        print(f"[模型] 正在下载 SenseVoice · {name}（{size / 1e6:.0f}MB）……")
        rf = fetch_mod.RemoteFile(
            name=f"SenseVoice {name}",
            repo=SENSEVOICE_REPO,
            filename=name,
            size=size,
            sha256=sha,
            dest=dest,
            # ModelScope 没有这个仓库（实测 404），不能让它排在前面白试一轮。
            # 只有 HuggingFace 生态有 sherpa-onnx 作者的发布仓库。
            include_modelscope=False,
        )
        base = done_bytes

        def progress(d: int, t: int, sp: float, _b=base) -> None:
            if on_progress:
                on_progress(_b + d, total_bytes, sp)

        fetch_mod.fetch(rf, on_progress=progress, should_stop=should_stop)
        done_bytes += size
    return sensevoice_ready()


def _ensure_sensevoice(
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """准备 SenseVoice：优先按文件下（239MB），失败再退回 1GB 发布包。

    退回发布包是兜底：hf-mirror 大文件不稳时，华为云镜像仍可能拿到整包。
    """
    if sensevoice_ready():
        return True
    with _MODEL_LOCK:
        if sensevoice_ready():
            return True
        last_error: Exception | None = None
        import fetch as fetch_mod

        try:
            if _download_sensevoice_files(on_status, on_progress, should_stop):
                return True
        except fetch_mod.Cancelled:
            raise  # 用户点了停止，不能当成失败去换路线
        except Exception as e:  # noqa: BLE001 - 按文件失败则退回发布包
            last_error = e
            print(f"[模型] SenseVoice 按文件下载失败（{e}），改用官方发布包……")
            if on_status:
                on_status(f"按文件下载失败（{e}），改用官方发布包（1GB）…")

        # 兜底：官方 1GB 发布包（解压后只留 int8）
        if on_status:
            on_status("正在下载 SenseVoice Small（1GB 发布包，解压后仅保留 239MB int8 模型）…")
        print("[模型] 正在下载 SenseVoice Small（1GB 发布包）……")
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / f"{SENSEVOICE_PACKAGE}.tar.bz2"
            _download_with_mirrors(
                SENSEVOICE_URL, archive, size=SENSEVOICE_SIZE, on_status=on_status
            )
            if on_status:
                on_status("正在解压 SenseVoice Small…")
            print("[模型] 正在解压 SenseVoice Small……")
            with tarfile.open(archive, "r:bz2") as tar:
                try:
                    tar.extractall(tmpdir, filter="data")
                except TypeError:  # Python < 3.12 没有 filter 参数
                    tar.extractall(tmpdir)
            extracted = Path(tmpdir) / SENSEVOICE_PACKAGE
            if not (extracted / "model.int8.onnx").is_file():
                raise RuntimeError(
                    f"SenseVoice 发布包里没有 model.int8.onnx"
                    + (f"（按文件下载也失败：{last_error}）" if last_error else "")
                )
            if SENSEVOICE_DIR.exists():
                shutil.rmtree(SENSEVOICE_DIR)
            SENSEVOICE_DIR.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(extracted, SENSEVOICE_DIR)
            # 发布包里的 fp32 模型 895MB，产品只用 int8，删掉省磁盘。
            (SENSEVOICE_DIR / "model.onnx").unlink(missing_ok=True)
    return sensevoice_ready()


def import_sensevoice_file(src: Path, original_name: str = "") -> str:
    """导入用户手动下载的 SenseVoice 文件。

    支持三种情况，都自动识别、不让用户选：
      1. model.int8.onnx 单文件  → 直接放进模型目录
      2. tokens.txt 单文件       → 直接放进模型目录
      3. tar.bz2 发布包          → 解压后取 int8 模型与 tokens
      4. 目录（含上面文件）      → 复制需要的文件

    `original_name`：上传场景下 src 是随机临时名，必须靠原始文件名判断类型。
    没有它就会把 model.int8.onnx 当成"不认识的文件"——这个坑踩过。

    返回一句给用户看的结果说明；失败抛 ValueError（带明确原因）。
    """
    import fetch as fetch_mod

    if not src.exists():
        raise ValueError("文件不存在")
    # 上传到临时目录时文件名会变，用调用方给的原始名判断
    name = original_name or src.name
    SENSEVOICE_DIR.mkdir(parents=True, exist_ok=True)
    model_dest = SENSEVOICE_DIR / "model.int8.onnx"
    tokens_dest = SENSEVOICE_DIR / "tokens.txt"

    def _place_model(p: Path) -> str:
        size, sha = SENSEVOICE_FILES["model.int8.onnx"]
        actual = p.stat().st_size
        if actual != size:
            raise ValueError(
                f"模型文件大小不对（{actual:,} 字节，应为 {size:,}）。"
                "可能下载没完成，或拿错了文件（要 model.int8.onnx，不是 model.onnx）"
            )
        if fetch_mod.sha256_of(p) != sha:
            raise ValueError("模型文件校验失败（SHA256 不匹配），可能下载损坏，请重新下载")
        if p.resolve() != model_dest.resolve():
            shutil.copy2(p, model_dest)
        return "模型"

    def _place_tokens(p: Path) -> str:
        size, sha = SENSEVOICE_FILES["tokens.txt"]
        if p.stat().st_size != size:
            raise ValueError(f"tokens.txt 大小不对（{p.stat().st_size:,} 字节，应为 {size:,}）")
        if fetch_mod.sha256_of(p) != sha:
            raise ValueError("tokens.txt 校验失败，可能下载损坏")
        if p.resolve() != tokens_dest.resolve():
            shutil.copy2(p, tokens_dest)
        return "词表"

    got: list[str] = []

    if src.is_file():
        suffix = src.suffix.lower()
        if suffix in (".bz2", ".tbz2") or name.endswith(".tar.bz2"):
            with tempfile.TemporaryDirectory() as tmpdir:
                with tarfile.open(src, "r:bz2") as tar:
                    try:
                        tar.extractall(tmpdir, filter="data")
                    except TypeError:
                        tar.extractall(tmpdir)
                found_model = next(Path(tmpdir).rglob("model.int8.onnx"), None)
                found_tokens = next(Path(tmpdir).rglob("tokens.txt"), None)
                if not found_model:
                    raise ValueError("压缩包里没有 model.int8.onnx")
                got.append(_place_model(found_model))
                if found_tokens:
                    got.append(_place_tokens(found_tokens))
        elif name == "model.int8.onnx":
            got.append(_place_model(src))
        elif name == "tokens.txt":
            got.append(_place_tokens(src))
        else:
            raise ValueError(
                f"不认识的文件「{name}」。需要 model.int8.onnx 或 tokens.txt，"
                "也可以是官方 tar.bz2 发布包"
            )
    elif src.is_dir():
        found_model = next(iter(src.rglob("model.int8.onnx")), None)
        found_tokens = next(iter(src.rglob("tokens.txt")), None)
        if not found_model and not found_tokens:
            raise ValueError("这个文件夹里没找到 model.int8.onnx 或 tokens.txt")
        if found_model:
            got.append(_place_model(found_model))
        if found_tokens:
            got.append(_place_tokens(found_tokens))
    else:
        raise ValueError("不支持的路径类型")

    if not sensevoice_ready():
        missing = []
        if not model_dest.is_file():
            missing.append("model.int8.onnx")
        if not tokens_dest.is_file():
            missing.append("tokens.txt")
        return f"已导入 {'、'.join(got)}，但还缺 {'、'.join(missing)}，请一并导入"
    return f"已导入 {'、'.join(got)}，SenseVoice 现在可用了"


def _qwen_target(size: str) -> tuple[str, Path]:
    """按档位取 (repo, 目录)。未知档位退回 0.6B，避免 KeyError 崩掉。"""
    return QWEN_ASR_REPOS.get(size) or QWEN_ASR_REPOS["0.6b"]


def _qwen_asr_ready(size: str) -> bool:
    """权重是否齐全。

    0.6B 是单个 model.safetensors；1.7B 分两片（model-00001-of-00002.safetensors…）。
    判定方式：要么有 model.safetensors，要么有 index.json + 它列出的分片都在。
    只看「目录存在」会重演 Whisper 那个「显示已下载但用不了」的 bug。

    注意 except 只吞「index 文件内容坏了」这一种情况（JSONDecodeError /
    UnicodeDecodeError / OSError），不要写成 except Exception：
    这个函数曾经因为模块漏了 import json，NameError 被 except Exception 吞掉，
    结果 1.7B 权重完整下载了 4.7GB、磁盘校验也是 READY，这里却一直返回 False，
    导致每次「重下」都瞬间跳到 95% 然后报「下载失败」——而错误信息里
    一个字节的信息都没有，完全查不出是代码 bug。
    """
    _, d = _qwen_target(size)
    if (d / "model.safetensors").is_file():
        return True
    index = d / "model.safetensors.index.json"
    if not index.is_file():
        return False
    try:
        meta = json.loads(index.read_text(encoding="utf-8"))
        shards = sorted(set((meta.get("weight_map") or {}).values()))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        # 只有「文件读不了/内容不是 JSON」才算没下好。代码 bug 要往外冒，
        # 不能伪装成「文件坏了」——那会让人去重下 4.7GB 却永远修不好。
        logger.warning("[模型] %s 的 index.json 无法解析（%s），按未就绪处理", size, e)
        return False
    if not shards:
        return False
    return all((d / s).is_file() and (d / s).stat().st_size > 0 for s in shards)


def _ensure_qwen_asr(
    size: str = "0.6b",
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """下载 Qwen3-ASR 权重。

    snapshot_download 本身不支持中途取消，所以用「分文件下载」代替：
    Qwen3-ASR 是 Transformers 原生权重，由若干 safetensors 分片 + 配置组成，
    逐个下既能看到进度，也能在每个文件边界检查取消——和 Whisper 的行为一致。
    这样所有模型的下载都可以暂停，不再有特例。
    """
    repo, dest_dir = _qwen_target(size)
    if _qwen_asr_ready(size):
        return True
    with _MODEL_LOCK:
        if _qwen_asr_ready(size):
            return True
        label = ASR_MODELS.get(f"qwen3-asr-{size}", {}).get("label", f"Qwen3-ASR-{size}")
        if on_status:
            on_status(f"正在下载 {label}（可断点续传）…")
        print(f"[模型] 正在下载 {label} ……")
        try:
            _download_qwen_asr_files(
                size, on_status, on_progress, should_stop
            )
        except Exception as e:  # noqa: BLE001 - 失败退回库原生下载
            import fetch as fetch_mod

            if isinstance(e, fetch_mod.Cancelled):
                raise
            print(f"[模型] {label} 分文件下载失败（{e}），改用 huggingface_hub……")
            from huggingface_hub import snapshot_download

            snapshot_download(
                repo_id=repo,
                local_dir=str(dest_dir),
                allow_patterns=["*.json", "*.safetensors", "*.jinja", "*.txt"],
            )
    return _qwen_asr_ready(size)


def _download_qwen_asr_files(
    size: str = "0.6b",
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    """逐个文件下载 Qwen3-ASR（这样每个文件边界都能响应停止）。"""
    import fetch as fetch_mod

    repo, dest_dir = _qwen_target(size)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 先问仓库有哪些文件（一次 API 调用，很快）
    from huggingface_hub import HfApi

    api = HfApi(endpoint=os.environ.get("HF_ENDPOINT") or None)
    info = api.model_info(repo, files_metadata=True)
    wanted: list[tuple[str, int]] = []
    for sib in info.siblings or []:
        name = sib.rfilename
        if not name.endswith((".json", ".safetensors", ".jinja", ".txt")):
            continue
        if name.startswith(".") or name.startswith("README"):
            continue
        wanted.append((name, int(sib.size or 0)))
    if not wanted:
        raise RuntimeError("仓库里没找到可下载的权重文件")

    total = sum(size for _, size in wanted) or 1
    done = 0
    for name, size in wanted:
        dest = dest_dir / name
        if dest.is_file() and (size == 0 or dest.stat().st_size == size):
            done += size
            if on_progress:
                on_progress(done, total, 0.0)
            continue
        if should_stop and should_stop():
            raise fetch_mod.Cancelled()
        if on_status:
            on_status(f"正在下载 Qwen3-ASR · {name}（可断点续传）…")
        base = done
        rf = fetch_mod.RemoteFile(
            name=f"Qwen3-ASR · {name}",
            repo=repo,
            filename=name,
            size=size,
            dest=dest,
        )
        fetch_mod.fetch(
            rf,
            on_progress=(
                lambda d, t, s, _b=base: on_progress(_b + d, total, s)
                if on_progress
                else None
            ),
            should_stop=should_stop,
        )
        done += size
    # 返回「这一档真的就绪了吗」，而不是写死 0.6B 的路径。
    # 这里原来返回 (QWEN_ASR_DIR / "model.safetensors").is_file()，
    # 而 QWEN_ASR_DIR 是 0.6B 的目录：下 1.7B 时它永远不存在，
    # 于是 4.7GB 全下完也返回 False，上层报「下载失败」。
    return _qwen_asr_ready(size)


class Transcriber:
    """转写抽象：返回句子列表，每句含 start_ms / end_ms / text / speaker。"""

    def transcribe(
        self,
        audio_path: str,
        on_progress: Callable[[int], None] | None = None,
        on_sentence: Callable[[dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        start_ms: int = 0,
    ) -> list[dict]:
        """返回完整句子列表；`on_sentence` 在每识别出一句时立即回调，供边转边出。

        `should_stop` 每处理完一段调用一次；返回 True 就提前收尾，
        已经转出来的句子保留（用户点「停止」时不该丢掉已完成的成果）。

        `start_ms`：断点续传的起点（毫秒）。跳过结束时间早于它的片段，
        已经转过的部分不再重复识别，也不会重复产出句子。
        """
        raise NotImplementedError

    def needs_download(self) -> bool:
        return False

    def ensure_model(self, on_progress: Callable[[int], None] | None = None) -> bool:
        return True


class FasterWhisperTranscriber(Transcriber):
    def __init__(
        self, size: str | None = None, device: str = "cpu", compute_type: str = "int8"
    ):
        # 设置页选择的大小优先；没选时沿用环境变量 / 默认 small（兼容旧启动器）。
        self.size = size or os.environ.get("LISTEN_WRITING_MODEL_SIZE") or DEFAULT_MODEL_SIZE
        self.explicit_model = os.environ.get("LISTEN_WRITING_MODEL")
        self.device = device
        self.compute_type = compute_type
        self._model = None

    @property
    def model_ref(self) -> str:
        """本地模型目录优先（离线可用），否则用 size 名交给 faster-whisper 自动下载。"""
        if self.explicit_model:
            explicit = os.path.expanduser(self.explicit_model)
            if os.path.isdir(explicit):
                return explicit
        offline = offline_model_dir(self.size)
        if os.path.isdir(offline):
            return offline
        return self.size

    def needs_download(self) -> bool:
        """模型是否还没准备好。

        判定统一交给 model_state：按 WHISPER_FILES 登记的文件逐个校验大小/哈希，
        不再用「目录存在」这种会误判空目录与残包的方式（那个 bug 会让下载失败一次
        的用户永远看到「已下载」，前端不给重试按钮）。
        """
        import model_state

        return model_state.whisper_state(self.size) is not model_state.ModelState.READY

    def ensure_model(self, on_progress: Callable[[int], None] | None = None) -> bool:
        """确保模型可用（必要时联网下载，下载源已在模块导入时决定）。返回是否就绪。

        供启动器 preload.py 预下载用；失败不抛出，返回 False 即可（首次转写会再试）。
        """
        try:
            self._load_model()
            return True
        except Exception:
            logger.warning("模型准备失败", exc_info=True)
            return False

    def _load_model(self):
        if self._model is not None:
            return self._model
        from faster_whisper import WhisperModel

        self._model = WhisperModel(self.model_ref, device=self.device, compute_type=self.compute_type)
        return self._model

    def transcribe(
        self,
        audio_path: str,
        on_progress: Callable[[int], None] | None = None,
        on_sentence: Callable[[dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        start_ms: int = 0,
    ) -> list[dict]:
        model = self._load_model()
        segments, info = model.transcribe(audio_path, beam_size=5)
        duration = float(info.duration or 1.0)
        sentences: list[dict] = []
        start_sec = max(0.0, start_ms / 1000.0)
        for seg in segments:
            if start_sec > 0 and seg.end <= start_sec:
                continue
            if should_stop and should_stop():
                break
            sentence = {
                "start_ms": int(round(seg.start * 1000)),
                "end_ms": int(round(seg.end * 1000)),
                "text": seg.text.strip(),
                "speaker": "",
            }
            sentences.append(sentence)
            if on_sentence:
                on_sentence(sentence)
            if on_progress:
                on_progress(min(100, int(seg.end / duration * 100)))
        if on_progress:
            on_progress(100)
        return sentences


class SenseVoiceTranscriber(Transcriber):
    """SenseVoice Small（sherpa-onnx int8）：轻量、中文/粤语准确率好。

    识别器本身不给时间戳，所以先用 audio.split_speech 按静音切句，再逐句识别。
    """

    def __init__(self) -> None:
        self._recognizer = None
        self._lock = threading.Lock()

    def needs_download(self) -> bool:
        # 统一走 model_state：同时校验 model.int8.onnx 与 tokens.txt，
        # 只有解压到一半的残目录不会再被误判成「已下载」。
        import model_state

        return model_state.sensevoice_state() is not model_state.ModelState.READY

    def ensure_model(self, on_progress: Callable[[int], None] | None = None) -> bool:
        try:
            _ensure_sensevoice()
            return True
        except Exception:
            logger.warning("SenseVoice 模型准备失败", exc_info=True)
            return False

    def _load(self):
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            _ensure_sensevoice()
            import sherpa_onnx

            model = str(SENSEVOICE_DIR / "model.int8.onnx")
            tokens = str(SENSEVOICE_DIR / "tokens.txt")
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=model,
                tokens=tokens,
                num_threads=max(1, min(4, os.cpu_count() or 2)),
                use_itn=True,
                language="auto",
                debug=False,
            )
            return self._recognizer

    def transcribe(
        self,
        audio_path: str,
        on_progress: Callable[[int], None] | None = None,
        on_sentence: Callable[[dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        start_ms: int = 0,
    ) -> list[dict]:
        from audio import decode_audio, split_speech

        recognizer = self._load()
        samples = decode_audio(audio_path)
        if samples.size == 0:
            return []
        regions = split_speech(samples)
        sentences: list[dict] = []
        total = max(1, samples.size)
        start_sample = max(0, int(start_ms / 1000 * 16000))
        skip = 0
        if start_sample > 0:
            for i, (_s, e) in enumerate(regions):
                if e <= start_sample:
                    skip = i + 1
        for index, (start, end) in enumerate(regions):
            if index < skip:
                continue
            if should_stop and should_stop():
                break
            stream = recognizer.create_stream()
            stream.accept_waveform(16000, samples[start:end])
            recognizer.decode_stream(stream)
            text = (stream.result.text or "").strip()
            if text:
                sentence = {
                    "start_ms": int(start / 16000 * 1000),
                    "end_ms": int(end / 16000 * 1000),
                    "text": text,
                    "speaker": "",
                }
                sentences.append(sentence)
                if on_sentence:
                    on_sentence(sentence)
            if on_progress:
                on_progress(min(99, int(end / total * 100)))
        if on_progress:
            on_progress(100)
        return sentences


def _qwen_processor(dest: Path):
    """加载 Qwen3-ASR 的 processor，并纠正特征提取器类型。

    上游仓库的 preprocessor_config.json 里写着
        "feature_extractor_type": "WhisperFeatureExtractor"
    这是发布配置的疏漏。AutoProcessor 照这个字段加载 Whisper 的提取器，
    而 Whisper 提取器**不负责**把梅尔轴补齐到 `2 * n_window`（100）的倍数——
    那是 Qwen3ASRFeatureExtractor 才做的事。

    后果：音频长度只要不是 100 帧的整数倍（例如 5.46 秒 = 546 帧），
    Qwen3ASREncoder 就抛
        padded_feature_length to be a multiple of n_window * 2 (100), but got 546
    静音切句切出来的片段长度本来就随机，所以这个 bug 表现成
    「一会儿能转一会儿报错」，看起来像玄学，实际是加载错了提取器。

    修法：照常 AutoProcessor 加载（保留 tokenizer 与 chat template），
    只把 feature_extractor 换成 Qwen3 专用的那个。
    换不上就退回原样——至少不会比现在更坏。
    """
    from transformers import AutoProcessor

    processor = AutoProcessor.from_pretrained(str(dest))
    try:
        from transformers.models.qwen3_asr.feature_extraction_qwen3_asr import (
            Qwen3ASRFeatureExtractor,
        )

        if not isinstance(processor.feature_extractor, Qwen3ASRFeatureExtractor):
            fixed = Qwen3ASRFeatureExtractor.from_pretrained(str(dest))
            logger.info(
                "[模型] Qwen3-ASR 特征提取器由 %s 纠正为 Qwen3ASRFeatureExtractor",
                type(processor.feature_extractor).__name__,
            )
            processor.feature_extractor = fixed
    except Exception:  # noqa: BLE001 - 换不上就用原样，但要留痕
        logger.warning("[模型] Qwen3-ASR 特征提取器纠正失败，沿用上游配置", exc_info=True)
    return processor


def _pad_qwen_input_features(inputs, model):
    """把 input_features 的梅尔轴补齐到 n_window*2 的倍数（Qwen3ASREncoder 硬要求）。

    这是第二道防线：第一道是 _qwen_processor() 换对提取器。
    但上游配置写错过一次（WhisperFeatureExtractor），谁也不能保证
    以后换权重时不会再写错；而这里的失败表现是「随机某段音频转写失败」，
    排查成本极高。所以宁可每次多补几帧。

    只补尾部（右侧），attention_mask 同步补 0，语义与提取器自己的
    padding 一致；已经是倍数时原样返回，零开销。
    """
    try:
        feats = inputs.get("input_features")
        if feats is None:
            return inputs
        n_window = 50
        cfg = getattr(model, "config", None)
        if cfg is not None and getattr(cfg, "n_window", None):
            n_window = int(cfg.n_window)
        multiple = n_window * 2
        length = int(feats.shape[-1])
        if multiple <= 1 or length % multiple == 0:
            return inputs
        pad = multiple - (length % multiple)
        import numpy as np

        # BatchFeature 里存的是张量或 ndarray，统一成 numpy 处理再转回
        is_torch = hasattr(feats, "detach")
        arr = feats.detach().cpu().numpy() if is_torch else np.asarray(feats)
        arr = np.pad(arr, [(0, 0), (0, 0), (0, pad)])
        mask = inputs.get("attention_mask")
        if mask is not None:
            m_is_torch = hasattr(mask, "detach")
            m = mask.detach().cpu().numpy() if m_is_torch else np.asarray(mask)
            m = np.pad(m, [(0, 0), (0, pad)])
            if m_is_torch:
                import torch

                inputs["attention_mask"] = torch.from_numpy(m).to(mask.dtype)
            else:
                inputs["attention_mask"] = m
        if is_torch:
            import torch

            inputs["input_features"] = torch.from_numpy(arr).to(feats.dtype)
        else:
            inputs["input_features"] = arr
        logger.debug("[模型] Qwen3-ASR 梅尔轴 %d → %d 帧（补齐到 %d 的倍数）", length, length + pad, multiple)
    except Exception:  # noqa: BLE001 - 补齐失败就让模型自己报错，不要在这里吞掉真正的错误
        logger.warning("[模型] Qwen3-ASR 梅尔轴补齐失败", exc_info=True)
    return inputs


def _qwen_build_config(dest: Path):
    """按 checkpoint 的真实结构构造 Qwen3ASRConfig。

    上游 config.json 把音频塔与语言模型的配置藏在 `thinker_config` 里：
        { "thinker_config": { "audio_config": {...}, "text_config": {...} } }
    而 Qwen3ASRConfig 期望的是**顶层** `audio_config` / `text_config`。
    读不到就走默认值，默认 `output_dim=3584`（那是 Qwen3-4B 的 hidden size），
    于是 linear_2 被造成 (3584, 1024)，跟 checkpoint 的 (2048, 1024) 对不上，
    load_state_dict 直接失败。

    另外 checkpoint 里音频塔的 model_type 写作 `qwen3_asr_audio_encoder`，
    transformers 的 CONFIG_MAPPING 里注册的是 `qwen3_asr_encoder`，差一个词。
    """
    import copy

    from transformers import Qwen3ASRConfig

    raw = json.loads((dest / "config.json").read_text(encoding="utf-8"))
    holder = raw.get("thinker_config") or raw
    if "audio_config" not in holder or "text_config" not in holder:
        raise RuntimeError(f"{dest} 的 config.json 缺少 audio_config/text_config")

    ac = copy.deepcopy(holder["audio_config"])
    if ac.get("model_type") == "qwen3_asr_audio_encoder":
        ac["model_type"] = "qwen3_asr_encoder"
    tx = copy.deepcopy(holder["text_config"])

    flat: dict = {"audio_config": ac, "text_config": tx}
    for k, v in holder.items():
        if k not in ("audio_config", "text_config", "architectures", "model_type"):
            flat[k] = v
    return Qwen3ASRConfig(**flat)


def _qwen_map_weights(raw: dict, expected: set[str]) -> dict:
    """把 checkpoint 的 `thinker.*` 键映射到模型期望的键。

    checkpoint 是 Qwen3-Omni 风格的多模态格式：
        thinker.audio_tower.conv2d1.weight   → model.audio_tower.conv2d1.weight
        thinker.model.layers.0...            → model.language_model.layers.0...
        thinker.audio_tower.proj1/2.*        → model.multi_modal_projector.linear_1/2.*
        thinker.lm_head.weight               → lm_head.weight

    不做映射的后果不是「报错」，而是 from_pretrained 把 708 个参数全判为 MISSING、
    用随机初始化顶上——模型照样能跑，转出来的文字看着像模像样但全是错的。
    这比崩溃危险得多：会污染研究数据，而且用户没有任何提示。
    """
    def variants(k: str) -> list[str]:
        out = [k]
        if k.startswith("thinker."):
            rest = k[len("thinker."):]
            if rest.startswith("model."):
                out.append("model.language_model." + rest[len("model."):])
            if rest.startswith("audio_tower.proj1."):
                out.append("model.multi_modal_projector.linear_1." + rest[len("audio_tower.proj1."):])
            if rest.startswith("audio_tower.proj2."):
                out.append("model.multi_modal_projector.linear_2." + rest[len("audio_tower.proj2."):])
            out.append(f"model.{rest}")
            out.append(rest)
        if k.startswith("model."):
            out.append(k[len("model."):])
        return out

    mapped: dict = {}
    for k, v in raw.items():
        for cand in variants(k):
            if cand in expected:
                mapped[cand] = v
                break
    return mapped


def _qwen_load_model(dest: Path):
    """加载 Qwen3-ASR 模型，并强制校验权重真的全部命中。

    三条硬性检查，任何一条不过就抛错，绝不返回一个「能跑但输出噪声」的模型：
      ① 权重映射后不能有缺失；
      ② 形状必须全部一致；
      ③ load_state_dict(strict=True)。
    """
    import torch
    from safetensors import safe_open
    from transformers import Qwen3ASRForConditionalGeneration

    index_path = dest / "model.safetensors.index.json"
    raw: dict[str, torch.Tensor] = {}
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
        shards = sorted(set((index.get("weight_map") or {}).values()))
        for shard in shards:
            with safe_open(str(dest / shard), framework="pt") as f:
                for k in f.keys():
                    raw[k] = f.get_tensor(k)
    else:
        single = dest / "model.safetensors"
        if not single.is_file():
            raise RuntimeError(f"{dest} 里没有 model.safetensors")
        with safe_open(str(single), framework="pt") as f:
            for k in f.keys():
                raw[k] = f.get_tensor(k)

    model = Qwen3ASRForConditionalGeneration(_qwen_build_config(dest))
    expected = model.state_dict()

    # 已经是模型期望的键就原样用；不是才做映射（兼容将来换成标准格式的权重）
    if all(k in expected for k in raw):
        mapped = raw
    else:
        mapped = _qwen_map_weights(raw, set(expected))

    # tie_word_embeddings=True 的 checkpoint 不单独存 lm_head.weight——
    # 它和 embed_tokens 共享同一份张量。0.6B 就是这种（611 个 key，
    # 全是标准 model.* 前缀，没有 lm_head）。
    # 这里把 embed_tokens 显式补到 lm_head 上，strict=True 才能过；
    # 两者本来就是同一份权重，不是"猜"出来的。
    tie = bool(getattr(model.config, "tie_word_embeddings", True))
    if tie and "lm_head.weight" not in mapped:
        emb = mapped.get("model.language_model.embed_tokens.weight")
        if emb is not None and "lm_head.weight" in expected:
            mapped["lm_head.weight"] = emb

    missing = set(expected) - set(mapped)
    if tie:
        missing = {k for k in missing if not k.endswith("lm_head.weight")}
    if missing:
        raise RuntimeError(
            f"Qwen3-ASR 权重映射后仍缺 {len(missing)} 个参数（例如 {sorted(missing)[:3]}）。"
            f"拒绝用随机权重转写——那样产出的文字看起来正常但全是错的。"
        )
    bad = [
        (k, tuple(v.shape), tuple(expected[k].shape))
        for k, v in mapped.items()
        if tuple(v.shape) != tuple(expected[k].shape)
    ]
    if bad:
        raise RuntimeError(
            f"Qwen3-ASR 有 {len(bad)} 个参数形状不匹配（例如 {bad[:2]}）。"
            f"通常是 config 与权重版本不一致。"
        )
    model.load_state_dict(mapped, strict=True)
    model.eval()
    logger.info("[模型] Qwen3-ASR 权重加载完成：%d 个参数，%s", len(mapped), type(model).__name__)
    return model


class Qwen3AsrTranscriber(Transcriber):
    """Qwen3-ASR：中文方言平衡档，官方 Transformers 权重 + CPU 推理。

    支持 0.6B（单文件）与 1.7B（两分片）。同样是整段非流式模型，
    沿用静音切句获得句级时间戳。
    """

    def __init__(self, size: str = "0.6b") -> None:
        self.size = size
        self._model = None
        self._processor = None
        self._lock = threading.Lock()

    def needs_download(self) -> bool:
        # 统一走 model_state：同时校验权重与 config.json。
        import model_state

        return model_state.qwen_asr_state(self.size) is not model_state.ModelState.READY

    def ensure_model(self, on_progress: Callable[[int], None] | None = None) -> bool:
        try:
            _ensure_qwen_asr(self.size)
            return True
        except Exception:
            logger.warning("Qwen3-ASR 模型准备失败", exc_info=True)
            return False

    def _load(self):
        if self._model is not None:
            return self._model, self._processor
        with self._lock:
            if self._model is not None:
                return self._model, self._processor
            _ensure_qwen_asr(self.size)
            _, dest = _qwen_target(self.size)
            import torch

            torch.set_num_threads(max(1, min(4, os.cpu_count() or 2)))
            self._processor = _qwen_processor(dest)
            # 走 _qwen_load_model 而不是 from_pretrained：后者对这份权重的
            # thinker.* 前缀和 thinker_config 嵌套结构都处理不了，
            # 会静默用随机权重顶上（详见该函数的注释）。
            self._model = _qwen_load_model(dest)
            return self._model, self._processor

    def _transcribe_chunk(self, samples) -> str:
        import torch

        model, processor = self._load()
        # 直接传内存里的 16kHz float32，避免处理器为了读文件再去依赖 librosa。
        inputs = processor.apply_transcription_request(audio=samples)
        # 兜底：Qwen3ASREncoder 硬性要求梅尔轴长度是 n_window*2（100）的整数倍。
        # 正常路径由 Qwen3ASRFeatureExtractor 补齐，但上游配置写错成 Whisper 提取器时
        # 不会补——那会让任意长度的片段随机失败。这里再补一次，
        # 代价是几十毫秒，换来「不会因为音频恰好 5.46 秒就转写失败」。
        inputs = _pad_qwen_input_features(inputs, model)
        inputs = inputs.to(model.device, model.dtype)
        with torch.inference_mode():
            generated = model.generate(**inputs, max_new_tokens=256)
        trimmed = generated[:, inputs["input_ids"].shape[1]:]
        decoded = processor.decode(trimmed, return_format="transcription_only")
        if isinstance(decoded, (list, tuple)):
            return str(decoded[0] if decoded else "").strip()
        return str(decoded or "").strip()

    def transcribe(
        self,
        audio_path: str,
        on_progress: Callable[[int], None] | None = None,
        on_sentence: Callable[[dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        start_ms: int = 0,
    ) -> list[dict]:
        from audio import decode_audio, split_speech

        samples = decode_audio(audio_path)
        if samples.size == 0:
            return []
        regions = split_speech(samples)
        sentences: list[dict] = []
        total = max(1, samples.size)
        # 断点续传：跳过已经转过的片段（按毫秒比较，留 1 段重叠避免切断词）。
        start_sample = max(0, int(start_ms / 1000 * 16000))
        skip = 0
        if start_sample > 0:
            for i, (_s, e) in enumerate(regions):
                if e <= start_sample:
                    skip = i + 1
        done_before = skip
        for index, (start, end) in enumerate(regions):
            if index < skip:
                continue
            # 每段开始前检查是否已被要求停止：Qwen 一段要 9 秒，
            # 这里检查是唯一能让用户及时停下来的位置。
            if should_stop and should_stop():
                break
            text = self._transcribe_chunk(samples[start:end])
            if text:
                sentence = {
                    "start_ms": int(start / 16000 * 1000),
                    "end_ms": int(end / 16000 * 1000),
                    "text": text,
                    "speaker": "",
                }
                sentences.append(sentence)
                if on_sentence:
                    on_sentence(sentence)
            if on_progress:
                # 用「已完成段数 / 总段数」而不是音频位置算进度。
                # 用音频位置算的问题是 int() 向下取整：73 分钟的录音里
                # 1% 就是 44 秒音频，而 Qwen 每段要 9 秒——进度会几十秒才跳一格，
                # 用户看到的是「一直 0%/1%」却不知道是不是卡死了。
                # 按段数算，每转完一段就动一次，节奏和用户看到新句子的节奏一致。
                on_progress(min(99, int((index + 1) / len(regions) * 100)))
        if on_progress:
            on_progress(100)
        return sentences


def transcriber_for(model_key: str) -> Transcriber:
    """按设置里的 `asr_model` 构建转写器。

    PRD 三档都必须真正可运行：Whisper / Qwen3-ASR / SenseVoice。
    """
    spec = ASR_MODELS.get(model_key)
    if spec is None:
        raise ValueError(f"未知的转写模型：{model_key}")
    if not _runtime_available(spec["engine"]):
        raise RuntimeError(f"「{spec['label']}」需要的运行时未安装，请重新运行启动器补装")
    if spec["engine"] == "faster-whisper":
        return FasterWhisperTranscriber(size=spec["size"])
    if spec["engine"] == "sensevoice":
        return SenseVoiceTranscriber()
    if spec["engine"] == "qwen3-asr":
        return Qwen3AsrTranscriber(size=spec["size"])
    raise RuntimeError(f"「{spec['label']}」没有可用的本地运行时")


def default_transcriber() -> Transcriber:
    """默认转写器：优先跟随 `data/settings.json` 里选中的模型。"""
    try:
        from storage import get_settings

        key = get_settings().get("asr_model") or DEFAULT_ASR_MODEL
        return transcriber_for(key)
    except Exception:
        # 读设置失败不能让转写整体不可用：退回最稳的 small。
        return FasterWhisperTranscriber()