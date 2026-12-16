"""12 项确定性 QA 引擎（DESIGN_SPEC.md §4.2⑧，工单 T5）。

8 项 ERROR（E1–E8）+ 4 项 WARN（W1–W4），统一入口 ``run_chapter_qa``，
并提供 ``write_qa_report_json`` 与全书汇总表 ``write_qa_summary_md``。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from lxml import etree
from pydantic import BaseModel, Field, model_validator

from .config import PunctuationPolicy, QAConfig
from .glossary import GlossaryEntry, GlossaryMatcher
from .source_codec import ChapterIR, render_xhtml

__all__ = [
    "QAIssue",
    "QAReport",
    "check_e1_dom_xml",
    "check_e2_strict_terms",
    "check_e3_hard_forbidden",
    "check_e4_english_residual",
    "check_e5_length_ratio",
    "check_e6_bracket_balance",
    "check_e7_paren_meta",
    "check_e8_title_h2",
    "check_w1_context_forbidden",
    "check_w2_system_you",
    "check_w3_ai_cliche",
    "check_w4_alias_split",
    "run_chapter_qa",
    "write_qa_report_json",
    "write_qa_summary_md",
]

# ---------------------------------------------------------------------------
# 正则与常量
# ---------------------------------------------------------------------------

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
# 连续 ≥3 个拉丁词（允许词内 ' - 与所有格）
_LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z'’-]*(?:[ \t]+[A-Za-z][A-Za-z'’-]*){2,}")
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_SYSTEM_BRACKET_RE = re.compile(r"［([^］]*)］")

# §4.2⑧ E6：八对全角引号/括号（与 PunctuationPolicy 默认值一一对应）
_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (
    ("“", "”"),  # dialogue
    ("‘", "’"),  # inner_quote
    ("「", "」"),  # monologue
    ("『", "』"),  # outer_god_brackets
    ("［", "］"),  # system_brackets
    ("【", "】"),  # true_voice_brackets
    ("〈", "〉"),  # nebula_brackets
    ("《", "》"),  # book_brackets
)

# E1：必须零丢失的结构标签
_STRUCTURAL_TAGS: tuple[str, ...] = ("fieldset", "aside", "a", "img")

_XHTML_NS = "http://www.w3.org/1999/xhtml"


def _local(el: Any) -> str | None:
    """元素的 localname（剥离 XHTML 命名空间）。"""
    if not isinstance(el.tag, str):
        return None
    return etree.QName(el.tag).localname


def _parse_xhtml(xhtml: str) -> Any:
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    return etree.fromstring(xhtml.encode("utf-8"), parser)


# ---------------------------------------------------------------------------
# Pydantic 模型
# ---------------------------------------------------------------------------


class QAIssue(BaseModel):
    """单条 QA 发现。``code`` 为 E1–E8 / W1–W4。"""

    code: str
    level: Literal["ERROR", "WARN"]
    block_id: str | None = None
    message: str
    detail: str = ""


class QAReport(BaseModel):
    """一章的 QA 汇总。``error_count``/``warn_count`` 由 ``issues`` 自动重算。"""

    chapter: int
    issues: list[QAIssue] = Field(default_factory=list)
    error_count: int = 0
    warn_count: int = 0

    @model_validator(mode="after")
    def _recount(self) -> "QAReport":
        self.error_count = sum(1 for i in self.issues if i.level == "ERROR")
        self.warn_count = sum(1 for i in self.issues if i.level == "WARN")
        return self

    @property
    def passed(self) -> bool:
        return self.error_count == 0


# ---------------------------------------------------------------------------
# ERROR 检查：E1–E8
# ---------------------------------------------------------------------------


def _expected_structural_counts(ir: ChapterIR) -> dict[str, int]:
    """从 IR 骨架推导 fieldset/aside/a/img 的期望数量（与渲染器同构）。"""
    counts = {t: 0 for t in _STRUCTURAL_TAGS}
    block_by_id = {b.id: b for b in ir.blocks}

    def walk(nodes: list[dict]) -> None:
        for node in nodes:
            if node["type"] == "container":
                if node["tag"] in counts:
                    counts[node["tag"]] += 1
                walk(node["children"])
            elif node["type"] == "block":
                b = block_by_id.get(node["id"])
                if b is not None and b.tag in counts:
                    counts[b.tag] += 1

    walk(ir.raw_skeleton_meta.get("body_nodes", []))
    for inline_list in ir.raw_skeleton_meta.get("inlines", {}).values():
        for inl in inline_list:
            tag = inl.get("tag")
            if tag in counts:
                counts[tag] += 1
    return counts


def check_e1_dom_xml(ir: ChapterIR, xhtml: str) -> list[QAIssue]:
    """E1：渲染结果 XML 合法性 + 结构标签数量与关键属性零丢失。"""
    issues: list[QAIssue] = []
    try:
        root = _parse_xhtml(xhtml)
    except etree.XMLSyntaxError as exc:
        return [QAIssue(code="E1", level="ERROR", message=f"XML 解析失败: {exc}")]
    if root is None:
        return [QAIssue(code="E1", level="ERROR", message="XML 解析结果为空")]

    rendered_counts = {t: 0 for t in _STRUCTURAL_TAGS}
    rendered_elems: dict[str, list[Any]] = {}
    for el in root.iter():
        name = _local(el)
        if name is None:
            continue
        rendered_elems.setdefault(name, []).append(el)
        if name in rendered_counts:
            rendered_counts[name] += 1

    expected = _expected_structural_counts(ir)
    for tag in _STRUCTURAL_TAGS:
        if rendered_counts[tag] != expected[tag]:
            issues.append(
                QAIssue(
                    code="E1",
                    level="ERROR",
                    message=f"<{tag}> 数量丢失：期望 {expected[tag]}，实际 {rendered_counts[tag]}",
                )
            )

    # 关键属性零丢失：每个带 attrs 的块，渲染文档中必须存在同 tag 且 attrs 超集的元素
    nsmap = dict(getattr(root, "nsmap", {}) or {})

    def _expand(key: str) -> str:
        """将 ``epub:type`` 这类前缀键展开为 lxml 的 ``{uri}local`` 形式。"""
        if ":" in key:
            prefix, local = key.split(":", 1)
            uri = nsmap.get(prefix)
            if uri:
                return f"{{{uri}}}{local}"
        return key

    for b in ir.blocks:
        if not b.attrs:
            continue
        need = dict(b.attrs)
        ok = False
        for el in rendered_elems.get(b.tag, []):
            have = dict(el.attrib)
            if all(have.get(k) == v or have.get(_expand(k)) == v for k, v in need.items()):
                ok = True
                break
        if not ok:
            issues.append(
                QAIssue(
                    code="E1",
                    level="ERROR",
                    block_id=b.id,
                    message=f"<{b.tag}> 关键属性丢失: {need}",
                )
            )
    return issues


def check_e2_strict_terms(
    ir: ChapterIR, translated_map: dict[str, str], matcher: GlossaryMatcher
) -> list[QAIssue]:
    """E2：``strict=true`` 命中术语，译文必须出现指定中文译名。"""
    issues: list[QAIssue] = []
    for b in ir.blocks:
        if not b.translatable:
            continue
        zh = translated_map.get(b.id, "")
        for m in matcher.match_text(b.text):
            if m.strict and m.zh not in zh:
                issues.append(
                    QAIssue(
                        code="E2",
                        level="ERROR",
                        block_id=b.id,
                        message=f"术语 {m.en!r} 应译为 {m.zh!r}，译文未出现",
                    )
                )
    return issues


def check_e3_hard_forbidden(full_zh: str, entries: list[GlossaryEntry]) -> list[QAIssue]:
    """E3：``hard`` 级禁用词回归（扫描译文全文）。"""
    issues: list[QAIssue] = []
    for e in entries:
        for r in e.forbidden:
            if r.scope == "hard" and r.term in full_zh:
                issues.append(
                    QAIssue(
                        code="E3",
                        level="ERROR",
                        message=f"hard 禁用词回归: {r.term!r}（词条 {e.en!r}）",
                    )
                )
    return issues


def check_e4_english_residual(
    translated_map: dict[str, str], whitelist: list[str]
) -> list[QAIssue]:
    """E4：译文英文残留（连续 ≥3 个拉丁词；仅扫描块文本，天然排除 XML 标签/属性）。"""
    issues: list[QAIssue] = []
    wl = {w.lower() for w in whitelist}
    for bid, zh in translated_map.items():
        for m in _LATIN_RUN_RE.finditer(zh):
            words = re.split(r"[ \t]+", m.group(0))
            bad = [w for w in words if w.lower() not in wl]
            if bad:
                issues.append(
                    QAIssue(
                        code="E4",
                        level="ERROR",
                        block_id=bid,
                        message=f"英文残留: {m.group(0)!r}",
                        detail=f"非白名单词: {bad}",
                    )
                )
    return issues


def check_e5_length_ratio(
    ir: ChapterIR, translated_map: dict[str, str], qa: QAConfig
) -> list[QAIssue]:
    """E5：长度比异常（跳过源词数 < ``short_block_word_threshold`` 的极短块）+ n-gram 复读。"""
    issues: list[QAIssue] = []
    for b in ir.blocks:
        if not b.translatable:
            continue
        zh = translated_map.get(b.id, "")
        en_words = len(b.text.split())
        if en_words < qa.short_block_word_threshold:
            continue  # 极短叹词块（如 "And." -> “然后。”）免检
        zh_chars = len(_CJK_RE.findall(zh))
        ratio = zh_chars / en_words
        if ratio < qa.length_ratio_min or ratio > qa.length_ratio_max:
            issues.append(
                QAIssue(
                    code="E5",
                    level="ERROR",
                    block_id=b.id,
                    message=f"长度比异常: zh_chars/en_words = {ratio:.2f}，超出 [{qa.length_ratio_min}, {qa.length_ratio_max}]",
                )
            )

    # n-gram 复读死循环：长度 n 的短语连续重复 ≥ k 次
    n, k = qa.repeat_ngram_min_len, qa.repeat_ngram_min_count
    for bid, zh in translated_map.items():
        if len(zh) < n * k:
            continue
        for i in range(len(zh) - n * k + 1):
            if zh[i : i + n * k] == zh[i : i + n] * k:
                issues.append(
                    QAIssue(
                        code="E5",
                        level="ERROR",
                        block_id=bid,
                        message=f"n-gram 复读: {zh[i:i + n]!r} 连续重复 {k} 次",
                    )
                )
                break
    return issues


def check_e6_bracket_balance(
    translated_map: dict[str, str], policy: PunctuationPolicy
) -> list[QAIssue]:
    """E6：八对全角引号/括号栈式平衡校验（允许合法嵌套 ``「“……”」``）。"""
    pairs = (
        (policy.dialogue[0], policy.dialogue[1]),
        (policy.inner_quote[0], policy.inner_quote[1]),
        (policy.monologue[0], policy.monologue[1]),
        (policy.outer_god_brackets[0], policy.outer_god_brackets[1]),
        (policy.system_brackets[0], policy.system_brackets[1]),
        (policy.true_voice_brackets[0], policy.true_voice_brackets[1]),
        (policy.nebula_brackets[0], policy.nebula_brackets[1]),
        (policy.book_brackets[0], policy.book_brackets[1]),
    )
    openers = {o: c for o, c in pairs}
    closers = {c: o for o, c in pairs}

    issues: list[QAIssue] = []
    for bid, zh in translated_map.items():
        stack: list[str] = []
        ok = True
        for ch in zh:
            if ch in openers:
                stack.append(ch)
            elif ch in closers:
                if not stack or stack[-1] != closers[ch]:
                    ok = False
                    break
                stack.pop()
        if not ok:
            issues.append(
                QAIssue(code="E6", level="ERROR", block_id=bid, message="引号/括号配对错乱")
            )
        elif stack:
            issues.append(
                QAIssue(
                    code="E6",
                    level="ERROR",
                    block_id=bid,
                    message=f"引号/括号未闭合: {''.join(stack)!r}",
                )
            )
    return issues


def check_e7_paren_meta(
    ir: ChapterIR, translated_map: dict[str, str]
) -> list[QAIssue]:
    """E7：源文 ``(...)`` 内含汉字/韩文元文本时，核对译文是否保留。"""
    issues: list[QAIssue] = []
    for b in ir.blocks:
        if not b.translatable:
            continue
        zh = translated_map.get(b.id, "")
        for m in _PAREN_RE.finditer(b.text):
            inner = m.group(1)
            metas = _CJK_RE.findall(inner) + _HANGUL_RE.findall(inner)
            if not metas:
                continue
            missing = [ch for ch in metas if ch not in zh]
            if missing:
                issues.append(
                    QAIssue(
                        code="E7",
                        level="ERROR",
                        block_id=b.id,
                        message=f"括号内元文本丢失: {''.join(missing)!r}（源文 ({inner})）",
                    )
                )
    return issues


def check_e8_title_h2(xhtml: str) -> list[QAIssue]:
    """E8：``<title>`` 与译后 ``<h2>`` 缺失或不一致。"""
    issues: list[QAIssue] = []
    try:
        root = _parse_xhtml(xhtml)
    except etree.XMLSyntaxError:
        # XML 合法性已由 E1 报告，此处不重复
        return issues
    if root is None:
        return issues

    title_el = root.find(f".//{{{_XHTML_NS}}}title")
    if title_el is None:
        title_el = root.find(".//title")
    title = (title_el.text or "").strip() if title_el is not None else None

    body = root.find(f"{{{_XHTML_NS}}}body")
    if body is None:
        body = root.find("body")
    h2_text: str | None = None
    if body is not None:
        for el in body.iter():
            if _local(el) == "h2":
                h2_text = "".join(el.itertext()).strip()
                break

    if title is None:
        issues.append(QAIssue(code="E8", level="ERROR", message="<title> 缺失"))
    if h2_text is None:
        issues.append(QAIssue(code="E8", level="ERROR", message="<h2> 缺失"))
    if title is not None and h2_text is not None and title != h2_text:
        issues.append(
            QAIssue(
                code="E8",
                level="ERROR",
                message=f"<title> 与 <h2> 不一致: {title!r} != {h2_text!r}",
            )
        )
    return issues


# ---------------------------------------------------------------------------
# WARN 检查：W1–W4
# ---------------------------------------------------------------------------


def check_w1_context_forbidden(
    ir: ChapterIR, translated_map: dict[str, str], entries: list[GlossaryEntry]
) -> list[QAIssue]:
    """W1：``context`` 级禁用词——仅当对应区块英文命中 ``en_trigger`` 时才告警。"""
    issues: list[QAIssue] = []
    for b in ir.blocks:
        if not b.translatable:
            continue
        zh = translated_map.get(b.id, "")
        en_lower = b.text.lower()
        for e in entries:
            for r in e.forbidden:
                if r.scope != "context":
                    continue
                triggered = any(t.lower() in en_lower for t in r.en_trigger)
                if triggered and r.term in zh:
                    issues.append(
                        QAIssue(
                            code="W1",
                            level="WARN",
                            block_id=b.id,
                            message=f"context 禁用词 {r.term!r} 在 en_trigger 命中区块出现（词条 {e.en!r}）",
                        )
                    )
    return issues


def check_w2_system_you(translated_map: dict[str, str]) -> list[QAIssue]:
    """W2：系统框 ``［...］`` 内残留第二人称 ``你``（未用 ``您``）。"""
    issues: list[QAIssue] = []
    for bid, zh in translated_map.items():
        for m in _SYSTEM_BRACKET_RE.finditer(zh):
            if "你" in m.group(1):
                issues.append(
                    QAIssue(
                        code="W2",
                        level="WARN",
                        block_id=bid,
                        message=f"系统框内残留“你”: ［{m.group(1)}］",
                    )
                )
    return issues


def check_w3_ai_cliche(full_zh: str, qa: QAConfig) -> list[QAIssue]:
    """W3：AI 水词密度告警（每千字出现频次超阈值）。"""
    if not full_zh or not qa.ai_cliche_words:
        return []
    total = sum(full_zh.count(w) for w in qa.ai_cliche_words)
    density = total / (len(full_zh) / 1000.0)
    if density > qa.ai_cliche_max_per_1k_chars:
        return [
            QAIssue(
                code="W3",
                level="WARN",
                message=f"AI 水词密度 {density:.1f}/千字，超过阈值 {qa.ai_cliche_max_per_1k_chars}",
            )
        ]
    return []


def check_w4_alias_split(ir: ChapterIR, entries: list[GlossaryEntry]) -> list[QAIssue]:
    """W4：同章内同一角色出现多种别名分裂（英文源文命中 ≥2 个同词条别名）。

    长别名优先计数并占用其匹配区间；短别名（如 ``Dokja``）仅当存在
    不与长别名（如 ``Kim Dokja``）重叠的独立出现时才计入，避免子串误报。
    """
    issues: list[QAIssue] = []
    full_en = " ".join(b.text for b in ir.blocks)
    for e in entries:
        variants = sorted({v for v in [e.en, *e.en_variants] if v}, key=len, reverse=True)
        counted: list[str] = []
        occupied: list[tuple[int, int]] = []
        for v in variants:
            pat = rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])"
            spans = [m.span() for m in re.finditer(pat, full_en, re.IGNORECASE)]
            fresh = [
                s
                for s in spans
                if not any(not (s[1] <= o[0] or s[0] >= o[1]) for o in occupied)
            ]
            if fresh:
                counted.append(v)
                occupied.extend(fresh)
        if len(counted) >= 2:
            issues.append(
                QAIssue(
                    code="W4",
                    level="WARN",
                    message=f"别名分裂风险: {e.zh!r} 在本章出现 {' / '.join(counted)}",
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 统一入口与报告写出
# ---------------------------------------------------------------------------


def run_chapter_qa(
    chapter: int,
    ir: ChapterIR,
    translated_map: dict[str, str],
    matcher: GlossaryMatcher,
    qa_config: QAConfig,
    policy: PunctuationPolicy | None = None,
) -> QAReport:
    """对一章执行全部 12 项检查，返回 ``QAReport``。"""
    policy = policy or PunctuationPolicy()
    xhtml = render_xhtml(ir, translated_map)
    full_zh = "\n".join(translated_map.get(b.id, "") for b in ir.blocks)

    issues: list[QAIssue] = []
    issues += check_e1_dom_xml(ir, xhtml)
    issues += check_e2_strict_terms(ir, translated_map, matcher)
    issues += check_e3_hard_forbidden(full_zh, matcher.entries)
    issues += check_e4_english_residual(translated_map, qa_config.en_whitelist)
    issues += check_e5_length_ratio(ir, translated_map, qa_config)
    issues += check_e6_bracket_balance(translated_map, policy)
    issues += check_e7_paren_meta(ir, translated_map)
    issues += check_e8_title_h2(xhtml)
    issues += check_w1_context_forbidden(ir, translated_map, matcher.entries)
    issues += check_w2_system_you(translated_map)
    issues += check_w3_ai_cliche(full_zh, qa_config)
    issues += check_w4_alias_split(ir, matcher.entries)
    return QAReport(chapter=chapter, issues=issues)


def write_qa_report_json(report: QAReport, out_json: Path) -> Path:
    """将单章 QA 报告写为 JSON。"""
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps(report.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return out_json


def write_qa_summary_md(reports: list[QAReport], out_md: Path) -> Path:
    """全书汇总表：按 ``error_count`` 降序、``warn_count`` 降序排列。"""
    ordered = sorted(reports, key=lambda r: (-r.error_count, -r.warn_count, r.chapter))
    lines: list[str] = ["# QA 全书汇总", "", "| 章节 | ERROR | WARN | 状态 |", "|---|---|---|---|"]
    for r in ordered:
        status = "PASS" if r.passed else "FAIL"
        lines.append(f"| ch_{r.chapter:04d} | {r.error_count} | {r.warn_count} | {status} |")
    out_md = Path(out_md)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_md


