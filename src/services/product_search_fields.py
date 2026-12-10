"""
商品可检索字段的纯提取函数（不依赖数据库，也不依赖其它服务模块）。

``result_storage_service`` 写入商品时要预提取可检索文本和容量，
``history_search_service`` 检索时要用同一套规则做精确核对。两边共用这里的实现，
避免「入库时怎么想、检索时怎么查」出现分歧，也避免两个服务互相引用形成环。

这里只关心「商品信息」里的文本。任务关键词、卖家在售的其他商品、AI 分析结论
都不能证明这件商品的规格；没有写明的规格视为「无法确认」。
"""
from __future__ import annotations

import re
from typing import Any

from src.keyword_rule_engine import normalize_text


# 支持核对的规格类型，以及面向用户的名称。
SPEC_KINDS = {"memory": "内存", "storage": "硬盘"}

# 商品信息里不参与规格核对的字段：链接、图片、ID、卖家昵称都不是商品描述。
_SKIPPED_PRODUCT_KEYS = re.compile(r"链接|图片|ID$")

# 容量写法：16GB / 16G / 1T / 1TB。前面不能紧跟字母数字，避免切到型号串。
_CAPACITY_PATTERN = re.compile(
    r"(?<![a-z0-9.])(?P<value>\d{1,5}(?:\.\d+)?)\s*(?P<unit>tb|t|gb|g)(?![a-z])",
    re.IGNORECASE,
)

# 「16+512G」「16GB+512GB」这类内存 + 硬盘的合并写法。
_COMBINED_CAPACITY_PATTERN = re.compile(
    r"(?<![a-z0-9.])(?P<first>\d{1,5})\s*(?:gb|g)?\s*\+\s*"
    r"(?P<second>\d{1,5})\s*(?P<unit>tb|t|gb|g)?(?![a-z])",
    re.IGNORECASE,
)

# 容量前面的限定词：说明这个数字不是机器当前的配置。
_UPGRADE_MARKER_PATTERN = re.compile(
    r"可升级|可扩容|可扩展|升级到|升级至|扩容到|扩容至|扩展到|扩展至|"
    r"最大支持|最高支持|最多支持|支持扩展|支持升级"
)

# 规格类别词，长词在前，保证「运行内存」不会被当成普通的「内存」截断。
_CATEGORY_WORD_PATTERN = re.compile(
    r"(?P<memory>运行内存|统一内存|内存|运存)"
    r"|(?P<storage>硬盘|存储|固态|磁盘|闪存)"
    r"|(?P<ascii>(?<![a-z0-9])(?:ram|rom|ssd)(?![a-z0-9]))",
    re.IGNORECASE,
)
_ASCII_CATEGORY_KINDS = {"ram": "memory", "rom": "storage", "ssd": "storage"}

# 类别词与容量数字之间允许出现的连接符。
_CONNECTOR_PATTERN = re.compile(r"[\s:：\-—为的]*")

# 容量与类别词之间允许的最大距离（字符）。
_CATEGORY_LOOKBEHIND = 10
_CATEGORY_LOOKAHEAD = 8
# 命中原文前后各保留的字符数。
_EVIDENCE_CONTEXT = 10

# 纯英数字短语按完整词匹配，和关键词规则引擎一致，避免「m1」命中「m1a」。
_ASCII_PHRASE_PATTERN = re.compile(r"^[a-z0-9 ]+$")

# 单个容量数字的合理上限（GB），超过的不当作容量。
_MAX_CAPACITY_GB = 102400

# SQLite 自带的 unicode61 分词器不对连续中文切词：整句会变成一个 token，
# 「笔记本」就再也匹配不到「苹果笔记本电脑」。写入和查询都按同一套规则在
# CJK 字符之间补空格，把中文拆成单字 token，ASCII / 数字词组保持完整。
_CJK_RANGES = (
    r"\u3040-\u30ff"  # 假名
    r"\u3400-\u4dbf"  # 扩展 A
    r"\u4e00-\u9fff"  # 基本区
    r"\uf900-\ufaff"  # 兼容汉字
    r"\uac00-\ud7af"  # 谚文
)
_CJK_CLASS = f"[{_CJK_RANGES}]"
_ASCII_WORD_CLASS = r"[0-9a-zA-Z]"
_CJK_GAP_PATTERN = re.compile(
    rf"(?<={_CJK_CLASS})(?={_CJK_CLASS})"
    rf"|(?<={_CJK_CLASS})(?={_ASCII_WORD_CLASS})"
    rf"|(?<={_ASCII_WORD_CLASS})(?={_CJK_CLASS})"
)
# 至少含一个可被分词器认作 token 的字符，否则 FTS5 短语查询会报语法错误。
_FTS_WORD_PATTERN = re.compile(rf"{_CJK_CLASS}|{_ASCII_WORD_CLASS}")


# ── 商品自身的文本 ──────────────────────────────────────────────────────


def product_text_fields(product: dict) -> list[tuple[str, str, str]]:
    """取出商品信息里可用于核对的文本字段，返回 (字段名, 原文, 规范化文本)。"""
    fields: list[tuple[str, str, str]] = []
    for key, value in (product or {}).items():
        if not isinstance(key, str) or _SKIPPED_PRODUCT_KEYS.search(key):
            continue
        if key == "卖家昵称":
            continue
        if isinstance(value, str):
            text = value
        elif isinstance(value, list):
            text = " ".join(str(item) for item in value if isinstance(item, str))
        else:
            continue
        normalized = normalize_text(text)
        if normalized:
            fields.append((key, text, normalized))
    return fields


def space_cjk(text: str) -> str:
    """在 CJK 字符之间（以及 CJK 与 ASCII 词之间）插入空格。

    「MacBook Air M1 苹果笔记本」→「macbook air m1 苹 果 笔 记 本」。
    写入索引和构造查询必须走同一个函数，否则中文子串会漏召回。
    """
    return _CJK_GAP_PATTERN.sub(" ", text or "")


def build_search_text(product: dict) -> str:
    """生成写入 ``result_items.search_text`` 的可检索文本。

    取的字段与 ``product_text_fields`` 完全一致：FTS5 只用来缩小候选范围，
    绝不能把 Python 侧精确核对本来会放行的记录提前过滤掉。
    """
    parts = [normalized for _, _, normalized in product_text_fields(product)]
    return space_cjk(" ".join(parts))


def fts_phrase(phrase: str) -> str | None:
    """把一条关键词写法转成 FTS5 短语查询；无法构成有效短语时返回 None。"""
    prepared = space_cjk(normalize_text(str(phrase or ""))).replace('"', " ").strip()
    if not prepared or not _FTS_WORD_PATTERN.search(prepared):
        return None
    return f'"{prepared}"'


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    # 统一忽略大小写：判断用规范化文本，截取证据时回到原文。
    if _ASCII_PHRASE_PATTERN.fullmatch(phrase):
        # 英数字短语按完整词匹配，并允许中间出现任意空白。
        tokens = r"\s+".join(re.escape(token) for token in phrase.split())
        return re.compile(rf"(?<![a-z0-9]){tokens}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(phrase), re.IGNORECASE)


def _snippet(text: str, start: int, end: int) -> str:
    """截取命中位置附近的原文，作为可追溯的证据。"""
    left = max(0, start - _EVIDENCE_CONTEXT)
    right = min(len(text), end + _EVIDENCE_CONTEXT)
    return text[left:right].strip(" \t\r\n,，;；|")


def _snippet_around(text: str, match: re.Match[str]) -> str:
    return _snippet(text, match.start(), match.end())


# ── 容量证据 ────────────────────────────────────────────────────────────


def _to_gb(value: float, unit: str) -> float:
    return value * 1024 if unit.lower().startswith("t") else value


def _category_kind(match: re.Match[str]) -> str:
    if match.lastgroup == "ascii":
        return _ASCII_CATEGORY_KINDS[match.group(0).lower()]
    return match.lastgroup


def _nearest_category(
    text: str,
    start: int,
    end: int,
    prev_end: int,
    next_start: int,
) -> str | None:
    """判断一个容量数字描述的是内存还是硬盘。

    只在「上一个容量到这一个容量」以及「这一个容量到下一个容量」的间隙里找
    类别词，取离得最近的那个。这样「M1 16G 256G SSD」里的 16G 不会被后面
    属于 256G 的 SSD 拉过去。
    """
    before = text[max(prev_end, start - _CATEGORY_LOOKBEHIND):start]
    after = text[end:min(next_start, end + _CATEGORY_LOOKAHEAD)]
    has_prev = prev_end < start and start - prev_end <= _CATEGORY_LOOKBEHIND

    best: tuple[int, str] | None = None
    for match in _CATEGORY_WORD_PATTERN.finditer(before):
        # 紧跟在上一个容量后面的类别词属于上一个容量（「8GB 内存 512GB」里的
        # 「内存」说的是 8GB）。
        if has_prev and match.start() == 0:
            continue
        # 类别词和数字之间只允许空白或冒号之类的连接符；隔着「/」等分隔符的
        # 类别词不算（如「16g内存/512g」里的「内存」）。
        if not _CONNECTOR_PATTERN.fullmatch(before[match.end():]):
            continue
        distance = len(before) - match.end()
        if best is None or distance < best[0]:
            best = (distance, _category_kind(match))
    for match in _CATEGORY_WORD_PATTERN.finditer(after):
        if not _CONNECTOR_PATTERN.fullmatch(after[:match.start()]):
            continue
        distance = match.start()
        # 距离相同时优先取数字后面的类别词（「8GB 内存 512GB 硬盘」）。
        if best is None or distance <= best[0]:
            best = (distance, _category_kind(match))
    return best[1] if best else None


def capacity_mentions(text: str) -> list[dict]:
    """找出文本里所有能确认类别的容量描述。

    每一项包含 kind（memory / storage）、value（GB）和 evidence（原文片段）。
    没有类别词的裸容量、「可升级至 16GB」这类非当前配置都不返回。
    """
    mentions: list[dict] = []
    combined_spans: list[tuple[int, int]] = []

    for match in _COMBINED_CAPACITY_PATTERN.finditer(text):
        first = float(match.group("first"))
        second = _to_gb(float(match.group("second")), match.group("unit") or "g")
        before = text[max(0, match.start() - _CATEGORY_LOOKBEHIND):match.start()]
        # 「16+512」约定俗成是内存 + 硬盘；前面已经写了类别的（如「硬盘 1T+512G」）
        # 不按这个约定理解。内存不会到 64GB 以上这个量级，硬盘也不会比内存小。
        is_memory_plus_storage = (
            first <= 64
            and second > first
            and second <= _MAX_CAPACITY_GB
            and not _UPGRADE_MARKER_PATTERN.search(before)
            and not _CATEGORY_WORD_PATTERN.search(before)
        )
        if not is_memory_plus_storage:
            continue
        combined_spans.append((match.start(), match.end()))
        evidence = _snippet(text, match.start(), match.end())
        mentions.append({"kind": "memory", "value": first, "evidence": evidence})
        mentions.append({"kind": "storage", "value": second, "evidence": evidence})

    matches = list(_CAPACITY_PATTERN.finditer(text))
    for index, match in enumerate(matches):
        if any(start <= match.start() < end for start, end in combined_spans):
            continue
        before = text[max(0, match.start() - _CATEGORY_LOOKBEHIND):match.start()]
        if _UPGRADE_MARKER_PATTERN.search(before):
            continue
        value = _to_gb(float(match.group("value")), match.group("unit"))
        if value > _MAX_CAPACITY_GB:
            continue
        prev_end = matches[index - 1].end() if index else 0
        next_start = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        kind = _nearest_category(text, match.start(), match.end(), prev_end, next_start)
        if kind is None:
            continue
        mentions.append(
            {
                "kind": kind,
                "value": value,
                "evidence": _snippet(text, match.start(), match.end()),
            }
        )
    return mentions


def spec_label(spec: dict) -> str:
    value = float(spec["value"])
    text = str(int(value)) if value.is_integer() else str(value)
    return f"{SPEC_KINDS.get(spec['kind'], spec['kind'])} {text}GB"


def spec_evidence(fields: list[tuple[str, str, str]], spec: dict) -> dict | None:
    """核对一项容量要求；能确认时返回证据，否则返回 None。"""
    wanted = float(spec["value"])
    for field_name, original, normalized in fields:
        for mention in capacity_mentions(normalized):
            if mention["kind"] == spec["kind"] and abs(mention["value"] - wanted) < 0.5:
                # 回到原文截取片段，保留原始大小写。
                original_match = re.search(re.escape(mention["evidence"]), original, re.IGNORECASE)
                text = _snippet_around(original, original_match) if original_match else mention["evidence"]
                return {"condition": spec_label(spec), "field": field_name, "text": text}
    return None


def keyword_evidence(fields: list[tuple[str, str, str]], keyword: dict) -> dict | None:
    """核对一项关键词要求：任一候选写法命中，且没有被排除的写法。"""
    for phrase in keyword.get("exclude") or []:
        pattern = _phrase_pattern(phrase)
        if any(pattern.search(normalized) for _, _, normalized in fields):
            return None
    for phrase in keyword.get("phrases") or []:
        pattern = _phrase_pattern(phrase)
        for field_name, original, normalized in fields:
            # 先在规范化文本上判断命中，再回到原文里截取片段，保留原始大小写。
            if pattern.search(normalized):
                original_match = pattern.search(original)
                if original_match:
                    return {
                        "condition": keyword["label"],
                        "field": field_name,
                        "text": _snippet_around(original, original_match),
                    }
    return None


# ── 入库预提取 ──────────────────────────────────────────────────────────


def extract_capacity(product: dict) -> tuple[float | None, float | None]:
    """从商品文本里预提取 (memory_gb, storage_gb)。

    只有「能确认且取值唯一」时才给出数值：同一件商品写了多个不同容量
    （多配置、可选升级等）时返回 None，交给检索阶段用原文逐条核对，
    避免 SQL 预筛把本来能确认的商品误杀。
    """
    values: dict[str, set[float]] = {"memory": set(), "storage": set()}
    for _field_name, _original, normalized in product_text_fields(product):
        for mention in capacity_mentions(normalized):
            kind = mention.get("kind")
            if kind in values:
                values[kind].add(round(float(mention["value"]), 3))

    def _single(kind: str) -> float | None:
        candidates = values[kind]
        return next(iter(candidates)) if len(candidates) == 1 else None

    return _single("memory"), _single("storage")


def build_search_fields(product: dict) -> dict[str, Any]:
    """入库时一次算出要写进 result_items 的三个检索列。"""
    memory_gb, storage_gb = extract_capacity(product)
    return {
        "search_text": build_search_text(product),
        "memory_gb": memory_gb,
        "storage_gb": storage_gb,
    }
