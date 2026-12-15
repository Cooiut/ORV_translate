"""精校语料挖掘与官方本传台词锚点提取（DESIGN_SPEC.md 4.2③）。

职责：
1. 从 git proof 标签区间（默认 ch_553-ch_590）剥离全局改词提交与格式噪音，
   采用支持 1:1 / 1:2 / 2:1 的带状单调动态规划对齐「初翻 → 精校」段落；
2. 过滤纯名词替换，筛选高价值改写范例并统一对齐官方本传符号标准，输出
   ``data/proof_exemplars.json``；
3. 扫描官方中文本传 EPUB，提取系统播报模板与核心角色原声台词，输出
   ``data/main_story_anchors.json``。
"""

from __future__ import annotations

import difflib
import glob
import json
import re
import subprocess
import zipfile
from collections import Counter
from pathlib import Path
from typing import Literal

from lxml import etree, html as lxml_html
from pydantic import BaseModel, Field

__all__ = [
    "SceneType",
    "AlignedSpan",
    "ProofExample",
    "ProofExemplarBundle",
    "MainStoryAnchor",
    "MainStoryAnchorsBundle",
    "parse_xhtml_paragraphs",
    "bigram_dice_similarity",
    "align_paragraphs_dp",
    "normalize_proof_symbols_for_exemplar",
    "classify_scene_type",
    "detect_rewrite_signals",
    "is_pure_term_swap",
    "extract_proof_pairs",
    "select_exemplars_for_scene",
    "extract_main_story_anchors",
    "mine_corpus",
]

SceneType = Literal[
    "system_panel",
    "banter_monologue",
    "combat",
    "constellation_dialogue",
    "memory_playback",
]

ALL_SCENE_TYPES: tuple[SceneType, ...] = (
    "system_panel",
    "banter_monologue",
    "combat",
    "constellation_dialogue",
    "memory_playback",
)

_AI_CLICHE_WORDS = (
    "瞬间",
    "剧烈",
    "滔天",
    "面若寒霜",
    "施施然",
    "宛如",
    "极其",
    "猛然",
    "令人窒息",
    "骤然",
    "狠狠",
)

_SYSTEM_KEYWORDS = (
    "任务",
    "道具资讯",
    "人物资讯",
    "登场人物浏览",
    "专用技能",
    "Coin",
    "星座‘",
    "星座'",
    "故事‘",
    "传说‘",
    "注视",
    "赞助",
    "奖励",
    "惩罚",
    "条件",
    "已进入",
    "已获得",
)

_COMBAT_KEYWORDS = (
    "剑",
    "斩",
    "刺",
    "杀气",
    "杀意",
    "击",
    "血",
    "火焰",
    "魔力",
    "格位",
    "战场",
    "攻击",
    "防御",
    "破天",
)

_CONSTELLATION_KEYWORDS = (
    "星座",
    "化身",
    "老夫",
    "本座",
    "真言",
    "星云",
    "神座",
    "故事",
)

_SPEECH_VERBS = (
    "说",
    "道",
    "问",
    "答",
    "喊",
    "叫",
    "笑",
    "叹",
    "吼",
    "低语",
    "冷冷",
    "轻声",
    "开口",
    "嘟囔",
    "插嘴",
    "反驳",
    "咆哮",
    "回答",
    "叮嘱",
)


class AlignedSpan(BaseModel):
    """单次 DP 对齐产生的段落跨度映射。"""

    draft_indices: list[int]
    proof_indices: list[int]
    draft_text: str
    proof_text: str
    similarity: float = Field(ge=0.0, le=1.0)
    relation: Literal["1:1", "1:2", "2:1"]


class ProofExample(BaseModel):
    """单条可供 Few-Shot 动态检索的高质量「初翻 → 精校」对照样本。"""

    id: str
    chapter: int
    scene_type: SceneType
    en_context: str = ""
    draft_zh: str
    proof_zh: str
    relation: Literal["1:1", "1:2", "2:1"] = "1:1"
    similarity: float = Field(ge=0.0, le=1.0)
    rewrite_signals: list[str] = Field(default_factory=list)
    score: float = 0.0


class ProofExemplarBundle(BaseModel):
    """挖掘产出的精校范例库顶层结构（data/proof_exemplars.json）。"""

    version: str = "2.0"
    proof_tag: str
    chapter_range: tuple[int, int]
    total_chapters_mined: int
    exemplars: list[ProofExample] = Field(default_factory=list)


class MainStoryAnchor(BaseModel):
    """单个角色在官方中文本传中的原声台词标本。"""

    character_id: str
    zh_name: str
    voice_snippets: list[str] = Field(default_factory=list)


class MainStoryAnchorsBundle(BaseModel):
    """官方中文本传系统句式与角色台词锚点集合（data/main_story_anchors.json）。"""

    version: str = "2.0"
    epub_sources: list[str] = Field(default_factory=list)
    system_templates: list[str] = Field(default_factory=list)
    character_anchors: list[MainStoryAnchor] = Field(default_factory=list)


def _local_tag(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def parse_xhtml_paragraphs(xhtml_text: str) -> list[str]:
    """提取 XHTML 文档中所有非空 <p> 与 <h3> 的纯文本，按文档顺序返回。"""
    if not xhtml_text or not xhtml_text.strip():
        return []

    root = None
    try:
        parser = etree.XMLParser(recover=False, resolve_entities=False)
        root = etree.fromstring(xhtml_text.encode("utf-8"), parser=parser)
    except Exception:
        try:
            root = lxml_html.fromstring(xhtml_text)
        except Exception:
            return []

    paragraphs: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) not in ("p", "h3"):
            continue
        raw = "".join(elem.itertext())
        cleaned = re.sub(r"\s+", " ", raw).strip()
        if not cleaned or cleaned in (".", "。", "…", "……"):
            continue
        paragraphs.append(cleaned)
    return paragraphs


def _clean_for_similarity(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)


def bigram_dice_similarity(a: str, b: str) -> float:
    """计算两段中文文本的字符二元组 Dice 相似度。"""
    ca = _clean_for_similarity(a)
    cb = _clean_for_similarity(b)
    if not ca and not cb:
        return 1.0
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0
    if len(ca) == 1 or len(cb) == 1:
        sa, sb = set(ca), set(cb)
        return (2.0 * len(sa & sb)) / (len(sa) + len(sb))

    bg_a = Counter(ca[i : i + 2] for i in range(len(ca) - 1))
    bg_b = Counter(cb[i : i + 2] for i in range(len(cb) - 1))
    overlap = sum((bg_a & bg_b).values())
    total = sum(bg_a.values()) + sum(bg_b.values())
    return (2.0 * overlap) / total if total > 0 else 0.0


def _pair_affinity(u: str, v: str) -> float:
    dice = bigram_dice_similarity(u, v)
    if dice < 0.15:
        return -0.55
    lu, lv = max(len(u), 1), max(len(v), 1)
    len_sim = min(lu, lv) / max(lu, lv)
    return (0.75 * dice + 0.25 * len_sim) - 0.30


def align_paragraphs_dp(
    draft_blocks: list[str],
    proof_blocks: list[str],
    min_sim: float = 0.22,
) -> list[tuple[list[int], list[int]]]:
    """支持 1:1、1:2、2:1 合段/拆段的带状单调动态规划段落对齐。"""
    m = len(draft_blocks)
    n = len(proof_blocks)
    if m == 0 or n == 0:
        return []

    gap_penalty = -0.20
    merge_split_penalty = -0.06
    neg_inf = -1e9
    band = max(35, int(max(m, n) * 0.35))
    slope = m / max(n, 1)

    dp: list[list[float]] = [[neg_inf] * (n + 1) for _ in range(m + 1)]
    bp: list[list[tuple[int, int] | None]] = [[None] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = 0.0

    for i in range(m + 1):
        j_center = int(round(i / max(slope, 1e-6)))
        j_lo = max(0, j_center - band)
        j_hi = min(n, j_center + band)
        for j in range(j_lo, j_hi + 1):
            if i == 0 and j == 0:
                continue
            best_score = neg_inf
            best_prev: tuple[int, int] | None = None

            if i >= 1 and dp[i - 1][j] > neg_inf / 2:
                cand = dp[i - 1][j] + gap_penalty
                if cand > best_score:
                    best_score = cand
                    best_prev = (i - 1, j)

            if j >= 1 and dp[i][j - 1] > neg_inf / 2:
                cand = dp[i][j - 1] + gap_penalty
                if cand > best_score:
                    best_score = cand
                    best_prev = (i, j - 1)

            if i >= 1 and j >= 1 and dp[i - 1][j - 1] > neg_inf / 2:
                cand = dp[i - 1][j - 1] + _pair_affinity(
                    draft_blocks[i - 1], proof_blocks[j - 1]
                )
                if cand > best_score:
                    best_score = cand
                    best_prev = (i - 1, j - 1)

            if i >= 2 and j >= 1 and dp[i - 2][j - 1] > neg_inf / 2:
                merged_draft = f"{draft_blocks[i - 2]} {draft_blocks[i - 1]}"
                cand = (
                    dp[i - 2][j - 1]
                    + _pair_affinity(merged_draft, proof_blocks[j - 1])
                    + merge_split_penalty
                )
                if cand > best_score:
                    best_score = cand
                    best_prev = (i - 2, j - 1)

            if i >= 1 and j >= 2 and dp[i - 1][j - 2] > neg_inf / 2:
                merged_proof = f"{proof_blocks[j - 2]} {proof_blocks[j - 1]}"
                cand = (
                    dp[i - 1][j - 2]
                    + _pair_affinity(draft_blocks[i - 1], merged_proof)
                    + merge_split_penalty
                )
                if cand > best_score:
                    best_score = cand
                    best_prev = (i - 1, j - 2)

            dp[i][j] = best_score
            bp[i][j] = best_prev

    pairs: list[tuple[list[int], list[int]]] = []
    i, j = m, n
    if bp[i][j] is None:
        # 兜底寻找最近可达终点
        best_end = neg_inf
        best_ij = (0, 0)
        for ii in range(m, -1, -1):
            for jj in range(n, -1, -1):
                if dp[ii][jj] > best_end and bp[ii][jj] is not None:
                    best_end = dp[ii][jj]
                    best_ij = (ii, jj)
        i, j = best_ij

    while i > 0 or j > 0:
        prev = bp[i][j]
        if prev is None:
            break
        pi, pj = prev
        di = list(range(pi, i))
        dj = list(range(pj, j))
        if di and dj:
            u = " ".join(draft_blocks[k] for k in di)
            v = " ".join(proof_blocks[k] for k in dj)
            if bigram_dice_similarity(u, v) >= min_sim:
                pairs.append((di, dj))
        i, j = pi, pj

    pairs.reverse()
    return pairs


def _replace_brackets_preserving_footnotes(text: str) -> str:
    """将普通 [...] 转为全角 ［...］，严格豁免 Note [1] / [NOTE 1] / 注 [1] / [注 1]。"""
    pattern = re.compile(r"\[([^\[\]\n]+)\]")
    out: list[str] = []
    last = 0
    for m in pattern.finditer(text):
        inner = m.group(1)
        before = text[: m.start()]
        is_footnote = bool(
            re.search(r"(?:Note|NOTE|注)\s*$", before)
            or re.match(r"^(?:NOTE|Note|注)\s*\d+$", inner.strip())
        )
        out.append(text[last : m.start()])
        if is_footnote:
            out.append(m.group(0))
        else:
            out.append(f"［{inner}］")
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def _pair_ascii_double_quotes(text: str) -> str:
    if '"' not in text:
        return text
    out: list[str] = []
    open_q = True
    for ch in text:
        if ch == '"':
            out.append("“" if open_q else "”")
            open_q = not open_q
        else:
            out.append(ch)
    return "".join(out)


def normalize_proof_symbols_for_exemplar(text: str) -> str:
    """将历史上 proof 章节中的半角标点/实体无损对齐到官方本传规范，防止污染 Few-Shot。"""
    s = _replace_brackets_preserving_footnotes(text)
    s = re.sub(r"&lt;([^<>]{1,60})&gt;", r"〈\1〉", s)
    s = re.sub(r"<([^<>\s][^<>]{0,58})>", r"〈\1〉", s)
    s = re.sub(r"(\d)\s*[Cc]oins?\b", r"\1 Coin", s)
    s = re.sub(r"\bcoins?\b", "Coin", s)
    s = _pair_ascii_double_quotes(s)
    return s


def classify_scene_type(proof_zh: str, en_context: str = "") -> SceneType:
    """基于确定性特征将范例划分为 5 类场景。"""
    if "「“" in proof_zh or "「" in proof_zh or any(
        k in proof_zh for k in ("回忆", "第40轮", "记忆")
    ):
        return "memory_playback"

    if proof_zh.startswith("〈") or any(k in proof_zh for k in _SYSTEM_KEYWORDS):
        return "system_panel"

    if any(k in proof_zh for k in _CONSTELLATION_KEYWORDS) or (
        "［" in proof_zh and "］" in proof_zh
    ):
        return "constellation_dialogue"

    if any(k in proof_zh for k in _COMBAT_KEYWORDS) or any(
        w in en_context.lower() for w in ("sword", "slash", "blade", "aura", "strike")
    ):
        return "combat"

    return "banter_monologue"


def detect_rewrite_signals(
    draft_zh: str, proof_zh: str, relation: str
) -> list[str]:
    """识别「初翻 → 精校」中的有效改写模式标签。"""
    signals: list[str] = []

    norm_proof = normalize_proof_symbols_for_exemplar(proof_zh)
    if (
        ("[" in draft_zh or "［" in draft_zh)
        and (
            ("注视着你" in draft_zh and "注视着您" in norm_proof)
            or ("正注视着" in draft_zh and "注视着" in norm_proof and "正注视着" not in norm_proof)
            or ("激活" in draft_zh and "发动" in norm_proof)
            or ("技能‘" in draft_zh and "专用技能" in norm_proof)
            or ("你" in draft_zh and "您" in norm_proof)
        )
    ):
        signals.append("system_honorific_fix")

    draft_cliches = sum(draft_zh.count(w) for w in _AI_CLICHE_WORDS)
    proof_cliches = sum(norm_proof.count(w) for w in _AI_CLICHE_WORDS)
    if draft_cliches > proof_cliches and draft_cliches >= 1:
        signals.append("ai_cliche_trimmed")

    if relation in ("1:2", "2:1"):
        signals.append("paragraph_restructured")

    sim = bigram_dice_similarity(draft_zh, norm_proof)
    if len(norm_proof) <= len(draft_zh) * 0.85 and sim >= 0.35:
        signals.append("concise_rewrite")

    if ("“" in norm_proof or "「" in norm_proof) and 0.25 <= sim <= 0.82:
        signals.append("voice_polish")

    return signals


def is_pure_term_swap(draft_zh: str, proof_zh: str) -> bool:
    """判断两段差异是否仅为纯 Ctrl+F 术语替换，若是则过滤以免浪费 Few-Shot 名额。"""
    norm_draft = normalize_proof_symbols_for_exemplar(draft_zh)
    norm_proof = normalize_proof_symbols_for_exemplar(proof_zh)
    if norm_draft == norm_proof:
        return True

    # 若触发高价值改写信号，绝不当作纯替换过滤
    if ("你" in norm_draft and "您" in norm_proof and "［" in norm_proof) or (
        "正注视着" in norm_draft and "正注视着" not in norm_proof
    ):
        return False

    draft_cliches = sum(norm_draft.count(w) for w in _AI_CLICHE_WORDS)
    proof_cliches = sum(norm_proof.count(w) for w in _AI_CLICHE_WORDS)
    if draft_cliches > proof_cliches:
        return False

    sm = difflib.SequenceMatcher(None, norm_draft, norm_proof)
    if sm.ratio() <= 0.84:
        return False

    non_equal = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not non_equal or len(non_equal) > 2:
        return False

    for tag, i1, i2, j1, j2 in non_equal:
        if tag != "replace":
            return False
        if (i2 - i1) > 8 or (j2 - j1) > 8:
            return False
    return True


def _run_git(repo_root: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout


def _build_commit_chapter_file_counts(repo_root: Path, proof_tag: str) -> dict[str, int]:
    """一次扫描 git log，统计每次 commit 改动的章节文件数量以识别全局 Ctrl+F 提交。"""
    out = _run_git(
        repo_root,
        ["log", "--format=__C__%H", "--name-only", proof_tag, "--", "orv_sequel/OEBPS/"],
    )
    counts: dict[str, int] = {}
    cur: str | None = None
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("__C__"):
            cur = s[5:]
            counts[cur] = 0
        elif cur is not None and re.search(r"ch_\d+\.xhtml$", s):
            counts[cur] += 1
    return counts


def _find_proof_commit_span(
    repo_root: Path,
    chapter: int,
    proof_tag: str,
    commit_file_counts: dict[str, int],
    global_ctrl_f_file_threshold: int,
) -> tuple[str, str] | None:
    """定位单章在 proof 标签下真正的「精校前 -> 精校后」提交对。"""
    rel_path = f"orv_sequel/OEBPS/ch_{chapter}.xhtml"
    out = _run_git(
        repo_root,
        ["log", "--format=__C__%H|%s", "--numstat", proof_tag, "--", rel_path],
    )
    if not out:
        return None

    entries: list[tuple[str, str, int, int]] = []
    cur_hash = ""
    cur_msg = ""
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("__C__"):
            rest = s[5:]
            cur_hash, _, cur_msg = rest.partition("|")
        else:
            parts = s.split("\t")
            if len(parts) >= 2 and cur_hash:
                added = int(parts[0]) if parts[0].isdigit() else 0
                deleted = int(parts[1]) if parts[1].isdigit() else 0
                entries.append((cur_hash, cur_msg, added, deleted))

    if not entries:
        return None

    substantive_hashes: list[str] = []
    ch_pat = re.compile(rf"\b{chapter}\b.*(?:complete|half|二润|润色|校对)", re.IGNORECASE)
    for chash, msg, added, deleted in entries:
        # 跳过首次导入/重命名新增全文件
        if deleted == 0 and added > 50:
            continue
        touched = commit_file_counts.get(chash, 999)
        if (
            ch_pat.search(msg)
            or (added + deleted >= 15)
            or (touched <= global_ctrl_f_file_threshold and added + deleted >= 4)
        ):
            substantive_hashes.append(chash)

    if not substantive_hashes:
        return None

    # entries 按新到旧排序，取最早一次实质精校 commit 的父提交作为 draft 基线
    earliest = substantive_hashes[-1]
    before_ref = f"{earliest}~1"
    check = subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "cat-file",
            "-e",
            f"{before_ref}:{rel_path}",
        ],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if check.returncode != 0:
        return None
    return (before_ref, proof_tag)


def _score_example(
    similarity: float, signals: list[str], draft_zh: str, proof_zh: str
) -> float:
    score = 0.0
    weights = {
        "system_honorific_fix": 3.0,
        "ai_cliche_trimmed": 2.6,
        "paragraph_restructured": 2.2,
        "concise_rewrite": 1.6,
        "voice_polish": 1.8,
    }
    for sig in signals:
        score += weights.get(sig, 0.5)
    # 相似度在 0.35-0.78 黄金区间说明改写幅度最合适
    if 0.35 <= similarity <= 0.78:
        score += 1.5
    elif 0.25 <= similarity < 0.35:
        score += 0.7
    if 15 <= len(proof_zh) <= 120:
        score += 0.6
    if len(draft_zh) >= 12:
        score += 0.3
    return round(score, 3)


def extract_proof_pairs(
    repo_root: Path,
    chapter_range: tuple[int, int] = (553, 590),
    proof_tag: str = "v553-1057-proof590-20261213",
    global_ctrl_f_file_threshold: int = 5,
    eng_dir: Path | None = None,
    max_examples: int = 200,
) -> list[ProofExample]:
    """从 git proof 标签区间提取去噪、DP 对齐并对齐官方符号的高价值精校范例。"""
    commit_file_counts = _build_commit_chapter_file_counts(repo_root, proof_tag)
    candidates: list[ProofExample] = []
    seen_proof_norm: set[str] = set()

    for ch in range(chapter_range[0], chapter_range[1] + 1):
        span_refs = _find_proof_commit_span(
            repo_root, ch, proof_tag, commit_file_counts, global_ctrl_f_file_threshold
        )
        if span_refs is None:
            continue
        before_ref, after_ref = span_refs
        rel_path = f"orv_sequel/OEBPS/ch_{ch}.xhtml"
        before_html = _run_git(repo_root, ["show", f"{before_ref}:{rel_path}"])
        after_html = _run_git(repo_root, ["show", f"{after_ref}:{rel_path}"])
        if not before_html or not after_html:
            continue

        draft_paras = parse_xhtml_paragraphs(before_html)
        proof_paras = parse_xhtml_paragraphs(after_html)
        if not draft_paras or not proof_paras:
            continue

        eng_paras: list[str] = []
        if eng_dir is not None:
            eng_file = eng_dir / f"ch_{ch}.xhtml"
            if eng_file.exists():
                eng_paras = parse_xhtml_paragraphs(
                    eng_file.read_text(encoding="utf-8", errors="ignore")
                )

        aligned = align_paragraphs_dp(draft_paras, proof_paras)
        for idx, (di, dj) in enumerate(aligned):
            draft_text = "\n".join(draft_paras[k] for k in di)
            raw_proof_text = "\n".join(proof_paras[k] for k in dj)
            if len(draft_text) < 8 or len(raw_proof_text) < 8:
                continue

            proof_text = normalize_proof_symbols_for_exemplar(raw_proof_text)
            if draft_text == proof_text or is_pure_term_swap(draft_text, proof_text):
                continue

            if len(di) == 1 and len(dj) == 1:
                relation: Literal["1:1", "1:2", "2:1"] = "1:1"
            elif len(di) > len(dj):
                relation = "2:1"
            else:
                relation = "1:2"

            signals = detect_rewrite_signals(draft_text, proof_text, relation)
            if not signals:
                continue

            dedup_key = _clean_for_similarity(proof_text)[:48]
            if dedup_key in seen_proof_norm:
                continue
            seen_proof_norm.add(dedup_key)

            en_context = ""
            if eng_paras and proof_paras:
                approx_idx = min(
                    len(eng_paras) - 1,
                    int(round(dj[0] * (len(eng_paras) / max(len(proof_paras), 1)))),
                )
                en_context = eng_paras[approx_idx]

            sim = round(bigram_dice_similarity(draft_text, proof_text), 4)
            scene = classify_scene_type(proof_text, en_context)
            sc = _score_example(sim, signals, draft_text, proof_text)

            candidates.append(
                ProofExample(
                    id=f"ch{ch}_{idx:03d}",
                    chapter=ch,
                    scene_type=scene,
                    en_context=en_context,
                    draft_zh=draft_text,
                    proof_zh=proof_text,
                    relation=relation,
                    similarity=sim,
                    rewrite_signals=signals,
                    score=sc,
                )
            )

    # 按场景配额均衡挑选，避免单一场景挤占名额
    by_scene: dict[SceneType, list[ProofExample]] = {s: [] for s in ALL_SCENE_TYPES}
    for item in candidates:
        by_scene[item.scene_type].append(item)
    for s in ALL_SCENE_TYPES:
        by_scene[s].sort(key=lambda x: (-x.score, x.chapter, x.id))

    selected: list[ProofExample] = []
    selected_ids: set[str] = set()
    quota = max(1, max_examples // len(ALL_SCENE_TYPES))
    for s in ALL_SCENE_TYPES:
        for item in by_scene[s][:quota]:
            selected.append(item)
            selected_ids.add(item.id)

    if len(selected) < max_examples:
        remaining = sorted(
            (c for c in candidates if c.id not in selected_ids),
            key=lambda x: (-x.score, x.chapter, x.id),
        )
        selected.extend(remaining[: max_examples - len(selected)])

    selected.sort(key=lambda x: (-x.score, x.chapter, x.id))
    return selected[:max_examples]


def select_exemplars_for_scene(
    exemplars: list[ProofExample],
    scene_type: SceneType,
    k: int = 4,
) -> list[ProofExample]:
    """按当前块所属场景动态挑选最匹配的 k 条高分对照范例。"""
    if k <= 0 or not exemplars:
        return []
    primary = sorted(
        (e for e in exemplars if e.scene_type == scene_type),
        key=lambda x: (-x.score, x.chapter, x.id),
    )
    picked = list(primary[:k])
    if len(picked) < k:
        picked_ids = {e.id for e in picked}
        fallback = sorted(
            (e for e in exemplars if e.id not in picked_ids),
            key=lambda x: (-x.score, x.chapter, x.id),
        )
        picked.extend(fallback[: k - len(picked)])
    return picked


def _load_target_characters(characters_json: Path | None) -> list[tuple[str, str]]:
    if characters_json and characters_json.exists():
        data = json.loads(characters_json.read_text(encoding="utf-8"))
        chars = data.get("characters", [])
        return [(c["id"], c["zh"]) for c in chars if c.get("id") and c.get("zh")]
    return [
        ("kim_dokja", "金独子"),
        ("yoo_joonghyuk", "刘众赫"),
        ("han_sooyoung", "韩秀英"),
        ("jung_heewon", "郑熙媛"),
        ("lee_hyunsung", "李贤诚"),
        ("lee_jihye", "李智慧"),
        ("yoo_sangah", "刘尚雅"),
        ("shin_yoosung", "申流承"),
        ("lee_gilyoung", "李吉永"),
        ("surya", "苏利亚"),
    ]


def extract_main_story_anchors(
    epub_glob: str,
    out_json: Path,
    characters_json: Path | None = None,
    max_system_templates: int = 40,
    max_snippets_per_char: int = 8,
) -> MainStoryAnchorsBundle:
    """从官方中文本传 EPUB 提取系统句式模板与核心角色台词原声标本。"""
    epub_paths = sorted(glob.glob(epub_glob))
    targets = _load_target_characters(characters_json)

    sys_templates: list[str] = []
    seen_sys: set[str] = set()
    char_snippets: dict[str, list[str]] = {cid: [] for cid, _ in targets}
    seen_snippets: dict[str, set[str]] = {cid: set() for cid, _ in targets}

    sys_pattern = re.compile(r"［([^［］\n]{8,75})］")
    quote_pattern = re.compile(r"“([^“”\n]{8,80})”")

    for ep_path in epub_paths:
        with zipfile.ZipFile(ep_path, "r") as zf:
            html_names = sorted(
                n for n in zf.namelist() if n.endswith((".xhtml", ".html"))
            )
            for name in html_names:
                raw = zf.read(name).decode("utf-8", errors="ignore")
                paras = parse_xhtml_paragraphs(raw)
                for idx, p in enumerate(paras):
                    # 1. 系统播报句式采集
                    if len(sys_templates) < max_system_templates:
                        for sm in sys_pattern.finditer(p):
                            box = f"［{sm.group(1)}］"
                            if any(
                                k in box
                                for k in (
                                    "注视",
                                    "赞助",
                                    "Coin",
                                    "任务",
                                    "专用技能",
                                    "传说",
                                    "故事",
                                    "登场人物",
                                )
                            ):
                                norm_key = re.sub(r"\d+", "N", box)
                                if norm_key not in seen_sys:
                                    seen_sys.add(norm_key)
                                    sys_templates.append(box)
                                    if len(sys_templates) >= max_system_templates:
                                        break

                    # 2. 角色台词标本采集（当前段含角色名+说话动词，或前一段点名+本段纯台词）
                    for cid, zh_name in targets:
                        if len(char_snippets[cid]) >= max_snippets_per_char:
                            continue
                        prev_p = paras[idx - 1] if idx > 0 else ""
                        attributed_here = (
                            zh_name in p
                            and any(v in p for v in _SPEECH_VERBS)
                        )
                        attributed_prev = (
                            p.startswith("“")
                            and zh_name in prev_p
                            and any(v in prev_p for v in _SPEECH_VERBS)
                        )
                        if not (attributed_here or attributed_prev):
                            continue
                        for qm in quote_pattern.finditer(p):
                            line = f"“{qm.group(1)}”"
                            if line not in seen_snippets[cid]:
                                seen_snippets[cid].add(line)
                                char_snippets[cid].append(line)
                                break

    anchors = [
        MainStoryAnchor(
            character_id=cid,
            zh_name=zh_name,
            voice_snippets=char_snippets[cid][:max_snippets_per_char],
        )
        for cid, zh_name in targets
        if char_snippets[cid]
    ]

    bundle = MainStoryAnchorsBundle(
        epub_sources=[Path(p).name for p in epub_paths],
        system_templates=sys_templates[:max_system_templates],
        character_anchors=anchors,
    )
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        bundle.model_dump_json(indent=2), encoding="utf-8"
    )
    return bundle


def mine_corpus(
    repo_root: Path,
    data_dir: Path,
    epub_glob: str,
    eng_dir: Path | None = None,
    proof_tag: str = "v553-1057-proof590-20261213",
    chapter_range: tuple[int, int] = (553, 590),
    global_ctrl_f_file_threshold: int = 5,
) -> dict[str, int]:
    """一键运行精校语料与官方本传台词挖掘，落盘至 data/。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    exemplars = extract_proof_pairs(
        repo_root=repo_root,
        chapter_range=chapter_range,
        proof_tag=proof_tag,
        global_ctrl_f_file_threshold=global_ctrl_f_file_threshold,
        eng_dir=eng_dir,
    )
    exemplars_bundle = ProofExemplarBundle(
        proof_tag=proof_tag,
        chapter_range=chapter_range,
        total_chapters_mined=len({e.chapter for e in exemplars}),
        exemplars=exemplars,
    )
    (data_dir / "proof_exemplars.json").write_text(
        exemplars_bundle.model_dump_json(indent=2), encoding="utf-8"
    )

    chars_json = data_dir / "characters.json"
    anchors_bundle = extract_main_story_anchors(
        epub_glob=epub_glob,
        out_json=data_dir / "main_story_anchors.json",
        characters_json=chars_json if chars_json.exists() else None,
    )

    return {
        "proof_exemplars": len(exemplars),
        "proof_chapters": exemplars_bundle.total_chapters_mined,
        "system_templates": len(anchors_bundle.system_templates),
        "character_anchors": len(anchors_bundle.character_anchors),
    }
