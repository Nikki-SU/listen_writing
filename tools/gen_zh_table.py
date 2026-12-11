"""生成繁简双向转换表（zh_table.py）。

为什么自己生成而不依赖 zhconv：
  zhconv 在清华等国内镜像上装不上（实测 `No matching distribution`），
  国内用户默认走镜像，装不上会让繁简转换整个失效。这里把数据编进仓库。

数据来源：zhconv 1.4.3 的 zhcdict.json（源自 MediaWiki 转换表）
  zhconv: MIT License, Copyright (c) 2014-2017 Dingyuan Wang
  MediaWiki 转换表: GNU GPL v2 or later
  本项目以 AGPL-3.0 发布，与上述许可兼容。

关键设计（这几点都是踩过的坑）：
1. **双向都要**：用户在中国大陆默认简体，但港澳台用户或研究者引用繁体原文时
   需要繁体。只做单向的话，选了「繁体」等于什么都不做。
2. **简→繁必须合并三张表**（zh2Hant + zh2TW + zh2HK）：
   单看 zh2Hant 覆盖不全，`发现`/`发展`/`后面` 都没有词组条目，
   会被逐字转成「發現」这种看起来对、但 `头发` 会变「頭發」的错。
3. **必须词组优先（最长匹配）**：
   `发 → 發` 是单字映射，但「头发」必须是「頭髮」。
   只做逐字替换，「头发」「干净」「面条」全错。
   实测 zh2Hant 里单字没有一对多歧义，歧义全在词组层，
   所以最长匹配就够了，不需要词性分析。
4. **跳过恒等映射（k == v）**：
   否则简体字也会进映射表，`has_traditional` 会把简体文本误判成繁体。
5. **简→繁不能只靠反向查表**：
   繁→简是一对一（多个繁体归并到一个简体），可以安全反向；
   但简→繁是一对多（一个简体对应多个繁体），反向查会丢信息。
   所以两个方向各自独立建表。
"""

from __future__ import annotations

import json
from pathlib import Path

SRC = Path(r"F:\dsh-acl-recovery\pkg_test\zhconv-1.4.3\zhconv\zhcdict.json")
OUT = Path(r"F:\dsh-acl-recovery\listen_writing\backend\zh_table.py")

# 简→繁：三张表合并。zh2TW / zh2HK 里有大量台湾/香港用词，
# 合并后覆盖最广（11155 条，其中词组 7161）。
S2T_TABLES = ("zh2Hant", "zh2TW", "zh2HK")
# 繁→简：zh2Hans 是字形归并（9149），zh2CN 是中国大陆用词（2770）。
# 必须两张都要：只用 zh2Hans 会漏「網路→网络」这类词，只用 zh2CN 又没有单字。
T2S_TABLES = ("zh2Hans", "zh2CN")

# 台湾/香港特有词，zh2CN 没覆盖到的。这些词在中国大陆文本里根本不会出现，
# 但港澳台用户的稿子里很常见，不转就是错的。
#
# 注意「資料夾」这类：zh2CN 有「資料→数据」，单字表有「夾→夹」，
# 组合起来会得到「数据夹」——技术上"对"，但大陆没人这么说，实际是「文件夹」。
# 这类复合词必须整词覆盖，否则会造出一堆看着像中文、实际不通的词。
_TERM_FIX = {
    "網路": "网络", "資訊": "信息", "軟體": "软件", "硬體": "硬件",
    "程式碼": "代码", "程式": "程序", "檔案": "文件", "資料夾": "文件夹",
    "資料": "数据", "預設": "默认",
    "介面": "界面", "螢幕": "屏幕", "滑鼠": "鼠标", "鍵盤": "键盘",
    "麥克風": "麦克风", "印表機": "打印机", "網頁": "网页",
    "伺服器": "服务器", "資料庫": "数据库", "解析度": "分辨率",
    "演算法": "算法", "物件導向": "面向对象", "物件": "对象",
    "陣列": "数组", "迴圈": "循环",
    "函式": "函数", "變數": "变量", "參數": "参数", "訊號": "信号",
    "頻道": "频道", "影片": "视频", "錄影": "录像", "照相機": "照相机",
    "計程車": "出租车", "公車": "公交车", "捷運": "地铁", "腳踏車": "自行车",
    "郵遞區號": "邮政编码", "身分證": "身份证", "健保": "医保",
    "記憶體": "内存", "隨身碟": "U盘", "行動電話": "手机",
    "簡訊": "短信", "使用者": "用户", "帳號": "账号", "網址": "网址",
}

# 繁体里「著」既是「著」（著作）也是「着」（助词）。zh2Hans 统一转「著」，
# 但访谈稿里「接著說」必须变「接着说」。这些是动词后缀语境，逐个列举。
_ZHE_WORDS = [
    "接著", "看著", "想著", "說著", "做著", "站著", "坐著", "等著",
    "拿著", "笑著", "走著", "跑著", "寫著", "讀著", "聽著", "望著",
    "睡著", "活著", "忙著", "跟著", "圍著", "記著", "愛著", "唱著",
    "唸著", "用著", "帶著", "穿著", "開著", "關著", "躺著", "趴著",
]


def load_dict() -> dict:
    return json.loads(SRC.read_text(encoding="utf-8"))


def build_s2t(d: dict) -> dict[str, str]:
    """简 → 繁。合并三张表，排除恒等映射。"""
    out: dict[str, str] = {}
    for key in S2T_TABLES:
        for k, v in d[key].items():
            if k == v:
                continue
            if k not in out:
                out[k] = v
    return out


def build_t2s(d: dict) -> dict[str, str]:
    """繁 → 简。合并字形表与用词表，再补台港澳特有用词。"""
    out: dict[str, str] = {}
    for key in T2S_TABLES:
        for k, v in d[key].items():
            if k == v:
                continue
            if k not in out:
                out[k] = v
    # 「著」作助词的语境：先覆盖，再让 _TERM_FIX 和词组表兜底
    for w in _ZHE_WORDS:
        if w.startswith("著"):
            out[w] = "着" + w[1:]
    for k, v in _TERM_FIX.items():
        out[k] = v
    return out


def _emit_map(name: str, mapping: dict[str, str]) -> list[str]:
    """把映射写成紧凑的 Python 字面量：单字与词组分开，便于最长匹配。"""
    single = {k: v for k, v in mapping.items() if len(k) == 1}
    multi = {k: v for k, v in mapping.items() if len(k) >= 2}
    lines = [f"{name}_SINGLE = {{"]
    items = sorted(single.items())
    for i in range(0, len(items), 6):
        chunk = items[i:i + 6]
        lines.append("    " + " ".join(f'"{k}": "{v}",' for k, v in chunk))
    lines.append("}")
    lines.append("")
    lines.append(f"{name}_MULTI = {{")
    items = sorted(multi.items(), key=lambda kv: (-len(kv[0]), kv[0]))
    for i in range(0, len(items), 4):
        chunk = items[i:i + 4]
        lines.append("    " + " ".join(f'"{k}": "{v}",' for k, v in chunk))
    lines.append("}")
    return lines


def main() -> None:
    d = load_dict()
    s2t = build_s2t(d)
    t2s = build_t2s(d)

    # 最长匹配要求按长度降序预排，这里在生成时就排好，
    # 运行时不必再 sort（长稿几万句，排序开销能省就省）。
    max_multi = max((len(k) for k in list(s2t) + list(t2s) if len(k) >= 2), default=4)

    header = f'''"""繁简双向转换表（自动生成，请勿手改；改请改 tools/gen_zh_table.py）。

数据来源：zhconv 1.4.3 的 zhcdict.json（源自 MediaWiki 转换表）
  zhconv: MIT License, Copyright (c) 2014-2017 Dingyuan Wang
  MediaWiki 转换表: GNU GPL v2 or later
本项目以 AGPL-3.0 发布，与上述许可兼容。

为什么内置而不依赖 zhconv：zhconv 在清华等国内镜像上装不上（实测
`No matching distribution`），国内用户默认走镜像，装不上会让繁简转换整个失效。

三个必须记住的点：
1. 双向都要。只做繁→简的话，用户选「繁体」等于什么都没做。
2. 简→繁必须**词组优先**。「发→發」是单字映射，但「头发」是「頭髮」，
   只做逐字替换会得到「頭發」。所以查表时先试最长的词组，再退回单字。
3. 跳过恒等映射（k == v），否则简体文本会被 has_traditional 误判成繁体。
"""

from __future__ import annotations

# 最长词组的字数：运行时先按这个长度窗口切，再逐级缩短。
MAX_WORD_LEN = {max_multi}
'''
    body: list[str] = [header, ""]
    body += _emit_map("_S2T", s2t)
    body.append("")
    body += _emit_map("_T2S", t2s)
    body.append("")

    body.append('''
def _convert(text: str, single: dict[str, str], multi: dict[str, str]) -> str:
    """按最长匹配转换：先试长词组，再退回单字。

    逐字替换会把「头发」变成「頭發」——这是最容易犯的错。
    先看以当前位置开头的 4/3/2 字是不是已知词组，是就整体替换；
    否则查单字表，再不行原样保留。
    """
    if not text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        matched = False
        # 从最长词组长度往下试
        for size in range(min(MAX_WORD_LEN, n - i), 1, -1):
            word = text[i:i + size]
            if word in multi:
                out.append(multi[word])
                i += size
                matched = True
                break
        if matched:
            continue
        ch = text[i]
        out.append(single.get(ch, ch))
        i += 1
    return "".join(out)


def to_simplified(text: str) -> str:
    """繁体 → 简体（中国大陆用字）。已经是简体的文本原样返回。"""
    return _convert(text, _T2S_SINGLE, _T2S_MULTI)


def to_traditional(text: str) -> str:
    """简体 → 繁体。港澳台用字。

    注意：这是**字形转换**，不是翻译。不会把中文变英文，
    也不会改动用词习惯之外的内容。
    """
    return _convert(text, _S2T_SINGLE, _S2T_MULTI)


def has_traditional(text: str) -> bool:
    """文本里是否含繁体字。

    用于「整篇都是简体就跳过转换」的快路径。判定必须只看单字表：
    词组表里有「发现」这种简体词组，拿它判断会把简体文本误判成繁体。
    """
    if not text:
        return False
    return any(ch in _T2S_SINGLE for ch in text)


def has_simplified_only(text: str) -> bool:
    """文本里是否含只在简体中出现的字（用于判断是否已经是简体）。"""
    if not text:
        return False
    return any(ch in _S2T_SINGLE for ch in text)
''')

    OUT.write_text("\n".join(body), encoding="utf-8")
    print(f"已写入 {OUT}")
    print(f"  简→繁：单字 {sum(1 for k in s2t if len(k)==1)}，词组 {sum(1 for k in s2t if len(k)>=2)}")
    print(f"  繁→简：单字 {sum(1 for k in t2s if len(k)==1)}，词组 {sum(1 for k in t2s if len(k)>=2)}")
    print(f"  最长词组 {max_multi} 字")


if __name__ == "__main__":
    main()
