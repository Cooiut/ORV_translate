"""glossary.py 单元测试（工单 T4）。

覆盖：真实 .agents/glossary 9 份词表零报错解析、Wansanju 去重、git 改名挖掘、
双源融合 forbidden 关联、最长匹配优先、大小写/复数/所有格、命中哈希、
候选词发现与写回。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orv_local.glossary import (
    ForbiddenRule,
    GitRename,
    GlossaryEntry,
    GlossaryMatcher,
    TermCandidate,
    apply_approved_candidates,
    build_glossary,
    compute_hit_glossary_hash,
    discover_candidates,
    import_agents_glossary,
    mine_git_renames,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AGGLOSS = REPO_ROOT / ".agents" / "glossary"


def _mk(en: str, zh: str, variants: list[str] | None = None, cat: str = "t") -> GlossaryEntry:
    return GlossaryEntry(
        id=f"{cat}::{en}",
        en=en,
        en_variants=variants or [en],
        zh=zh,
        forbidden=[],
        category=cat,
    )


# --------------------------------------------------------------------------
# 源 1：真实词表解析
# --------------------------------------------------------------------------


def test_nine_glossary_files_present():
    assert len(sorted(AGGLOSS.glob("*.md"))) == 9


def test_import_real_glossary_zero_errors():
    entries, conflicts = import_agents_glossary(AGGLOSS)
    assert len(entries) > 300
    ids = [e.id for e in entries]
    assert len(ids) == len(set(ids)), "entry id 必须唯一"

    kd = next(e for e in entries if e.en == "Kim Dokja")
    assert kd.zh == "金独子"
    assert kd.category == "core"

    # `/` 多别名展开
    fable = next(e for e in entries if e.en == "Fable")
    assert "Story" in fable.en_variants

    # *(...)* 注释剥离至 note
    hm = next(e for e in entries if e.en == "Han Myungoh")
    assert hm.note == "台版译名固定"
    jeon = next(e for e in entries if e.en == "Jeon Inho")
    assert "角色壳" in jeon.note


def test_wansanju_dedup_and_conflict_report():
    entries, conflicts = import_agents_glossary(AGGLOSS)
    wans = [e for e in entries if e.en == "Wansanju"]
    assert len(wans) == 1, "Wansanju 重复项必须被合并"
    assert wans[0].zh == "完山州"
    assert any("Wansanju" in c for c in conflicts), "必须记录冲突报告"


# --------------------------------------------------------------------------
# 源 2：git 改名挖掘
# --------------------------------------------------------------------------


def test_mine_git_renames_real():
    renames = mine_git_renames(REPO_ROOT)
    assert len(renames) > 50
    assert all(len(r.commit) == 40 for r in renames)
    pairs = {(r.old_zh, r.new_zh) for r in renames}
    assert ("金币", "Coin") in pairs
    assert ("原著", "正传") in pairs
    assert ("圣痕", "星痕") in pairs
    # A、B -> C 拆分为原子改名
    assert ("房铁洙", "方铁洙") in pairs
    assert ("方哲洙", "方铁洙") in pairs


# --------------------------------------------------------------------------
# 双源融合
# --------------------------------------------------------------------------


def test_build_glossary_real_outputs(tmp_path):
    out_json = tmp_path / "glossary.json"
    audit = tmp_path / "audit.md"
    entries = build_glossary(AGGLOSS, REPO_ROOT, out_json, audit)
    assert out_json.exists() and audit.exists()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(data) == len(entries)
    # 圣痕>星痕 应关联到 Stigma 词条并写入 hard 禁用
    stigma = next(e for e in entries if e.zh == "星痕")
    assert any(f.term == "圣痕" and f.scope == "hard" for f in stigma.forbidden)


def test_build_glossary_scope_and_audit(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "core.md").write_text(
        "* Probability -> 概然性\n* Star Stream -> 星星直播\n", encoding="utf-8"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm",
         "概率->概然性，星流>星星直播"],
        cwd=repo, check=True,
    )
    entries = build_glossary(agents, repo, tmp_path / "g.json", tmp_path / "a.md")

    prob = next(e for e in entries if e.zh == "概然性")
    rule = next(f for f in prob.forbidden if f.term == "概率")
    assert rule.scope == "context"
    assert "probability" in rule.en_trigger

    star = next(e for e in entries if e.zh == "星星直播")
    assert any(f.term == "星流" and f.scope == "hard" for f in star.forbidden)

    audit_text = (tmp_path / "a.md").read_text(encoding="utf-8")
    assert "未归属改名项" in audit_text


# --------------------------------------------------------------------------
# 匹配器
# --------------------------------------------------------------------------


def test_matcher_longest_first_suppresses_short():
    king = _mk("King", "王")
    konk = _mk("King of No Killing", "不杀之王")
    m = GlossaryMatcher([king, konk])
    hits = m.match_text("King of No Killing arrived.")
    assert konk in hits
    assert king not in hits, "长词必须压制短词"
    assert king in m.match_text("King arrived.")


def test_matcher_case_sensitive_toggle():
    kd = _mk("Kim Dokja", "金独子")
    assert kd in GlossaryMatcher([kd]).match_text("KIM DOKJA left.")
    m2 = GlossaryMatcher([kd], case_sensitive=True)
    assert m2.match_text("KIM DOKJA left.") == []
    assert kd in m2.match_text("Kim Dokja left.")


def test_matcher_plural_and_possessive():
    kd = _mk("Kim Dokja", "金独子")
    m = GlossaryMatcher([kd])
    assert kd in m.match_text("Kim Dokjas gathered.")
    assert kd in m.match_text("Kim Dokja's Company rose.")


def test_matcher_en_variants():
    fable = _mk("Fable", "故事", variants=["Fable", "Story"])
    m = GlossaryMatcher([fable])
    assert fable in m.match_text("The Story begins.")
    assert fable in m.match_text("A Fable here.")


# --------------------------------------------------------------------------
# 命中哈希
# --------------------------------------------------------------------------


def test_hit_hash_order_independent_and_sensitive():
    a, b = _mk("A", "甲"), _mk("B", "乙")
    h1 = compute_hit_glossary_hash([a, b])
    assert h1 == compute_hit_glossary_hash([b, a])
    b.zh = "丙"
    assert compute_hit_glossary_hash([a, b]) != h1


# --------------------------------------------------------------------------
# 候选词发现与写回
# --------------------------------------------------------------------------


def test_discover_candidates():
    kd = _mk("Kim Dokja", "金独子")
    m = GlossaryMatcher([kd])
    cands = discover_candidates(
        553, ["Kim Dokja met the Ancient Relic."], ["金独子遇见了远古遗物。"], m
    )
    ens = [c.en for c in cands]
    assert "Ancient Relic" in ens
    assert "Kim Dokja" not in ens
    assert all(c.status == "pending" for c in cands)
    assert all(c.chapters == [553] for c in cands)


def test_mine_git_renames_strips_qualifier():
    renames = mine_git_renames(REPO_ROOT)
    pairs = {(r.old_zh, r.new_zh) for r in renames}
    # （技能）激活>发动 应剥离前缀限定词，还原术语本体 激活
    assert ("激活", "发动") in pairs
    assert not any(o.startswith("（") for o, _ in pairs)


def test_matcher_hyphen_normalization():
    vd = _mk("Void-district", "虚无区")
    m = GlossaryMatcher([vd])
    assert vd in m.match_text("The Void-district is empty.")
    assert vd in m.match_text("The Void district is empty.")


def test_apply_approved_candidates(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    gj = tmp_path / "g.json"
    gj.write_text("[]", encoding="utf-8")
    md = tmp_path / "c.md"
    md.write_text(
        "- [x] Ancient Relic -> 远古遗物 (category=items; ch=553)\n"
        "- [ ] Pending Term -> 待审 (category=misc)\n",
        encoding="utf-8",
    )
    entries = apply_approved_candidates(md, gj, agents)
    assert len(entries) == 1
    assert entries[0].en == "Ancient Relic"
    assert entries[0].category == "items"
    assert (agents / "items.md").read_text(encoding="utf-8").strip() == "* Ancient Relic -> 远古遗物"
    data = json.loads(gj.read_text(encoding="utf-8"))
    assert data[0]["en"] == "Ancient Relic"
