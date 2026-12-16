"""工单 T7 单测：角色声纹卡选择、三层记忆缓存与内容寻址增量判定。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orv_local.character_state import (
    SKIP_HASH_KEYS,
    TAIL_CHARS,
    ChapterMeta,
    ChapterState,
    CharacterVoiceCard,
    chapter_meta_path,
    chapter_state_path,
    episode_path,
    load_chapter_meta,
    load_memory_context,
    resolve_round_variant,
    save_chapter_meta,
    save_chapter_state,
    save_episode_summary,
    select_active_characters,
    should_skip_chapter,
)


def make_card(
    cid: str,
    names: list[str],
    zh: str = "角色",
    variants: dict[str, str] | None = None,
) -> CharacterVoiceCard:
    return CharacterVoiceCard(
        id=cid,
        names_en=names,
        zh=zh,
        round_variants=variants or {},
        persona_rules=["规则"],
        address_matrix={"自己": "我"},
        voice_samples=["样例"],
    )


# ---------------------------------------------------------------------------
# Pydantic 模型契约（DESIGN_SPEC.md 4.2⑤ / 3.2 节）
# ---------------------------------------------------------------------------


def test_character_voice_card_fields() -> None:
    card = make_card("yoo_joonghyuk", ["Yoo Joonghyuk"], "刘众赫")
    assert card.id == "yoo_joonghyuk"
    assert card.names_en == ["Yoo Joonghyuk"]
    assert card.zh == "刘众赫"
    assert card.round_variants == {}
    assert card.persona_rules == ["规则"]
    assert card.address_matrix == {"自己": "我"}
    assert card.voice_samples == ["样例"]
    with pytest.raises(Exception):
        CharacterVoiceCard(id="x")  # 缺少必填字段


def test_chapter_state_fields() -> None:
    state = ChapterState(
        chapter=591,
        episode="012",
        location="汉江",
        present_chars=["yoo_joonghyuk"],
        active_disguises={"kim_dokja": "千仁浩"},
        key_events=["事件"],
        tail_en="tail en",
        tail_zh="尾中",
    )
    assert state.chapter == 591
    assert state.episode == "012"
    assert state.active_disguises == {"kim_dokja": "千仁浩"}


def test_chapter_meta_defaults_match_spec_32() -> None:
    meta = ChapterMeta(
        chapter=591,
        source_sha256="s",
        prev_draft_sha256="d",
        glossary_hit_sha256="g",
        style_sha256="t",
        prompt_version="v2.0",
        model_id="qwen4-35b-q6_k",
    )
    assert meta.mode == "B"
    assert meta.hit_glossary_ids == []
    assert meta.qa_errors == 0
    assert meta.qa_warns == 0
    assert meta.draft_fallback_chunks == []
    assert meta.promoted_at is None
    dumped = meta.model_dump()
    for key in (
        "chapter",
        "mode",
        "source_sha256",
        "prev_draft_sha256",
        "hit_glossary_ids",
        "glossary_hit_sha256",
        "style_sha256",
        "prompt_version",
        "model_id",
        "qa_errors",
        "qa_warns",
        "draft_fallback_chunks",
        "promoted_at",
    ):
        assert key in dumped


# ---------------------------------------------------------------------------
# select_active_characters：频次排序、词边界、人数截断、轮回/马甲收敛
# ---------------------------------------------------------------------------


def test_select_truncates_to_max_chars() -> None:
    cards = [make_card(f"c{i:02d}", [f"Hero{i:02d}"]) for i in range(10)]
    en_text = " ".join(f"Hero{i:02d} appears." for i in range(10))
    selected = select_active_characters(en_text, 591, cards)
    assert len(selected) == 8  # 默认 max_chars=8，按章人数截断
    assert len(select_active_characters(en_text, 591, cards, max_chars=3)) == 3
    assert select_active_characters(en_text, 591, cards, max_chars=0) == []


def test_select_orders_by_frequency_and_is_deterministic() -> None:
    rare = make_card("rare", ["Rare"])
    common = make_card("common", ["Common"])
    en_text = "Common " * 5 + "Rare "
    selected = select_active_characters(en_text, 1, [rare, common])
    assert [c.id for c in selected] == ["common", "rare"]
    # 频次相同时按 id 字典序，结果稳定
    tie = select_active_characters("A B", 1, [make_card("b", ["B"]), make_card("a", ["A"])])
    assert [c.id for c in tie] == ["a", "b"]


def test_select_case_insensitive_and_word_boundary() -> None:
    card = make_card("king", ["King"])
    assert select_active_characters("the KING arrives", 1, [card]) == [card]
    # 词边界：Kingdom 中的 King 不得误计
    assert select_active_characters("Kingdom falls", 1, [card]) == []


def test_select_round_variants_by_chapter_range() -> None:
    liu = make_card(
        "yoo_joonghyuk",
        ["Yoo Joonghyuk"],
        "刘众赫",
        variants={"41": "第 41 轮：独宠的恶人", "1864": "第 1864 轮：回归者"},
    )
    en_text = "Yoo Joonghyuk walks."
    early = select_active_characters(en_text, 41, [liu])[0]
    assert early.round_variants == {"41": "第 41 轮：独宠的恶人"}
    late = select_active_characters(en_text, 1864, [liu])[0]
    assert late.round_variants == {"1864": "第 1864 轮：回归者"}
    # 原卡不被篡改
    assert len(liu.round_variants) == 2


def test_resolve_round_variant_ranges_and_fallback() -> None:
    variants = {"41-550": "旧", "551-9999": "新"}
    assert resolve_round_variant(variants, 100) == "旧"
    assert resolve_round_variant(variants, 551) == "新"
    assert resolve_round_variant(variants, 9999) == "新"
    # 无区间覆盖时取起点最接近且小于章号者
    assert resolve_round_variant({"10": "a", "500": "b"}, 600) == "b"
    assert resolve_round_variant({}, 1) is None
    assert resolve_round_variant({"abc": "x"}, 1) is None


# ---------------------------------------------------------------------------
# 三层记忆读写：L1 末尾 500 字 / L2 状态 JSON / L3 Episode 摘要
# ---------------------------------------------------------------------------


def test_save_and_load_memory_context(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    long_en = "e" * 900
    state = ChapterState(
        chapter=590,
        episode="011",
        location="首尔",
        present_chars=["yoo_joonghyuk"],
        active_disguises={},
        key_events=["k"],
        tail_en=long_en,
        tail_zh="中" * 900,
    )
    save_chapter_state(state, memory)
    save_episode_summary("011", "# Episode 摘要\n剧情要点。", memory)

    # 文件布局：chapters/ch_0590.json 与 episodes/ep_011.md
    assert chapter_state_path(memory, 590).name == "ch_0590.json"
    assert episode_path(memory, "011").name == "ep_011.md"
    assert chapter_state_path(memory, 590).is_file()
    assert episode_path(memory, "011").is_file()

    ctx_state, summary = load_memory_context(591, memory)
    assert ctx_state is not None
    assert ctx_state.chapter == 590
    # L1：末尾记忆截断至 500 字
    assert ctx_state.tail_en == "e" * TAIL_CHARS
    assert ctx_state.tail_zh == "中" * TAIL_CHARS
    # L3：Episode 摘要
    assert summary is not None and "剧情要点" in summary


def test_load_memory_context_missing_files(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    assert load_memory_context(591, memory) == (None, None)
    assert load_memory_context(1, memory) == (None, None)  # 无上章
    # 有 L2 但缺 L3
    save_chapter_state(
        ChapterState(
            chapter=590,
            episode="011",
            location="x",
            present_chars=[],
            active_disguises={},
            key_events=[],
            tail_en="",
            tail_zh="",
        ),
        memory,
    )
    state, summary = load_memory_context(591, memory)
    assert state is not None
    assert summary is None


# ---------------------------------------------------------------------------
# 内容寻址增量缓存：命中跳过 / 术语变更精准失效 / force
# ---------------------------------------------------------------------------


def make_meta(**overrides) -> ChapterMeta:
    base = dict(
        chapter=591,
        source_sha256="src",
        prev_draft_sha256="draft",
        glossary_hit_sha256="gloss",
        style_sha256="style",
        prompt_version="v2.0",
        model_id="qwen4-35b-q6_k",
    )
    base.update(overrides)
    return ChapterMeta(**base)


def current_hashes_from(meta: ChapterMeta) -> dict[str, str]:
    return {k: getattr(meta, k) for k in SKIP_HASH_KEYS}


def test_should_skip_on_full_cache_hit() -> None:
    meta = make_meta()
    assert should_skip_chapter(meta, current_hashes_from(meta)) is True


def test_should_skip_force_overrides() -> None:
    meta = make_meta()
    assert should_skip_chapter(meta, current_hashes_from(meta), force=True) is False


def test_glossary_change_invalidates_only_hit_chapters() -> None:
    meta = make_meta(hit_glossary_ids=["stigma_01"])
    hashes = current_hashes_from(meta)
    # 术语译名修改 → 本章命中术语子集哈希变化 → 精准失效
    hashes["glossary_hit_sha256"] = "gloss-v2"
    assert should_skip_chapter(meta, hashes) is False
    # 未命中该术语的章节哈希不变，仍可跳过
    other = make_meta(chapter=900, glossary_hit_sha256="gloss-v2")
    assert should_skip_chapter(other, current_hashes_from(other)) is True


@pytest.mark.parametrize("key", SKIP_HASH_KEYS)
def test_any_hash_mismatch_blocks_skip(key: str) -> None:
    meta = make_meta()
    hashes = current_hashes_from(meta)
    hashes[key] = hashes[key] + "-changed"
    assert should_skip_chapter(meta, hashes) is False


def test_qa_errors_block_skip() -> None:
    meta = make_meta(qa_errors=1)
    assert should_skip_chapter(meta, current_hashes_from(meta)) is False
    meta.qa_errors = 0
    assert should_skip_chapter(meta, current_hashes_from(meta)) is True


def test_missing_current_hash_blocks_skip() -> None:
    meta = make_meta()
    hashes = current_hashes_from(meta)
    del hashes["style_sha256"]
    assert should_skip_chapter(meta, hashes) is False


def test_meta_round_trip(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    meta = make_meta(qa_warns=2, draft_fallback_chunks=[2], promoted_at=None)
    path = save_chapter_meta(meta, memory)
    assert path.name == "ch_0591.meta.json"
    loaded = load_chapter_meta(memory, 591)
    assert loaded == meta
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["hit_glossary_ids"] == []
    assert raw["promoted_at"] is None
    assert load_chapter_meta(memory, 999) is None
