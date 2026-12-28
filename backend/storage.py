"""存储层：人可读文本落盘（JSON / CSV / Markdown + 音频二进制目录）。

目录结构见 API_CONTRACT.md「数据目录结构」。
数据根目录默认 <项目根>/data，可用环境变量 LISTEN_WRITING_DATA 覆盖
（引导部署时前端经 File System Access API 写入的启动器会把它指向用户本地路径）。
"""

import csv
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

DATA_ROOT = Path(
    os.environ.get("LISTEN_WRITING_DATA", Path(__file__).resolve().parent.parent / "data")
)

SENTENCE_COLUMNS = ["id", "recording_id", "index", "text", "start_ms", "end_ms", "speaker"]

SETTINGS_PATH = DATA_ROOT / "settings.json"

# 按路径划分的进程内读写锁（见 _path_lock）。字典本身也要一把锁保护。
_path_locks: dict[str, threading.RLock] = {}
_path_locks_guard = threading.Lock()

# 默认设置：没有登录界面，昵称 + 设备码就是身份；模型选择在设置页随时可改。
DEFAULT_SETTINGS = {
    "identity": {"nick": "研究者", "device_code": ""},
    "asr_model": "whisper-small",
    "llm_model": "qwen3-4b",
    # 转写结果的用字风格：simplified（简体，默认）| traditional（保留繁体）。
    # ASR 有时输出繁体（Whisper 训练语料里繁体不少），中国大陆用户不需要；
    # 但也不能强制所有人，所以做成开关。转换只改文字，不动时间轴与发言人。
    "zh_style": "simplified",
    # 转写完成后是否自动执行 AI 合并断句、AI 纠错（在用户界面逐步展示结果并留独立版本）。
    "auto_resegment": True,
    "auto_polish": True,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def now_iso() -> str:
    """对外暴露的当前时间戳（ISO 8601 UTC），统一从 storage 取。"""
    return _now_iso()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def new_id() -> str:
    """对外暴露的短 id 生成（例如句子主键），统一从 storage 取，保证生成规则一致。"""
    return _new_id()


def _path_lock(path: Path) -> threading.RLock:
    """取某个文件路径的进程内锁（同路径共用一把，不同路径互不影响）。

    为什么必须有它：os.replace 在 Windows 上要求目标文件没有其他未关闭句柄。
    本进程里「转写线程写 recording.json」与「HTTP 线程轮询读 recording.json」
    会高频交错，光靠退避重试只能降低概率——实测读取 3.8 万次时，
    重试窗口仍会被下一轮读请求连续占满，写入持续失败。

    用一把按路径划分的锁把同一文件的读与写串行化，竞争从「文件系统层面」
    降到「进程内锁层面」：锁等待是微秒级，不会像重试那样被反复打断。
    不同录音/不同项目的文件用不同的锁，并发度不受影响。
    """
    key = str(path)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _path_locks[key] = lock
        return lock


def _atomic_write_text(path: Path, text: str) -> None:
    """先写同目录临时文件，再原子替换。

    前端在上传后立刻轮询录制详情，而转写线程同时在改写 recording.json；
    直接覆盖写会让并发读读到空文件或半截 JSON（曾导致详情请求断连）。

    替换本身走 _replace_with_retry（同路径锁 + 退避重试），
    原因见那个函数的注释：Windows 的 os.replace 在目标被占用时会抛 WinError 5。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        _replace_with_retry(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            # 临时文件删不掉不该盖住真正的错误
            pass


def _write_json(path: Path, data: dict) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    # 与写入共用同一把路径锁：Windows 上「读」会持有目标文件的句柄，
    # 让并发的 os.replace 拿到 WinError 5。读加锁是这条竞态的另一半。
    with _path_lock(path):
        return json.loads(path.read_text(encoding="utf-8"))


# ---------- 项目 ----------


def projects_dir() -> Path:
    return DATA_ROOT / "projects"


def project_dir(project_id: str) -> Path:
    return projects_dir() / project_id


def coding_path(project_id: str) -> Path:
    return project_dir(project_id) / "coding.json"


def load_coding_store(project_id: str) -> dict | None:
    """本机编码库（码本 + 编码 + 案例属性）落盘位置。

    和 sentences.csv 一样属于项目数据：换浏览器 / 清缓存不会丢，
    但只在本人机器上，不进入群组。
    """
    return _read_json(coding_path(project_id))


def save_coding_store(project_id: str, store: dict) -> dict:
    _write_json(coding_path(project_id), store)
    return store


def create_project(name: str, description: str = "") -> dict:
    project = {
        "id": _new_id(),
        "name": name,
        "description": description or "",
        "created_at": _now_iso(),
    }
    _write_json(project_dir(project["id"]) / "project.json", project)
    return project


def list_projects() -> list[dict]:
    root = projects_dir()
    if not root.exists():
        return []
    projects = []
    for d in root.iterdir():
        if d.is_dir():
            p = _read_json(d / "project.json")
            if p:
                projects.append(p)
    projects.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    return projects


def get_project(project_id: str) -> dict | None:
    return _read_json(project_dir(project_id) / "project.json")


def delete_project(project_id: str) -> bool:
    """删除整个项目目录（含所有录音、音频、转写与版本）。"""
    d = project_dir(project_id)
    if not d.is_dir():
        return False
    shutil.rmtree(d)
    return True


# ---------- 录音 ----------


def recordings_dir(project_id: str) -> Path:
    return project_dir(project_id) / "recordings"


def recording_dir(project_id: str, recording_id: str) -> Path:
    return recordings_dir(project_id) / recording_id


def create_recording(project_id: str, name: str, fmt: str) -> dict:
    recording = {
        "id": _new_id(),
        "project_id": project_id,
        "name": name,
        "audio_path": "",  # 保存音频后回填
        "format": fmt,
        "duration_sec": 0.0,
        "created_at": _now_iso(),
        # 最后内容修改时间：仅写操作刷新，查看（GET）不动；列表据此排序（微信式）。
        "updated_at": _now_iso(),
        "transcribe": {"status": "pending", "progress": 0, "error": ""},
    }
    _write_json(recording_dir(project_id, recording["id"]) / "recording.json", recording)
    return recording


def save_audio(project_id: str, recording_id: str, fmt: str, data: bytes) -> str:
    ext = fmt.lower()
    audio_path = recording_dir(project_id, recording_id) / f"audio.{ext}"
    audio_path.write_bytes(data)
    return str(audio_path)


def get_recording(project_id: str, recording_id: str) -> dict | None:
    return _read_json(recording_dir(project_id, recording_id) / "recording.json")


def list_recordings(project_id: str) -> list[dict]:
    """列出项目下全部录音（按创建倒序），仅元数据、不含句子全文。"""
    root = recordings_dir(project_id)
    if not root.exists():
        return []
    recordings = []
    for d in root.iterdir():
        if d.is_dir():
            r = _read_json(d / "recording.json")
            if r:
                recordings.append(r)
    # 按最后内容修改倒序（查看不计入）；老数据无该字段时回退 created_at。
    recordings.sort(key=lambda r: r.get("updated_at") or r.get("created_at", ""), reverse=True)
    return recordings


def delete_recording(project_id: str, recording_id: str) -> bool:
    """删除一条录音及其音频、句子、版本、脱敏标记（整目录删除）。"""
    d = recording_dir(project_id, recording_id)
    if not d.is_dir():
        return False
    shutil.rmtree(d)
    return True


def update_recording(project_id: str, recording_id: str, **fields) -> dict | None:
    recording = get_recording(project_id, recording_id)
    if recording is None:
        return None
    recording.update(fields)
    # 任何写操作都刷新“最后修改时间”；查看路径不经过这里，所以查看不算修改。
    recording["updated_at"] = _now_iso()
    _write_json(recording_dir(project_id, recording_id) / "recording.json", recording)
    return recording


def set_transcribe(
    project_id: str, recording_id: str, status: str, progress: int,
    error: str = "", message: str = "",
) -> None:
    """写转写状态。`message` 是给用户看的阶段说明（加载模型 / 解码 / 已出 N 句）。"""
    update_recording(
        project_id, recording_id,
        transcribe={"status": status, "progress": progress, "error": error, "message": message, "updated_at": now_iso()},
    )


# ---------- 句子（CSV） ----------


def _sentences_path(project_id: str, recording_id: str) -> Path:
    return recording_dir(project_id, recording_id) / "sentences.csv"


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """把 tmp 原子替换成 path，带同路径锁与退避重试。

    这是全项目**唯一**允许做 os.replace 的地方。之前 save_sentences 自己写了
    一份不带锁、不带重试的 os.replace，于是「边转边出」时崩得比 recording.json 更惨：
    转写线程每攒几句就 save_sentences，同时前端在轮询录音详情读 sentences.csv，
    一撞就是 PermissionError。而 _run_transcribe 的 except Exception 把它吞成
    「转写失败」，用户看到的是进度在走、句子永远是 0 句。

    实测：save_sentences 并发 5 秒抛 590 次 WinError 5。
    抽成一个函数，避免下次又有人漏掉锁。
    """
    lock = _path_lock(path)
    delay = 0.004
    last: PermissionError | None = None
    for attempt in range(12):
        try:
            with lock:
                os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            if attempt == 11:
                break
            time.sleep(delay)
            delay = min(delay * 1.7, 0.12)
    raise PermissionError(
        f"写入 {path.name} 失败：文件被其他程序或线程占用，重试 12 次仍无法替换。"
        f"这通常是杀毒软件正在扫描该文件，或同一份数据被两个窗口同时打开。"
        f"（原始错误：{last}）"
    ) from last


def save_sentences(project_id: str, recording_id: str, sentences: list[dict]) -> None:
    path = _sentences_path(project_id, recording_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=SENTENCE_COLUMNS)
            writer.writeheader()
            for s in sentences:
                writer.writerow({c: s.get(c, "") for c in SENTENCE_COLUMNS})
        _replace_with_retry(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def load_sentences(project_id: str, recording_id: str) -> list[dict]:
    path = _sentences_path(project_id, recording_id)
    if not path.exists():
        return []
    # 与 save_sentences 共用同一把路径锁：Windows 上「读」持有句柄期间，
    # 并发的 os.replace 会拿到 WinError 5。只给写加锁是不够的——读这边
    # 每秒几十次，足以让写的重试窗口全被占满（实测 5 秒仍失败 6 次）。
    with _path_lock(path):
        with path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            sentences = []
            for row in reader:
                sentences.append({
                    "id": row["id"],
                    "recording_id": row["recording_id"],
                    "index": int(row["index"]),
                    "text": row["text"],
                    "start_ms": int(row["start_ms"]),
                    "end_ms": int(row["end_ms"]),
                    "speaker": row["speaker"],
                })
    # 一次性修复：旧版逐字稿导入把「姓名(时:分:秒):」按折行劈开过，
    # 留下 speaker 带未闭合括号、或正文以 "02):" 开头的怪句。
    # 读到就就地修好并写回，用户不必重新导入。只在确实有病句时才写盘。
    try:
        import transcript_parse
        repaired, changed = transcript_parse.repair_broken_sentences(sentences)
        if changed:
            for i, s in enumerate(repaired):
                s["index"] = i
            save_sentences(project_id, recording_id, repaired)
            return repaired
    except Exception:  # noqa: BLE001 - 修复失败不影响正常读取
        pass
    return sentences


# ---------- 设置（身份 / 模型选择） ----------


def get_settings() -> dict:
    """读取设置；首次调用时生成设备码并落盘，保证同一台设备始终是同一个身份。"""
    settings = _read_json(SETTINGS_PATH)
    if settings is None:
        # 全新安装：这里必须把 DEFAULT_SETTINGS 的每个键都写进去。
        # 之前手写字典漏了 zh_style，导致新用户拿到 None（前端只能自己兜底），
        # 而老用户走下面的 setdefault 分支反而是对的——两条路径行为不一致。
        # 现在改成从 DEFAULT_SETTINGS 展开，加新字段不会再漏。
        settings = {**DEFAULT_SETTINGS}
        settings["identity"] = {
            "nick": DEFAULT_SETTINGS["identity"]["nick"],
            "device_code": _new_id(),
        }
        _write_json(SETTINGS_PATH, settings)
        return settings
    # 兼容旧文件：缺字段时补默认值，不覆盖用户已设置的内容
    identity = settings.setdefault("identity", {})
    identity.setdefault("nick", DEFAULT_SETTINGS["identity"]["nick"])
    if not identity.get("device_code"):
        identity["device_code"] = _new_id()
        _write_json(SETTINGS_PATH, settings)
    settings.setdefault("asr_model", DEFAULT_SETTINGS["asr_model"])
    settings.setdefault("llm_model", DEFAULT_SETTINGS["llm_model"])
    # 老用户的 settings.json 里没有这个字段：补默认简体，不覆盖已设置的值。
    settings.setdefault("zh_style", DEFAULT_SETTINGS["zh_style"])
    settings.setdefault("auto_resegment", DEFAULT_SETTINGS["auto_resegment"])
    settings.setdefault("auto_polish", DEFAULT_SETTINGS["auto_polish"])
    return settings


def update_settings(fields: dict) -> dict:
    settings = get_settings()
    identity = fields.get("identity")
    if isinstance(identity, dict):
        if "nick" in identity and str(identity["nick"]).strip():
            settings["identity"]["nick"] = str(identity["nick"]).strip()
        if "device_code" in identity and str(identity["device_code"]).strip():
            settings["identity"]["device_code"] = str(identity["device_code"]).strip()
    for key in ("asr_model", "llm_model", "zh_style"):
        if fields.get(key):
            settings[key] = str(fields[key])
    for bkey in ("auto_resegment", "auto_polish"):
        if bkey in fields and isinstance(fields[bkey], bool):
            settings[bkey] = fields[bkey]
    _write_json(SETTINGS_PATH, settings)
    return settings


# ---------- 脱敏 ----------

# 建议起点标签（PRD 第 10 节）：可编辑的预设，不是不可变清单。
# 课题模板落在项目下，录音里的标记快照类别名与占位符，模板后续改名不影响历史版本。
# 脱敏是以「自然通顺的模糊说法」替换敏感原文（如「特朗普」→「美国某政治人物」），
# 不是插入 [人名] 之类机械方括号标签；这里给出各类别的默认模糊代称，可按项目自定义。
DEFAULT_REDACTION_CATEGORIES = [
    {"id": "person", "name": "人名", "color": "#e5484d", "placeholder": "某人", "enabled": True},
    {"id": "place", "name": "地点/机构", "color": "#f76808", "placeholder": "某地", "enabled": True},
    {"id": "date_contact", "name": "日期/联系方式", "color": "#1f6feb", "placeholder": "某时间或联系方式", "enabled": True},
    {"id": "job", "name": "职业/身份", "color": "#7c3aed", "placeholder": "某职业身份", "enabled": True},
    {"id": "politics", "name": "政治黑话", "color": "#991b1b", "placeholder": "某敏感指代", "enabled": True},
]

# 旧版方括号占位符 → 自然模糊代称，保证历史标记与历史版本导出也不再出现机械标签。
LEGACY_PLACEHOLDER_MAP = {
    "[人名]": "某人",
    "[地点/机构]": "某地",
    "[日期/联系方式]": "某时间或联系方式",
    "[职业/身份]": "某职业身份",
    "[政治黑话]": "某敏感指代",
}


def normalize_replacement(value_or_mark) -> str:
    """把旧方括号占位符统一转成自然模糊代称（读时归一，不改历史快照）。"""
    raw = value_or_mark
    if isinstance(raw, dict):
        raw = raw.get("placeholder") or ""
    text = str(raw or "")
    return LEGACY_PLACEHOLDER_MAP.get(text, text if text else "某处内容")


def redaction_template_path(project_id: str) -> Path:
    return project_dir(project_id) / "redaction.json"


def get_redaction_categories(project_id: str) -> list[dict]:
    """项目级类别模板；首次访问写入默认模糊代称。

    老项目兼容：① 内置新增类别（如「政治黑话」）用 seeded_defaults 自动补齐一次，
    用户之后手动删除/改名/停用不会被反复写回；② 旧版 [人名] 类方括号占位符自动升级为模糊代称。
    """
    data = _read_json(redaction_template_path(project_id))
    if data and isinstance(data.get("categories"), list) and data["categories"]:
        categories = list(data["categories"])
        seeded = set(data.get("seeded_defaults") or [])
        present_ids = {str(c.get("id")) for c in categories}
        added = []
        upgraded = False
        for default in DEFAULT_REDACTION_CATEGORIES:
            cid = str(default["id"])
            if cid not in present_ids and cid not in seeded:
                added.append(dict(default))
                seeded.add(cid)
            elif cid in present_ids:
                seeded.add(cid)
                for c in categories:
                    if str(c.get("id")) == cid and c.get("placeholder") in LEGACY_PLACEHOLDER_MAP:
                        c["placeholder"] = LEGACY_PLACEHOLDER_MAP[c["placeholder"]]
                        upgraded = True
        if added or upgraded:
            _write_json(redaction_template_path(project_id), {
                "categories": categories + added,
                "seeded_defaults": sorted(seeded),
            })
        return categories + added
    categories = [dict(c) for c in DEFAULT_REDACTION_CATEGORIES]
    _write_json(redaction_template_path(project_id), {
        "categories": categories,
        "seeded_defaults": sorted(str(c["id"]) for c in DEFAULT_REDACTION_CATEGORIES),
    })
    return categories


def save_redaction_categories(project_id: str, categories: list[dict]) -> list[dict]:
    # 用户显式保存类别列表即确认当前内置模板：把全部内置 id 记入 seeded_defaults，
    # 用户删掉或没启用的内置类以后不会被 get 自动补回。
    _write_json(redaction_template_path(project_id), {
        "categories": categories,
        "seeded_defaults": sorted(str(c["id"]) for c in DEFAULT_REDACTION_CATEGORIES),
    })
    return categories


def redactions_path(project_id: str, recording_id: str) -> Path:
    return recording_dir(project_id, recording_id) / "redactions.json"


def get_redactions(project_id: str, recording_id: str) -> list[dict]:
    data = _read_json(redactions_path(project_id, recording_id))
    if not data or not isinstance(data.get("marks"), list):
        return []
    # 历史标记里的 [人名] 类旧占位符在读时归一为自然模糊代称，导出与界面呈现一致。
    return [
        {**m, "placeholder": normalize_replacement(m)} if isinstance(m, dict) else m
        for m in data["marks"]
    ]


def save_redactions(project_id: str, recording_id: str, marks: list[dict]) -> list[dict]:
    _write_json(redactions_path(project_id, recording_id), {"marks": marks})
    return marks


# ---------- 版本（阶段.阶段内序号） ----------


def versions_dir(project_id: str, recording_id: str) -> Path:
    return recording_dir(project_id, recording_id) / "versions"


def version_path(project_id: str, recording_id: str, stage: int, seq: int) -> Path:
    return versions_dir(project_id, recording_id) / f"{stage}.{seq}.json"


def list_versions(project_id: str, recording_id: str) -> list[dict]:
    root = versions_dir(project_id, recording_id)
    if not root.exists():
        return []
    versions = []
    for f in root.glob("*.json"):
        v = _read_json(f)
        if v:
            versions.append(v)
    versions.sort(key=lambda v: (v.get("stage", 0), v.get("seq", 0)))
    return versions


def get_version(project_id: str, recording_id: str, stage: int, seq: int) -> dict | None:
    return _read_json(version_path(project_id, recording_id, stage, seq))


def ensure_current_version(project_id: str, recording_id: str) -> dict | None:
    """兼容旧数据：录音没有 version 字段时，从已有版本文件中推导并回填。"""
    recording = get_recording(project_id, recording_id)
    if recording is None:
        return None
    current = recording.get("version")
    if current and current.get("current"):
        return current
    versions = list_versions(project_id, recording_id)
    if not versions:
        return None
    last = versions[-1]
    current = {
        "stage": last.get("stage", 0),
        "seq": last.get("seq", 1),
        "current": last.get("version", f"{last.get('stage', 0)}.{last.get('seq', 1)}"),
    }
    update_recording(project_id, recording_id, version=current)
    return current


def commit_version(
    project_id: str,
    recording_id: str,
    sentences: list[dict],
    diff: list[dict],
    message: str,
    author_nick: str = "",
    advance_stage: bool = False,
    advance_to: int | None = None,
    redactions: list[dict] | None = None,
) -> dict:
    """提交一次改动，产生新版本号。

    - 阶段内序号 +1；`advance_stage=True` 时阶段 +1、序号归 1（如 0→1 润色、1→2 脱敏）。
    - `advance_to` 允许跨阶段推进（用户未先润色就直接脱敏时，0→2）。
    - 版本 JSON 同时保存完整句子快照、脱敏标记与本次 diff：任意两版之间可复刻。
    """
    recording = get_recording(project_id, recording_id)
    current = (recording or {}).get("version") or ensure_current_version(project_id, recording_id)
    if not current:
        current = {"stage": 0, "seq": 0}
    if advance_to is not None and advance_to > current["stage"]:
        stage, seq = advance_to, 1
    elif advance_stage:
        stage, seq = current["stage"] + 1, 1
    else:
        stage, seq = current["stage"], current["seq"] + 1
    version = {
        "recording_id": recording_id,
        "version": f"{stage}.{seq}",
        "stage": stage,
        "seq": seq,
        "parent": f"{current['stage']}.{current['seq']}",
        "author_nick": author_nick,
        "timestamp": _now_iso(),
        "message": message,
        "diff": diff,
        "sentences": sentences,
        "redactions": redactions or [],
    }
    save_version(project_id, recording_id, stage, seq, version)
    update_recording(
        project_id,
        recording_id,
        version={"stage": stage, "seq": seq, "current": f"{stage}.{seq}"},
    )
    return version


# ---------- 正文稿（Markdown） ----------


def save_transcript_md(project_id: str, recording_id: str, text: str) -> None:
    path = recording_dir(project_id, recording_id) / "transcript.md"
    _atomic_write_text(path, text)


def save_source_text(project_id: str, recording_id: str, text: str) -> None:
    """逐字稿导入时的原始文本。

    必须留档：解析规则以后可能再修（例如 PDF 折行），有原文才能重放，
    不必让用户重新导一遍文件。
    """
    path = recording_dir(project_id, recording_id) / "source.txt"
    _atomic_write_text(path, text)


def load_source_text(project_id: str, recording_id: str) -> str | None:
    path = recording_dir(project_id, recording_id) / "source.txt"
    return path.read_text(encoding="utf-8") if path.is_file() else None


# ---------- 版本引用（JSON） ----------


def save_version(project_id: str, recording_id: str, stage: int, seq: int, version: dict) -> None:
    _write_json(
        recording_dir(project_id, recording_id) / "versions" / f"{stage}.{seq}.json",
        version,
    )