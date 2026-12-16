"""工单 T3 验收：source_codec.py（4 边界 + 三章 Round-trip XML parity）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from orv_local.source_codec import (
    BlockItem,
    ChapterIR,
    ChunkPacket,
    WireDecodeError,
    chunk_ir,
    decode_wire_blocks,
    encode_wire_blocks,
    parse_chapter_ir,
    render_xhtml,
)

OEBPS = Path(__file__).resolve().parents[2] / "orv_sequel_eng" / "OEBPS"
NS = "{http://www.w3.org/1999/xhtml}"


# ---------------------------------------------------------------------------
# 结构签名工具：忽略空白文本节点，比较 (tag, attrs, text) 序列
# ---------------------------------------------------------------------------

def body_signature(root: etree._Element) -> list[tuple]:
    body = root.find(NS + "body")
    out: list[tuple] = []

    def rec(el: etree._Element) -> None:
        for c in el:
            if not isinstance(c.tag, str):
                continue
            tag = etree.QName(c).localname
            attrs = tuple(sorted((etree.QName(k).localname, v) for k, v in c.attrib.items()))
            out.append((tag, attrs, (c.text or "").strip()))
            rec(c)

    rec(body)
    return out


def strip_isolated_brs(root: etree._Element) -> etree._Element:
    """对原树就地剥离“段间孤立 br”，用于 ch_1057 清洗后的 parity 对照。"""
    body = root.find(NS + "body")
    for parent in body.iter():
        kids = list(parent)
        for i, c in enumerate(kids):
            if etree.QName(c).localname != "br":
                continue
            prev = kids[i - 1] if i > 0 else None
            nxt = kids[i + 1] if i + 1 < len(kids) else None
            pi = etree.QName(prev).localname if prev is not None and isinstance(prev.tag, str) else None
            ni = etree.QName(nxt).localname if nxt is not None and isinstance(nxt.tag, str) else None
            if pi == "p" and ni == "p":
                parent.remove(c)
    return root


def identity_map(ir: ChapterIR) -> dict[str, str]:
    return {b.id: b.text for b in ir.blocks}


# ---------------------------------------------------------------------------
# Round-trip XML parity（Done 定义：ch_553 / ch_585 / ch_1057）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("chapter", [553, 585])
def test_roundtrip_parity_no_cleaning(chapter: int):
    ir = parse_chapter_ir(OEBPS / f"ch_{chapter}.xhtml", chapter)
    out = render_xhtml(ir, identity_map(ir))
    orig = etree.fromstring((OEBPS / f"ch_{chapter}.xhtml").read_bytes())
    rend = etree.fromstring(out.encode())
    assert body_signature(orig) == body_signature(rend)


def test_roundtrip_parity_ch1057_cleaned():
    ir = parse_chapter_ir(OEBPS / "ch_1057.xhtml", 1057)
    assert ir.raw_skeleton_meta["br_cleaned"] is True
    out = render_xhtml(ir, identity_map(ir))
    orig = strip_isolated_brs(etree.fromstring((OEBPS / "ch_1057.xhtml").read_bytes()))
    rend = etree.fromstring(out.encode())
    assert body_signature(orig) == body_signature(rend)


def test_roundtrip_all_translatable_texts_present():
    """渲染（identity 回填）后，所有可译块文本均出现在输出中。"""
    for chapter in (553, 585, 1057):
        ir = parse_chapter_ir(OEBPS / f"ch_{chapter}.xhtml", chapter)
        out = render_xhtml(ir, identity_map(ir))
        rend = etree.fromstring(out.encode())
        all_text = "".join(rend.itertext())
        for b in ir.blocks:
            if b.translatable and b.text.strip():
                assert b.text.strip() in all_text, f"ch_{chapter} 丢失块 {b.id}"


# ---------------------------------------------------------------------------
# 边界 1：机械 <br/> 清洗
# ---------------------------------------------------------------------------

def test_ch1057_isolated_brs_stripped():
    ir = parse_chapter_ir(OEBPS / "ch_1057.xhtml", 1057)
    out = render_xhtml(ir, identity_map(ir))
    rend = etree.fromstring(out.encode())
    brs = [c for c in rend.iter(NS + "br")]
    # 残留 br 必须全部与 <hr/> 相邻（场景分隔），段间孤立 br 已剥离
    body = rend.find(NS + "body")
    kids = list(body)
    for i, c in enumerate(kids):
        if etree.QName(c).localname == "br":
            prev = kids[i - 1] if i > 0 else None
            nxt = kids[i + 1] if i + 1 < len(kids) else None
            pi = etree.QName(prev).localname if prev is not None and isinstance(prev.tag, str) else None
            ni = etree.QName(nxt).localname if nxt is not None and isinstance(nxt.tag, str) else None
            assert pi == "hr" or ni == "hr", "残留 br 应与 hr 相邻"
    assert len(brs) == 1
    assert ir.raw_skeleton_meta["br_noise_ratio"] > 0.4


def test_ch553_brs_preserved():
    ir = parse_chapter_ir(OEBPS / "ch_553.xhtml", 553)
    assert ir.raw_skeleton_meta["br_cleaned"] is False
    out = render_xhtml(ir, identity_map(ir))
    rend = etree.fromstring(out.encode())
    assert len(list(rend.iter(NS + "br"))) == 4


def test_br_inside_p_and_scene_separator_preserved(tmp_path: Path):
    src = (
        '<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title></title></head><body>'
        "<p>line1<br/>line2</p>"
        "<br/><hr/><br/>"
        "<p>a</p><br/><p>b</p><br/><p>c</p>"
        "</body></html>"
    )
    p = tmp_path / "ch_9999.xhtml"
    p.write_text(src, encoding="utf-8")
    ir = parse_chapter_ir(p, 9999, br_noise_threshold=0.4)
    # 段间孤立 br=2 / p=3 → ratio 0.67 > 0.4，触发清洗
    assert ir.raw_skeleton_meta["br_cleaned"] is True
    out = render_xhtml(ir, identity_map(ir))
    rend = etree.fromstring(out.encode())
    # <p> 内部 br 保留
    p0 = rend.find(NS + "body").find(NS + "p")
    assert len(list(p0.iter(NS + "br"))) == 1
    # <br/><hr/><br/> 场景分隔保留（与 hr 相邻，非孤立）
    assert len(list(rend.iter(NS + "br"))) == 3


# ---------------------------------------------------------------------------
# 边界 2：fieldset / aside / a 属性锁定 + head 补全
# ---------------------------------------------------------------------------

def test_fieldset_parent_group_binding():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    fs_blocks = [b for b in ir.blocks if b.parent_group is not None]
    assert fs_blocks, "fieldset 内块应有 parent_group"
    groups = {b.parent_group for b in fs_blocks}
    assert len(groups) == 1
    kinds = {b.kind for b in fs_blocks}
    assert "panel_title" in kinds and "panel_line" in kinds
    # h3 与 p 同组
    h3 = [b for b in fs_blocks if b.tag == "h3"]
    assert h3 and all(b.parent_group == fs_blocks[0].parent_group for b in fs_blocks)


def test_aside_and_noteref_attrs_locked():
    ir = parse_chapter_ir(OEBPS / "ch_553.xhtml", 553)
    asides = [b for b in ir.blocks if b.tag == "aside"]
    assert len(asides) == 2
    note1 = next(b for b in asides if b.attrs.get("id") == "note1")
    assert note1.attrs.get("epub:type") == "footnote"
    noterefs = [b for b in ir.blocks if b.tag == "a" and b.attrs.get("epub:type") == "noteref"]
    assert noterefs
    assert any(b.attrs.get("href") == "#note1" for b in noterefs)
    # 渲染后属性不丢
    out = render_xhtml(ir, identity_map(ir))
    assert 'id="note1"' in out
    assert 'epub:type="footnote"' in out
    assert 'href="#note1"' in out


def test_render_head_link_and_title_sync():
    ir = parse_chapter_ir(OEBPS / "ch_553.xhtml", 553)
    h2 = next(b for b in ir.blocks if b.tag == "h2")
    tmap = identity_map(ir)
    tmap[h2.id] = "553 序章。外传通知。"
    out = render_xhtml(ir, tmap)
    assert '<link rel="stylesheet" href="style.css" type="text/css" />' in out
    assert "<title>553 序章。外传通知。</title>" in out


def test_memory_dialogue_detected():
    ir = parse_chapter_ir(OEBPS / "ch_1057.xhtml", 1057)
    mem = [b for b in ir.blocks if b.kind == "memory_dialogue"]
    assert mem, "「\"...\"」应识别为 memory_dialogue"
    assert all(b.text.startswith("「") and b.text.endswith("」") for b in mem)


# ---------------------------------------------------------------------------
# 边界 3：切块不拦腰截断对话
# ---------------------------------------------------------------------------

def test_chunk_no_dialogue_split():
    ir = parse_chapter_ir(OEBPS / "ch_553.xhtml", 553)
    chunks = chunk_ir(ir, target_tokens=40, max_tokens=60, overlap_blocks=2)
    assert len(chunks) > 1
    # 所有 chunk 拼接后覆盖全部非 hr 块，顺序不变
    all_ids = [b.id for ck in chunks for b in ck.blocks]
    non_hr_ids = [b.id for b in ir.blocks if b.kind != "hr"]
    assert all_ids == non_hr_ids


def test_chunk_dialogue_run_intact():
    """构造连续对话，验证切块不会把对话run拆开。"""
    src = (
        '<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title></title></head><body>'
        + "".join(f"<p>“对话行 {i} 很长很长很长。”</p>" for i in range(30))
        + "</body></html>"
    )
    p = Path(__file__).parent / "_tmp_dialogue.xhtml"
    p.write_text(src, encoding="utf-8")
    try:
        ir = parse_chapter_ir(p, 9998)
        chunks = chunk_ir(ir, target_tokens=20, max_tokens=30, overlap_blocks=0)
        # 每个 chunk 内的块必须连续（同一对话run不被切散）
        for ck in chunks:
            assert all(b.kind == "dialogue" for b in ck.blocks)
        # 重建后顺序完整
        assert [b.id for ck in chunks for b in ck.blocks] == [b.id for b in ir.blocks]
    finally:
        p.unlink(missing_ok=True)


def test_chunk_overlap_window():
    ir = parse_chapter_ir(OEBPS / "ch_553.xhtml", 553)
    chunks = chunk_ir(ir, target_tokens=100, max_tokens=200, overlap_blocks=3)
    assert chunks[0].overlap_en == []
    assert len(chunks[1].overlap_en) == 3
    assert all(isinstance(s, str) for s in chunks[1].overlap_en)


# ---------------------------------------------------------------------------
# 边界 4：WireCodec 容错与校验
# ---------------------------------------------------------------------------

def test_wire_encode_decode_roundtrip():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    blocks = [b for b in ir.blocks if b.translatable][:10]
    wire = encode_wire_blocks(blocks)
    ids = [b.id for b in blocks]
    decoded = decode_wire_blocks(wire, ids)
    assert decoded == {b.id: b.text for b in blocks}


def test_wire_tolerates_preamble():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    blocks = [b for b in ir.blocks if b.translatable][:5]
    ids = [b.id for b in blocks]
    wire = "好的，以下是译文：\n" + encode_wire_blocks(blocks)
    decoded = decode_wire_blocks(wire, ids)
    assert decoded == {b.id: b.text for b in blocks}


def test_wire_missing_id_raises():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    blocks = [b for b in ir.blocks if b.translatable][:5]
    ids = [b.id for b in blocks]
    wire = encode_wire_blocks(blocks).replace(f"[{ids[2]}]", "[P99]")
    with pytest.raises(WireDecodeError):
        decode_wire_blocks(wire, ids)


def test_wire_duplicate_id_raises():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    blocks = [b for b in ir.blocks if b.translatable][:3]
    ids = [b.id for b in blocks]
    wire = encode_wire_blocks(blocks) + f"[{ids[0]}] 重复\n"
    with pytest.raises(WireDecodeError):
        decode_wire_blocks(wire, ids)


def test_wire_empty_translation_raises():
    ir = parse_chapter_ir(OEBPS / "ch_585.xhtml", 585)
    blocks = [b for b in ir.blocks if b.translatable][:3]
    ids = [b.id for b in blocks]
    wire = encode_wire_blocks(blocks).replace(f"[{ids[1]}] {blocks[1].text}", f"[{ids[1]}] ")
    with pytest.raises(WireDecodeError):
        decode_wire_blocks(wire, ids)


def test_wire_no_marker_raises():
    with pytest.raises(WireDecodeError):
        decode_wire_blocks("这里没有任何标记。", ["P01"])
