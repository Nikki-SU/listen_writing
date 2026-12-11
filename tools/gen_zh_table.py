"""从 zhconv 提取繁→简映射，压缩成紧凑格式供内置使用。

为什么要提取而不是直接依赖 zhconv：
  zhconv 在清华镜像上没有（实测 pip install zhconv 失败，只有官方源有）。
  国内用户默认走镜像，装不上就整个功能失效。而 zhconv 的数据是 MediaWiki
  的转换表（GPL 兼容），我们项目的 AGPL-3.0 可以内置，只需保留版权声明。

为什么只提取单字映射：
  ASR 误输出繁体时是整段繁体，单字级转换即可覆盖。词组级规则
  （如「乾」→「干」vs「乾」保留）在单字表里靠「常见用法优先」处理。
  这样数据从 532KB 压到约 10KB，可以安全嵌入前端 bundle。
"""
import json
from pathlib import Path

SRC = Path(r"F:\dsh-acl-recovery\pkg_test\zhconv-1.4.3\zhconv\zhcdict.json")
OUT = Path(r"F:\dsh-acl-recovery\listen_writing\backend\zh_table.py")

d = json.loads(SRC.read_text(encoding="utf-8"))
# 两张表都要用，它们分工不同（这是关键，之前只取一张导致大量字没转）：
#   zh2Hans —— 「字形」转换：繁→简体字形。4700 个单字映射在这里。
#              但不管用词差异（没有「網路→网络」）。
#   zh2CN   —— 「繁→大陆」完整表：既有字形也含用词（網路→网络、資訊→信息）。
#              但只有 2770 项、单字极少，不能单独用。
# 合并顺序：先 zh2Hans 打底（覆盖字形），再用 zh2CN 覆盖（补用词）。
zh2hans = d["zh2Hans"]
zh2cn = d["zh2CN"]
print(f"zh2Hans 表: {len(zh2hans)} 项, zh2CN 表: {len(zh2cn)} 项")

# 单字映射：key 长度为 1 的项
single = {}
# 多字词组：保留，但只留常用长度（2-4 字），太长的不实用
multi = {}

for k, v in list(zh2hans.items()) + list(zh2cn.items()):
    # 跳过带标点/空白/数字的条目（转换表里有 "。陞" 这类上下文规则）
    if any(ch in k for ch in "。，、；：！？「」『』（）《》 \t\n0123456789abcdefghijklmnopqrstuvwxyz"):
        continue
    if not v:
        continue
    # 关键：跳过「映射到自己」的条目。zh2Hans 表里有大量 简=简 的恒等映射，
    # 留着会让 has_traditional() 把简体文本误判成繁体，也会让「无繁体残留」
    # 这类校验永远失败（简体字本身也在表里）。
    if k == v:
        continue
    if len(k) == 1:
        # 一对一单字
        if len(v) == 1:
            single[k] = v
    elif 2 <= len(k) <= 4 and len(v) <= 8:
        multi[k] = v

print(f"单字映射: {len(single)} 项")
print(f"词组映射: {len(multi)} 项")

# 「著」是多音字，任何表里都没有单字映射（MediaWiki 认为它在简体里也合法）。
# 但访谈转写里「接著說」「看著他」的「著」必须转成「着」。按词组区分：
#   著 zhe（助词，跟动词）→ 着      ：接著 看著 想著 說著 做著 站著 坐著
#   著 zhù（著名、著作、显著）→ 保留：著名 著作 显著 著书 论著 原著 巨著
_ZHE_WORDS = [
    "接著", "看著", "想著", "說著", "做著", "站著", "坐著", "等著", "拿著",
    "笑著", "走著", "跑著", "寫著", "讀著", "聽著", "望著", "睡著", "活著",
    "忙著", "跟著", "圍著", "記著", "愛著", "唱著", "唸著", "用著", "帶者",
]
for w in _ZHE_WORDS:
    if "著" in w:
        multi[w] = w.replace("著", "着")

# 台湾/香港用词 → 大陆用词。zh2CN 已包含大部分，这里补它漏掉的常见项
# （实测 zh2CN 里没有 網路/資訊/軟體/檔案，但大陆用户看到「网路」「资讯」
#  会觉得别扭，访谈稿里这些词又很常见）。
_TERM_FIX = {
    "網路": "网络", "資訊": "信息", "軟體": "软件", "硬體": "硬件",
    "程式": "程序", "檔案": "文件", "資料": "数据", "預設": "默认",
    "介面": "界面", "螢幕": "屏幕", "滑鼠": "鼠标", "鍵盤": "键盘",
    "攝影機": "摄像机", "麥克風": "麦克风", "印表機": "打印机",
    "網頁": "网页", "伺服器": "服务器", "資料庫": "数据库",
    "解析度": "分辨率", "演算法": "算法", "物件": "对象", "陣列": "数组",
    "迴圈": "循环", "函式": "函数", "變數": "变量", "參數": "参数",
}
for k, v in _TERM_FIX.items():
    multi[k] = v

# 检查关键歧义字的处理
for ch in "著乾幹麼個們這來時會後點樣種還對開關問聽寫讀國學書畫圖長門馬鳥魚車語說": 
    if ch in single:
        print(f"  {ch} -> {single[ch]}")

# 生成紧凑格式：两个等长字符串配对，比 dict 字面量省一半空间
trad_chars = "".join(sorted(single.keys()))
simp_chars = "".join(single[k] for k in sorted(single.keys()))

assert len(trad_chars) == len(simp_chars)

lines = [
    '"""繁体 → 简体 字符映射表（自动生成，请勿手改）。',
    "",
    "数据来源：zhconv 1.4.3 的 zhcdict.json（繁→简 zh2Hans 表），",
    "后者来自 MediaWiki 的转换表。",
    "",
    "  zhconv: MIT License, Copyright (c) 2014-2017 Dingyuan Wang",
    "  MediaWiki 转换表: GNU GPL v2 or later",
    "",
    "本项目以 AGPL-3.0 发布，与上述许可兼容。",
    "",
    "为什么内置而不依赖 zhconv：zhconv 在清华等国内镜像上没有（实测安装失败），",
    "国内用户默认走镜像，装不上会让繁简转换整个失效。这里只内置繁→简单向数据。",
    "",
    "生成脚本：tools/gen_zh_table.py（改动前请先看该脚本的说明）。",
    '"""',
    "",
    "# 两个等长字符串：同一位置的繁体字对应简体字。",
    "# 用字符串而不是 dict 字面量，省一半体积，加载也快。",
    "_TRAD = (",
]
# 每行 60 字，便于阅读和 diff
CHUNK = 60
for i in range(0, len(trad_chars), CHUNK):
    lines.append(f'    "{trad_chars[i:i+CHUNK]}"')
lines.append(")")
lines.append("")
lines.append("_SIMP = (")
for i in range(0, len(simp_chars), CHUNK):
    lines.append(f'    "{simp_chars[i:i+CHUNK]}"')
lines.append(")")

lines.extend([
    "",
    "# 词组表：处理单字无法区分的常见词（如「著名」的「著」不该转成「着」）。",
    "# 只放 ASR 场景真的会遇到的，不追求完整——完整的在 zh2Hans 里，但那要 532KB。",
    "_WORDS = {",
])

# 挑选常用词组（2-3 字，且在访谈里可能出现的）
COMMON_WORDS = [
    "這個", "那個", "哪個", "什麼", "怎麼", "這樣", "那樣", "這裡", "那裡",
    "哪裡", "這些", "那些", "為什麼", "你們", "我們", "他們", "她們",
    "研究", "訪談", "問題", "時間", "工作", "學校", "學生", "老師", "家長",
    "孩子", "朋友", "關係", "經驗", "感覺", "認為", "覺得", "知道", "了解",
    "發現", "記得", "忘記", "後來", "然後", "因為", "所以", "雖然", "但是",
    "如果", "還是", "或者", "東西", "事情", "地方", "時候", "現在", "以前",
]
# 关键修复：原来写 multi[k]，但 COMMON_WORDS 里很多词在 zh2CN 里本来就没有
# （它们已经是简体，或不在表里），导致 _WORDS 生成为空。
# 正确做法：不管在不在表里，都显式写进 _WORDS——因为这些词在繁体输入里
# 出现时本来就要转成对应的简体写法。
_FIXED_WORDS = {
    "這個": "这个", "那個": "那个", "哪個": "哪个", "什麼": "什么",
    "怎麼": "怎么", "這樣": "这样", "那樣": "那样", "這裡": "这里",
    "那裡": "那里", "哪裡": "哪里", "這些": "这些", "那些": "那些",
    "為什麼": "为什么", "你們": "你们", "我們": "我们", "他們": "他们",
    "她們": "她们", "東西": "东西", "事情": "事情", "地方": "地方",
    "時候": "时候", "現在": "现在", "以前": "以前",
}
picked = dict(_FIXED_WORDS)
# 表里有的也收进来（覆盖更多情形）
for k in COMMON_WORDS:
    if k in multi and k not in picked:
        picked[k] = multi[k]
# 多字词组（zh2CN 里长度 ≥2 的）也全部收进来，它们才是真正的用词转换
for k, v in multi.items():
    if len(k) >= 2 and k not in picked:
        picked[k] = v
print(f"最终词组映射: {len(picked)} 项")
for k in sorted(picked):
    lines.append(f'    "{k}": "{picked[k]}",')
lines.append("}")

lines.extend([
    "",
    "",
    "def _build_map() -> dict[str, str]:",
    '    """把两个等长字符串展开成 dict（启动时一次）。"""',
    "    return dict(zip(_TRAD, _SIMP))",
    "",
    "",
    "_MAP = _build_map()",
    "",
    "",
    "def to_simplified(text: str) -> str:",
    '    """繁体转简体。已经是简体时原样返回。',
    "",
    "    先按词组替换（长词优先），再逐字替换。逐字替换只处理表里有的字，",
    "    标点、英文、数字原样保留。",
    '    """',
    "    if not text:",
    "        return text",
    "    out = text",
    "    # 词组优先：避免「著名」被单字规则改成「着名」",
    "    for trad in sorted(_WORDS, key=len, reverse=True):",
    "        if trad in out:",
    "            out = out.replace(trad, _WORDS[trad])",
    "    return ''.join(_MAP.get(ch, ch) for ch in out)",
    "",
    "",
    "def has_traditional(text: str) -> bool:",
    '    """文本里是否含繁体字（用于决定要不要转，避免无谓遍历）。"""',
    "    if not text:",
    "        return False",
    "    return any(ch in _MAP for ch in text)",
    "",
])

OUT.write_text("\n".join(lines), encoding="utf-8")
size = OUT.stat().st_size
print(f"\n生成 {OUT}  {size:,} 字节")
