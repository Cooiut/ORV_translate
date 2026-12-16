"""工单 T6：三栏可视化审阅页生成器 `diff_review.py` 单测。

验收标准（OPENCODE_TASKS.md T6）：
* 生成 HTML 可被 ``lxml.html`` 合法解析；
* 特殊字符 ``<``、``>``、``&`` 正确转义，无 XSS / 标签断裂；
* 三栏并排 + Block ID 栏、Mode C 旧译为空、字符级 diff 高亮、
  QA 徽章计数与跳转锚点、Critic 原因卡片、零外部依赖、确定性输出。

选择器一律使用 lxml 原生 XPath（venv 未安装 cssselect）。
"""

from __future__ import annotations

from pathlib import Path

from lxml import html as lxml_html

from orv_local.diff_review import (
    ChapterReview,
    ReviewBlock,
    char_diff,
    default_diff_path,
    render_diff_html,
    write_diff_review,
)
from orv_local.qa import QAIssue, QAReport


def _has_class(el, name: str) -> bool:
    return name in (el.get("class") or "").split()


def _sample_review() -> ChapterReview:
    return ChapterReview(
        chapter=591,
        title="千仁浩",
        blocks=[
            ReviewBlock(
                block_id="P01",
                block_kind="narration",
                en_text="He looked at the star stream.",
                old_zh="他注视着星星直播。",
                new_zh="他注视着星星直播。",
                critic_reason=None,
            ),
            ReviewBlock(
                block_id="P02",
                block_kind="dialogue",
                en_text='"I am you."',
                old_zh="“我是你。”",
                new_zh="“我是您。”",
                critic_reason="系统框内第二人称应使用敬称“您”。",
            ),
        ],
        qa_report=QAReport(
            chapter=591,
            issues=[
                QAIssue(code="W2", level="WARN", block_id="P02", message="系统框残留“你”"),
                QAIssue(code="E4", level="ERROR", block_id="P01", message="英文残留"),
            ],
        ),
    )


# ---------------------------------------------------------------------------
# 基础：lxml 可解析 + 转义
# ---------------------------------------------------------------------------


def test_render_parses_with_lxml():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    assert doc is not None
    rows = doc.xpath("//table//tbody/tr")
    assert len(rows) == 2


def test_special_characters_escaped_no_xss():
    review = ChapterReview(
        chapter=1,
        title="A & B",
        blocks=[
            ReviewBlock(
                block_id="P01",
                en_text='<script>alert("x&y")</script> A < B > C',
                old_zh="旧 & 旧",
                new_zh="新 < 新 > 新 & 新",
            )
        ],
    )
    out = render_diff_html(review)
    # 原始注入片段不得以未转义形式出现
    assert '<script>alert("x&y")</script>' not in out
    assert "&lt;script&gt;" in out
    # 全文只允许我们自己的内联 <script>（过滤器），不得有注入的脚本
    doc = lxml_html.fromstring(out)
    scripts = doc.xpath("//script")
    assert len(scripts) == 1
    assert "alert" not in (scripts[0].text or "")
    # 转义后的文本节点可还原为原文
    en_cell = doc.xpath("//td[@class='col-en']")[0]
    assert en_cell.text_content() == '<script>alert("x&y")</script> A < B > C'


def test_self_contained_no_external_refs():
    out = render_diff_html(_sample_review())
    low = out.lower()
    assert "http://" not in low and "https://" not in low
    assert "<link" not in low
    assert "cdn" not in low
    # 内联 CSS 与 JS 必须存在
    assert "<style>" in out and "<script>" in out


def test_deterministic_output():
    r = _sample_review()
    assert render_diff_html(r) == render_diff_html(_sample_review())


# ---------------------------------------------------------------------------
# 三栏布局与 Mode C
# ---------------------------------------------------------------------------


def test_three_column_layout():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    headers = [th.text_content() for th in doc.xpath("//thead/tr/th")]
    assert headers == ["Block", "英文源文", "旧中文初翻", "新精校译文"]
    for tr in doc.xpath("//table//tbody/tr"):
        tds = tr.xpath("./td")
        assert len(tds) == 4
        classes = [td.get("class") for td in tds]
        assert classes == ["col-id", "col-en", "col-old", "col-new"]


def test_mode_c_old_column_empty():
    review = ChapterReview(
        chapter=999,
        blocks=[
            ReviewBlock(block_id="P01", en_text="Hello.", old_zh="", new_zh="你好。")
        ],
    )
    doc = lxml_html.fromstring(render_diff_html(review))
    old_cell = doc.xpath("//td[@class='col-old']")[0]
    assert old_cell.text_content() == ""


# ---------------------------------------------------------------------------
# 字符级 diff
# ---------------------------------------------------------------------------


def test_char_diff_insert_and_delete():
    parts = char_diff("你好世界", "你好，世界")
    tags = [t for t, _ in parts]
    assert "ins" in tags
    ins_text = "".join(t for tag, t in parts if tag == "ins")
    assert ins_text == "，"

    parts2 = char_diff("我是你。", "我是您。")
    tags2 = [t for t, _ in parts2]
    assert "del" in tags2 and "ins" in tags2
    assert "".join(t for tag, t in parts2 if tag == "del") == "你"
    assert "".join(t for tag, t in parts2 if tag == "ins") == "您"


def test_diff_highlight_rendered_in_new_column():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    new_cell = doc.xpath("//table//tbody/tr")[1].xpath("./td[@class='col-new']")[0]
    ins = new_cell.xpath("./ins")
    dele = new_cell.xpath("./del")
    assert len(ins) == 1 and ins[0].text_content() == "您"
    assert len(dele) == 1 and dele[0].text_content() == "你"


# ---------------------------------------------------------------------------
# QA 徽章、锚点与过滤器
# ---------------------------------------------------------------------------


def test_qa_badges_counts_and_anchors():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    badges = doc.xpath("//div[@class='qa-badges']//a")
    texts = [b.text_content() for b in badges]
    assert any("ERROR: 1" in t for t in texts)
    assert any("WARN: 1" in t for t in texts)
    # 徽章跳转锚点存在
    assert doc.xpath("//*[@id='qa-list']")
    # QA 列表中的定位链接指向真实存在的块锚点
    links = [a.get("href") for a in doc.xpath("//*[@id='qa-list']//a")]
    assert "#blk-P01" in links and "#blk-P02" in links
    assert doc.xpath("//*[@id='blk-P01']") and doc.xpath("//*[@id='blk-P02']")
    # 行级高亮：P01 为 ERROR 行，P02 为 WARN 行
    row1 = doc.xpath("//*[@id='blk-P01']")[0]
    row2 = doc.xpath("//*[@id='blk-P02']")[0]
    assert _has_class(row1, "row-error")
    assert _has_class(row2, "row-warn")


def test_qa_pass_badge_when_clean():
    review = ChapterReview(
        chapter=2,
        blocks=[ReviewBlock(block_id="P01", en_text="Hi.", new_zh="你好。")],
        qa_report=QAReport(chapter=2, issues=[]),
    )
    out = render_diff_html(review)
    assert "QA PASS" in out
    assert "ERROR: 0" in out and "WARN: 0" in out


def test_filter_controls_present():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    filters = doc.xpath("//div[@class='filters']/button")
    assert len(filters) == 4
    assert [b.get("data-filter") for b in filters] == ["all", "error", "warn", "critic"]
    # 行携带过滤器所需 data 属性
    tr = doc.xpath("//table//tbody/tr")[1]
    assert tr.get("data-level") == "warn"
    assert tr.get("data-critic") == "1"


# ---------------------------------------------------------------------------
# Critic 卡片
# ---------------------------------------------------------------------------


def test_critic_reason_card():
    doc = lxml_html.fromstring(render_diff_html(_sample_review()))
    cards = doc.xpath("//div[@class='critic-card']")
    assert len(cards) == 1
    assert "系统框内第二人称应使用敬称“您”。" in cards[0].text_content()
    # 无 Critic 原因的块不得出现卡片
    first = doc.xpath("//table//tbody/tr")[0]
    assert not first.xpath(".//div[@class='critic-card']")


# ---------------------------------------------------------------------------
# 写盘与默认路径
# ---------------------------------------------------------------------------


def test_default_diff_path():
    p = default_diff_path(Path("work/reports"), 591)
    assert p == Path("work/reports/diff/ch_0591_diff.html")


def test_write_diff_review_creates_file(tmp_path: Path):
    out = write_diff_review(_sample_review(), tmp_path / "diff" / "ch_0591_diff.html")
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "三栏审阅" in text
    lxml_html.fromstring(text)  # 写盘内容仍可解析
