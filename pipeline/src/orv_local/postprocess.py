"""官方本传确定性后处理器（DESIGN_SPEC.md 第 2 节 + 4.2⑦）。

100% 确定性规则管道，按顺序幂等执行，彻底剥离 LLM 的标点负担：

1. 文本节点与标签隔离：仅作用于文本节点/块内容，绝不碰 HTML 标签属性与结构。
2. 空白与省略号/叹号/问号：连续 3 个以上英文点 → ``……``；中文句内半角
   ``!``/``?`` → 全角 ``！``/``？``（保留纯英文 URL/编号）。
3. ASCII 引号配对全角化：残留半角 ``"`` / ``'`` 按栈配对转为 ``“ ”`` /
   ``‘ ’``（保留英文缩写如 ``It's``、``I'm``）。
4. 系统方括号全角化：``[...]`` → ``［...］``，严格豁免脚注锚点
   ``Note [1]``、``[NOTE 1]``、``注 [1]``、``注[1]``（及变体 ``[注 1]``）。
5. 星云/任务单书名号：文本中的 ``&lt;...&gt;`` / ``<...>`` 转全角 ``〈...〉``。
6. 句首冗余破折号清理：``“——`` → ``“``、``「——`` → ``「``，严格保留句尾
   打断 ``“我——”`` 与行首独立白日幽会 ``——``。
7. ``Coin`` 规范化：``coins?``（大小写不敏感）统一为 ``Coin``，并规范化
   中文字符/数字与 ``Coin`` 之间的空格。
8. 系统框句式微调：``［...］`` 内部 ``正注视着`` → ``注视着``、
   ``注视着你`` → ``注视着您``、``获得了`` 后的 ``你`` → ``您``。
9. ``<title>`` 同步：强制同步 ``<head><title>`` 与译后 ``<h2>`` 一致。
"""

from __future__ import annotations

import re

from .config import PunctuationPolicy

__all__ = [
    "postprocess_text_block",
    "postprocess_xhtml",
]

# ---------------------------------------------------------------------------
# 基础字符类与编译正则
# ---------------------------------------------------------------------------

#: CJK 表意文字 + CJK 标点 + 假名 + 全角形式（用于“中文语境”判定）
_CJK = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uff5e"

#: 连续 3 个以上英文点 → 全角省略号
_ELLIPSIS_RE = re.compile(r"\.{3,}")

#: 半角叹号/问号连击（整体判定，避免 ``!?`` 被拆散）
_BANG_RUN_RE = re.compile(r"[!?]+")

#: 货币单位（前后不得再紧邻英文字母，兼容 ``100coin`` 这类数字紧贴形态）
_COIN_RE = re.compile(r"(?<![A-Za-z])coins?(?![A-Za-z])", re.IGNORECASE)

#: 系统方括号（不嵌套，内容不含方括号）
_SQ_BRACKET_RE = re.compile(r"\[([^\[\]]*)\]")

#: 脚注锚点内容：``1`` / ``注 1`` / ``NOTE 1`` / ``注1`` 等
_FOOTNOTE_CONTENT_RE = re.compile(r"\s*(?:Note|NOTE|注)?\s*\d+\s*")

#: 脚注锚点前缀：``Note `` / ``注`` / ``NOTE``
_FOOTNOTE_PREFIX_RE = re.compile(r"(?:Note|NOTE|注)\s*$")

#: 单书名号候选（解码后文本中的 ``<...>``，排除标签形态 ``<x`` / ``</x`` / ``<!`` / ``<?``）
_ANGLE_RE = re.compile(r"<([^<>/!?][^<>]*)>")

#: 系统框（全角，规则 8 的作用域）
_SYS_BRACKET_RE = re.compile(r"［(.*?)］")

#: 句首包裹型破折号（开引号/开括号后紧跟的 ``——``）
_LEAD_DASH_RE = re.compile(r"([“「『【])——")

#: HTML 标签（含引号属性、注释、DOCTYPE、PI；属性值内的 ``>`` 不误切）
_TAG_RE = re.compile(r"""<[A-Za-z/!?](?:[^>"']|"[^"]*"|'[^']*')*>""")

#: XML 实体
_ENTITY_RE = re.compile(r"&(lt|gt|amp|quot|apos|#(\d+)|#x([0-9a-fA-F]+));")

#: 英文缩写撇号白名单（``It's`` / ``I'm`` / ``don't`` 等，规则 3 豁免）
_CONTRACTION_RE = re.compile(r"[A-Za-z]'(?:s|t|re|ve|ll|d|m)\b")

#: title / h2 提取（规则 9）
_TITLE_RE = re.compile(r"(<title>)(.*?)(</title>)", re.S)
_H2_RE = re.compile(r"(<h2[^>]*>)(.*?)(</h2>)", re.S)


def _is_cjk(ch: str | None) -> bool:
    """判定单个字符是否属于中文语境（含 CJK 标点与全角形式）。"""
    return bool(ch) and bool(re.match(f"[{_CJK}]", ch))


# ---------------------------------------------------------------------------
# 实体编解码（postprocess_xhtml 专用，保证 ``&amp;`` 等无损往返）
# ---------------------------------------------------------------------------

def _decode_entities(s: str) -> str:
    def rep(m: re.Match) -> str:
        name = m.group(1)
        if name == "lt":
            return "<"
        if name == "gt":
            return ">"
        if name == "amp":
            return "&"
        if name == "quot":
            return '"'
        if name == "apos":
            return "'"
        if m.group(2):
            return chr(int(m.group(2)))
        return chr(int(m.group(3), 16))

    return _ENTITY_RE.sub(rep, s)


def _escape_text(s: str) -> str:
    """文本节点再转义：仅 ``&`` ``<`` ``>`` 三个 XML 必需字符。"""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------------------
# 规则 2/3/7/8 的独立子函数（便于单测与幂等验证）
# ---------------------------------------------------------------------------

def _convert_bang_question(text: str, policy: PunctuationPolicy) -> str:
    """中文语境内半角 ``!``/``?`` → 全角；纯英文 URL/编号 token 保留。"""
    bang, quest = "！", "？"

    def rep(m: re.Match) -> str:
        run = m.group(0)
        before = text[m.start() - 1] if m.start() > 0 else ""
        after = text[m.end()] if m.end() < len(text) else ""
        if _is_cjk(before) or _is_cjk(after):
            return run.replace("!", bang).replace("?", quest)
        return run

    return _BANG_RUN_RE.sub(rep, text)


def _pair_ascii_quotes(text: str, policy: PunctuationPolicy) -> str:
    """半角 ``"`` / ``'`` 栈配对全角化；英文缩写撇号豁免。"""
    d_open, d_close = policy.dialogue[0], policy.dialogue[1]
    i_open, i_close = policy.inner_quote[0], policy.inner_quote[1]

    out: list[str] = []
    stack: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == "'":
            m = _CONTRACTION_RE.match(text, pos)
            if m:
                out.append(m.group(0))
                pos = m.end()
                continue
            if stack and stack[-1] == "'":
                out.append(i_close)
                stack.pop()
            else:
                out.append(i_open)
                stack.append("'")
            pos += 1
            continue
        if ch == '"':
            if stack and stack[-1] == '"':
                out.append(d_close)
                stack.pop()
            else:
                out.append(d_open)
                stack.append('"')
            pos += 1
            continue
        # 普通片段：吞掉连续缩写撇号，避免误切
        m = _CONTRACTION_RE.match(text, pos)
        if m and ch.isalpha():
            out.append(m.group(0))
            pos = m.end()
            continue
        out.append(ch)
        pos += 1
    return "".join(out)


def _normalize_coin(text: str, policy: PunctuationPolicy) -> str:
    """``coins?`` → ``Coin``，并规范化中文/数字与 ``Coin`` 间空格。"""
    text = _COIN_RE.sub(policy.coin_canonical, text)
    coin = re.escape(policy.coin_canonical)
    # 中文紧跟数字紧跟 Coin：获得100 Coin → 获得 100 Coin
    text = re.sub(rf"(?<=[{_CJK}])\s*(?=\d[\d,]*\s*{coin}\b)", " ", text)
    # 中文紧跟 Coin：持有Coin → 持有 Coin
    text = re.sub(rf"(?<=[{_CJK}])\s*(?={coin}\b)", " ", text)
    # 数字紧跟 Coin：500Coin → 500 Coin
    text = re.sub(rf"(?<=\d)\s*(?={coin}\b)", " ", text)
    return text


def _fix_system_brackets(text: str, policy: PunctuationPolicy) -> str:
    """仅在 ``［...］`` 内部执行系统播报句式微调（规则 8）。"""
    you = policy.system_honorific_you

    def rep(m: re.Match) -> str:
        inner = m.group(1)
        inner = inner.replace("正注视着", "注视着")
        inner = inner.replace("注视着你", f"注视着{you}")
        inner = re.sub(rf"(?<=获得了)你", you, inner)
        return f"［{inner}］"

    return _SYS_BRACKET_RE.sub(rep, text)


# ---------------------------------------------------------------------------
# 规则 4/5/6 的独立子函数
# ---------------------------------------------------------------------------

def _convert_square_brackets(text: str, policy: PunctuationPolicy) -> str:
    """``[...]`` → ``［...］``，严格豁免脚注锚点（规则 4）。"""
    ob, cb = policy.system_brackets[0], policy.system_brackets[1]

    def rep(m: re.Match) -> str:
        content = m.group(1)
        if _FOOTNOTE_CONTENT_RE.fullmatch(content):
            prefix = text[: m.start()]
            if re.search(r"Note|NOTE|注", content) or _FOOTNOTE_PREFIX_RE.search(prefix):
                return m.group(0)
        return f"{ob}{content}{cb}"

    return _SQ_BRACKET_RE.sub(rep, text)


def _convert_angle_brackets(text: str, policy: PunctuationPolicy) -> str:
    """解码后文本中的 ``<...>`` → ``〈...〉``（规则 5）。"""
    ob, cb = policy.nebula_brackets[0], policy.nebula_brackets[1]
    return _ANGLE_RE.sub(lambda m: f"{ob}{m.group(1)}{cb}", text)


def _strip_leading_dashes(text: str, policy: PunctuationPolicy) -> str:
    """清除开引号后的包裹型破折号；句尾打断与行首独立 ``——`` 不动（规则 6）。"""
    return _LEAD_DASH_RE.sub(r"\1", text)


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------

def postprocess_text_block(
    text: str, policy: PunctuationPolicy, block_kind: str = "narration"
) -> str:
    """对单个文本块执行确定性标点/符号归一化（规则 2–8，幂等）。

    ``block_kind`` 为 ``"footnote"`` 且 ``policy.preserve_footnote_brackets``
    为真时，整块豁免方括号全角化。
    """
    text = _ELLIPSIS_RE.sub(policy.ellipsis, text)
    text = _convert_bang_question(text, policy)
    text = _pair_ascii_quotes(text, policy)
    text = _convert_angle_brackets(text, policy)
    if not (block_kind == "footnote" and policy.preserve_footnote_brackets):
        text = _convert_square_brackets(text, policy)
    text = _strip_leading_dashes(text, policy)
    text = _normalize_coin(text, policy)
    text = _fix_system_brackets(text, policy)
    return text


def _split_text_segments(xhtml: str) -> list[tuple[str, str]]:
    """按标签切分 XHTML，返回 ``("tag"|"text", 片段)`` 序列（规则 1）。"""
    parts: list[tuple[str, str]] = []
    pos = 0
    for m in _TAG_RE.finditer(xhtml):
        if m.start() > pos:
            parts.append(("text", xhtml[pos : m.start()]))
        parts.append(("tag", m.group(0)))
        pos = m.end()
    if pos < len(xhtml):
        parts.append(("text", xhtml[pos:]))
    return parts


def _sync_title(xhtml: str) -> str:
    """规则 9：``<title>`` 与首个 ``<h2>`` 译后文本强制一致。"""
    h2 = _H2_RE.search(xhtml)
    title = _TITLE_RE.search(xhtml)
    if not h2 or not title:
        return xhtml
    h2_text = _decode_entities(h2.group(2))
    title_text = _decode_entities(title.group(2))
    if h2_text == title_text:
        return xhtml
    return xhtml[: title.start(2)] + _escape_text(h2_text) + xhtml[title.end(2) :]


def postprocess_xhtml(xhtml: str, policy: PunctuationPolicy) -> str:
    """对整篇 XHTML 做无损标点对齐：仅处理文本节点，标签/属性零改动。"""
    out: list[str] = []
    for kind, seg in _split_text_segments(xhtml):
        if kind == "tag":
            out.append(seg)
        else:
            decoded = _decode_entities(seg)
            out.append(_escape_text(postprocess_text_block(decoded, policy)))
    return _sync_title("".join(out))
