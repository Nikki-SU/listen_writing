"""转写期实时断句合并（方案 C）：把 ASR 碎片边转边并成可读句子。

为什么需要这一层：
- faster-whisper 的 segment 由模型自身 token 时间戳决定，遇到换气/短停顿就断句；
- SenseVoice / Qwen3-ASR 走 audio.split_speech 的静音切分，min_silence_sec 偏小时
  一句完整的话会被切成三五片；
- 访谈稿的正确形态是「一句话一段」，不是「一个换气一段」。

这里提供两层：
1. `RuleMerger`：纯规则、零依赖、确定性。转写线程每来一个碎片就喂进来，
   凑够一句就吐出去（`push` 返回已完成的句子）。不依赖 LLM 运行时，永远可用。
2. `ai_refine`：转写完成后（或用户主动触发）用本地 LLM 复查分组是否合理。
   模型只提议分组，文字以原文为准；模型不可用时静默跳过，不影响已合并结果。

规则合并的判据（与 llm.py 的 resegment 兜底保持一致，避免两处行为分叉）：
- 前一片已带句末标点（。！？…）→ 必须断开；
- 停顿超过 `max_gap_ms` → 断开；
- 一句跨度超过 `max_span_ms` → 断开；
- 发言人变化 → 断开；
- 问句收尾（访谈的问答轮次边界）→ 断开。

**刻意不设字数上限。** 原实现有 `max_chars`，到 40 字就硬性切断，
于是受访者讲一段完整经历会被切成十几截。用户明确指出这不是形式化标准：
「他可能一下子说了很多，不是这样的。」字数不是判断一句话说完没说完的依据，
真实停顿才是。
"""

from __future__ import annotations

import re

# 句末标点：出现即视为完整一句，不能再向后并。
_STRONG_END = re.compile(r"[。！？!?…]+$")
# 任何标点（含逗号），用于拼接时判断要不要补逗号。
_ANY_END = "，。！？；：、,.!?;:…"
_SENTENCE_END = "。！？!?…"

# 少于这个字数（去标点后）的句子不允许被 AI 拆开：本来就是一句话，没有可拆的边界。
# 实测 Qwen3-1.7B 会把「嗯，明白了。」也建议拆成两半，不加这条限制 AI 复查反而改坏稿子。
SPLIT_MIN_CHARS = 24

# 问句特征：以疑问词收尾的碎片，通常是一轮提问的结束，下一句该另起。
# 访谈是问答结构，把「访员提问」和「受访者回答」粘成一句是最刺眼的错误，
# 而发言人聚类（diarize）要等整段转写结束才有结果，流式合并阶段拿不到，
# 所以这里用句式特征做一次近似判断。
#
# 这个正则必须**窄**。原写法把「么」「吧」单列，结果「没有那么」结尾的「么」
# 被当成疑问词，一句话被硬切成两半——实测 10 个碎片的普通陈述句被劈开。
# 判断原则：只有当这些字是完整疑问词的一部分时才算，不能只看最后一个字。
#   ✅ 什么 / 怎么 / 那么…吗 / 为什么 / 是不是 / 对不对
#   ❌ 没有那么（陈述） / 我们就这么定了（陈述）
_QUESTION_TAIL = re.compile(
    r"(?:"
    r"什么|怎么|怎么样|如何|为什么|为何"
    r"|谁|哪里|哪儿|多少|几个|几天|多久|多大"
    r"|是不是|对不对|好不好|行不行|有没有|能不能|可不可以"
    r"|吗|呢"          # 「吗」「呢」本身就是疑问语气词，单字成立
    r")[？?]?$"
)
# 应答/语气开头：这类碎片通常是新一轮发言的开始。
_RESPONSE_HEAD = re.compile(r"^(嗯|呃|啊|哦|对|是的|好的|行|可以|那个|这个|其实|我觉得|我想)")


def norm_text(text: str) -> str:
    """只保留文字与数字，用于比对「AI 有没有改掉内容」。"""
    return re.sub(r"[\s\W_]+", "", text or "")


def join_texts(parts: list[str]) -> str:
    """按中文书写习惯拼接碎片：中间缺标点补逗号，结尾缺句号补句号。"""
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


class RuleMerger:
    """流式规则合并器：喂碎片，吐句子。

    用法（转写线程里）::

        merger = RuleMerger()
        def on_sentence(seg):
            for sentence in merger.push(seg):
                save(sentence)
        # 转写结束
        for sentence in merger.flush():
            save(sentence)

    `push` 只返回「已经确定结束」的句子；最后一段悬着的由 `flush` 吐出。
    """

    def __init__(
        self,
        max_span_ms: int = 30000,
        max_gap_ms: int = 1200,
        max_fragments: int = 20,
    ) -> None:
        self.max_span_ms = max_span_ms
        self.max_gap_ms = max_gap_ms
        self.max_fragments = max_fragments
        self._current: list[dict] = []

    # ---- 内部 ----

    def _span(self, group: list[dict]) -> int:
        return int(group[-1].get("end_ms") or 0) - int(group[0].get("start_ms") or 0)

    def _gap(self, prev: dict, cur: dict) -> int:
        return int(cur.get("start_ms") or 0) - int(prev.get("end_ms") or 0)

    def _should_close(self, cur: dict) -> bool:
        """当前累积组是否应该在 cur 之前断开（即 cur 另起一句）。

        只看真实停顿与语义边界，不看字数。
        """
        if not self._current:
            return False
        prev = self._current[-1]
        prev_text = str(prev.get("text") or "").strip()
        if _STRONG_END.search(prev_text):
            return True
        if self._gap(prev, cur) > self.max_gap_ms:
            return True
        span_after = int(cur.get("end_ms") or 0) - int(self._current[0].get("start_ms") or 0)
        if span_after > self.max_span_ms:
            return True
        if len(self._current) >= self.max_fragments:
            return True
        prev_sp = str(prev.get("speaker") or "")
        cur_sp = str(cur.get("speaker") or "")
        if prev_sp and cur_sp and prev_sp != cur_sp:
            return True
        # 问答轮次边界（拿不到发言人时的近似判断）：
        # 上一句以疑问词收尾 → 这是提问结束，当前碎片应另起一句（受访者开始回答）。
        # 注意用原文匹配，不能用 norm_text（它会把问号等标点一起删掉）。
        if _QUESTION_TAIL.search(prev_text):
            return True
        return False

    def _emit(self) -> dict:
        group = self._current
        self._current = []
        text = join_texts([str(s.get("text") or "") for s in group])
        speaker = next((s.get("speaker") for s in group if s.get("speaker")), "")
        return {
            "text": text,
            "start_ms": int(group[0].get("start_ms") or 0),
            "end_ms": int(group[-1].get("end_ms") or 0),
            "speaker": speaker,
            # 来源碎片，供排查与 AI 复查使用；落盘前调用方可剔除。
            "source_texts": [str(s.get("text") or "") for s in group],
        }

    # ---- 对外 ----

    def push(self, seg: dict) -> list[dict]:
        """喂一个碎片，返回因此完成的句子（0 或 1 个）。"""
        if not str(seg.get("text") or "").strip():
            return []
        out: list[dict] = []
        if self._should_close(seg):
            out.append(self._emit())
        self._current.append(seg)
        # 单条碎片自身就带句末标点：立刻成句，不必等下一个。
        if _STRONG_END.search(str(seg.get("text") or "").strip()):
            out.append(self._emit())
        return out

    def flush(self) -> list[dict]:
        """转写结束：把悬着的最后一句吐出来。"""
        if not self._current:
            return []
        return [self._emit()]

    @property
    def pending_count(self) -> int:
        """还没成句的碎片数（用于进度显示 / 判断是否需要 flush）。"""
        return len(self._current)


def merge_static(
    sentences: list[dict],
    max_span_ms: int = 30000,
    max_gap_ms: int = 1200,
    max_fragments: int = 20,
) -> list[dict]:
    """对已有句子列表做一次性规则合并（重新转写 / 导入逐字稿时用）。

    与 `RuleMerger` 行为一致，只是不流式。
    """
    merger = RuleMerger(
        max_span_ms=max_span_ms,
        max_gap_ms=max_gap_ms,
        max_fragments=max_fragments,
    )
    out: list[dict] = []
    for seg in sentences:
        out.extend(merger.push(seg))
    out.extend(merger.flush())
    return out


# ---------------------------------------------------------------------------
# AI 复查：判断规则合并的结果对不对（依赖本地 LLM，可选）
# ---------------------------------------------------------------------------

_AI_REVIEW_SYSTEM = (
    "你是中文访谈转写稿的断句校对员。输入是已经按停顿合并好的句子，"
    "每条带编号和起止时间（毫秒）。你的任务只有一个：找出「断错了」的地方。"
    "判断标准：一句话被从中间切断（前后半句语法不完整、语义连贯却被拆开），"
    "或两句话被错误粘成一条（语义明显不连贯、发言人不同）。"
    "不要改写文字，不要润色，不要调整标点；只报告需要调整的边界。"
    "语气词（嗯、呃、啊、那个）是访谈数据，不构成断句错误。"
    '只输出 JSON 数组，元素形如 {"merge": [i, j]}（把第 i 和第 j 条合并）'
    '或 {"split": [i]}（第 i 条应拆开）。没有问题就输出 []。'
    "不要输出解释，不要包代码块。 /no_think"
)


def ai_review_prompt(sentences: list[dict]) -> list[dict]:
    """构造 AI 复查用的 messages。单独暴露出来便于测试与复用。"""
    lines = []
    for i, s in enumerate(sentences):
        start = int(s.get("start_ms") or 0)
        end = int(s.get("end_ms") or 0)
        lines.append(f"{i}\t{start}-{end}\t{str(s.get('text') or '').strip()}")
    return [
        {"role": "system", "content": _AI_REVIEW_SYSTEM},
        {"role": "user", "content": "句子列表（编号 + 起止毫秒 + 原文）：\n" + "\n".join(lines)},
    ]


def parse_ai_review(raw: str, count: int, sentences: list[dict] | None = None) -> list[dict]:
    """解析 AI 复查输出，过滤越界/自相矛盾的建议。

    只接受「相邻两条合并」与「单条拆分」两类；其余一律丢弃——
    模型偶尔会给出跳号合并或重复建议，直接采用会把稿子搞乱。

    `sentences` 传入时额外做合理性约束（小模型极爱乱拆，必须拦住）：
    - 短句（< SPLIT_MIN_CHARS 字）不允许拆分：拆「嗯，明白了。」毫无意义；
    - 拆分点必须能落在句中，太短的句子本来就没有可拆的语义边界。
    """
    import json

    text = (raw or "").strip()
    if not text:
        return []
    # 去掉可能的代码块围栏
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    # 截取第一个 JSON 数组
    left, right = text.find("["), text.rfind("]")
    if left < 0 or right <= left:
        return []
    try:
        data = json.loads(text[left:right + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []

    out: list[dict] = []
    seen_merge: set[tuple[int, int]] = set()
    seen_split: set[int] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        merge = item.get("merge")
        if isinstance(merge, list) and len(merge) == 2:
            try:
                a, b = int(merge[0]), int(merge[1])
            except (TypeError, ValueError):
                continue
            if not (0 <= a < count and 0 <= b < count):
                continue
            if b != a + 1:  # 只接受相邻合并，跳号会打乱顺序
                continue
            if (a, b) in seen_merge:
                continue
            seen_merge.add((a, b))
            out.append({"merge": [a, b]})
            continue
        split = item.get("split")
        if isinstance(split, list) and len(split) == 1:
            try:
                i = int(split[0])
            except (TypeError, ValueError):
                continue
            if not (0 <= i < count) or i in seen_split:
                continue
            # 合理性约束：短句不许拆。实测 Qwen3-1.7B 会把「嗯，明白了。」也拆成两半，
            # 不加这条限制，AI 复查反而把稿子改坏。
            if sentences is not None:
                text_i = str(sentences[i].get("text") or "").strip()
                if len(norm_text(text_i)) < SPLIT_MIN_CHARS:
                    continue
            seen_split.add(i)
            out.append({"split": [i]})
    return out


def _best_split_point(text: str) -> int | None:
    """在句内找一个「自然边界」的字符下标，找不到返回 None。

    绝不能按字符中点硬切——实测会把「主要是社会学方向」劈成「主 / 要是」。
    优先在逗号/分号处切；没有标点就不拆（返回 None），宁可不拆也不制造病句。
    """
    stripped = text.strip()
    if len(stripped) < SPLIT_MIN_CHARS:
        return None
    # 句内标点（不含句末），按从中间向外找最近的一个
    inner = [i for i, ch in enumerate(stripped) if ch in "，；,;、：:"]
    if not inner:
        return None
    mid = len(stripped) // 2
    cut = min(inner, key=lambda i: abs(i - mid))
    # 切完两侧都要有足够内容，否则不如不拆
    if cut < 6 or len(stripped) - cut < 6:
        return None
    return cut


def apply_ai_review(sentences: list[dict], changes: list[dict]) -> list[dict]:
    """把 AI 复查建议应用到句子列表上。

    合并：相邻两条拼成一条，时间戳取并集。
    拆分：只在句内标点处拆；找不到自然边界就不拆（宁可漏改也不制造病句）。
    """
    if not changes:
        return sentences

    import uuid

    sentences = [dict(x) for x in sentences]
    merge_after: set[int] = set()
    split_at: set[int] = set()
    for c in changes:
        if "merge" in c:
            merge_after.add(int(c["merge"][0]))
        elif "split" in c:
            split_at.add(int(c["split"][0]))

    out: list[dict] = []
    i = 0
    while i < len(sentences):
        s = sentences[i]
        if i in split_at:
            text = str(s.get("text") or "")
            cut = _best_split_point(text)
            if cut is not None:
                start = int(s.get("start_ms") or 0)
                end = int(s.get("end_ms") or 0)
                # 按字符比例估算时间点，比死取中点更贴近实际语速分布。
                ratio = cut / max(1, len(text))
                mid = start + int((end - start) * ratio)
                head = text[:cut].strip()
                tail = text[cut:].strip()
                # 切点本身是逗号/分号时，后半句会以标点开头，必须去掉。
                tail = tail.lstrip("，；,;、：: ")
                # 拆分后每段都要能独立成句：补齐句末标点。
                if head and head[-1] in "，、；：,;:":
                    head = head[:-1].rstrip()
                if head and head[-1] not in _SENTENCE_END:
                    head += "。"
                if tail and tail[-1] in "，、；：,;:":
                    tail = tail[:-1].rstrip()
                if tail and tail[-1] not in _SENTENCE_END:
                    tail += "。"
                # 拆出的后半句必须给新 id：与首句共用 id 会让前端按 id 编辑/删除时串行。
                out.append({**s, "text": head, "end_ms": mid})
                out.append({**s, "id": uuid.uuid4().hex[:12], "text": tail, "start_ms": mid})
                i += 1
                continue
        if i in merge_after and i + 1 < len(sentences):
            nxt = sentences[i + 1]
            # AI 复查显式判断「两句粘连/一句被切断」并要求合并时，不再用机械句末句号拦截：
            # 转写规则合并给碎片都补了句号，用「有没有句号」判断会把模型的合并全拦掉。
            out.append({
                **s,
                "text": join_texts([str(s.get("text") or ""), str(nxt.get("text") or "")]),
                "end_ms": int(nxt.get("end_ms") or 0),
            })
            i += 2
            continue
        out.append(s)
        i += 1
    for idx, s in enumerate(out):
        s["index"] = idx
    return out

