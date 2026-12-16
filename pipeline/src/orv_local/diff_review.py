"""三栏可视化审阅页生成器（DESIGN_SPEC.md 3.2 / 4.2⑧）。

为每章生成零外部依赖、自包含的静态单文件 HTML
（默认路径 ``<reports_dir>/diff/ch_XXXX_diff.html``）：

* 并排展示 **Block ID + 类型 | 英文源文 | 旧中文初翻（Mode C 为空） | 新精校译文**；
* 新译文相对旧初翻做 **字符级 diff**，以 ``<ins>``/``<del>`` 高亮增删；
* 顶部展示本章 QA 汇总徽章（ERROR / WARN 计数）与跳转锚点；
* 每段可附 Critic 修改原因卡片；
* 内嵌精简 CSS + JS 过滤器，支持按告警级别 / Critic 过滤。
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型依赖，运行期不强制要求 qa 模块
    from .qa import QAReport

__all__ = [
    "ReviewBlock",
    "ChapterReview",
    "char_diff",
    "default_diff_path",
    "render_diff_html",
    "write_diff_review",
]


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class ReviewBlock:
    """审阅页中的单个段落条目。

    ``old_zh`` 为空字符串即 Mode C（无旧初翻）情形，旧译文栏渲染为空。
    """

    block_id: str
    block_kind: str = "narration"
    en_text: str = ""
    old_zh: str = ""
    new_zh: str = ""
    critic_reason: str | None = None


@dataclass
class ChapterReview:
    """一章的审阅页输入。``qa_report`` 为 ``orv_local.qa.QAReport``（可选）。"""

    chapter: int
    title: str = ""
    blocks: list[ReviewBlock] = field(default_factory=list)
    qa_report: "QAReport | None" = None


# ---------------------------------------------------------------------------
# 字符级 diff
# ---------------------------------------------------------------------------


def char_diff(old: str, new: str) -> list[tuple[str, str]]:
    """旧文 → 新文的字符级 diff。

    返回 ``[(tag, text), ...]``，``tag`` 为 ``"eq"`` / ``"ins"`` / ``"del"``。
    """
    sm = SequenceMatcher(None, old, new, autojunk=False)
    out: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            if i2 > i1:
                out.append(("eq", old[i1:i2]))
        else:
            if tag in ("delete", "replace") and i2 > i1:
                out.append(("del", old[i1:i2]))
            if tag in ("insert", "replace") and j2 > j1:
                out.append(("ins", new[j1:j2]))
    return out


def _render_diff_spans(old: str, new: str) -> str:
    parts: list[str] = []
    for tag, text in char_diff(old, new):
        esc = html.escape(text, quote=True)
        if tag == "eq":
            parts.append(f'<span class="d-eq">{esc}</span>')
        elif tag == "del":
            parts.append(f'<del class="d-del">{esc}</del>')
        else:
            parts.append(f'<ins class="d-ins">{esc}</ins>')
    return "".join(parts)


# ---------------------------------------------------------------------------
# 路径约定
# ---------------------------------------------------------------------------


def default_diff_path(reports_dir: Path, chapter: int) -> Path:
    """``<reports_dir>/diff/ch_XXXX_diff.html``（规范 4.2⑧ 固定位置）。"""
    return Path(reports_dir) / "diff" / f"ch_{chapter:04d}_diff.html"


# ---------------------------------------------------------------------------
# HTML 渲染
# ---------------------------------------------------------------------------

_CSS = """
body{font-family:"Segoe UI","Microsoft YaHei",sans-serif;margin:1rem;background:#f7f7f8;color:#222}
h1{font-size:1.3rem}
.qa-badges{margin:.5rem 0}
.badge{display:inline-block;padding:.2rem .6rem;border-radius:.6rem;text-decoration:none;
font-weight:700;margin-right:.4rem;color:#fff}
.badge-error{background:#c0392b}.badge-warn{background:#d68910}.badge-ok{background:#1e8449}
.filters button{margin-right:.4rem;padding:.25rem .7rem;cursor:pointer}
#qa-list{background:#fff;border:1px solid #ddd;border-radius:.4rem;padding:.5rem 1rem}
.qa-item{margin:.2rem 0}.qa-error{color:#c0392b}.qa-warn{color:#b9770e}
table{border-collapse:collapse;width:100%;background:#fff;margin-top:1rem}
th,td{border:1px solid #ccc;padding:.45rem .6rem;vertical-align:top;font-size:.92rem}
th{background:#eef0f3;position:sticky;top:0}
.col-id{white-space:nowrap;width:7rem}
.bid{font-family:Consolas,monospace;font-weight:700}
.bkind{display:block;color:#777;font-size:.78rem}
.col-en{width:32%}.col-old{width:32%}.col-new{width:32%}
tr.row-error{background:#fdecea}tr.row-warn{background:#fef5e7}
ins.d-ins{background:#d5f5e3;text-decoration:none}
del.d-del{background:#fadbd8;color:#922b21}
.critic-card{margin-top:.5rem;border-left:3px solid #8e44ad;background:#f4ecf7;
padding:.35rem .6rem;font-size:.85rem}
.critic-card .critic-title{font-weight:700;color:#6c3483}
"""

_JS = """
document.addEventListener('DOMContentLoaded',function(){
var rows=Array.prototype.slice.call(document.querySelectorAll('tr[data-level]'));
var btns=document.querySelectorAll('.filters button');
function apply(f){rows.forEach(function(r){
var show=true;
if(f==='error'){show=r.dataset.level==='error';}
else if(f==='warn'){show=r.dataset.level==='error'||r.dataset.level==='warn';}
else if(f==='critic'){show=r.dataset.critic==='1';}
r.style.display=show?'':'none';});}
btns.forEach(function(b){b.addEventListener('click',function(){apply(b.dataset.filter);});});
});
"""


def _qa_badges(report: "QAReport | None") -> str:
    errors = report.error_count if report is not None else 0
    warns = report.warn_count if report is not None else 0
    if errors == 0 and warns == 0:
        ok = '<span class="badge badge-ok">QA PASS</span>'
    else:
        ok = ""
    return (
        f'<a class="badge badge-error" href="#qa-list">ERROR: {errors}</a>'
        f'<a class="badge badge-warn" href="#qa-list">WARN: {warns}</a>{ok}'
    )


def _qa_list(report: "QAReport | None") -> str:
    if report is None or not report.issues:
        return ""
    items: list[str] = []
    for i, issue in enumerate(report.issues):
        cls = "qa-error" if issue.level == "ERROR" else "qa-warn"
        code = html.escape(issue.code, quote=True)
        msg = html.escape(issue.message, quote=True)
        if issue.block_id:
            link = f'<a href="#blk-{html.escape(issue.block_id, quote=True)}">定位</a>'
        else:
            link = ""
        items.append(
            f'<li class="qa-item {cls}"><strong>[{code}]</strong> {msg} {link}</li>'
        )
    return (
        f'<section id="qa-list"><h2>QA 汇总（{len(report.issues)} 条）</h2>'
        f'<ul>{"".join(items)}</ul></section>'
    )


def _block_row(block: ReviewBlock, level: str, has_critic: bool) -> str:
    bid = html.escape(block.block_id, quote=True)
    kind = html.escape(block.block_kind, quote=True)
    en = html.escape(block.en_text, quote=True)
    old = html.escape(block.old_zh, quote=True)
    new = _render_diff_spans(block.old_zh, block.new_zh)
    critic = ""
    if block.critic_reason:
        critic = (
            '<div class="critic-card"><span class="critic-title">Critic 修改原因</span>'
            f'<div>{html.escape(block.critic_reason, quote=True)}</div></div>'
        )
    row_cls = "row" + (f" row-{level}" if level in ("error", "warn") else "")
    return (
        f'<tr id="blk-{bid}" class="{row_cls}" data-level="{level}" '
        f'data-critic="{1 if has_critic else 0}">'
        f'<td class="col-id"><span class="bid">{bid}</span>'
        f'<span class="bkind">{kind}</span></td>'
        f'<td class="col-en">{en}</td>'
        f'<td class="col-old">{old}</td>'
        f'<td class="col-new">{new}{critic}</td>'
        f"</tr>"
    )


def render_diff_html(review: ChapterReview) -> str:
    """渲染一章的自包含三栏审阅 HTML（确定性输出，无时间戳）。"""
    report = review.qa_report

    # 每段的最高告警级别（ERROR > WARN），用于行高亮与过滤器
    level_by_block: dict[str, str] = {}
    if report is not None:
        for issue in report.issues:
            if not issue.block_id:
                continue
            rank = {"error": 2, "warn": 1}.get(level_by_block.get(issue.block_id, ""), 0)
            new_rank = 2 if issue.level == "ERROR" else 1
            if new_rank > rank:
                level_by_block[issue.block_id] = "error" if new_rank == 2 else "warn"

    rows = "".join(
        _block_row(
            b,
            level_by_block.get(b.block_id, ""),
            bool(b.critic_reason),
        )
        for b in review.blocks
    )

    title = html.escape(review.title, quote=True)
    chap = review.chapter
    head_title = f"ch_{chap:04d} 三栏审阅" + (f" · {title}" if title else "")

    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{html.escape(head_title, quote=True)}</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<header><h1>第 {chap} 章 · 三栏审阅{(' · ' + title) if title else ''}</h1>\n"
        f'<div class="qa-badges">{_qa_badges(report)}</div>\n'
        '<div class="filters">'
        '<button data-filter="all">全部</button>'
        '<button data-filter="error">仅 ERROR</button>'
        '<button data-filter="warn">仅 WARN</button>'
        '<button data-filter="critic">仅 Critic</button>'
        "</div></header>\n"
        f"{_qa_list(report)}\n"
        "<table>\n<thead><tr><th>Block</th><th>英文源文</th>"
        "<th>旧中文初翻</th><th>新精校译文</th></tr></thead>\n"
        f"<tbody>{rows}</tbody>\n</table>\n"
        f"<script>{_JS}</script>\n</body>\n</html>\n"
    )


def write_diff_review(review: ChapterReview, out_path: Path) -> Path:
    """写出审阅 HTML（UTF-8），自动创建父目录。返回写入路径。"""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_diff_html(review), encoding="utf-8")
    return out_path
