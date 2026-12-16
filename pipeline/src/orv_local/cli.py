"""统一 CLI 胶水层（DESIGN_SPEC.md 第 3 节、4.2⑨ 节；工单 T8）。

子命令总览（对应四级隔离构建 Stage 0–3）：

* ``orv init``             Stage 0：构建 ``glossary.json`` / ``glossary_audit.md`` 并初始化目录骨架
* ``orv mine``             Stage 0：挖掘 proof 标签精校范例与官方本传台词锚点（依赖 Tier A ``corpus_miner``）
* ``orv migrate-punct``    存量精校章无损标点对齐（纯确定性，不调用 LLM）
* ``orv eval``             黄金 5 章模型/量化对比评测（依赖 Tier A ``engine``）
* ``orv run``              Stage 1/2：单槽构建流水线 Mode B/C（依赖 Tier A ``engine``）
* ``orv qa``               重跑 12 项 QA 与全书汇总报告
* ``orv terms list|apply`` 查看与审批 ``term_candidates.md`` 回写双词表
* ``orv promote``          Stage 3：门禁晋升 ``staging/`` 至 ``orv_sequel/OEBPS/`` 并运行 ``script/validator.py``

路径约定：``work/staging`` 与 ``work/meta`` 按规范使用补零 ``ch_XXXX`` 文件名；
``orv_sequel/OEBPS`` 沿用仓库既有不补零 ``ch_XXX.xhtml`` 命名。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import inspect
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from lxml import etree
from rich.console import Console
from rich.table import Table

from .character_state import (
    ChapterMeta,
    ChapterState,
    CharacterVoiceCard,
    load_memory_context,
    save_chapter_state,
    select_active_characters,
    should_skip_chapter,
)
from .config import PipelineConfig, load_config
from .corpus_miner import ProofExample, select_exemplars_for_scene
from .diff_review import ChapterReview, ReviewBlock, default_diff_path, write_diff_review
from .glossary import (
    GlossaryEntry,
    GlossaryMatcher,
    apply_approved_candidates,
    build_glossary,
    compute_hit_glossary_hash,
)
from .postprocess import postprocess_xhtml
from .qa import (
    check_e2_strict_terms,
    check_e3_hard_forbidden,
    check_e4_english_residual,
    check_e5_length_ratio,
    check_e6_bracket_balance,
    run_chapter_qa,
    write_qa_report_json,
    write_qa_summary_md,
)
from .source_codec import BlockItem, ChapterIR, chunk_ir, parse_chapter_ir, render_xhtml

__all__ = ["app", "parse_chapter_range"]

#: ``pipeline/`` 根目录（本文件位于 ``pipeline/src/orv_local/cli.py``）
PIPELINE_DIR = Path(__file__).resolve().parents[2]

#: Prompt 版本（写入 ``ChapterMeta.prompt_version``，参与增量缓存失效判定）
PROMPT_VERSION = "v2.0"

#: 黄金 5 章基准集（DESIGN_SPEC.md §6.2：系统面板/喜剧吐槽/高密战斗/记忆嵌套）
GOLDEN_CHAPTERS: tuple[int, ...] = (553, 556, 585, 589, 590)

app = typer.Typer(
    help="ORV 外传本地翻译与分级精校工具链（llama.cpp + qwen4）",
    no_args_is_help=True,
)
console = Console()

# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _default_config_path() -> Path:
    """默认配置：``pipeline/config.yaml`` 优先，缺失时回退 ``config.example.yaml``。"""
    local = PIPELINE_DIR / "config.yaml"
    return local if local.is_file() else PIPELINE_DIR / "config.example.yaml"


def _load(cfg: Optional[Path]) -> PipelineConfig:
    return load_config(Path(cfg) if cfg is not None else _default_config_path())


def parse_chapter_range(spec: str) -> list[int]:
    """解析章节区间表达式：``591``、``591-610``、``553,585,591-600``。

    返回去重后的章节号列表（保持首次出现顺序）。非法输入抛 ``ValueError``。
    """
    chapters: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"非法章节区间: {spec!r}（存在空段）")
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError as exc:
                raise ValueError(f"非法章节区间: {part!r}") from exc
            if lo > hi:
                raise ValueError(f"非法章节区间: {part!r}（起点大于终点）")
            chapters.extend(range(lo, hi + 1))
        else:
            try:
                chapters.append(int(part))
            except ValueError as exc:
                raise ValueError(f"非法章节号: {part!r}") from exc
    if not chapters:
        raise ValueError(f"非法章节区间: {spec!r}")
    for c in chapters:
        if c < 1:
            raise ValueError(f"非法章节号: {c}（必须 >= 1）")
    seen: set[int] = set()
    ordered: list[int] = []
    for c in chapters:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


def _chapters(spec: str) -> list[int]:
    """命令入口包装：把 ``ValueError`` 转为干净的 CLI 参数错误。"""
    try:
        return parse_chapter_range(spec)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--chapters") from exc


def _atomic_write(path: Path, content: str) -> None:
    """``.tmp`` + ``os.replace`` 原子写入（Stage 2 门禁语义）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _repo_root(cfg: PipelineConfig) -> Path:
    """仓库根：``eng_dir`` 为 ``<repo>/orv_sequel_eng/OEBPS``。"""
    return cfg.paths.eng_dir.parent.parent


def _ensure_dirs(cfg: PipelineConfig) -> None:
    """初始化四级构建目录骨架（幂等）。"""
    for d in (
        cfg.paths.data_dir / "memory" / "chapters",
        cfg.paths.data_dir / "memory" / "episodes",
        cfg.paths.build_dir,
        cfg.paths.staging_dir,
        cfg.paths.meta_dir,
        cfg.paths.reports_dir / "diff",
    ):
        d.mkdir(parents=True, exist_ok=True)


def _load_glossary(cfg: PipelineConfig) -> tuple[list[GlossaryEntry], GlossaryMatcher]:
    """从 ``data/glossary.json`` 加载词条；缺失时返回空词表。"""
    json_path = cfg.paths.data_dir / "glossary.json"
    entries: list[GlossaryEntry] = []
    if json_path.is_file():
        entries = [
            GlossaryEntry.model_validate(d)
            for d in json.loads(json_path.read_text(encoding="utf-8"))
        ]
    return entries, GlossaryMatcher(entries)


# ---------------------------------------------------------------------------
# 旧译提取与对齐（Mode B 反锚定 / qa 命令共用）
# ---------------------------------------------------------------------------

_ZH_TEXT_TAGS = frozenset({"p", "h2", "h3", "aside", "a"})


def _extract_zh_blocks(xhtml: str) -> list[str]:
    """按文档顺序提取中文 XHTML 的可译文本块（与 ``source_codec`` 块序同构）。

    ``<aside>`` 整体取文本（不再深入其内部 ``<p>``），容器标签递归下钻。
    """
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xhtml.encode("utf-8"), parser)
    if root is None:
        return []
    body = root.find("{http://www.w3.org/1999/xhtml}body")
    if body is None:
        body = root.find("body")
    if body is None:
        return []
    out: list[str] = []

    def local(el) -> str:
        tag = el.tag
        if isinstance(tag, str) and tag.startswith("{"):
            return tag.split("}", 1)[1]
        return str(tag)

    def walk(el) -> None:
        for child in el:
            name = local(child)
            if name == "aside":
                out.append("".join(child.itertext()).strip())
            elif name in _ZH_TEXT_TAGS:
                out.append("".join(child.itertext()).strip())
            else:
                walk(child)

    walk(body)
    return out


def _align_zh(ir, zh_blocks: list[str]) -> dict[str, str]:
    """把提取的旧译块按位置对齐到 IR 可译块；数量不齐时取前缀对齐。"""
    translatable = [b for b in ir.blocks if b.translatable]
    n = min(len(translatable), len(zh_blocks))
    return {translatable[i].id: zh_blocks[i] for i in range(n)}


# ---------------------------------------------------------------------------
# Prompt 动态Suffix 组装（术语/声纹卡/范例/记忆）
# ---------------------------------------------------------------------------


def _format_glossary(hits: list[GlossaryEntry]) -> str:
    lines: list[str] = []
    for e in hits:
        fb = "; ".join(f"{r.term}({r.scope})" for r in e.forbidden)
        lines.append(f"{e.en} -> {e.zh}" + (f"  [禁用: {fb}]" if fb else ""))
    return "\n".join(lines)


def _load_character_cards(cfg: PipelineConfig) -> list[CharacterVoiceCard]:
    """加载 ``data/characters.json`` 声纹卡；缺失或损坏时返回空列表。"""
    path = cfg.paths.data_dir / "characters.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        cards = raw.get("characters", raw) if isinstance(raw, dict) else raw
        return [CharacterVoiceCard.model_validate(c) for c in cards]
    except (ValueError, OSError):
        return []


def _format_cards(cards: list[CharacterVoiceCard]) -> str:
    lines: list[str] = []
    for c in cards:
        parts = [f"### {c.zh}（{'/'.join(c.names_en[:4])}）"]
        if c.round_variants:
            variants = "; ".join(f"{k}: {v}" for k, v in c.round_variants.items())
            parts.append(f"- 当前状态: {variants}")
        if c.persona_rules:
            parts.append("- 声纹准则: " + "；".join(c.persona_rules))
        if c.address_matrix:
            addr = "；".join(f"{k}->{v}" for k, v in c.address_matrix.items())
            parts.append(f"- 称呼矩阵: {addr}")
        if c.voice_samples:
            parts.append("- 台词标本: " + " / ".join(c.voice_samples[:2]))
        lines.append("\n".join(parts))
    return "\n\n".join(lines)


def _load_proof_exemplars(cfg: PipelineConfig) -> list[ProofExample]:
    """从 ``data/proof_exemplars.json`` 加载场景对照范例池。"""
    path = cfg.paths.data_dir / "proof_exemplars.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.get("exemplars", []) if isinstance(raw, dict) else raw
        return [ProofExample.model_validate(item) for item in items]
    except (ValueError, OSError):
        return []


def _format_exemplars(exemplars: list[ProofExample], scene_type: str, k: int = 4) -> str:
    if not exemplars:
        return ""
    valid_scenes = {
        "system_panel",
        "banter_monologue",
        "combat",
        "constellation_dialogue",
        "memory_playback",
    }
    target_scene = scene_type if scene_type in valid_scenes else "banter_monologue"
    picked = select_exemplars_for_scene(exemplars, target_scene, k=k)  # type: ignore[arg-type]
    return "\n\n".join(
        f"[旧译] {ex.draft_zh}\n[精校] {ex.proof_zh}" for ex in picked
    )


def _format_memory(state, summary: Optional[str]) -> str:
    parts: list[str] = []
    if state is not None:
        if state.tail_zh:
            parts.append(f"[上章末尾] {state.tail_zh}")
        if state.key_events:
            parts.append("[上章关键事件] " + "；".join(state.key_events))
    if summary:
        parts.append(f"[Episode 摘要] {summary}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 引擎挂载（Tier A 依赖；未就绪时给出清晰占位提示）
# ---------------------------------------------------------------------------


def _make_engine(cfg: PipelineConfig):
    """构造 ``TranslationEngine``；``engine``/``prompts`` 缺失时抛清晰错误。"""
    from .engine import LlamaClient, PromptBundle, TranslationEngine

    try:
        prompts = PromptBundle.from_config(cfg)
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Prompt 资产缺失（待 Tier A 接入）: {exc}"
        ) from exc
    return TranslationEngine(cfg, LlamaClient(cfg), prompts=prompts)


def _make_chunk_qa_validator(
    cfg: PipelineConfig,
    matcher: GlossaryMatcher,
):
    """构造挂载到 TranslationEngine.qa_validator 的轻量块级 QA 回调。"""
    entries = matcher.entries
    valid_kinds = {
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
    }

    def _validate(text_map: dict[str, str], chunk) -> list[str]:
        mini_ir = ChapterIR(
            chapter=chunk.chapter,
            head_title="",
            blocks=[
                BlockItem(
                    id=b.id,
                    tag="p",
                    kind=b.kind if b.kind in valid_kinds else "narration",  # type: ignore[arg-type]
                    text=b.en,
                    attrs={},
                    translatable=True,
                )
                for b in chunk.blocks
            ],
            raw_skeleton_meta={},
        )
        issues = [
            *check_e2_strict_terms(mini_ir, text_map, matcher),
            *check_e3_hard_forbidden("\n".join(text_map.values()), entries),
            *check_e4_english_residual(text_map, cfg.qa.en_whitelist),
            *check_e5_length_ratio(mini_ir, text_map, cfg.qa),
            *check_e6_bracket_balance(text_map, cfg.punctuation_policy),
        ]
        return [
            f"[{iss.code}:{iss.block_id or '-'}] {iss.message}"
            for iss in issues
            if iss.level == "ERROR"
        ]

    return _validate


async def _close_engine_client(engine) -> None:
    """统一关闭异步推理客户端连接池，避免事件循环关闭后泄漏。"""
    client = getattr(engine, "client", None)
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        res = aclose()
        if inspect.isawaitable(res):
            await res


def _append_term_candidates(
    candidates_path: Path, chapter: int, terms: list
) -> None:
    """将引擎发现的新专名候选追加至 data/term_candidates.md（去重）。"""
    if not terms:
        return
    candidates_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = (
        candidates_path.read_text(encoding="utf-8").splitlines()
        if candidates_path.is_file()
        else []
    )
    existing_en: set[str] = set()
    for line in existing_lines:
        m = _CAND_DISPLAY_RE.match(line.strip())
        if m:
            existing_en.add(m.group(2).strip().lower())

    new_lines: list[str] = []
    for t in terms:
        key = t.en.strip().lower()
        if not key or key in existing_en:
            continue
        existing_en.add(key)
        new_lines.append(f"- [ ] {t.en} -> {t.zh} (category={t.category}; ch={chapter})")

    if new_lines:
        prefix = "\n".join(existing_lines)
        content = (prefix + "\n" if prefix else "") + "\n".join(new_lines) + "\n"
        _atomic_write(candidates_path, content)


def _build_chunk_inputs(
    cfg: PipelineConfig,
    ir,
    chunks,
    matcher: GlossaryMatcher,
    mode: str,
    old_zh: dict[str, str],
) -> tuple[list, list[CharacterVoiceCard]]:
    """把 ``ChunkPacket`` 列表组装为引擎 ``ChunkInput``（含动态 Suffix）。"""
    from .engine import ChunkInput, WireBlock

    cards = _load_character_cards(cfg)
    full_en = " ".join(b.text for b in ir.blocks)
    active = select_active_characters(full_en, ir.chapter, cards) if cards else []
    cards_text = _format_cards(active)
    exemplars_pool = _load_proof_exemplars(cfg)
    memory_state, memory_summary = load_memory_context(
        ir.chapter, cfg.paths.data_dir / "memory"
    )
    memory_text = _format_memory(memory_state, memory_summary)

    inputs = []
    for cp in chunks:
        blocks = [
            WireBlock(id=b.id, kind=b.kind, en=b.text, old_zh=old_zh.get(b.id, ""))
            for b in cp.blocks
        ]
        hits = matcher.match_text(" ".join(b.text for b in cp.blocks))
        inputs.append(
            ChunkInput(
                chunk_id=cp.chunk_id,
                chapter=cp.chapter,
                episode_title=ir.head_title,
                scene_type=cp.scene_type,
                blocks=blocks,
                overlap_en=cp.overlap_en,
                overlap_zh=cp.overlap_zh,
                glossary_text=_format_glossary(hits),
                character_cards_text=cards_text,
                exemplars_text=_format_exemplars(exemplars_pool, cp.scene_type),
                memory_text=memory_text,
            )
        )
    return inputs, active


# ---------------------------------------------------------------------------
# 子命令：init / mine / migrate-punct / eval
# ---------------------------------------------------------------------------


@app.command()
def init(config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径")):
    """Stage 0：构建术语库基线（glossary.json + glossary_audit.md）并初始化目录。"""
    cfg = _load(config)
    _ensure_dirs(cfg)
    entries = build_glossary(
        cfg.paths.agents_glossary_dir,
        _repo_root(cfg),
        cfg.paths.data_dir / "glossary.json",
        cfg.paths.data_dir / "glossary_audit.md",
    )
    console.print(
        f"[green]init 完成[/]：术语 {len(entries)} 条 → "
        f"{cfg.paths.data_dir / 'glossary.json'}；目录骨架已就绪"
    )


@app.command()
def mine(config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径")):
    """Stage 0：挖掘 proof 标签精校范例与官方本传台词锚点（依赖 Tier A corpus_miner）。"""
    cfg = _load(config)
    _ensure_dirs(cfg)
    try:
        from .corpus_miner import mine_corpus
    except ImportError as exc:  # pragma: no cover - A4 未就绪时的占位检查
        console.print(f"[yellow]mine 未就绪（待 Tier A 接入）: {exc}[/]")
        raise typer.Exit(1) from exc
    stats = mine_corpus(
        repo_root=_repo_root(cfg),
        data_dir=cfg.paths.data_dir,
        epub_glob=cfg.paths.main_story_epub_glob,
        eng_dir=cfg.paths.eng_dir,
        proof_tag=cfg.git.proof_tag,
        chapter_range=(553, 590),
        global_ctrl_f_file_threshold=cfg.git.global_ctrl_f_file_threshold,
    )
    table = Table(title="mine 结果")
    for key, val in stats.items():
        table.add_row(key, str(val))
    console.print(table)


@app.command("migrate-punct")
def migrate_punct(
    chapters: str = typer.Option(..., "--chapters", help="章节区间，如 553-590"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """存量精校章无损标点对齐：仅运行确定性 postprocess，不调用 LLM。"""
    cfg = _load(config)
    _ensure_dirs(cfg)
    chs = _chapters(chapters)
    diff_lines: list[str] = ["# migrate-punct diff 报告", ""]
    changed = 0
    missing = 0
    for ch in chs:
        src = cfg.paths.zh_dir / f"ch_{ch}.xhtml"
        if not src.is_file():
            console.print(f"[yellow]ch_{ch}: 译文源缺失，跳过[/]")
            missing += 1
            continue
        raw = src.read_text(encoding="utf-8")
        out = postprocess_xhtml(raw, cfg.punctuation_policy)
        _atomic_write(cfg.paths.staging_dir / f"ch_{ch:04d}.xhtml", out)

        xml_ok = True
        try:
            etree.fromstring(out.encode("utf-8"))
        except etree.XMLSyntaxError:
            xml_ok = False
        eng_file = cfg.paths.eng_dir / f"ch_{ch}.xhtml"
        src_sha = _sha256_file(eng_file) if eng_file.is_file() else ""
        meta = ChapterMeta(
            chapter=ch,
            mode="migrate",
            source_sha256=src_sha,
            prev_draft_sha256=_sha256_file(src),
            hit_glossary_ids=[],
            glossary_hit_sha256="",
            style_sha256="",
            prompt_version=PROMPT_VERSION,
            model_id="deterministic-postprocess",
            qa_errors=0 if xml_ok else 1,
            qa_warns=0,
        )
        meta_path = cfg.paths.meta_dir / f"ch_{ch:04d}.meta.json"
        _atomic_write(meta_path, meta.model_dump_json(indent=2))

        if out != raw:
            changed += 1
            diff_lines += [
                f"## ch_{ch}",
                "",
                "```diff",
                *difflib.unified_diff(
                    raw.splitlines(),
                    out.splitlines(),
                    fromfile=f"before/ch_{ch}.xhtml",
                    tofile=f"staging/ch_{ch:04d}.xhtml",
                    lineterm="",
                ),
                "```",
                "",
            ]
    report_path = cfg.paths.reports_dir / "migrate_punct_diff.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(diff_lines) + "\n", encoding="utf-8")
    console.print(
        f"[green]migrate-punct 完成[/]：{len(chs)} 章中 {changed} 章有改动，"
        f"{missing} 章缺失；staging → {cfg.paths.staging_dir}；报告 → {report_path}"
    )


@app.command()
def eval(
    model: Optional[str] = typer.Option(None, "--model", help="覆盖配置中的模型 ID"),
    chapters: Optional[str] = typer.Option(None, "--chapters", help="章节区间（默认黄金 5 章）"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """黄金 5 章评测：跑 Mode C 盲翻 + QA 自动打分，输出模型对比表。"""
    cfg = _load(config)
    _ensure_dirs(cfg)
    if model:
        cfg.llm.model = model
    chs = _chapters(chapters) if chapters else list(GOLDEN_CHAPTERS)
    try:
        engine = _make_engine(cfg)
    except (ImportError, RuntimeError) as exc:
        console.print(f"[yellow]eval 未就绪（待 Tier A 接入）: {exc}[/]")
        raise typer.Exit(1) from exc

    _, matcher = _load_glossary(cfg)
    if hasattr(engine, "qa_validator") and getattr(engine, "qa_validator", None) is None:
        engine.qa_validator = _make_chunk_qa_validator(cfg, matcher)

    async def _eval_batch() -> list[tuple[str, str, str, str, str]]:
        rows: list[tuple[str, str, str, str, str]] = []
        try:
            for ch in chs:
                eng_file = cfg.paths.eng_dir / f"ch_{ch}.xhtml"
                if not eng_file.is_file():
                    rows.append((f"ch_{ch}", "-", "-", "-", "英文源缺失"))
                    continue
                t0 = time.perf_counter()
                try:
                    ir = parse_chapter_ir(eng_file, ch, cfg.chunking.br_noise_ratio_threshold)
                    chunks = chunk_ir(
                        ir,
                        cfg.chunking.target_tokens,
                        cfg.chunking.max_tokens,
                        cfg.chunking.overlap_blocks,
                    )
                    inputs, _ = _build_chunk_inputs(cfg, ir, chunks, matcher, "C", {})
                    result = await engine.translate_chapter(inputs, "C")
                    report = run_chapter_qa(
                        ch, ir, result.translated_map, matcher, cfg.qa, cfg.punctuation_policy
                    )
                    rows.append(
                        (
                            f"ch_{ch}",
                            cfg.llm.model,
                            str(report.error_count),
                            str(report.warn_count),
                            f"{time.perf_counter() - t0:.1f}s",
                        )
                    )
                except Exception as exc:  # 单章失败不阻断整批评测
                    rows.append((f"ch_{ch}", cfg.llm.model, "-", "-", f"错误: {exc}"))
        finally:
            await _close_engine_client(engine)
        return rows

    rows = asyncio.run(_eval_batch())

    table = Table(title=f"eval 对比（模型: {cfg.llm.model}）")
    for col in ("章节", "模型", "ERROR", "WARN", "耗时"):
        table.add_column(col)
    for row in rows:
        table.add_row(*row)
    console.print(table)


# ---------------------------------------------------------------------------
# 子命令：run / qa
# ---------------------------------------------------------------------------


async def _run_one_chapter(
    cfg: PipelineConfig,
    engine,
    matcher: GlossaryMatcher,
    ch: int,
    mode: str,
    force: bool,
    style_sha: str,
) -> None:
    """单章 Stage 1/2 流水线：解析 → 切块 → 推理 → 渲染 → QA → staging/meta/diff/记忆。"""
    eng_file = cfg.paths.eng_dir / f"ch_{ch}.xhtml"
    if not eng_file.is_file():
        console.print(f"[yellow]ch_{ch}: 英文源缺失，跳过[/]")
        return
    source_sha = _sha256_file(eng_file)
    draft_file = cfg.paths.zh_dir / f"ch_{ch}.xhtml"
    prev_draft_sha = _sha256_file(draft_file) if draft_file.is_file() else ""

    ir = parse_chapter_ir(eng_file, ch, cfg.chunking.br_noise_ratio_threshold)
    chunks = chunk_ir(
        ir,
        cfg.chunking.target_tokens,
        cfg.chunking.max_tokens,
        cfg.chunking.overlap_blocks,
    )
    old_zh = (
        _align_zh(ir, _extract_zh_blocks(draft_file.read_text(encoding="utf-8")))
        if draft_file.is_file()
        else {}
    )

    hit_entries = matcher.match_text(" ".join(b.text for b in ir.blocks))
    gloss_hash = compute_hit_glossary_hash(hit_entries)
    current_hashes = {
        "source_sha256": source_sha,
        "prev_draft_sha256": prev_draft_sha,
        "glossary_hit_sha256": gloss_hash,
        "style_sha256": style_sha,
        "prompt_version": PROMPT_VERSION,
    }

    meta_path = cfg.paths.meta_dir / f"ch_{ch:04d}.meta.json"
    if meta_path.is_file() and not force:
        old_meta = ChapterMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if should_skip_chapter(old_meta, current_hashes, force=False):
            console.print(f"ch_{ch}: 缓存命中（哈希一致且 qa_errors==0），跳过")
            return

    chunk_inputs, active_cards = _build_chunk_inputs(cfg, ir, chunks, matcher, mode, old_zh)
    result = await engine.translate_chapter(
        chunk_inputs, mode, build_dir=cfg.paths.build_dir
    )

    xhtml = render_xhtml(ir, result.translated_map)
    _atomic_write(cfg.paths.staging_dir / f"ch_{ch:04d}.xhtml", xhtml)

    report = run_chapter_qa(
        ch, ir, result.translated_map, matcher, cfg.qa, cfg.punctuation_policy
    )
    write_qa_report_json(
        report, cfg.paths.build_dir / f"ch_{ch:04d}" / "qa_report.json"
    )

    meta = ChapterMeta(
        chapter=ch,
        mode=mode,
        source_sha256=source_sha,
        prev_draft_sha256=prev_draft_sha,
        hit_glossary_ids=[e.id for e in hit_entries],
        glossary_hit_sha256=gloss_hash,
        style_sha256=style_sha,
        prompt_version=PROMPT_VERSION,
        model_id=cfg.llm.model,
        qa_errors=report.error_count,
        qa_warns=report.warn_count,
        draft_fallback_chunks=result.fallback_chunks,
    )
    _atomic_write(meta_path, meta.model_dump_json(indent=2))

    critic_reasons = {
        p.block_id: p.reason
        for cr in result.chunks
        for p in cr.critic_patches
    }
    review = ChapterReview(
        chapter=ch,
        title=ir.head_title,
        blocks=[
            ReviewBlock(
                block_id=b.id,
                block_kind=b.kind,
                en_text=b.text,
                old_zh=old_zh.get(b.id, ""),
                new_zh=result.translated_map.get(b.id, ""),
                critic_reason=critic_reasons.get(b.id),
            )
            for b in ir.blocks
            if b.translatable
        ],
        qa_report=report,
    )
    write_diff_review(review, default_diff_path(cfg.paths.reports_dir, ch))

    # L1/L2 记忆持久化 + 发现新专名候选写入
    translatable_blocks = [b for b in ir.blocks if b.translatable]
    tail_en = "\n".join(b.text for b in translatable_blocks[-6:])
    tail_zh = "\n".join(result.translated_map.get(b.id, "") for b in translatable_blocks[-6:])
    ep_m = re.search(r"(?:Episode|第)\s*(\d+)", result.translated_map.get("P01", "") or ir.head_title)
    ep_id = ep_m.group(1) if ep_m else str(ch)
    save_chapter_state(
        ChapterState(
            chapter=ch,
            episode=ep_id,
            location="",
            present_chars=[c.zh for c in active_cards],
            active_disguises={},
            key_events=[],
            tail_en=tail_en,
            tail_zh=tail_zh,
        ),
        cfg.paths.data_dir / "memory",
    )
    _append_term_candidates(
        cfg.paths.data_dir / "term_candidates.md", ch, result.discovered_terms
    )

    status = "[green]PASS[/]" if report.passed else "[red]FAIL[/]"
    console.print(
        f"ch_{ch}: 构建完成（mode={mode}，ERROR={report.error_count}，"
        f"WARN={report.warn_count}）{status} → staging"
    )


@app.command()
def run(
    chapters: str = typer.Option(..., "--chapters", help="章节区间，如 591-650"),
    mode: str = typer.Option("B", "--mode", help="B=存量二润（反锚定）/ C=增量新翻"),
    force: bool = typer.Option(False, "--force", help="忽略内容寻址缓存强制重跑"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """Stage 1/2：单槽（-np 1）串行构建流水线。"""
    if mode not in ("B", "C"):
        raise typer.BadParameter("--mode 必须为 B 或 C", param_hint="--mode")
    cfg = _load(config)
    _ensure_dirs(cfg)
    chs = _chapters(chapters)
    _, matcher = _load_glossary(cfg)
    style_path = cfg.paths.data_dir / "style_rules_core.md"
    style_sha = _sha256_file(style_path) if style_path.is_file() else ""
    try:
        engine = _make_engine(cfg)
    except (ImportError, RuntimeError) as exc:
        console.print(f"[yellow]run 未就绪（待 Tier A 接入）: {exc}[/]")
        raise typer.Exit(1) from exc

    if hasattr(engine, "qa_validator") and getattr(engine, "qa_validator", None) is None:
        engine.qa_validator = _make_chunk_qa_validator(cfg, matcher)

    async def _run_batch() -> None:
        try:
            for ch in chs:
                await _run_one_chapter(cfg, engine, matcher, ch, mode, force, style_sha)
        finally:
            await _close_engine_client(engine)

    asyncio.run(_run_batch())


@app.command()
def qa(
    chapters: str = typer.Option(..., "--chapters", help="章节区间"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """重跑 12 项 QA：目标译文优先取 staging/，缺失时回退 orv_sequel/OEBPS/。"""
    cfg = _load(config)
    _ensure_dirs(cfg)
    entries, matcher = _load_glossary(cfg)
    reports = []
    for ch in _chapters(chapters):
        eng_file = cfg.paths.eng_dir / f"ch_{ch}.xhtml"
        if not eng_file.is_file():
            console.print(f"[yellow]ch_{ch}: 英文源缺失，跳过[/]")
            continue
        staged = cfg.paths.staging_dir / f"ch_{ch:04d}.xhtml"
        target = staged if staged.is_file() else cfg.paths.zh_dir / f"ch_{ch}.xhtml"
        if not target.is_file():
            console.print(f"[yellow]ch_{ch}: 无译文（staging/OEBPS 均缺失），跳过[/]")
            continue
        ir = parse_chapter_ir(eng_file, ch, cfg.chunking.br_noise_ratio_threshold)
        tmap = _align_zh(ir, _extract_zh_blocks(target.read_text(encoding="utf-8")))
        report = run_chapter_qa(
            ch, ir, tmap, matcher, cfg.qa, cfg.punctuation_policy
        )
        write_qa_report_json(
            report, cfg.paths.build_dir / f"ch_{ch:04d}" / "qa_report.json"
        )
        reports.append(report)
    if reports:
        write_qa_summary_md(reports, cfg.paths.reports_dir / "qa_summary.md")
    table = Table(title="QA 结果")
    for col in ("章节", "ERROR", "WARN", "状态"):
        table.add_column(col)
    for r in reports:
        table.add_row(
            f"ch_{r.chapter}",
            str(r.error_count),
            str(r.warn_count),
            "PASS" if r.passed else "FAIL",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# 子命令：terms list|apply
# ---------------------------------------------------------------------------

terms_app = typer.Typer(help="查看与审批术语候选词回写", no_args_is_help=True)
app.add_typer(terms_app, name="terms")

_CAND_DISPLAY_RE = re.compile(
    r"^- \[( |x)\]\s*(.+?)\s*->\s*(.+?)\s*(?:\((.+?)\))?\s*$"
)


@terms_app.command("list")
def terms_list(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """查看 ``data/term_candidates.md`` 中的候选词（勾选 ``[x]`` 为已批准）。"""
    cfg = _load(config)
    md = cfg.paths.data_dir / "term_candidates.md"
    if not md.is_file():
        console.print(f"[yellow]候选词文件不存在: {md}[/]")
        return
    table = Table(title="术语候选词")
    for col in ("状态", "英文", "建议译文", "元信息"):
        table.add_column(col)
    n = 0
    for line in md.read_text(encoding="utf-8").splitlines():
        m = _CAND_DISPLAY_RE.match(line.strip())
        if not m:
            continue
        checked, en, zh, meta = m.groups()
        table.add_row("已批准" if checked == "x" else "待审", en, zh, meta or "")
        n += 1
    if n == 0:
        console.print("（无候选词条目）")
    else:
        console.print(table)


@terms_app.command("apply")
def terms_apply(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """把已批准候选词写回 ``glossary.json`` 与 ``.agents/glossary/<category>.md``。"""
    cfg = _load(config)
    entries = apply_approved_candidates(
        cfg.paths.data_dir / "term_candidates.md",
        cfg.paths.data_dir / "glossary.json",
        cfg.paths.agents_glossary_dir,
    )
    console.print(f"[green]terms apply 完成[/]：词表现共 {len(entries)} 条")


# ---------------------------------------------------------------------------
# 子命令：promote
# ---------------------------------------------------------------------------


@app.command()
def promote(
    chapters: str = typer.Option(..., "--chapters", help="章节区间"),
    allow_errors: bool = typer.Option(
        False, "--allow-errors", help="降级标记：qa_errors > 0 时也允许晋升"
    ),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
):
    """Stage 3：门禁晋升 staging/ → orv_sequel/OEBPS/，并运行 script/validator.py。"""
    cfg = _load(config)
    chs = _chapters(chapters)
    promoted: list[int] = []
    for ch in chs:
        staging = cfg.paths.staging_dir / f"ch_{ch:04d}.xhtml"
        meta_path = cfg.paths.meta_dir / f"ch_{ch:04d}.meta.json"
        if not staging.is_file():
            console.print(f"[red]ch_{ch}: staging 文件缺失[/]")
            raise typer.Exit(1)
        if not meta_path.is_file():
            console.print(f"[red]ch_{ch}: meta 缺失，无法核验 qa_errors[/]")
            raise typer.Exit(1)
        meta = ChapterMeta.model_validate_json(meta_path.read_text(encoding="utf-8"))
        if meta.qa_errors != 0 and not allow_errors:
            console.print(
                f"[red]ch_{ch}: qa_errors={meta.qa_errors}，门禁未过"
                f"（--allow-errors 可降级晋升）[/]"
            )
            raise typer.Exit(1)
        dest = cfg.paths.zh_dir / f"ch_{ch}.xhtml"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(staging.read_bytes())
        os.replace(tmp, dest)
        meta.promoted_at = datetime.now(timezone.utc).isoformat()
        meta_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")
        promoted.append(ch)

    proc = subprocess.run(
        [str(cfg.paths.python_executable), str(cfg.paths.validator_script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        console.print(
            f"[red]validator.py 失败（exit {proc.returncode}）[/]\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
        raise typer.Exit(1)
    console.print(
        f"[green]promote 完成[/]：{len(promoted)} 章 → {cfg.paths.zh_dir}；"
        f"validator.py 校验通过"
    )


if __name__ == "__main__":  # 支持 ``python -m orv_local.cli``
    app()
