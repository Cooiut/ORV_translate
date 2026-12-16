"""角色声纹卡与三层记忆缓存（DESIGN_SPEC.md 4.2⑤、3.2 节）。

三层记忆布局（``memory_dir`` 下）::

    memory_dir/
        chapters/ch_XXXX.json        # L2 上章状态（ChapterState，含 L1 末尾 500 字）
        chapters/ch_XXXX.meta.json   # 内容寻址增量缓存（ChapterMeta，见 3.2 节）
        episodes/ep_XXX.md           # L3 所属 Episode Markdown 摘要

重跑判定（3.2 节）：仅当 ``source_sha256``、``prev_draft_sha256``、
``glossary_hit_sha256``、``style_sha256``、``prompt_version`` 完全一致
且 ``qa_errors == 0`` 时自动跳过；术语译名变更只影响命中该词条的章节
（由 ``glossary_hit_sha256`` 按本章命中术语子集计算来精准失效）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

__all__ = [
    "CharacterVoiceCard",
    "ChapterState",
    "ChapterMeta",
    "TAIL_CHARS",
    "select_active_characters",
    "resolve_round_variant",
    "load_memory_context",
    "save_chapter_state",
    "save_episode_summary",
    "chapter_state_path",
    "chapter_meta_path",
    "episode_path",
    "load_chapter_meta",
    "save_chapter_meta",
    "should_skip_chapter",
]

#: L1 记忆：上章末尾保留字数（DESIGN_SPEC.md 4.2⑤）。
TAIL_CHARS = 500

#: ``should_skip_chapter`` 比对的内容寻址哈希键（3.2 节重跑判定规则）。
SKIP_HASH_KEYS: tuple[str, ...] = (
    "source_sha256",
    "prev_draft_sha256",
    "glossary_hit_sha256",
    "style_sha256",
    "prompt_version",
)


class CharacterVoiceCard(BaseModel):
    """单个角色的声纹卡（核心 15 名角色，见 data/characters.json）。"""

    id: str
    names_en: list[str]
    zh: str
    round_variants: dict[str, str]
    persona_rules: list[str]
    address_matrix: dict[str, str]
    voice_samples: list[str]


class ChapterState(BaseModel):
    """L2 上章状态；``tail_en``/``tail_zh`` 同时承载 L1 上章末尾记忆。"""

    chapter: int
    episode: str
    location: str
    present_chars: list[str]
    active_disguises: dict[str, str]
    key_events: list[str]
    tail_en: str
    tail_zh: str


class ChapterMeta(BaseModel):
    """内容寻址增量缓存 ``ch_XXXX.meta.json``（字段与 3.2 节 JSON 一一对应）。"""

    chapter: int
    mode: str = "B"
    source_sha256: str
    prev_draft_sha256: str
    hit_glossary_ids: list[str] = Field(default_factory=list)
    glossary_hit_sha256: str
    style_sha256: str
    prompt_version: str
    model_id: str
    qa_errors: int = 0
    qa_warns: int = 0
    draft_fallback_chunks: list[int] = Field(default_factory=list)
    promoted_at: str | None = None


# ---------------------------------------------------------------------------
# 角色选择与轮回/马甲状态解析
# ---------------------------------------------------------------------------


def _name_patterns(names_en: list[str]) -> list[re.Pattern[str]]:
    """为每个英文别名构造大小写不敏感、词边界匹配的正则。"""
    return [re.compile(rf"\b{re.escape(name)}\b", re.IGNORECASE) for name in names_en]


def _resolve_round_variant_key(
    round_variants: dict[str, str], chapter: int
) -> str | None:
    """返回命中的键；约定同 ``resolve_round_variant``。"""
    if not round_variants:
        return None
    best_key: str | None = None
    best_start = -(10**12)
    for key in round_variants:
        parts = key.split("-")
        try:
            if len(parts) == 1:
                start = end = int(parts[0])
            elif len(parts) == 2:
                start, end = int(parts[0]), int(parts[1])
            else:
                continue
        except ValueError:
            continue
        if start <= chapter <= end:
            if start > best_start:
                best_start, best_key = start, key
        elif start < chapter and start > best_start:
            best_start, best_key = start, key
    return best_key


def resolve_round_variant(round_variants: dict[str, str], chapter: int) -> str | None:
    """按章节范围从 ``round_variants`` 中解析当前轮回/马甲状态。

    键约定：精确章号（``"41"``）或闭区间（``"41-550"``、``"1864-9999"``）。
    优先取包含 ``chapter`` 的区间中起点最大者；否则取起点 ≤ ``chapter``
    的最大者；无匹配时返回 ``None``（调用方应保留完整字典）。
    """
    key = _resolve_round_variant_key(round_variants, chapter)
    return None if key is None else round_variants[key]


def select_active_characters(
    en_text: str,
    chapter: int,
    cards: list[CharacterVoiceCard],
    max_chars: int = 8,
) -> list[CharacterVoiceCard]:
    """按匹配频次选出本章出场核心角色（截断至 ``max_chars`` 人）。

    频次为各英文别名（大小写不敏感、词边界）在 ``en_text`` 中的出现次数
    之和；频次相同按 ``id`` 字典序保证确定性。返回的卡片其
    ``round_variants`` 已按章节范围收敛为当前轮回/马甲状态
    （例如第 41 轮 vs 第 1864 轮刘众赫、千仁浩马甲）。
    """
    if max_chars <= 0:
        return []
    scored: list[tuple[int, str, CharacterVoiceCard]] = []
    for card in cards:
        patterns = _name_patterns(card.names_en)
        count = sum(len(p.findall(en_text)) for p in patterns)
        if count > 0:
            scored.append((count, card.id, card))
    scored.sort(key=lambda item: (-item[0], item[1]))
    selected: list[CharacterVoiceCard] = []
    for _count, _cid, card in scored[:max_chars]:
        active_key = _resolve_round_variant_key(card.round_variants, chapter)
        if active_key is not None:
            card = card.model_copy(
                update={"round_variants": {active_key: card.round_variants[active_key]}}
            )
        selected.append(card)
    return selected


# ---------------------------------------------------------------------------
# 三层记忆读写
# ---------------------------------------------------------------------------


def chapter_state_path(memory_dir: Path, chapter: int) -> Path:
    """L2 状态文件路径 ``chapters/ch_XXXX.json``。"""
    return Path(memory_dir) / "chapters" / f"ch_{chapter:04d}.json"


def chapter_meta_path(memory_dir: Path, chapter: int) -> Path:
    """增量缓存文件路径 ``chapters/ch_XXXX.meta.json``（3.2 节）。"""
    return Path(memory_dir) / "chapters" / f"ch_{chapter:04d}.meta.json"


def episode_path(memory_dir: Path, episode: str) -> Path:
    """L3 Episode 摘要文件路径 ``episodes/ep_XXX.md``。"""
    return Path(memory_dir) / "episodes" / f"ep_{episode}.md"


def save_chapter_state(state: ChapterState, memory_dir: Path) -> Path:
    """写入 L2 上章状态（同时落盘 L1 末尾记忆，截断至最后 500 字）。"""
    path = chapter_state_path(memory_dir, state.chapter)
    path.parent.mkdir(parents=True, exist_ok=True)
    truncated = state.model_copy(
        update={
            "tail_en": state.tail_en[-TAIL_CHARS:],
            "tail_zh": state.tail_zh[-TAIL_CHARS:],
        }
    )
    path.write_text(
        json.dumps(truncated.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def save_episode_summary(episode: str, summary_md: str, memory_dir: Path) -> Path:
    """写入 L3 所属 Episode Markdown 摘要。"""
    path = episode_path(memory_dir, episode)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(summary_md, encoding="utf-8")
    return path


def load_memory_context(
    chapter: int, memory_dir: Path
) -> tuple[ChapterState | None, str | None]:
    """读取本章翻译所需记忆：L1 上章末尾 500 字 + L2 上章状态 + L3 Episode 摘要。

    返回 ``(上章状态, Episode 摘要)``；任一缺失对应 ``None``。
    L1 记忆随 L2 状态的 ``tail_en``/``tail_zh`` 字段一并返回。
    """
    memory_dir = Path(memory_dir)
    prev = chapter - 1
    if prev < 1:
        return None, None
    state_file = chapter_state_path(memory_dir, prev)
    state: ChapterState | None = None
    if state_file.is_file():
        state = ChapterState.model_validate_json(state_file.read_text(encoding="utf-8"))
    summary: str | None = None
    if state is not None and state.episode:
        ep_file = episode_path(memory_dir, state.episode)
        if ep_file.is_file():
            summary = ep_file.read_text(encoding="utf-8")
    return state, summary


# ---------------------------------------------------------------------------
# 内容寻址增量缓存
# ---------------------------------------------------------------------------


def save_chapter_meta(meta: ChapterMeta, memory_dir: Path) -> Path:
    """写入 ``ch_XXXX.meta.json``。"""
    path = chapter_meta_path(memory_dir, meta.chapter)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(meta.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def load_chapter_meta(memory_dir: Path, chapter: int) -> ChapterMeta | None:
    """读取 ``ch_XXXX.meta.json``；不存在时返回 ``None``。"""
    path = chapter_meta_path(memory_dir, chapter)
    if not path.is_file():
        return None
    return ChapterMeta.model_validate_json(path.read_text(encoding="utf-8"))


def should_skip_chapter(
    meta: ChapterMeta, current_hashes: dict[str, str], force: bool = False
) -> bool:
    """内容寻址重跑判定（3.2 节）。

    仅当 ``source_sha256``、``prev_draft_sha256``、``glossary_hit_sha256``、
    ``style_sha256``、``prompt_version`` 与上次运行完全一致且
    ``meta.qa_errors == 0`` 时跳过；``force=True`` 时无条件重跑。
    术语译名变更或新增 ``forbidden`` 会改变本章命中术语子集的
    ``glossary_hit_sha256``，从而仅使受影响章节失效。
    """
    if force:
        return False
    if meta.qa_errors != 0:
        return False
    for key in SKIP_HASH_KEYS:
        if current_hashes.get(key) != getattr(meta, key):
            return False
    return True
