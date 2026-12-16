"""qa.py 单元测试（工单 T5）。

覆盖：12 项规则（E1–E8 / W1–W4）各自正例（PASS）与反例（命中）、
统一入口 run_chapter_qa、报告 JSON 与全书汇总表，以及对真实
ch_585.xhtml 跑出完整 QAReport 的端到端测试。
"""

from __future__ import annotations

import json
from pathlib import Path

from orv_local.config import PunctuationPolicy, QAConfig
from orv_local.glossary import ForbiddenRule, GlossaryEntry, GlossaryMatcher
from orv_local.qa import (
    QAIssue,
    QAReport,
    check_e1_dom_xml,
    check_e2_strict_terms,
    check_e3_hard_forbidden,
    check_e4_english_residual,
    check_e5_length_ratio,
    check_e6_bracket_balance,
    check_e7_paren_meta,
    check_e8_title_h2,
    check_w1_context_forbidden,
    check_w2_system_you,
    check_w3_ai_cliche,
    check_w4_alias_split,
    run_chapter_qa,
    write_qa_report_json,
    write_qa_summary_md,
)
from orv_local.source_codec import BlockItem, ChapterIR, parse_chapter_ir, render_xhtml

REPO_ROOT = Path(__file__).resolve().parents[2]
CH585 = REPO_ROOT / "orv_sequel_eng" / "OEBPS" / "ch_585.xhtml"

_WHITELIST = ["Coin", "ORV", "Steam", "NEP", "BE", "DF", "SS", "SSS", "EX", "Note", "NOTE", "sing", "song"]
_CLICHE = ["瞬间", "剧烈", "滔天", "面若寒霜", "宛如", "极其", "猛然", "令人窒息", "骤然", "狠狠"]


def _qa_config() -> QAConfig:
    return QAConfig(
        en_whitelist=list(_WHITELIST),
        length_ratio_min=0.8,
        length_ratio_max=3.8,
        short_block_word_threshold=4,
        repeat_ngram_min_len=6,
        repeat_ngram_min_count=4,
        ai_cliche_words=list(_CLICHE),
        ai_cliche_max_per_1k_chars=6.0,
    )


def _block(
    bid: str,
    text: str,
    tag: str = "p",
    kind: str = "narration",
    attrs: dict[str, str] | None = None,
    translatable: bool = True,
) -> BlockItem:
    return BlockItem(
        id=bid,
        tag=tag,
        kind=kind,  # type: ignore[arg-type]
        text=text,
        attrs=attrs or {},
        translatable=translatable,
    )


def _ir(blocks: list[BlockItem], head_title: str = "T") -> ChapterIR:
    nodes = [{"type": "block", "id": b.id} for b in blocks]
    return ChapterIR(
        chapter=1,
        head_title=head_title,
        blocks=blocks,
        raw_skeleton_meta={"body_nodes": nodes},
    )


def _entry(
    en: str,
    zh: str,
    variants: list[str] | None = None,
    forbidden: list[ForbiddenRule] | None = None,
    strict: bool = True,
) -> GlossaryEntry:
    return GlossaryEntry(
        id=f"t::{en}",
        en=en,
        en_variants=variants or [en],
        zh=zh,
        forbidden=forbidden or [],
        category="t",
        strict=strict,
    )


# --------------------------------------------------------------------------
# E1：DOM 与 XML 合法性
# --------------------------------------------------------------------------


def test_e1_pass_structural_counts_and_attrs():
    blocks = [
        _block("P01", "正文。"),
        _block("P02", "脚注。", tag="aside", kind="footnote", attrs={"id": "note1", "epub:type": "footnote"}),
        _block("P03", "", tag="img", kind="img_only", attrs={"src": "stigma.png", "alt": "icon"}),
        _block("P04", "注 [1]", tag="a", kind="footnote", attrs={"href": "#note1"}),
    ]
    ir = _ir(blocks)
    xhtml = render_xhtml(ir, {"P01": "正文。", "P02": "脚注。", "P04": "注 [1]"})
    assert check_e1_dom_xml(ir, xhtml) == []


def test_e1_fail_broken_xml():
    ir = _ir([_block("P01", "正文。")])
    issues = check_e1_dom_xml(ir, "<html><body><p>未閉合</body></html>")
    assert len(issues) == 1
    assert issues[0].code == "E1" and issues[0].level == "ERROR"


def test_e1_fail_attr_loss():
    blocks = [
        _block("P02", "脚注。", tag="aside", kind="footnote", attrs={"id": "note1", "epub:type": "footnote"}),
    ]
    ir = _ir(blocks)
    xhtml = render_xhtml(ir, {"P02": "脚注。"})
    broken = xhtml.replace('id="note1"', "")
    issues = check_e1_dom_xml(ir, broken)
    assert any(i.code == "E1" and "属性丢失" in i.message for i in issues)


# --------------------------------------------------------------------------
# E2：strict 术语译名
# --------------------------------------------------------------------------


def test_e2_pass_strict_term_present():
    matcher = GlossaryMatcher([_entry("Kim Dokja", "金獨子")])
    ir = _ir([_block("P01", "Kim Dokja smiled.")])
    assert check_e2_strict_terms(ir, {"P01": "金獨子笑了。"}, matcher) == []


def test_e2_fail_strict_term_missing():
    matcher = GlossaryMatcher([_entry("Kim Dokja", "金獨子")])
    ir = _ir([_block("P01", "Kim Dokja smiled.")])
    issues = check_e2_strict_terms(ir, {"P01": "笑了。"}, matcher)
    assert len(issues) == 1
    assert issues[0].code == "E2" and issues[0].block_id == "P01"


# --------------------------------------------------------------------------
# E3：hard 级禁用词回归
# --------------------------------------------------------------------------


def test_e3_pass_no_hard_forbidden():
    entries = [_entry("Star Relic", "星辰遺物", forbidden=[ForbiddenRule(term="星辰遺物", scope="hard")])]
    assert check_e3_hard_forbidden("他握住了遺物。", entries) == []


def test_e3_fail_hard_forbidden_regression():
    entries = [_entry("Star Relic", "星辰遺物", forbidden=[ForbiddenRule(term="星辰遺物", scope="hard")])]
    issues = check_e3_hard_forbidden("這是星辰遺物。", entries)
    assert len(issues) == 1
    assert issues[0].code == "E3" and issues[0].level == "ERROR"


# --------------------------------------------------------------------------
# E4：英文残留
# --------------------------------------------------------------------------


def test_e4_pass_whitelist_only():
    issues = check_e4_english_residual({"P01": "他獲得了 Coin ORV Steam。"}, _WHITELIST)
    assert issues == []


def test_e4_fail_three_latin_words():
    issues = check_e4_english_residual({"P01": "他打開了 Coin ORV Steam Valve。"}, _WHITELIST)
    assert len(issues) == 1
    assert issues[0].code == "E4" and issues[0].block_id == "P01"


# --------------------------------------------------------------------------
# E5：长度比异常与 n-gram 复读
# --------------------------------------------------------------------------


def test_e5_pass_short_interjection_skipped():
    qa = _qa_config()
    ir = _ir([_block("P01", "And.")])
    assert check_e5_length_ratio(ir, {"P01": "然後。"}, qa) == []


def test_e5_fail_ratio_out_of_range():
    qa = _qa_config()
    en = "he slowly walked toward the old wooden door and stopped"  # 11 词
    ir = _ir([_block("P01", en)])
    issues = check_e5_length_ratio(ir, {"P01": "門。"}, qa)  # 1 汉字 / 11 词 = 0.09
    assert len(issues) == 1
    assert issues[0].code == "E5" and "长度比" in issues[0].message


def test_e5_fail_ngram_repeat():
    qa = _qa_config()
    ir = _ir([_block("P01", "He walked to the door and stopped there again and again.")])
    zh = "他慢慢地走向" * 4  # 6-gram 短语连续重复 4 次
    issues = check_e5_length_ratio(ir, {"P01": zh}, qa)
    assert any(i.code == "E5" and "n-gram" in i.message for i in issues)


# --------------------------------------------------------------------------
# E6：引号/括号成对平衡
# --------------------------------------------------------------------------


def test_e6_pass_nested_memory_dialogue():
    policy = PunctuationPolicy()
    assert check_e6_bracket_balance({"P01": "「“依然有許多讀者……”」"}, policy) == []


def test_e6_fail_unclosed():
    policy = PunctuationPolicy()
    issues = check_e6_bracket_balance({"P01": "“未閉合的引號"}, policy)
    assert len(issues) == 1
    assert issues[0].code == "E6" and issues[0].level == "ERROR"


# --------------------------------------------------------------------------
# E7：源文括号内汉字/韩文元文本保留
# --------------------------------------------------------------------------


def test_e7_pass_cjk_meta_preserved():
    ir = _ir([_block("P01", "He smiled (千仁浩).")])
    assert check_e7_paren_meta(ir, {"P01": "他笑了（千仁浩）。"}) == []


def test_e7_fail_cjk_meta_lost():
    ir = _ir([_block("P01", "He smiled (千仁浩).")])
    issues = check_e7_paren_meta(ir, {"P01": "他笑了。"})
    assert len(issues) == 1
    assert issues[0].code == "E7" and issues[0].block_id == "P01"


def test_e7_fail_hangul_meta_lost():
    ir = _ir([_block("P01", "She whispered (한국어).")])
    issues = check_e7_paren_meta(ir, {"P01": "她低語。"})
    assert len(issues) == 1
    assert issues[0].code == "E7"


# --------------------------------------------------------------------------
# E8：title 与 h2
# --------------------------------------------------------------------------


def test_e8_pass_title_synced():
    blocks = [_block("P01", "585 Episode 6. Star Relic (2)", tag="h2", kind="heading")]
    ir = _ir(blocks, head_title="585 Episode 6. Star Relic (2)")
    xhtml = render_xhtml(ir, {"P01": "585 章 星遺物（下）"})
    assert check_e8_title_h2(xhtml) == []


def test_e8_fail_h2_missing():
    ir = _ir([_block("P01", "正文。")], head_title="T")
    xhtml = render_xhtml(ir, {"P01": "正文。"})
    issues = check_e8_title_h2(xhtml)
    assert any(i.code == "E8" and "h2" in i.message for i in issues)


def test_e8_fail_title_mismatch():
    blocks = [_block("P01", "Old Title", tag="h2", kind="heading")]
    ir = _ir(blocks, head_title="Old Title")
    # tmap 未含 h2 → title 回落为空串，与渲染出的 <h2> 原文不一致
    xhtml = render_xhtml(ir, {})
    issues = check_e8_title_h2(xhtml)
    assert any(i.code == "E8" and "不一致" in i.message for i in issues)


# --------------------------------------------------------------------------
# W1：context 级禁用词
# --------------------------------------------------------------------------


def test_w1_pass_trigger_absent():
    entries = [
        _entry(
            "activate",
            "激活",
            forbidden=[ForbiddenRule(term="激活", scope="context", en_trigger=["activate"])],
        )
    ]
    ir = _ir([_block("P01", "It will sleep now.")])
    assert check_w1_context_forbidden(ir, {"P01": "它現在沉睡。"}, entries) == []


def test_w1_fail_trigger_hit():
    entries = [
        _entry(
            "activate",
            "激活",
            forbidden=[ForbiddenRule(term="激活", scope="context", en_trigger=["activate"])],
        )
    ]
    ir = _ir([_block("P01", "It will activate soon.")])
    issues = check_w1_context_forbidden(ir, {"P01": "它很快就會激活。"}, entries)
    assert len(issues) == 1
    assert issues[0].code == "W1" and issues[0].level == "WARN"


# --------------------------------------------------------------------------
# W2：系统框内残留“你”
# --------------------------------------------------------------------------


def test_w2_pass_honorific():
    assert check_w2_system_you({"P01": "［注視著您］"}) == []


def test_w2_fail_second_person():
    issues = check_w2_system_you({"P01": "［注視著你］"})
    assert len(issues) == 1
    assert issues[0].code == "W2" and issues[0].level == "WARN"


# --------------------------------------------------------------------------
# W3：AI 水词密度
# --------------------------------------------------------------------------


def test_w3_pass_sparse():
    qa = _qa_config()
    full = "他走向門。" * 50  # 250 字，0 水词
    assert check_w3_ai_cliche(full, qa) == []


def test_w3_fail_dense():
    qa = _qa_config()
    # 用 _CLICHE[0] 构造，避免字面量字形差异；密度 = 10 / (70/1000) ≈ 142 > 6
    full = _CLICHE[0] * 10 + "x" * 50
    issues = check_w3_ai_cliche(full, qa)
    assert len(issues) == 1
    assert issues[0].code == "W3" and issues[0].level == "WARN"


# --------------------------------------------------------------------------
# W4：别名分裂
# --------------------------------------------------------------------------


def test_w4_pass_single_alias():
    entries = [_entry("Kim Dokja", "金獨子", variants=["Kim Dokja", "Dokja"])]
    ir = _ir([_block("P01", "Kim Dokja smiled.")])
    assert check_w4_alias_split(ir, entries) == []


def test_w4_fail_multi_alias():
    entries = [_entry("Kim Dokja", "金獨子", variants=["Kim Dokja", "Dokja"])]
    ir = _ir([_block("P01", "Kim Dokja smiled. Then Dokja walked away.")])
    issues = check_w4_alias_split(ir, entries)
    assert len(issues) == 1
    assert issues[0].code == "W4" and issues[0].level == "WARN"


# --------------------------------------------------------------------------
# 统一入口 run_chapter_qa：干净章节应全绿
# --------------------------------------------------------------------------


def test_run_chapter_qa_clean_chapter_passes():
    qa = _qa_config()
    matcher = GlossaryMatcher([_entry("Star Relic", "星之遺物")])
    blocks = [
        _block("P01", "585 Episode 6. Star Relic (2)", tag="h2", kind="heading"),
        _block("P02", "Kyung Sein prayed and light exploded from the box."),
    ]
    ir = _ir(blocks, head_title="585 Episode 6. Star Relic (2)")
    tmap = {"P01": "第585章 星之遺物（2）", "P02": "京善禱告，光從盒子裡炸開。"}
    report = run_chapter_qa(1, ir, tmap, matcher, qa)
    assert report.passed
    assert report.error_count == 0
    assert report.warn_count == 0


def test_run_chapter_qa_counts_consistent():
    qa = _qa_config()
    matcher = GlossaryMatcher([_entry("Kim Dokja", "金獨子")])
    blocks = [
        _block("P01", "585 Episode 6. Star Relic (2)", tag="h2", kind="heading"),
        _block("P02", "Kim Dokja smiled at the box."),
    ]
    ir = _ir(blocks, head_title="錯的標題")
    tmap = {"P02": "笑了。"}  # E2 未译出术语；h2 未译 → title 回落 head_title 与 h2 不一致
    report = run_chapter_qa(585, ir, tmap, matcher, qa)
    assert not report.passed
    assert report.error_count == sum(1 for i in report.issues if i.level == "ERROR")
    assert report.warn_count == sum(1 for i in report.issues if i.level == "WARN")
    assert any(i.code == "E2" for i in report.issues)
    assert any(i.code == "E8" for i in report.issues)


# --------------------------------------------------------------------------
# 报告写出：JSON 与全书汇总表
# --------------------------------------------------------------------------


def test_write_qa_report_json(tmp_path):
    report = QAReport(chapter=585, issues=[])
    out = write_qa_report_json(report, tmp_path / "qa" / "ch_0585.json")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["chapter"] == 585
    assert data["error_count"] == 0


def test_write_qa_summary_md_sorted(tmp_path):
    reports = [
        QAReport(chapter=1, issues=[]),  # 0/0
        QAReport(
            chapter=2,
            issues=[QAIssue(code="E1", level="ERROR", message="x")],
        ),
        QAReport(
            chapter=3,
            issues=[
                QAIssue(code="E1", level="ERROR", message="x"),
                QAIssue(code="W1", level="WARN", message="y"),
            ],
        ),
    ]
    out = write_qa_summary_md(reports, tmp_path / "summary.md")
    text = out.read_text(encoding="utf-8")
    order = [line.split("|")[1].strip() for line in text.splitlines() if line.startswith("| ch_")]
    assert order == ["ch_0003", "ch_0002", "ch_0001"]


# --------------------------------------------------------------------------
# 端到端：真实 ch_585.xhtml 跑出完整 QAReport
# --------------------------------------------------------------------------


def test_ch585_end_to_end():
    qa = _qa_config()
    matcher = GlossaryMatcher([])
    ir = parse_chapter_ir(CH585, 585)
    assert ir.chapter == 585
    assert ir.head_title  # 解析出 <h2>
    tmap = {b.id: b.text for b in ir.blocks}  # 恒等“译文”：必触发英文残留等检查
    report = run_chapter_qa(585, ir, tmap, matcher, qa)
    assert report.chapter == 585
    assert report.error_count == sum(1 for i in report.issues if i.level == "ERROR")
    assert report.warn_count == sum(1 for i in report.issues if i.level == "WARN")
    assert report.error_count > 0  # 恒等译文必现 E4 英文残留
    assert any(i.code == "E4" for i in report.issues)
    # 渲染产物合法且带样式表
    xhtml = render_xhtml(ir, tmap)
    assert 'rel="stylesheet"' in xhtml
    from orv_local.qa import _parse_xhtml

    assert _parse_xhtml(xhtml) is not None


def test_real_chapters_e1_zero_issues():
    import pytest

    eng_dir = REPO_ROOT / "orv_sequel_eng" / "OEBPS"
    if not eng_dir.is_dir():
        pytest.skip("orv_sequel_eng/OEBPS not present")
    for ch in (553, 585, 590, 1057):
        p = eng_dir / f"ch_{ch}.xhtml"
        if not p.is_file():
            pytest.skip(f"missing {p}")
        ir = parse_chapter_ir(p, ch, 0.4)
        tmap = {b.id: b.text for b in ir.blocks if b.translatable}
        rendered = render_xhtml(ir, tmap)
        assert check_e1_dom_xml(ir, rendered) == [], f"ch_{ch} triggered unexpected E1"




