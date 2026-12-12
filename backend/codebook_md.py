"""码本 Markdown 解析：把分级 Markdown 转成 CodingCode 树。

为什么单独一个模块：纯函数，不碰 IO、不碰 HTTP，可以直接单测。
导入码本是破坏性操作（可能清空用户手建的码），逻辑必须能被反复验证。

设计依据见 docs/codebook-import-plan.md。关键约束：
- `#` 层级 = parent_id 层级，任意深度都支持
- 跳级要容错（`#` 直接跟 `###`），挂到最近的上层，不能崩
- 代码块围栏内的 `#` 不是标题（最容易误判的一条）
- 超深嵌套限制 6 级，超出合并到第 6 级
- CRLF / BOM / `#` 后无空格 都要容错
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

MAX_LEVEL = 6
MAX_BYTES = 1024 * 1024
MAX_HEADINGS = 2000

# 新码按序取色。暖白底上可读的色系，和手建码用的调色板一致。
PALETTE = [
    "#b8542f",
    "#3f6f5a",
    "#4a5f9e",
    "#8a6d3b",
    "#7a4a72",
    "#2f6f7a",
    "#9e4a4a",
    "#5a6b2f",
]

# 标题行：允许 `#` 后无空格（`#学习动机`），但 `#` 必须在行首。
# 尾部 ATX closing 的 `#` 也去掉。
_HEADING_RE = re.compile(r"^(#{1,9})[ \t]*(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)")


@dataclass
class Node:
    """解析出来的一个码节点。children 保持文档里的出现顺序。"""

    level: int
    name: str
    definition: str = ""
    children: list["Node"] = field(default_factory=list)


def parse(md_text: str) -> list[Node]:
    """解析分级 Markdown，返回顶层节点列表。

    容错点（都是真实用户会遇到的情况）：
    - BOM 开头（Windows 记事本）
    - CRLF 换行
    - 围栏代码块里的 `#` 不算标题
    - `#标题` 没有空格
    - 跳级（1 → 3）
    """
    text = _normalize(md_text)
    roots: list[Node] = []
    # stack 里是当前路径上的节点，栈顶就是最近一级祖先。
    # 跳级时缺失的层级不补空节点——补了会凭空造出用户没写的码。
    stack: list[Node] = []
    current: Node | None = None
    in_fence = False
    body: list[str] = []

    def flush() -> None:
        nonlocal body
        if current is not None and body:
            joined = "\n".join(body).strip()
            if joined:
                # 只取第一段：码本里标题下通常就一句定义，再多是注释，不收。
                current.definition = joined.split("\n\n")[0].strip()
        body = []

    for raw in text.split("\n"):
        line = raw.rstrip()

        if _FENCE_RE.match(line):
            in_fence = not in_fence
            body.append(line)
            continue
        if in_fence:
            body.append(line)
            continue

        m = _HEADING_RE.match(line)
        if not m:
            body.append(line)
            continue

        flush()
        level = min(len(m.group(1)), MAX_LEVEL)
        name = m.group(2).strip()
        if not name:
            continue

        node = Node(level=level, name=name)
        while stack and stack[-1].level >= level:
            stack.pop()
        if stack:
            stack[-1].children.append(node)
        else:
            roots.append(node)
        stack.append(node)
        current = node

    flush()
    return roots


def count_nodes(nodes: list[Node]) -> int:
    return sum(1 + count_nodes(n.children) for n in nodes)


def _normalize(md_text: str) -> str:
    text = md_text.lstrip("\ufeff")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _code_id(path: str) -> str:
    """用「父级路径 + 名字」算稳定 id。

    为什么不用随机 id：同一份码本导两次，第二次要能认出「这是同一个码」，
    才能走「跳过」而不是生成两套。路径做种子天然幂等。
    """
    return "code-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def to_codes(
    nodes: list[Node],
    codebook_id: str,
    existing: list[dict],
    mode: str = "merge",
) -> dict:
    """把解析结果转成 CodingCode 列表，并算出差异。

    mode='merge'   已存在的（按父路径+名字判等）跳过，新的追加
    mode='replace' 现有码全部丢弃，只留新的

    返回 {
      "codes": [...],      合并后完整的码列表（可直接存进 coding.json）
      "added": [...],      新增的
      "skipped": [...],    已存在被跳过的
      "conflicts": [...],  同名同层但定义不同（保留旧的，报告给用户）
    }
    """
    if mode not in ("merge", "replace"):
        raise ValueError(f"未知的导入模式：{mode}")

    base: list[dict] = [] if mode == "replace" else list(existing)

    # 已存在的码按「父路径/名字」建索引，用于判重。
    # existing 是扁平列表，靠 parent_id 串树，先还原路径。
    by_id = {str(c.get("id")): c for c in base}
    index: dict[str, dict] = {_path_of(c, by_id): c for c in base}

    added: list[dict] = []
    skipped: list[dict] = []
    conflicts: list[dict] = []

    def walk(items: list[Node], parent_path: str, parent_id: str | None) -> None:
        for node in items:
            path = f"{parent_path}/{node.name}" if parent_path else node.name

            old = index.get(path)
            if old is not None:
                skipped.append({"name": node.name, "path": path, "id": old.get("id")})
                # 定义冲突：用户手工改过的不覆盖，但要告诉用户两边不一样
                old_def = str(old.get("definition") or "").strip()
                if node.definition and old_def and node.definition != old_def:
                    conflicts.append({
                        "name": node.name,
                        "path": path,
                        "existing_definition": old_def,
                        "imported_definition": node.definition,
                    })
                # 子节点挂到已存在的这个码上
                walk(node.children, path, str(old.get("id")))
                continue

            code = {
                "id": _code_id(path),
                "codebook_id": codebook_id,
                "parent_id": parent_id,
                "name": node.name,
                "definition": node.definition,
                "color": PALETTE[len(added) % len(PALETTE)],
                "status": "active",
                "created_at": _now(),
            }
            added.append(code)
            index[path] = code
            walk(node.children, path, code["id"])

    walk(nodes, "", None)

    return {
        "codes": base + added,
        "added": added,
        "skipped": skipped,
        "conflicts": conflicts,
    }


def _path_of(code: dict, by_id: dict[str, dict]) -> str:
    """从扁平列表还原「父路径/名字」。"""
    parts = [str(code.get("name") or "")]
    cur = code
    seen: set[str] = set()
    while True:
        pid = cur.get("parent_id")
        if not pid:
            break
        pid = str(pid)
        if pid in seen:  # 防御：数据损坏时不要死循环
            break
        seen.add(pid)
        parent = by_id.get(pid)
        if parent is None:
            break
        parts.append(str(parent.get("name") or ""))
        cur = parent
    return "/".join(reversed(parts))


def validate(md_text: str) -> str | None:
    """返回错误信息；没问题返回 None。超限明确报错，不静默截断。"""
    if len(md_text.encode("utf-8")) > MAX_BYTES:
        return f"文件太大（超过 {MAX_BYTES // 1024 // 1024}MB），请拆分后再导入"
    n = count_nodes(parse(md_text))
    if n == 0:
        return "没有解析出任何标题。码本需要用 # / ## / ### 分级写出层级。"
    if n > MAX_HEADINGS:
        return f"标题太多（{n} 个，上限 {MAX_HEADINGS} 个），请拆分后再导入"
    return None
