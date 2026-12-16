"""源文归一化、场景切块与 ``[P01]`` 编解码器（DESIGN_SPEC.md 4.2④）。

职责：

* ``parse_chapter_ir``：以 ``lxml.etree`` 严格解析 XHTML 章节，产出 ``ChapterIR``
  ——机械 ``<br/>`` 清洗、``「"..."」`` 记忆对话识别、``<fieldset>`` 原子组绑定、
  ``<aside>``/``<a>``/``<img>`` 属性锁定，并把重建所需骨架存入 ``raw_skeleton_meta``。
* ``chunk_ir``：在 ``<hr/>`` 与 ``<fieldset>`` 边界切块，目标 1,200–2,000 源 tokens，
  严禁拦腰截断连续对话，每块附带前 ``overlap_blocks`` 个只读上文。
* ``encode_wire_blocks`` / ``decode_wire_blocks``：极简 ``[Pnn]`` 行协议，容错前置废话，
  严格校验缺号/重号/空译文。
* ``render_xhtml``：按骨架重建合法 XHTML，自动补 ``<link rel="stylesheet">`` 并把
  ``<title>`` 同步为译后 ``<h2>``。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from lxml import etree
from pydantic import BaseModel

__all__ = [
    "BlockItem",
    "ChapterIR",
    "ChunkPacket",
    "WireDecodeError",
    "parse_chapter_ir",
    "chunk_ir",
    "encode_wire_blocks",
    "decode_wire_blocks",
    "render_xhtml",
]

# ---------------------------------------------------------------------------
# 数据模型（DESIGN_SPEC.md 4.2④，字段名/签名不可更改）
# ---------------------------------------------------------------------------

BlockKind = Literal[
    "narration",
    "dialogue",
    "memory_dialogue",
    "system",
    "heading",
    "panel_title",
    "panel_line",
    "footnote",
    "hr",
    "img_only",
]


class BlockItem(BaseModel):
    """单个内容块。``id`` 即 wire 协议中的 ``Pnn`` 标识。"""

    id: str
    tag: str
    kind: BlockKind
    text: str
    attrs: dict[str, str]
    parent_group: str | None = None
    translatable: bool = True


class ChapterIR(BaseModel):
    """一章的中间表示。``raw_skeleton_meta`` 保存无损重建所需骨架。"""

    chapter: int
    head_title: str
    blocks: list[BlockItem]
    raw_skeleton_meta: dict[str, Any]


class ChunkPacket(BaseModel):
    """一个翻译切块。``overlap_en``/``overlap_zh`` 为只读上文窗口。"""

    chunk_id: int
    chapter: int
    scene_type: str
    overlap_en: list[str]
    overlap_zh: list[str]
    blocks: list[BlockItem]


class WireDecodeError(ValueError):
    """``[Pnn]`` wire 协议校验失败（缺号/重号/空译文/顺序错乱）。"""


# ---------------------------------------------------------------------------
# lxml 辅助：命名空间、属性、文本
# ---------------------------------------------------------------------------

_XHTML_NS = "http://www.w3.org/1999/xhtml"


def _local(el: etree._Element) -> str:
    """返回去命名空间的本地标签名。"""
    tag = el.tag
    if isinstance(tag, str) and tag.startswith("{"):
        return tag.split("}", 1)[1]
    return str(tag)


def _attrs(el: etree._Element, ns_to_prefix: dict[str, str]) -> dict[str, str]:
    """提取属性，把 Clark 记法还原为 ``epub:type`` 等前缀形态（保持文档顺序）。"""
    out: dict[str, str] = {}
    for key, val in el.attrib.items():
        if key.startswith("{"):
            uri, local = key[1:].split("}", 1)
            prefix = ns_to_prefix.get(uri)
            name = f"{prefix}:{local}" if prefix else local
        else:
            name = key
        out[name] = val
    return out


def _ns_prefix_map(root: etree._Element) -> dict[str, str]:
    """由根元素 nsmap 构造 uri -> prefix 反查表。"""
    return {uri: pfx for pfx, uri in root.nsmap.items() if pfx}


def _p_content(el: etree._Element, ns_to_prefix: dict[str, str]) -> tuple[str, list[int], list[dict]]:
    """提取 ``<p>`` 内部内容：纯文本、``<br/>`` 偏移、行内 ``<a>`` 区间。

    返回 ``(text, br_offsets, inlines)``。``text`` 为剥离 ``<br/>`` 后的纯文本；
    ``br_offsets`` 为每个 ``<br/>`` 在 ``text`` 中的插入位置；``inlines`` 为
    ``{tag, attrs, text, start, end}`` 列表，用于无损重建行内锚点。
    """
    parts: list[str] = []
    br_offsets: list[int] = []
    inlines: list[dict] = []
    pos = 0
    if el.text:
        parts.append(el.text)
        pos += len(el.text)
    for child in el:
        tag = _local(child)
        if tag == "br":
            br_offsets.append(pos)
        elif tag == "a":
            seg = child.text or ""
            inlines.append(
                {"tag": "a", "attrs": _attrs(child, ns_to_prefix), "text": seg, "start": pos, "end": pos + len(seg)}
            )
            parts.append(seg)
            pos += len(seg)
        else:
            seg = child.text or ""
            parts.append(seg)
            pos += len(seg)
        if child.tail:
            parts.append(child.tail)
            pos += len(child.tail)
    return "".join(parts), br_offsets, inlines


def _classify(text: str) -> BlockKind:
    """按内容形态判定 ``<p>`` 的语义类别。"""
    t = text.strip()
    if t.startswith("「") and t.endswith("」"):
        return "memory_dialogue"
    if t.startswith("“") or t.startswith("―"):
        return "dialogue"
    if t.startswith("［") or t.startswith("["):
        return "system"
    return "narration"


# ---------------------------------------------------------------------------
# parse_chapter_ir：严格 XHTML 解析 -> ChapterIR
# ---------------------------------------------------------------------------

#: 视为“段落”的块标签（用于机械 <br/> 噪声判定）
_P_LIKE = {"p"}


def _emit_block(
    blocks: list[BlockItem],
    meta: dict[str, Any],
    tag: str,
    kind: BlockKind,
    text: str,
    attrs: dict[str, str],
    parent_group: str | None = None,
    translatable: bool = True,
) -> str:
    """分配 ``Pnn`` id 并登记块，返回 id。"""
    bid = f"P{len(blocks) + 1:02d}"
    blocks.append(
        BlockItem(id=bid, tag=tag, kind=kind, text=text, attrs=attrs, parent_group=parent_group, translatable=translatable)
    )
    return bid


def _walk(
    el: etree._Element,
    nodes: list[dict],
    blocks: list[BlockItem],
    meta: dict[str, Any],
    ns_to_prefix: dict[str, str],
    parent_group: str | None,
    fs_counter: list[int],
) -> None:
    """递归遍历容器，把叶子内容登记为块、容器登记为骨架节点。"""
    for child in el:
        tag = _local(child)
        if tag == "br":
            nodes.append({"type": "br"})
        elif tag in ("fieldset", "section"):
            container = {"type": "container", "tag": tag, "attrs": _attrs(child, ns_to_prefix), "children": []}
            nodes.append(container)
            if tag == "fieldset":
                fs_counter[0] += 1
                child_group = f"fieldset_{fs_counter[0]}"
            else:
                child_group = parent_group
            _walk(child, container["children"], blocks, meta, ns_to_prefix, child_group, fs_counter)
        elif tag == "img":
            bid = _emit_block(blocks, meta, "img", "img_only", "", _attrs(child, ns_to_prefix), parent_group, False)
            nodes.append({"type": "block", "id": bid})
        elif tag == "hr":
            bid = _emit_block(blocks, meta, "hr", "hr", "", _attrs(child, ns_to_prefix), parent_group, False)
            nodes.append({"type": "block", "id": bid})
        elif tag == "h2":
            bid = _emit_block(blocks, meta, "h2", "heading", (child.text or "").strip(), _attrs(child, ns_to_prefix), parent_group)
            nodes.append({"type": "block", "id": bid})
        elif tag == "h3":
            bid = _emit_block(blocks, meta, "h3", "panel_title", (child.text or "").strip(), _attrs(child, ns_to_prefix), parent_group)
            nodes.append({"type": "block", "id": bid})
        elif tag == "aside":
            inner = "".join(t for t in child.itertext())
            bid = _emit_block(blocks, meta, "aside", "footnote", inner, _attrs(child, ns_to_prefix), parent_group)
            nodes.append({"type": "block", "id": bid})
        elif tag == "a":
            bid = _emit_block(blocks, meta, "a", "footnote", (child.text or "").strip(), _attrs(child, ns_to_prefix), parent_group)
            nodes.append({"type": "block", "id": bid})
        elif tag == "p":
            text, brs, inlines = _p_content(child, ns_to_prefix)
            kind = "panel_line" if parent_group is not None else _classify(text)
            bid = _emit_block(blocks, meta, "p", kind, text, _attrs(child, ns_to_prefix), parent_group)
            if brs:
                meta.setdefault("brs", {})[bid] = brs
            if inlines:
                meta.setdefault("inlines", {})[bid] = inlines
            nodes.append({"type": "block", "id": bid})
        else:
            # 未知标签：尽力登记为通用块，保留属性与文本
            text = "".join(t for t in child.itertext())
            bid = _emit_block(blocks, meta, tag, "narration", text, _attrs(child, ns_to_prefix), parent_group)
            nodes.append({"type": "block", "id": bid})


def _collect_brs(nodes: list[dict], block_by_id: dict[str, BlockItem]) -> list[dict]:
    """收集节点列表中“段间孤立”的 br 节点（前后邻居均为 <p>）。"""
    isolated: list[dict] = []
    for idx, node in enumerate(nodes):
        if node["type"] != "br":
            continue
        prev = nodes[idx - 1] if idx > 0 else None
        nxt = nodes[idx + 1] if idx + 1 < len(nodes) else None
        prev_is_p = prev is not None and prev["type"] == "block" and block_by_id[prev["id"]].tag in _P_LIKE
        next_is_p = nxt is not None and nxt["type"] == "block" and block_by_id[nxt["id"]].tag in _P_LIKE
        if prev_is_p and next_is_p:
            isolated.append(node)
    return isolated


def _strip_brs(nodes: list[dict], isolated: list[dict]) -> None:
    """就地移除已判定的孤立 br 节点。"""
    drop = {id(n) for n in isolated}
    nodes[:] = [n for n in nodes if id(n) not in drop]


def _count_p_like(nodes: list[dict], block_by_id: dict[str, BlockItem]) -> int:
    total = 0
    for node in nodes:
        if node["type"] == "block" and block_by_id[node["id"]].tag in _P_LIKE:
            total += 1
        elif node["type"] == "container":
            total += _count_p_like(node["children"], block_by_id)
    return total


def _all_brs(nodes: list[dict]) -> list[dict]:
    out: list[dict] = []
    for node in nodes:
        if node["type"] == "br":
            out.append(node)
        elif node["type"] == "container":
            out.extend(_all_brs(node["children"]))
    return out


def parse_chapter_ir(xhtml_path: Path, chapter: int, br_noise_threshold: float = 0.4) -> ChapterIR:
    """严格解析 XHTML 章节为 ``ChapterIR``。

    机械 ``<br/>`` 清洗：当“段间孤立 br / p”比值 > ``br_noise_threshold`` 时，
    剥离这些噪声 br，严格保留 ``<br/><hr/><br/>`` 场景分隔（与 hr 相邻的 br）
    及 ``<p>`` 内部 br。
    """
    xhtml_path = Path(xhtml_path)
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    tree = etree.fromstring(xhtml_path.read_bytes(), parser)
    if tree is None:
        raise ValueError(f"无法解析 XHTML: {xhtml_path}")
    ns_to_prefix = _ns_prefix_map(tree)

    body = tree.find(f"{{{_XHTML_NS}}}body")
    if body is None:
        body = tree.find("body")
    if body is None:
        raise ValueError(f"缺少 <body>: {xhtml_path}")

    blocks: list[BlockItem] = []
    meta: dict[str, Any] = {}
    body_nodes: list[dict] = []
    _walk(body, body_nodes, blocks, meta, ns_to_prefix, None, [0])

    block_by_id = {b.id: b for b in blocks}
    meta["body_nodes"] = body_nodes

    # head_title 取首个 <h2> 文本
    head_title = ""
    for b in blocks:
        if b.tag == "h2":
            head_title = b.text
            break
    meta["head_title"] = head_title

    # 机械 <br/> 清洗
    p_count = _count_p_like(body_nodes, block_by_id)
    isolated_top = _collect_brs(body_nodes, block_by_id)
    isolated_nested: list[dict] = []
    for node in body_nodes:
        if node["type"] == "container":
            isolated_nested.extend(_collect_brs(node["children"], block_by_id))
    isolated_all = isolated_top + isolated_nested
    ratio = len(isolated_all) / p_count if p_count else 0.0
    meta["br_noise_ratio"] = ratio
    meta["br_cleaned"] = ratio > br_noise_threshold
    if meta["br_cleaned"]:
        _strip_brs(body_nodes, isolated_top)
        for node in body_nodes:
            if node["type"] == "container":
                _strip_brs(node["children"], _collect_brs(node["children"], block_by_id))

    return ChapterIR(chapter=chapter, head_title=head_title, blocks=blocks, raw_skeleton_meta=meta)


# ---------------------------------------------------------------------------
# chunk_ir：场景切块
# ---------------------------------------------------------------------------

def _tokens(block: BlockItem) -> int:
    """英文源文 token 估算（词数近似）。"""
    return max(1, len(block.text.split()))


def _is_dialogue(block: BlockItem) -> bool:
    return block.kind in ("dialogue", "memory_dialogue")


def _adjust_cut(seg: list[BlockItem], i: int, j: int, n: int) -> int:
    """把切点 j 滑出连续对话/fieldset 原子组，落到叙述句或组边界。"""
    if j <= i or j >= n:
        return j
    # fieldset 原子组：扩展到组尾
    pg = seg[j].parent_group
    if pg is not None:
        while j < n and seg[j].parent_group == pg:
            j += 1
        return j
    # 连续对话：边界落在对话run内部时向前滑到叙述句，否则向后滑
    if _is_dialogue(seg[j]) and _is_dialogue(seg[j - 1]):
        k = j
        while k < n and _is_dialogue(seg[k]):
            k += 1
        if k < n:
            return k
        k = j
        while k > i and _is_dialogue(seg[k - 1]):
            k -= 1
        if k > i:
            return k
        return j  # 整段皆对话，无从滑动，接受在 j 处切断
    return j


def chunk_ir(
    ir: ChapterIR,
    target_tokens: int = 1600,
    max_tokens: int = 2200,
    overlap_blocks: int = 6,
) -> list[ChunkPacket]:
    """按 ``<hr/>``/``<fieldset>`` 边界切块，避免拦腰截断对话。"""
    blocks = ir.blocks
    # 以 hr 为场景分隔
    segments: list[tuple[int, list[BlockItem]]] = []
    cur: list[BlockItem] = []
    scene_idx = 0
    for b in blocks:
        if b.kind == "hr":
            segments.append((scene_idx, cur))
            cur = []
            scene_idx += 1
        else:
            cur.append(b)
    segments.append((scene_idx, cur))

    chunks: list[ChunkPacket] = []
    emitted: list[BlockItem] = []
    chunk_id = 0
    for scene_idx, seg in segments:
        if not seg:
            continue
        i, n = 0, len(seg)
        while i < n:
            j = i
            tokens = 0
            while j < n and tokens < target_tokens:
                tokens += _tokens(seg[j])
                j += 1
                if tokens >= max_tokens:
                    break
            j = _adjust_cut(seg, i, j, n)
            chunk_blocks = seg[i:j]
            overlap_en = [b.text for b in emitted[-overlap_blocks:]] if overlap_blocks else []
            chunks.append(
                ChunkPacket(
                    chunk_id=chunk_id,
                    chapter=ir.chapter,
                    scene_type=f"scene_{scene_idx:03d}",
                    overlap_en=overlap_en,
                    overlap_zh=[],
                    blocks=chunk_blocks,
                )
            )
            chunk_id += 1
            emitted.extend(chunk_blocks)
            i = j
    return chunks


# ---------------------------------------------------------------------------
# WireCodec：[Pnn] 行协议
# ---------------------------------------------------------------------------

_WIRE_RE = re.compile(r"\[P(\d+)\]")


def encode_wire_blocks(blocks: list[BlockItem]) -> str:
    """把可译块编码为 ``[Pnn] 译文`` 行协议（跳过不可译块）。"""
    lines = [f"[{b.id}] {b.text}" for b in blocks if b.translatable]
    return "\n".join(lines) + ("\n" if lines else "")


def decode_wire_blocks(raw_text: str, expected_ids: list[str]) -> dict[str, str]:
    """解析 wire 输出，容错前置废话，严格校验缺号/重号/空译文/顺序。"""
    matches = list(_WIRE_RE.finditer(raw_text))
    if not matches:
        raise WireDecodeError("wire 输出中未找到任何 [Pnn] 标记")
    found: dict[str, str] = {}
    order: list[str] = []
    for idx, m in enumerate(matches):
        pid = f"P{int(m.group(1)):02d}"
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        content = raw_text[start:end].strip()
        if pid in found:
            raise WireDecodeError(f"重复 ID: {pid}")
        found[pid] = content
        order.append(pid)
    expected = list(expected_ids)
    missing = [e for e in expected if e not in found]
    if missing:
        raise WireDecodeError(f"缺少 ID: {missing}")
    extra = [k for k in found if k not in set(expected)]
    if extra:
        raise WireDecodeError(f"多余 ID: {extra}")
    if order != expected:
        raise WireDecodeError(f"顺序不符: 期望 {expected}，实际 {order}")
    empty = [k for k, v in found.items() if not v]
    if empty:
        raise WireDecodeError(f"空译文: {empty}")
    return found


# ---------------------------------------------------------------------------
# XHTMLRenderer：骨架重建
# ---------------------------------------------------------------------------

def _esc_text(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _esc_attr(t: str) -> str:
    return t.replace("&", "&amp;").replace('"', "&quot;")


def _attr_str(attrs: dict[str, str]) -> str:
    return "".join(f' {k}="{_esc_attr(v)}"' for k, v in attrs.items())


def _render_inner(ir: ChapterIR, bid: str, text: str) -> str:
    """重建块内部：按源文偏移重插 <br/> 与行内 <a>。"""
    brs = ir.raw_skeleton_meta.get("brs", {}).get(bid, [])
    inlines = ir.raw_skeleton_meta.get("inlines", {}).get(bid, [])
    if not brs and not inlines:
        return _esc_text(text)
    events: list[tuple[int, str, Any]] = [("br", off, None) for off in brs]
    events += [("a", inline["start"], inline) for inline in inlines]
    events.sort(key=lambda e: e[0])
    out: list[str] = []
    cur = 0
    for _, pos, data in events:
        pos = min(pos, len(text))
        out.append(_esc_text(text[cur:pos]))
        if data is None:
            out.append("<br/>")
            cur = pos
        else:
            out.append(f'<a{_attr_str(data["attrs"])}>{_esc_text(data["text"])}</a>')
            cur = max(pos, data["end"])
    out.append(_esc_text(text[cur:]))
    return "".join(out)


def _render_block(ir: ChapterIR, bid: str, tmap: dict[str, str]) -> str:
    b = next(x for x in ir.blocks if x.id == bid)
    text = tmap.get(bid, b.text)
    attrs = _attr_str(b.attrs)
    if b.tag == "img":
        return f"<img{attrs}/>"
    if b.tag == "hr":
        return "<hr/>"
    if b.tag == "a":
        return f"<a{attrs}>{_esc_text(text)}</a>"
    if b.tag == "aside":
        return f"<aside{attrs}><p>{_esc_text(text)}</p></aside>"
    inner = _render_inner(ir, bid, text)
    return f"<{b.tag}{attrs}>{inner}</{b.tag}>"


def _render_nodes(ir: ChapterIR, nodes: list[dict], tmap: dict[str, str]) -> str:
    parts: list[str] = []
    for node in nodes:
        if node["type"] == "br":
            parts.append("<br/>")
        elif node["type"] == "block":
            parts.append(_render_block(ir, node["id"], tmap))
        elif node["type"] == "container":
            inner = _render_nodes(ir, node["children"], tmap)
            parts.append(f"<{node['tag']}{_attr_str(node['attrs'])}>{inner}</{node['tag']}>")
    return "\n".join(parts)


def render_xhtml(ir: ChapterIR, translated_map: dict[str, str]) -> str:
    """按骨架重建 XHTML：补 <link rel="stylesheet">，<title> 同步译后 <h2>。"""
    h2_id = next((b.id for b in ir.blocks if b.tag == "h2"), None)
    title = translated_map.get(h2_id, "") if h2_id else ir.head_title
    head = (
        "<head>"
        f"<title>{_esc_text(title)}</title>"
        '<link rel="stylesheet" href="style.css" type="text/css" />'
        "</head>"
    )
    body = _render_nodes(ir, ir.raw_skeleton_meta["body_nodes"], translated_map)
    return (
        '<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        f"{head}<body>\n{body}\n</body></html>"
    )
