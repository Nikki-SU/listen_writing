"""网络环境探测与下载源优先级。

为什么需要区分
==============
国内和国外网络下，同一批下载源的可用性和速度差异是数量级的（实测数据）：

    源                国内实测          说明
    --------------    --------------    ----------------------------
    ModelScope        4–10 MB/s        阿里，国内最快，境外也可用
    hf-mirror         0.09–0.27 MB/s   慢 30–100 倍，仅国内兜底
    huggingface.co    超时（15s+）      国内不可达
    GitHub release    超时（130s+）     国内不可达
    GitHub 加速站     大多已死（404/403）

所以在国内环境下：
- 必须 ModelScope 优先；
- huggingface.co 根本不该放进列表（每次都要等 15 秒超时）；
- 已死的 GitHub 加速站不该再试（南大 404、gh-proxy 403）。

在国外环境下：
- huggingface.co 是官方源，速度最好，应该优先；
- ModelScope 作为备用（阿里有海外节点，但不如官方快）；
- hf-mirror 是国内的镜像，国外用反而慢，应该去掉。

结论：不能一套顺序走天下，必须按网络环境切换。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request

# 环境判定结果缓存：探测一次要发网络请求，不能每次下载都探。
_CACHE_TTL = 600.0          # 10 分钟内不重复探测
_cache: dict = {"env": "", "at": 0.0, "detail": {}}
_lock = threading.Lock()

# 环境常量
ENV_CN = "cn"               # 国内网络
ENV_GLOBAL = "global"       # 国外网络
ENV_UNKNOWN = "unknown"     # 探测失败，按国内保守处理


def _probe(url: str, timeout: float = 4.0) -> float:
    """探测一个 URL，返回耗时秒数；失败返回 -1。"""
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "listen-writing"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(256)
        return time.monotonic() - t0
    except Exception:
        return -1.0


def detect(force: bool = False) -> str:
    """判定当前网络环境：cn / global / unknown。

    判据不用 IP 地理位置（要额外服务，还可能不准），而是直接测「谁能通」：
    - huggingface.co 通 → 国外网络（国内必然不通）
    - huggingface.co 不通但 ModelScope 通 → 国内网络
    - 都不通 → unknown，按国内保守处理（镜像优先，官方不进列表）

    这个判据比查 IP 更实用：它直接反映「哪条下载链路能用」。
    """
    with _lock:
        now = time.monotonic()
        if not force and _cache["env"] and now - _cache["at"] < _CACHE_TTL:
            return _cache["env"]

    hf = _probe("https://huggingface.co/api/models/Systran/faster-whisper-tiny", 4.0)
    ms = _probe("https://modelscope.cn/api/v1/models/Systran/faster-whisper-small", 4.0)
    mirror = _probe("https://hf-mirror.com/api/models/Systran/faster-whisper-small", 4.0)

    if hf >= 0:
        env = ENV_GLOBAL
    elif ms >= 0 or mirror >= 0:
        env = ENV_CN
    else:
        env = ENV_UNKNOWN

    detail = {"hf": round(hf, 2), "modelscope": round(ms, 2), "hf_mirror": round(mirror, 2)}
    with _lock:
        _cache.update({"env": env, "at": time.monotonic(), "detail": detail})
    print(f"[网络] 环境判定：{env}（HF={hf:.1f}s ModelScope={ms:.1f}s 镜像={mirror:.1f}s）",
          flush=True)
    return env


def env() -> str:
    return detect()


def detail() -> dict:
    detect()
    with _lock:
        return dict(_cache["detail"])


# ---------------------------------------------------------------------------
# 各环境的源顺序
# ---------------------------------------------------------------------------
#
# 原则（用户明确要求）：
#   国内 IP → 镜像优先，官方不放进列表（反正不通，只会白等超时）
#   国外 IP → 官网优先，镜像作兜底
#
# 注意：ModelScope 在两个环境都保留——阿里有海外节点，国外也能用，
# 而且它是 GGUF / Whisper 唯一有完整镜像的地方，去掉就没兜底了。

# HF 风格仓库（Whisper / LLM GGUF / BGE-M3）的源顺序
HF_SOURCES_CN = ["modelscope", "hf-mirror"]
HF_SOURCES_GLOBAL = ["huggingface", "modelscope"]

# 各源的 URL 模板（{repo} / {filename} 占位）
HF_BASE = {
    "modelscope": "https://modelscope.cn/models/{repo}/resolve/master/{filename}",
    "hf-mirror": "https://hf-mirror.com/{repo}/resolve/main/{filename}",
    "huggingface": "https://huggingface.co/{repo}/resolve/main/{filename}",
}

# GitHub release 的源顺序（SenseVoice 用）
# 国内实测：南大 404、gh-proxy 403、ghproxy.net 超时/极慢、官方超时，
# 只有华为云镜像能通（0.12MB/s）。所以国内只留华为云，别把死源放进去白等。
GITHUB_SOURCES_CN = ["huaweicloud"]
GITHUB_SOURCES_GLOBAL = ["github", "huaweicloud"]

GITHUB_BASE = {
    "huaweicloud": (
        "https://mirrors.huaweicloud.com/github-release/"
        "{owner}/{repo}/releases/download/{tag}/{filename}"
    ),
    "github": "https://github.com/{owner}/{repo}/releases/download/{tag}/{filename}",
}


def hf_source_order(include_modelscope: bool = True) -> list[str]:
    """当前环境下的 HF 源顺序。"""
    order = list(HF_SOURCES_GLOBAL if env() == ENV_GLOBAL else HF_SOURCES_CN)
    if not include_modelscope:
        order = [s for s in order if s != "modelscope"]
    return order


def github_source_order() -> list[str]:
    """当前环境下的 GitHub release 源顺序。"""
    return list(GITHUB_SOURCES_GLOBAL if env() == ENV_GLOBAL else GITHUB_SOURCES_CN)


def hf_url(source: str, repo: str, filename: str) -> str:
    return HF_BASE[source].format(repo=repo, filename=filename)


def github_url(source: str, owner: str, repo: str, tag: str, filename: str) -> str:
    return GITHUB_BASE[source].format(owner=owner, repo=repo, tag=tag, filename=filename)


def describe() -> dict:
    """给接口/日志用：当前环境与生效的源顺序。"""
    e = env()
    return {
        "env": e,
        "detail": detail(),
        "hf_order": hf_source_order(),
        "github_order": github_source_order(),
    }
