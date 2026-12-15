"""工单 T2 验收：postprocess.py 确定性后处理器（7 边界 + 幂等 + dry-run）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from orv_local.config import PunctuationPolicy
from orv_local.postprocess import _TAG_RE, postprocess_text_block, postprocess_xhtml

POLICY = PunctuationPolicy()
OEBPS = Path(__file__).resolve().parents[2] / "orv_sequel" / "OEBPS"


def pp(text: str, kind: str = "narration") -> str:
    return postprocess_text_block(text, POLICY, kind)


# ---------------------------------------------------------------------------
# 边界 1：绝不破坏 HTML 结构（标签/属性/实体零误伤）
# ---------------------------------------------------------------------------

def test_xhtml_structure_preserved():
    src = '<p class="quote">他说 &amp; 她说"你好"</p><a href="#note1">[注 1]</a>'
    out = postprocess_xhtml(src, POLICY)
    assert '<p class="quote">' in out          # 标签与 class 属性原样
    assert "&amp;" in out                       # 实体无损往返
    assert 'href="#note1"' in out               # 属性引号不动
    assert "[注 1]" in out                      # 脚注锚点豁免
    assert "“你好”" in out                      # 文本节点内引号全角化


def test_tags_sequence_identical():
    raw = (OEBPS / "ch_553.xhtml").read_text(encoding="utf-8")
    out = postprocess_xhtml(raw, POLICY)
    assert _TAG_RE.findall(raw) == _TAG_RE.findall(out)


# ---------------------------------------------------------------------------
# 边界 2：脚注免误伤
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "s",
    ["Note [1] 参见", "[NOTE 1] 参见", "注 [1]：喻指。", "注[1]：喻指。", "[注 1]"],
)
def test_footnote_brackets_preserved(s):
    assert pp(s) == s


def test_non_footnote_brackets_converted():
    assert pp("[系统提示。]") == "［系统提示。］"
    assert pp("[全知读者视角 - 共551章]") == "［全知读者视角 - 共551章］"
    assert pp("[持有Coin：11,800]") == "［持有 Coin：11,800］"


def test_footnote_block_kind_exempt():
    assert pp("[任意括号]", "footnote") == "[任意括号]"


# ---------------------------------------------------------------------------
# 边界 3：单书名号转换
# ---------------------------------------------------------------------------

def test_angle_brackets_text_block():
    assert pp("<星星直播>") == "〈星星直播〉"
    assert pp("<金独子集团>") == "〈金独子集团〉"


def test_angle_brackets_xhtml_entity():
    out = postprocess_xhtml("<p>&lt;星星直播&gt;上推荐</p>", POLICY)
    assert "〈星星直播〉" in out
    assert "&lt;" not in out and "&gt;" not in out


# ---------------------------------------------------------------------------
# 边界 4：嵌套引号保留
# ---------------------------------------------------------------------------

def test_nested_memory_dialogue_preserved():
    s = "「“依然有许多读者在等待着您的故事呢，作者大人。”」"
    assert pp(s) == s


# ---------------------------------------------------------------------------
# 边界 5：破折号区分
# ---------------------------------------------------------------------------

def test_dash_rules():
    assert pp("“——你好”") == "“你好”"          # 句首包裹破折号清除
    assert pp("「——想。」") == "「想。」"
    assert pp("“我——”") == "“我——”"            # 句尾打断保留
    assert pp("——是我。") == "——是我。"        # 行首白日幽会保留
    assert pp("最关键的是——") == "最关键的是——"  # 句中/句末拉长保留


# ---------------------------------------------------------------------------
# 边界 6：Coin 归一化 + 幂等
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "src,want",
    [
        ("100coin", "100 Coin"),
        ("500 coins", "500 Coin"),
        ("1,000,000 coin", "1,000,000 Coin"),
        ("500Coin", "500 Coin"),
        ("获得100 Coin", "获得 100 Coin"),
        ("持有Coin：11,800", "持有 Coin：11,800"),
    ],
)
def test_coin_normalization(src, want):
    assert pp(src) == want
    assert pp(want) == want  # 幂等


def test_coin_idempotent():
    s = "获得100coin赞助。"
    once = pp(s)
    assert pp(once) == once


# ---------------------------------------------------------------------------
# 边界 7：系统框敬称与“正”字（仅 ［...］ 内部）
# ---------------------------------------------------------------------------

def test_system_bracket_honorific():
    assert pp("[星座‘X’正注视着你。]") == "［星座‘X’注视着您。］"
    assert pp("［星座‘X’正注视着你。］") == "［星座‘X’注视着您。］"
    assert pp("［获得了你的赞助。］") == "［获得了您的赞助。］"


def test_outside_system_bracket_untouched():
    assert pp("他正注视着你。") == "他正注视着你。"
    assert pp("［星座‘X’正在呼唤同伴。］") == "［星座‘X’正在呼唤同伴。］"


# ---------------------------------------------------------------------------
# 规则 2/3 补充：省略号、叹问号、ASCII 引号配对
# ---------------------------------------------------------------------------

def test_ellipsis_and_bang():
    assert pp("等等....") == "等等……"
    assert pp("真的!?", ) == "真的！？"
    assert pp("见到了吗?") == "见到了吗？"
    assert pp("http://a.com/x?y=1!") == "http://a.com/x?y=1!"


def test_ascii_quote_pairing():
    assert pp('他说"你好"。') == "他说“你好”。"
    assert pp("It's fine") == "It's fine"
    assert pp("don't stop") == "don't stop"


# ---------------------------------------------------------------------------
# 幂等性：文本块与整篇 XHTML
# ---------------------------------------------------------------------------

def test_text_block_idempotent():
    samples = [
        "等等....真的!?",
        '他说"你好"。',
        "[系统提示。][注 1]",
        "<星星直播>上推荐",
        "“——你好”“我——”——是我。",
        "获得100coin。［星座‘X’正注视着你。］",
        "「“依然有许多读者……”」",
    ]
    for s in samples:
        once = pp(s)
        assert pp(once) == once, f"幂等失败: {s!r} -> {once!r}"


def test_xhtml_idempotent():
    raw = (OEBPS / "ch_585.xhtml").read_text(encoding="utf-8")
    once = postprocess_xhtml(raw, POLICY)
    assert postprocess_xhtml(once, POLICY) == once


# ---------------------------------------------------------------------------
# dry-run：ch_553 / ch_585 XML 解析零报错 + 关键形态断言
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["ch_553.xhtml", "ch_585.xhtml"])
def test_dry_run_xml_valid(name):
    raw = (OEBPS / name).read_text(encoding="utf-8")
    out = postprocess_xhtml(raw, POLICY)
    root = etree.fromstring(out.encode("utf-8"))  # 零报错
    assert root.tag.endswith("html")


def test_dry_run_ch553_shapes():
    raw = (OEBPS / "ch_553.xhtml").read_text(encoding="utf-8")
    out = postprocess_xhtml(raw, POLICY)
    assert "［全知读者视角 - 共551章］" in out
    assert "[注 1]" in out and "[注 2]" in out          # 脚注锚点保留
    assert "「“依然有许多读者在等待着您的故事呢，作者大人。”」" in out
    assert "——作者大人。" in out                        # 行首幽会保留
    assert "〈" not in out                              # 本章无单书名号源


def test_dry_run_ch585_shapes():
    raw = (OEBPS / "ch_585.xhtml").read_text(encoding="utf-8")
    out = postprocess_xhtml(raw, POLICY)
    assert "〈伊甸〉" in out and "&lt;" not in out
    assert "［持有 Coin：11,800］" in out
    assert "［道具资讯］" in out
    assert "“给窝——”" in out                            # 句尾打断保留
    assert "正在呼唤同伴。］" in out                      # 不误改
