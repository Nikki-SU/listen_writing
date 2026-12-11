"""统一下载器：国内镜像优先 + 官方兜底 + 断点续传 + 大小/SHA256 双校验。

设计目标（用户明确要求）：
- 每个源文件都至少有一个国内可用源，官方只作最后兜底；
- 下载中断后再跑直接接着下，不从头来（HTTP Range + .part 文件）；
- 下载完必须同时匹配「精确字节数」和「SHA256」，不匹配就换源重下；
- 进度与取消通过回调暴露给上层（网页进度条 / 后端任务），黑窗口不再让用户干等。

本模块不 import llm / transcriber 等兄弟模块，避免循环依赖。
"""

import hashlib
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

MODELSCOPE = "https://modelscope.cn/models"
HF_MIRROR = "https://hf-mirror.com"
HF_OFFICIAL = "https://huggingface.co"

_DEAD_TTL_SEC = 180.0
_dead_hosts: dict[str, float] = {}


class Cancelled(Exception):
    """用户主动停止下载。

    这是全项目唯一的「取消」异常。llm.py 曾经自己定义过一个同名类，
    导致 main.py 只捕获 llm.Cancelled，从 fetch.py 抛出的取消被当成
    「下载失败」——用户点暂停，界面却显示错误。现在 llm.Cancelled 是
    本类的别名，两条路径捕获同一个类型，不再有特例。
    """
    """用户主动停止下载（已下载部分保留，下次可续传）。"""


def _host(url: str) -> str:
    return url.split("://", 1)[-1].split("/")[0]


def _alive(url: str) -> bool:
    return _dead_hosts.get(_host(url), 0) <= time.monotonic()


def _kill(url: str) -> None:
    _dead_hosts[_host(url)] = time.monotonic() + _DEAD_TTL_SEC


@dataclass
class RemoteFile:
    """一个可下载文件的完整描述。"""

    name: str                       # 中文名，用于状态提示
    repo: str                       # huggingface 风格 repo id
    filename: str                   # 仓库内文件名
    size: int                       # 精确字节数（必须来自官方/镜像 API）
    sha256: str = ""                # 精确 SHA256；为空则只校验大小
    dest: Path | None = None        # 目标路径；由调用方填
    extra_urls: list[str] = field(default_factory=list)  # 覆盖/补充下载源
    # 有些仓库只存在于 HuggingFace 生态（如 sherpa-onnx 作者的发布仓库），
    # ModelScope 上根本没有，留在列表里只会白试一轮 404。
    include_modelscope: bool = True


def model_urls(file: RemoteFile, include_modelscope: bool = True) -> list[str]:
    """构造有序下载源，顺序按当前网络环境决定（见 netenv.py）。

    国内：ModelScope → hf-mirror（官方不进列表——国内必然超时，白等 15 秒）
    国外：huggingface → ModelScope（官方最快；ModelScope 阿里海外节点可用作兜底）

    实测依据（2026-12-11，国内网络）：
        ModelScope   4–10 MB/s
        hf-mirror    0.09–0.27 MB/s（慢 30–100 倍）
        huggingface  超时 15s+
    """
    import netenv

    out: list[str] = []
    want_modelscope = include_modelscope and file.include_modelscope
    for source in netenv.hf_source_order(include_modelscope=want_modelscope):
        out.append(netenv.hf_url(source, file.repo, file.filename))
    out.extend(file.extra_urls)
    # 去重且保序
    seen: set[str] = set()
    unique = [u for u in out if not (u in seen or seen.add(u))]
    # 本进程内刚失败的源先跳过，避免每次都等满超时；TTL 后自动复活。
    live = [u for u in unique if _alive(u)]
    return live or unique


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _verify(part: Path, file: RemoteFile) -> None:
    got = part.stat().st_size if part.is_file() else 0
    if file.size and got != file.size:
        raise RuntimeError(f"文件大小不匹配：{got} / {file.size} 字节")
    if file.sha256:
        actual = sha256_of(part)
        if actual != file.sha256.lower():
            raise RuntimeError(f"SHA256 不匹配：{actual[:16]}… / {file.sha256[:16]}…")


def download_one(
    url: str,
    part: Path,
    file: RemoteFile,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """从单个 URL 断点续传到 part，完成后做大小+哈希双校验。

    中断时保留 .part 供下次续传；校验失败时删除 .part（坏数据不能续传）。
    """
    import socket

    offset = part.stat().st_size if part.is_file() else 0
    headers = {"User-Agent": "listen-writing"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    req = urllib.request.Request(url, headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = getattr(resp, "status", 200)
            content_range = resp.headers.get("Content-Range") or ""

            if status == 416 and offset:
                # 服务端认为区间超出范围：通常说明 part 已经完整，直接校验。
                _verify(part, file)
                return

            if status == 206 and "/" in content_range:
                total = int(content_range.rsplit("/", 1)[-1])
                mode = "ab"
            else:
                # 200（含 CDN 不认 Range）→ 从头写，避免把前半段重复追加。
                offset = 0
                total = int(resp.headers.get("Content-Length") or file.size)
                mode = "wb"

            done = offset
            last_t = last_b = None
            last_data_t = time.monotonic()
            speed = 0.0
            part.parent.mkdir(parents=True, exist_ok=True)
            with part.open(mode) as fh:
                while True:
                    if should_stop is not None and should_stop():
                        raise Cancelled()
                    try:
                        chunk = resp.read(262144)
                    except (socket.timeout, TimeoutError, ConnectionResetError):
                        raise RuntimeError("下载连接中断，可断点续传")
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    if now - last_data_t > 60:
                        raise RuntimeError("下载源 60 秒无数据，换源重试")
                    last_data_t = now
                    if last_t is None:
                        last_t, last_b = now, done
                    elif now - last_t >= 0.5:
                        speed = (done - last_b) / (now - last_t)
                        last_t, last_b = now, done
                        if on_progress:
                            on_progress(done, total or file.size, speed)
            if on_progress:
                on_progress(done, total or file.size, speed)
            if total and done < total:
                raise RuntimeError(f"下载中断：{done}/{total} 字节")
    except Cancelled:
        raise
    except urllib.error.HTTPError as e:
        if e.code == 416 and offset:
            _verify(part, file)
            return
        raise RuntimeError(f"HTTP {e.code}") from e

    _verify(part, file)


def fetch(
    file: RemoteFile,
    dest: Path | None = None,
    on_status: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Path:
    """确保 file 已下载到 dest（默认 file.dest）；已存在且校验通过则直接返回。

    依次尝试国内镜像与官方源，任一源成功即落盘；全部失败时抛最后一个错误。
    """
    dest = dest or file.dest
    if dest is None:
        raise ValueError("未指定下载目标路径")
    if dest.is_file() and (not file.size or dest.stat().st_size == file.size):
        if not file.sha256 or sha256_of(dest) == file.sha256.lower():
            return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last_error: Exception | None = None
    for url in model_urls(file):
        host = _host(url)
        if on_status:
            on_status(f"正在从 {host} 下载 {file.name}（约 {file.size / 1e6:.0f}MB，可断点续传）…")
        try:
            download_one(url, part, file, on_progress, should_stop)
            part.replace(dest)
            if on_status:
                on_status(f"{file.name} 已下载并校验通过")
            return dest
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - 换下一个源
            last_error = e
            _kill(url)
            # 校验失败说明数据坏了，必须删掉重下；网络中断则保留 .part 续传。
            if "不匹配" in str(e):
                part.unlink(missing_ok=True)
            if on_status:
                on_status(f"{host} 不可用（{e}），尝试下一个源…")
    raise RuntimeError(f"{file.name} 下载失败：{last_error}")
