"""双源术语库管理与匹配器（工单 T4）。

数据源：
1. ``.agents/glossary/*.md``（9 份分层词表，格式 ``* en -> zh *(note)*``，``/`` 为多别名）。
2. ``git log`` 历史修正提交中的 ``old_zh > new_zh`` / ``A、B -> C`` 改名记录。

融合规则（DESIGN_SPEC.md §4.2②）：
* 能唯一通过 ``new_zh`` 关联到词条的改名 → 写入该词条 ``forbidden``；
* 无法唯一关联的 → 写入 ``data/glossary_audit.md`` 供人工确认；
* ``hard`` 禁用词全书报 ERROR；``context`` 禁用词仅在英文块命中 ``en_trigger`` 时报警。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------
# Pydantic 模型（字段名 100% 对齐 DESIGN_SPEC.md §4.2②）
# --------------------------------------------------------------------------


class ForbiddenRule(BaseModel):
    term: str
    scope: Literal["hard", "context"]
    en_trigger: list[str] = Field(default_factory=list)


class GlossaryEntry(BaseModel):
    id: str
    en: str
    en_variants: list[str] = Field(default_factory=list)
    zh: str
    forbidden: list[ForbiddenRule] = Field(default_factory=list)
    category: str
    strict: bool = True
    official_ref: str = ""
    note: str = ""


class GitRename(BaseModel):
    commit: str
    old_zh: str
    new_zh: str
    commit_msg: str


class TermCandidate(BaseModel):
    en: str
    suggested_zh: str
    category: str
    chapters: list[int] = Field(default_factory=list)
    sample_en: str
    status: Literal["pending", "approved", "rejected"] = "pending"


# --------------------------------------------------------------------------
# 源 1：解析 .agents/glossary/*.md
# --------------------------------------------------------------------------

_ENTRY_RE = re.compile(r"^\*\s*(.+?)\s*->\s*(.+?)\s*$")
_NOTE_RE = re.compile(r"\*\(([^)]*)\)\*")


def _split_note(zh_side: str) -> tuple[str, str]:
    """剥离 ``*(...)*`` 注释，返回 (zh, note)。"""
    m = _NOTE_RE.search(zh_side)
    if not m:
        return zh_side.strip(), ""
    note = m.group(1).strip()
    zh = (zh_side[: m.start()] + zh_side[m.end():]).strip()
    return zh, note


def import_agents_glossary(glossary_dir: Path) -> tuple[list[GlossaryEntry], list[str]]:
    """解析 glossary_dir 下全部 ``*.md`` 词表。

    返回 ``(entries, conflicts)``：
    * ``en`` 侧按 ``/`` 展开为 ``en_variants``（首个为主词 ``en``）；
    * ``*(...)*`` 注释剥离至 ``note``；
    * 同 ``(en, zh)`` 的重复项（如 ``Wansanju``）自动合并：并入别名、合并注解，
      并在 ``conflicts`` 中记录冲突报告。
    """
    entries: list[GlossaryEntry] = []
    conflicts: list[str] = []
    by_key: dict[tuple[str, str], GlossaryEntry] = {}

    for md in sorted(glossary_dir.glob("*.md")):
        category = md.stem
        for lineno, raw in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line.startswith("*") or "->" not in line:
                continue
            m = _ENTRY_RE.match(line)
            if not m:
                continue
            en_side, zh_side = m.group(1), m.group(2)
            zh, note = _split_note(zh_side)
            if not en_side or not zh:
                continue
            aliases = [a.strip() for a in en_side.split("/") if a.strip()]
            en = aliases[0]
            key = (en, zh)
            if key in by_key:
                existing = by_key[key]
                for a in aliases:
                    if a not in existing.en_variants:
                        existing.en_variants.append(a)
                if note and note not in existing.note:
                    existing.note = f"{existing.note}; {note}" if existing.note else note
                conflicts.append(
                    f"{existing.id}: 重复词条 (en={en!r}, zh={zh!r}) 于 {md.name}:{lineno} "
                    f"已合并至首次出现处"
                )
                continue
            entry = GlossaryEntry(
                id=f"{category}::{en}",
                en=en,
                en_variants=aliases,
                zh=zh,
                forbidden=[],
                category=category,
                note=note,
            )
            by_key[key] = entry
            entries.append(entry)

    return entries, conflicts


# --------------------------------------------------------------------------
# 源 2：git 历史改名挖掘
# --------------------------------------------------------------------------

# 显式 ``A -> B``（旧侧可含空格与 ``、`` 多旧名；新侧止于分隔符或下一个 ``>``）
_ARROW_RE = re.compile(r"([^\n]+?)\s*->\s*([^\n>，；;]+)")
# 裸 ``A>B`` / ``A、B>C``（旧侧为无空格 token，可含 ``、``；新侧为无空格 token）
_GT_RE = re.compile(r"([^\s>，；;]+(?:、[^\s>，；;]+)*)\s*>\s*([^\s>，；;]+)")


def _extract_rename_pairs(msg: str) -> list[tuple[str, str]]:
    """从一条提交信息中抽取全部 ``(old_zh, new_zh)`` 对。"""
    pairs: list[tuple[str, str]] = []
    for m in _ARROW_RE.finditer(msg):
        pairs.append((m.group(1).strip(), m.group(2).strip()))
    stripped = _ARROW_RE.sub(" ", msg)
    for m in _GT_RE.finditer(stripped):
        pairs.append((m.group(1).strip(), m.group(2).strip()))
    return pairs


def mine_git_renames(repo_root: Path) -> list[GitRename]:
    """扫描 ``git log --format=%H|%s``，拆解含 ``>`` 的提交为 ``GitRename`` 列表。

    支持 ``A>B`` 与 ``A、B -> C``（``、`` 拆分为多条原子改名）。
    """
    proc = subprocess.run(
        ["git", "log", "--format=%H|%s"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    renames: list[GitRename] = []
    seen: set[tuple[str, str]] = set()
    for line in proc.stdout.splitlines():
        if "|" not in line:
            continue
        commit, msg = line.split("|", 1)
        if ">" not in msg:
            continue
        for old, new in _extract_rename_pairs(msg):
            for o in old.split("、"):
                # 剥离（技能）/ (xxx) 类前缀限定词，还原术语本体（如 激活）
                o = re.sub(r"^[（(][^）)]*[）)]\s*", "", o.strip()).strip()
                if not o or not new:
                    continue
                key = (o, new)
                if key in seen:
                    continue
                seen.add(key)
                renames.append(
                    GitRename(commit=commit, old_zh=o, new_zh=new, commit_msg=msg)
                )
    return renames


# --------------------------------------------------------------------------
# 双源融合
# --------------------------------------------------------------------------

# 常见词旧译 → context 作用域英文触发词（防止误报海啸）；其余旧译默认 hard。
_CONTEXT_SCOPE_OLD_ZH: dict[str, list[str]] = {
    "原著": ["original", "main story", "original work"],
    "恶灵": ["evil spirit", "evil"],
    "激活": ["activate", "activating", "activation"],
    "概率": ["probability"],
}


def _zh_candidates(zh: str) -> list[str]:
    return [z.strip() for z in zh.split("/") if z.strip()]


def build_glossary(
    agents_dir: Path,
    repo_root: Path,
    out_json: Path,
    audit_md: Path,
) -> list[GlossaryEntry]:
    """合并双源，输出 ``data/glossary.json`` 与 ``data/glossary_audit.md``。"""
    entries, conflicts = import_agents_glossary(agents_dir)
    renames = mine_git_renames(repo_root)

    zh_index: dict[str, list[GlossaryEntry]] = defaultdict(list)
    for e in entries:
        for z in _zh_candidates(e.zh):
            zh_index[z].append(e)

    audit_lines: list[str] = []
    for r in renames:
        uniq = {e.id: e for e in zh_index.get(r.new_zh, [])}
        if len(uniq) == 1:
            entry = next(iter(uniq.values()))
            scope: Literal["hard", "context"] = (
                "context" if r.old_zh in _CONTEXT_SCOPE_OLD_ZH else "hard"
            )
            trigger = _CONTEXT_SCOPE_OLD_ZH.get(r.old_zh, [])
            if not any(f.term == r.old_zh for f in entry.forbidden):
                entry.forbidden.append(
                    ForbiddenRule(term=r.old_zh, scope=scope, en_trigger=trigger)
                )
        else:
            audit_lines.append(
                f"- `{r.old_zh}` → `{r.new_zh}`（commit {r.commit[:8]}：{r.commit_msg}）"
                f"——无法唯一关联，请人工确认归属"
            )

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps([e.model_dump() for e in entries], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    header = "# 术语改名审计（待人工确认）\n\n"
    if conflicts:
        header += "## 重复词条冲突报告\n\n" + "\n".join(f"- {c}" for c in conflicts) + "\n\n"
    header += "## 未归属改名项\n\n"
    body = "\n".join(audit_lines) if audit_lines else "（无：所有历史改名均可自动关联）\n"
    audit_md.parent.mkdir(parents=True, exist_ok=True)
    audit_md.write_text(header + body + "\n", encoding="utf-8")

    return entries


# --------------------------------------------------------------------------
# 最长匹配优先词形匹配器（纯 Python，避免 pyahocorasick 的 C 编译依赖）
# --------------------------------------------------------------------------

_VARIANT_SUFFIXES = ("", "s", "es", "'s")


class GlossaryMatcher:
    """基于编译正则 alternation（词长降序）的最长匹配优先匹配器。

    * 附带英文词边界（``(?<![A-Za-z0-9])`` / ``(?![A-Za-z0-9])``）；
    * 支持大小写敏感开关（``case_sensitive``）；
    * 自动扩展复数 ``s``/``es`` 与 ``'s`` 所有格词形；
    * 长词（如 ``King of No Killing``）因 alternation 按词长降序排列而压制短词 ``King``。
    """

    def __init__(self, entries: list[GlossaryEntry], case_sensitive: bool = False) -> None:
        self.entries = entries
        self.case_sensitive = case_sensitive
        self._map: dict[str, GlossaryEntry] = {}
        variants: list[tuple[str, GlossaryEntry]] = []
        for e in entries:
            for v in [e.en, *e.en_variants]:
                if not v:
                    continue
                for suffix in _VARIANT_SUFFIXES:
                    variants.append((v + suffix, e))
        variants.sort(key=lambda t: len(t[0]), reverse=True)
        parts: list[str] = []
        for v, e in variants:
            # `-` 归一化为 [-\s]：Void-district 可命中 "Void district"
            parts.append(re.escape(v).replace(r"\-", r"[-\s]"))
            self._map.setdefault(self._norm_key(v), e)
        pattern = r"(?<![A-Za-z0-9])(" + "|".join(parts) + r")(?![A-Za-z0-9])"
        flags = 0 if case_sensitive else re.IGNORECASE
        self._re = re.compile(pattern, flags)

    def _norm_key(self, v: str) -> str:
        return (v if self.case_sensitive else v.lower()).replace("-", " ")

    def match_text(self, en_text: str) -> list[GlossaryEntry]:
        """返回 en_text 中命中的词条（按出现顺序去重）。"""
        found: list[GlossaryEntry] = []
        seen: set[str] = set()
        for m in self._re.finditer(en_text):
            e = self._map.get(self._norm_key(m.group(1)))
            if e is not None and e.id not in seen:
                seen.add(e.id)
                found.append(e)
        return found


def compute_hit_glossary_hash(entries: list[GlossaryEntry]) -> str:
    """对命中词条集合计算稳定 SHA-256（与输入顺序无关），用于增量缓存失效。"""
    h = hashlib.sha256()
    for payload in sorted(e.model_dump_json() for e in entries):
        h.update(payload.encode("utf-8"))
    return h.hexdigest()


# --------------------------------------------------------------------------
# 候选词发现与写回
# --------------------------------------------------------------------------

_CANDIDATE_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9'’-]*(?:\s+[A-Z][A-Za-z0-9'’-]*)+)\b"
)
_CAND_LINE_RE = re.compile(
    r"^- \[x\]\s*(.+?)\s*->\s*(.+?)\s*(?:\((.+?)\))?\s*$"
)
_META_CAT_RE = re.compile(r"category=([^;)]+)")


def discover_candidates(
    chapter: int,
    en_blocks: list[str],
    zh_blocks: list[str],
    matcher: GlossaryMatcher,
) -> list[TermCandidate]:
    """在 en_blocks 中发现未被现有词表覆盖的多词大写专有名词短语。"""
    known = set()
    for e in matcher.entries:
        for v in [e.en, *e.en_variants]:
            known.add(v.lower())
    candidates: list[TermCandidate] = []
    seen: set[str] = set()
    for block in en_blocks:
        for m in _CANDIDATE_RE.finditer(block):
            phrase = m.group(1).strip()
            low = phrase.lower()
            if not phrase or low in known or low in seen:
                continue
            seen.add(low)
            candidates.append(
                TermCandidate(
                    en=phrase,
                    suggested_zh="",
                    category="uncategorized",
                    chapters=[chapter],
                    sample_en=block.strip()[:200],
                )
            )
    return candidates


def apply_approved_candidates(
    candidates_md: Path,
    glossary_json: Path,
    agents_dir: Path,
) -> list[GlossaryEntry]:
    """读取候选词 Markdown（``- [x] en -> zh (category=X; ch=1,2)`` 为已批准），
    写回 ``glossary_json`` 并追加至 ``agents_dir/<category>.md``。"""
    entries: list[GlossaryEntry] = []
    if glossary_json.exists():
        entries = [
            GlossaryEntry.model_validate(d)
            for d in json.loads(glossary_json.read_text(encoding="utf-8"))
        ]
    by_key = {(e.en, e.zh): e for e in entries}

    if candidates_md.exists():
        for line in candidates_md.read_text(encoding="utf-8").splitlines():
            m = _CAND_LINE_RE.match(line.strip())
            if not m:
                continue
            en, zh, meta = m.group(1).strip(), m.group(2).strip(), m.group(3) or ""
            if not en or not zh:
                continue
            cat_m = _META_CAT_RE.search(meta)
            category = cat_m.group(1).strip() if cat_m else "misc"
            if (en, zh) in by_key:
                continue
            entry = GlossaryEntry(
                id=f"{category}::{en}",
                en=en,
                en_variants=[en],
                zh=zh,
                forbidden=[],
                category=category,
            )
            entries.append(entry)
            by_key[(en, zh)] = entry
            target = agents_dir / f"{category}.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as f:
                f.write(f"* {en} -> {zh}\n")

    glossary_json.parent.mkdir(parents=True, exist_ok=True)
    glossary_json.write_text(
        json.dumps([e.model_dump() for e in entries], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return entries
