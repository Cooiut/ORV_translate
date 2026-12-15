"""异步推理调度、Mode B 反锚定、Pass 2 Critic 精校与断点引擎（DESIGN_SPEC.md 4.2⑥）。

核心特性：
1. 固定静态 System Prefix（``system_core.md`` + ``style_rules_core.md``），最大化复用
   ``llama.cpp server`` KV Cache；
2. Mode B 反锚定健康度评分：低质量旧译块自动降级为 Mode C 盲翻；
3. 两阶段串行推理：Pass 1（主生成/二润）→ Pass 2（Critic 独立稀疏补丁）→
   Pass 3（``postprocess_text_block`` 确定性排版）→ Pass 4（QA 触发定点自修）；
4. Wire 线协议失配时自动携带精准报错重试（最多 2 次），仍失败则二分拆块降级；
5. Chunk 级原子断点缓存（``.tmp`` + ``os.replace``），单槽串行传递跨块只读衔接窗。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Literal

import httpx
from pydantic import BaseModel, Field

from .config import LLMProfile, PipelineConfig
from .postprocess import postprocess_text_block

__all__ = [
    "WireProtocolError",
    "WireBlock",
    "ChunkInput",
    "CriticPatch",
    "DiscoveredTerm",
    "ChunkResult",
    "ChapterBuildResult",
    "PromptBundle",
    "LlamaClient",
    "TranslationEngine",
    "strip_thinking_and_fences",
    "encode_mode_c_blocks",
    "encode_mode_b_blocks",
    "encode_critic_blocks",
    "parse_wire_response",
    "parse_critic_response",
    "compute_draft_health_score",
]

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```$", re.DOTALL)
_WIRE_LINE_RE = re.compile(r"^\[(?P<id>P\d+)(?:\|[^\]]+)?\]\s*(?P<text>.*)$")
_CRITIC_LINE_RE = re.compile(
    r"^\[(?P<id>P\d+)(?:\|[^\]]+)?\]\s*(?P<rev>.+?)\s*\|\s*(?:原因|Reason)[:：]\s*(?P<reason>.+)$"
)
_TERM_LINE_RE = re.compile(
    r"^(?P<en>.+?)\s*->\s*(?P<zh>[^|]+?)(?:\s*\|\s*(?P<cat>.+))?$"
)
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


class WireProtocolError(RuntimeError):
    """线协议解析或完整性校验失败。"""

    def __init__(
        self,
        message: str,
        *,
        missing_ids: list[str] | None = None,
        empty_ids: list[str] | None = None,
        raw_preview: str = "",
    ) -> None:
        super().__init__(message)
        self.missing_ids = missing_ids or []
        self.empty_ids = empty_ids or []
        self.raw_preview = raw_preview


class WireBlock(BaseModel):
    """待翻译/精校的最小块级传输单元。"""

    id: str
    kind: str = "narration"
    en: str
    old_zh: str = ""


class ChunkInput(BaseModel):
    """单个场景切块的完整上下文载荷。"""

    chunk_id: int
    chapter: int
    episode_title: str = ""
    scene_type: str = "banter_monologue"
    blocks: list[WireBlock]
    overlap_en: list[str] = Field(default_factory=list)
    overlap_zh: list[str] = Field(default_factory=list)
    glossary_text: str = ""
    character_cards_text: str = ""
    exemplars_text: str = ""
    memory_text: str = ""


class CriticPatch(BaseModel):
    """Pass 2 Critic 输出的单段稀疏修改补丁。"""

    block_id: str
    revised_text: str
    reason: str


class DiscoveredTerm(BaseModel):
    """模型在 [TERMS] 附录中主动上报的未收录新专名。"""

    en: str
    zh: str
    category: str = "misc"


class ChunkResult(BaseModel):
    """单块经过 Pass 1–4 后的完整执行结果（支持断点落盘）。"""

    chunk_id: int
    effective_mode: Literal["B", "C"]
    draft_health_score: float | None = None
    pass1_map: dict[str, str]
    critic_patches: list[CriticPatch] = Field(default_factory=list)
    final_map: dict[str, str]
    discovered_terms: list[DiscoveredTerm] = Field(default_factory=list)
    repair_attempts: int = 0
    used_binary_split: bool = False


class ChapterBuildResult(BaseModel):
    """整章串行构建汇总结果。"""

    chapter: int
    requested_mode: Literal["B", "C"]
    chunks: list[ChunkResult]
    translated_map: dict[str, str]
    discovered_terms: list[DiscoveredTerm] = Field(default_factory=list)
    fallback_chunks: list[int] = Field(default_factory=list)
    total_critic_patches: int = 0


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def strip_thinking_and_fences(raw_text: str) -> str:
    """剥离模型输出中的 <think>...</think> 思考块与外层 Markdown 代码围栏。"""
    text = _THINK_BLOCK_RE.sub("", raw_text).strip()
    m = _CODE_FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
    return text


def encode_mode_c_blocks(blocks: list[WireBlock]) -> str:
    """编码 Mode C（盲翻）待译英文块列表。"""
    lines: list[str] = []
    for b in blocks:
        en_clean = b.en.replace("\n", " ").strip()
        lines.append(f"[{b.id}|{b.kind}] {en_clean}")
    return "\n".join(lines)


def encode_mode_b_blocks(blocks: list[WireBlock]) -> str:
    """编码 Mode B（反锚定二润）英文真值 + 旧初翻对照块列表。"""
    parts: list[str] = []
    for b in blocks:
        en_clean = b.en.replace("\n", " ").strip()
        old_clean = b.old_zh.replace("\n", " ").strip() or "（缺失）"
        parts.append(f"[{b.id}|{b.kind}]\nEN: {en_clean}\nOLD_ZH: {old_clean}")
    return "\n\n".join(parts)


def encode_critic_blocks(
    blocks: list[WireBlock], candidate_map: dict[str, str]
) -> str:
    """编码 Pass 2 Critic 审阅对照块列表。"""
    parts: list[str] = []
    for b in blocks:
        en_clean = b.en.replace("\n", " ").strip()
        cand_clean = candidate_map.get(b.id, "").replace("\n", " ").strip()
        parts.append(
            f"[{b.id}|{b.kind}]\nEN: {en_clean}\nCANDIDATE_ZH: {cand_clean}"
        )
    return "\n\n".join(parts)


def parse_wire_response(
    raw_text: str, expected_ids: list[str]
) -> tuple[dict[str, str], list[DiscoveredTerm]]:
    """解析模型输出的 [Pxx] 线协议与可选 [TERMS] 附录并做严格完整性校验。"""
    cleaned = strip_thinking_and_fences(raw_text)
    lines = cleaned.splitlines()

    body_lines: list[str] = []
    term_lines: list[str] = []
    in_terms = False
    for line in lines:
        if line.strip() == "[TERMS]":
            in_terms = True
            continue
        if in_terms:
            term_lines.append(line)
        else:
            body_lines.append(line)

    parsed: dict[str, str] = {}
    expected_set = set(expected_ids)
    last_id: str | None = None

    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            continue
        m = _WIRE_LINE_RE.match(stripped)
        if m:
            bid = m.group("id")
            text = m.group("text").strip()
            if bid in expected_set:
                parsed[bid] = text
                last_id = bid
            else:
                last_id = None
        elif last_id is not None:
            parsed[last_id] = (
                f"{parsed[last_id]} {stripped}".strip()
                if parsed[last_id]
                else stripped
            )

    missing_ids = [bid for bid in expected_ids if bid not in parsed]
    empty_ids = [bid for bid in expected_ids if bid in parsed and not parsed[bid].strip()]

    if missing_ids or empty_ids:
        raise WireProtocolError(
            f"Wire 解析不完整: missing={missing_ids}, empty={empty_ids}",
            missing_ids=missing_ids,
            empty_ids=empty_ids,
            raw_preview=cleaned[:400],
        )

    terms: list[DiscoveredTerm] = []
    for tline in term_lines:
        s = tline.strip().lstrip("-*•").strip()
        if not s:
            continue
        tm = _TERM_LINE_RE.match(s)
        if tm:
            terms.append(
                DiscoveredTerm(
                    en=tm.group("en").strip(),
                    zh=tm.group("zh").strip(),
                    category=(tm.group("cat") or "misc").strip(),
                )
            )

    return parsed, terms


def parse_critic_response(
    raw_text: str, valid_ids: set[str]
) -> list[CriticPatch]:
    """解析 Pass 2 Critic 的稀疏修改补丁，若为 NO_CHANGE 则返回空列表。"""
    cleaned = strip_thinking_and_fences(raw_text)
    if not cleaned or cleaned.strip().upper() == "NO_CHANGE":
        return []

    patches: list[CriticPatch] = []
    for line in cleaned.splitlines():
        s = line.strip()
        if not s or s.upper() == "NO_CHANGE":
            continue
        m = _CRITIC_LINE_RE.match(s)
        if m and m.group("id") in valid_ids:
            patches.append(
                CriticPatch(
                    block_id=m.group("id"),
                    revised_text=m.group("rev").strip(),
                    reason=m.group("reason").strip(),
                )
            )
            continue
        # 兜底：若模型写了 `[P07] 改写正文 | 说明` 但漏写 `原因:` 前缀
        wm = _WIRE_LINE_RE.match(s)
        if wm and wm.group("id") in valid_ids and "|" in wm.group("text"):
            rev, _, reason = wm.group("text").rpartition("|")
            if rev.strip():
                patches.append(
                    CriticPatch(
                        block_id=wm.group("id"),
                        revised_text=rev.strip(),
                        reason=reason.strip() or "Critic 润色",
                    )
                )
    return patches


def compute_draft_health_score(
    blocks: list[WireBlock], en_whitelist: set[str] | None = None
) -> float:
    """评估 Mode B 旧初翻草稿的健康度（0.0–1.0），过低则触发反锚定降级为 Mode C。"""
    if not blocks:
        return 0.0

    whitelist = {w.lower() for w in (en_whitelist or {"Coin", "ORV", "Steam", "NEP", "BE", "DF", "SS"})}
    scores: list[float] = []

    for b in blocks:
        draft = b.old_zh.strip()
        if not draft:
            scores.append(0.0)
            continue

        block_score = 1.0
        # 1. 严重英文残留：连续 >= 3 个非白名单英文单词
        words = _LATIN_WORD_RE.findall(draft)
        non_wl_run = 0
        max_run = 0
        for w in words:
            if w.lower() in whitelist:
                non_wl_run = 0
            else:
                non_wl_run += 1
                max_run = max(max_run, non_wl_run)
        if max_run >= 3:
            block_score -= 0.55

        # 2. 极端长度比异常（排除短句叹词）
        en_words = len(_LATIN_WORD_RE.findall(b.en))
        zh_chars = len(_CJK_CHAR_RE.findall(draft))
        if en_words >= 4:
            ratio = zh_chars / en_words
            if ratio < 0.6 or ratio > 4.5:
                block_score -= 0.45

        # 3. 半角 ASCII 双引号混沌
        if draft.count('"') >= 2:
            block_score -= 0.25

        scores.append(max(0.0, block_score))

    return round(sum(scores) / len(scores), 4)


class PromptBundle:
    """加载并渲染静态 KV 前缀与各 Pass 动态用户提示词。"""

    def __init__(
        self,
        *,
        style_rules_core: str,
        system_core_tpl: str,
        mode_c_tpl: str,
        mode_b_tpl: str,
        critic_tpl: str,
    ) -> None:
        self.style_rules_core = style_rules_core
        self.static_system_prompt = system_core_tpl.replace(
            "{{STYLE_RULES_CORE}}", style_rules_core
        )
        self.mode_c_tpl = mode_c_tpl
        self.mode_b_tpl = mode_b_tpl
        self.critic_tpl = critic_tpl

    @classmethod
    def from_config(cls, cfg: PipelineConfig) -> "PromptBundle":
        prompts_dir = cfg.paths.prompts_dir
        data_dir = cfg.paths.data_dir
        return cls(
            style_rules_core=(data_dir / "style_rules_core.md").read_text(encoding="utf-8"),
            system_core_tpl=(prompts_dir / "system_core.md").read_text(encoding="utf-8"),
            mode_c_tpl=(prompts_dir / "pass1_mode_c.md").read_text(encoding="utf-8"),
            mode_b_tpl=(prompts_dir / "pass1_mode_b.md").read_text(encoding="utf-8"),
            critic_tpl=(prompts_dir / "pass2_critic.md").read_text(encoding="utf-8"),
        )

    @staticmethod
    def _format_overlap(chunk: ChunkInput) -> str:
        if not chunk.overlap_zh:
            return "（本章首段，无上文窗口）"
        lines: list[str] = []
        for idx, zh in enumerate(chunk.overlap_zh, 1):
            en = chunk.overlap_en[idx - 1] if idx - 1 < len(chunk.overlap_en) else ""
            if en:
                lines.append(f"[上文-{idx}] EN: {en}\n[上文-{idx}] ZH: {zh}")
            else:
                lines.append(f"[上文-{idx}] ZH: {zh}")
        return "\n".join(lines)

    @staticmethod
    def _format_meta(chunk: ChunkInput) -> str:
        ep = chunk.episode_title or "未知话名"
        return f"第 {chunk.chapter} 章 | {ep} | 切块 #{chunk.chunk_id} | 主场景: {chunk.scene_type}"

    @staticmethod
    def _fill(tpl: str, mapping: dict[str, str]) -> str:
        out = tpl
        for k, v in mapping.items():
            out = out.replace(k, v)
        return out

    def render_pass1_mode_c(self, chunk: ChunkInput) -> str:
        return self._fill(
            self.mode_c_tpl,
            {
                "{{CHAPTER_META}}": self._format_meta(chunk),
                "{{GLOSSARY_BLOCK}}": chunk.glossary_text or "（本块无特殊命中术语）",
                "{{CHARACTER_CARDS}}": chunk.character_cards_text or "（按通用叙事基线处理）",
                "{{EXEMPLARS_BLOCK}}": chunk.exemplars_text or "（无额外范例）",
                "{{MEMORY_BLOCK}}": chunk.memory_text or "（无跨章记忆）",
                "{{OVERLAP_BLOCK}}": self._format_overlap(chunk),
                "{{SOURCE_WIRE_BLOCKS}}": encode_mode_c_blocks(chunk.blocks),
            },
        )

    def render_pass1_mode_b(self, chunk: ChunkInput) -> str:
        return self._fill(
            self.mode_b_tpl,
            {
                "{{CHAPTER_META}}": self._format_meta(chunk),
                "{{GLOSSARY_BLOCK}}": chunk.glossary_text or "（本块无特殊命中术语）",
                "{{CHARACTER_CARDS}}": chunk.character_cards_text or "（按通用叙事基线处理）",
                "{{EXEMPLARS_BLOCK}}": chunk.exemplars_text or "（无额外范例）",
                "{{MEMORY_BLOCK}}": chunk.memory_text or "（无跨章记忆）",
                "{{OVERLAP_BLOCK}}": self._format_overlap(chunk),
                "{{PAIRED_EN_AND_DRAFT_BLOCKS}}": encode_mode_b_blocks(chunk.blocks),
            },
        )

    def render_pass2_critic(
        self, chunk: ChunkInput, candidate_map: dict[str, str]
    ) -> str:
        return self._fill(
            self.critic_tpl,
            {
                "{{STYLE_RULES_CORE}}": self.style_rules_core,
                "{{GLOSSARY_BLOCK}}": chunk.glossary_text or "（本块无特殊命中术语）",
                "{{CHARACTER_CARDS}}": chunk.character_cards_text or "（无特定角色卡）",
                "{{OVERLAP_BLOCK}}": self._format_overlap(chunk),
                "{{PAIRED_EN_AND_PASS1_BLOCKS}}": encode_critic_blocks(
                    chunk.blocks, candidate_map
                ),
            },
        )


class LlamaClient:
    """OpenAI 兼容异步客户端，对接本地 llama.cpp server。"""

    def __init__(
        self,
        config: PipelineConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay_sec: float = 0.5,
    ) -> None:
        self.config = config
        self.retry_delay_sec = retry_delay_sec
        headers = {"Authorization": f"Bearer {config.llm.api_key}"}
        self._client = httpx.AsyncClient(
            base_url=config.llm.base_url.rstrip("/"),
            headers=headers,
            timeout=float(config.llm.timeout_sec),
            transport=transport,
        )

    async def __aenter__(self) -> "LlamaClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self, system_prompt: str, user_prompt: str, profile: LLMProfile
    ) -> str:
        """向 /chat/completions 发送单次请求，自动重试瞬时传输/5xx 错误。"""
        payload: dict[str, Any] = {
            "model": self.config.llm.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": profile.temperature,
            "top_p": profile.top_p,
            "max_tokens": profile.max_tokens,
            "min_p": profile.min_p,
            "repeat_penalty": profile.repeat_penalty,
            "cache_prompt": self.config.llm.cache_prompt,
            "chat_template_kwargs": {"enable_thinking": profile.enable_thinking},
        }

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._client.post("/chat/completions", json=payload)
                if resp.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"Server error {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                data = resp.json()
                return str(data["choices"][0]["message"]["content"])
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt < 2 and self.retry_delay_sec > 0:
                    await asyncio.sleep(self.retry_delay_sec * (attempt + 1))
                elif attempt >= 2:
                    break
        assert last_exc is not None
        raise last_exc


class TranslationEngine:
    """四阶段单槽异步翻译与精校调度引擎。"""

    def __init__(
        self,
        config: PipelineConfig,
        client: LlamaClient,
        prompts: PromptBundle | None = None,
        qa_validator: Callable[[dict[str, str], ChunkInput], list[str]] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.prompts = prompts or PromptBundle.from_config(config)
        self.qa_validator = qa_validator

    async def _run_pass1_single(
        self,
        chunk: ChunkInput,
        mode: Literal["B", "C"],
        extra_error_note: str = "",
    ) -> tuple[dict[str, str], list[DiscoveredTerm]]:
        user_prompt = (
            self.prompts.render_pass1_mode_b(chunk)
            if mode == "B"
            else self.prompts.render_pass1_mode_c(chunk)
        )
        if extra_error_note:
            user_prompt = (
                f"{user_prompt}\n\n## 上次输出格式校验失败（请严格修正）\n{extra_error_note}"
            )
        raw = await self.client.chat(
            self.prompts.static_system_prompt,
            user_prompt,
            self.config.llm.pass1,
        )
        expected_ids = [b.id for b in chunk.blocks]
        return parse_wire_response(raw, expected_ids)

    async def _run_pass1_with_fallback(
        self, chunk: ChunkInput, mode: Literal["B", "C"]
    ) -> tuple[dict[str, str], list[DiscoveredTerm], bool]:
        note = ""
        last_err: WireProtocolError | None = None
        for _ in range(3):
            try:
                out_map, terms = await self._run_pass1_single(chunk, mode, note)
                return out_map, terms, False
            except WireProtocolError as exc:
                last_err = exc
                note = (
                    f"缺失编号: {exc.missing_ids}；空译文编号: {exc.empty_ids}。"
                    f"请严格按 1 对 1 输出全部 {[b.id for b in chunk.blocks]}！"
                )

        if len(chunk.blocks) <= 1:
            assert last_err is not None
            raise last_err

        # 连续 3 次线协议失败：二分拆块降级
        mid = len(chunk.blocks) // 2
        left_chunk = chunk.model_copy(update={"blocks": chunk.blocks[:mid]})
        right_chunk = chunk.model_copy(update={"blocks": chunk.blocks[mid:]})

        left_map, left_terms, _ = await self._run_pass1_with_fallback(left_chunk, mode)
        right_overlap_zh = [left_map[b.id] for b in left_chunk.blocks[-self.config.chunking.overlap_blocks :]]
        right_overlap_en = [b.en for b in left_chunk.blocks[-self.config.chunking.overlap_blocks :]]
        if right_overlap_zh:
            right_chunk = right_chunk.model_copy(
                update={"overlap_en": right_overlap_en, "overlap_zh": right_overlap_zh}
            )
        right_map, right_terms, _ = await self._run_pass1_with_fallback(right_chunk, mode)

        merged_map = {**left_map, **right_map}
        merged_terms = [*left_terms, *right_terms]
        return merged_map, merged_terms, True

    async def _run_qa_repair(
        self,
        chunk: ChunkInput,
        current_map: dict[str, str],
        errors: list[str],
    ) -> dict[str, str]:
        repair_prompt = (
            f"{self.prompts.render_pass1_mode_c(chunk)}\n\n"
            "## 当前译文存在以下 QA 阻断错误，请按 1 对 1 编号输出修正后的全部块\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\n\n## 当前待修正译文\n"
            + "\n".join(f"[{b.id}] {current_map.get(b.id, '')}" for b in chunk.blocks)
        )
        raw = await self.client.chat(
            self.prompts.static_system_prompt,
            repair_prompt,
            self.config.llm.pass1,
        )
        repaired, _ = parse_wire_response(raw, [b.id for b in chunk.blocks])
        return repaired

    def _apply_postprocess(
        self, blocks: list[WireBlock], text_map: dict[str, str]
    ) -> dict[str, str]:
        return {
            b.id: postprocess_text_block(
                text_map[b.id],
                self.config.punctuation_policy,
                block_kind=b.kind,
            )
            for b in blocks
        }

    async def translate_chunk(
        self,
        chunk: ChunkInput,
        requested_mode: Literal["B", "C"],
        checkpoint_dir: Path | None = None,
    ) -> ChunkResult:
        """执行单块四阶段流水线，支持原子断点读取与落盘。"""
        ckpt_path = (
            checkpoint_dir / f"chunk_{chunk.chunk_id:03d}.json"
            if checkpoint_dir is not None
            else None
        )
        if ckpt_path is not None and ckpt_path.exists():
            return ChunkResult.model_validate_json(ckpt_path.read_text(encoding="utf-8"))

        health_score: float | None = None
        effective_mode: Literal["B", "C"] = requested_mode
        if requested_mode == "B":
            health_score = compute_draft_health_score(
                chunk.blocks, set(self.config.qa.en_whitelist)
            )
            if health_score < self.config.mode_b.anti_anchor_health_threshold:
                effective_mode = "C"

        # Pass 1
        pass1_map, discovered_terms, used_split = await self._run_pass1_with_fallback(
            chunk, effective_mode
        )
        working_map = dict(pass1_map)

        # Pass 2: Critic
        critic_patches: list[CriticPatch] = []
        if self.config.mode_b.enable_critic:
            critic_user = self.prompts.render_pass2_critic(chunk, working_map)
            critic_raw = await self.client.chat(
                "你是严格遵循稀疏补丁协议的《全知读者视角》终审精校官。",
                critic_user,
                self.config.llm.critic,
            )
            critic_patches = parse_critic_response(
                critic_raw, {b.id for b in chunk.blocks}
            )
            for patch in critic_patches:
                working_map[patch.block_id] = patch.revised_text

        # Pass 3: 确定性排版后处理
        final_map = self._apply_postprocess(chunk.blocks, working_map)

        # Pass 4: QA 触发定点自修
        repair_attempts = 0
        if self.qa_validator is not None:
            for _ in range(self.config.mode_b.max_repair_retries):
                errors = self.qa_validator(final_map, chunk)
                if not errors:
                    break
                repair_attempts += 1
                try:
                    repaired = await self._run_qa_repair(chunk, final_map, errors)
                    final_map = self._apply_postprocess(chunk.blocks, repaired)
                except WireProtocolError:
                    break

        result = ChunkResult(
            chunk_id=chunk.chunk_id,
            effective_mode=effective_mode,
            draft_health_score=health_score,
            pass1_map=pass1_map,
            critic_patches=critic_patches,
            final_map=final_map,
            discovered_terms=discovered_terms,
            repair_attempts=repair_attempts,
            used_binary_split=used_split,
        )
        if ckpt_path is not None:
            _atomic_write_text(ckpt_path, result.model_dump_json(indent=2))
        return result

    async def translate_chapter(
        self,
        chunks: list[ChunkInput],
        requested_mode: Literal["B", "C"],
        build_dir: Path | None = None,
    ) -> ChapterBuildResult:
        """单槽严格串行处理整章全部切块，并自动向下一块传递只读上文窗口。"""
        if not chunks:
            raise ValueError("chunks 不能为空")

        chapter_num = chunks[0].chapter
        ckpt_dir = (
            build_dir / f"ch_{chapter_num:04d}" if build_dir is not None else None
        )
        overlap_n = self.config.chunking.overlap_blocks

        results: list[ChunkResult] = []
        translated_map: dict[str, str] = {}
        all_terms: list[DiscoveredTerm] = []
        seen_term_keys: set[str] = set()
        fallback_chunks: list[int] = []
        total_patches = 0

        prev_overlap_en: list[str] = []
        prev_overlap_zh: list[str] = []

        for chunk in chunks:
            active_chunk = chunk
            if not chunk.overlap_zh and prev_overlap_zh and overlap_n > 0:
                active_chunk = chunk.model_copy(
                    update={
                        "overlap_en": prev_overlap_en,
                        "overlap_zh": prev_overlap_zh,
                    }
                )

            res = await self.translate_chunk(
                active_chunk, requested_mode, checkpoint_dir=ckpt_dir
            )
            results.append(res)
            translated_map.update(res.final_map)
            total_patches += len(res.critic_patches)
            if requested_mode == "B" and res.effective_mode == "C":
                fallback_chunks.append(res.chunk_id)

            for t in res.discovered_terms:
                key = t.en.lower()
                if key not in seen_term_keys:
                    seen_term_keys.add(key)
                    all_terms.append(t)

            if overlap_n > 0:
                tail_blocks = active_chunk.blocks[-overlap_n:]
                prev_overlap_en = [b.en for b in tail_blocks]
                prev_overlap_zh = [res.final_map[b.id] for b in tail_blocks]

        if ckpt_dir is not None:
            _atomic_write_text(
                ckpt_dir / "pass1_chunks.json",
                json.dumps(
                    [r.model_dump() for r in results], ensure_ascii=False, indent=2
                ),
            )
            all_patches = [
                {"chunk_id": r.chunk_id, **p.model_dump()}
                for r in results
                for p in r.critic_patches
            ]
            _atomic_write_text(
                ckpt_dir / "critic_patches.json",
                json.dumps(all_patches, ensure_ascii=False, indent=2),
            )

        return ChapterBuildResult(
            chapter=chapter_num,
            requested_mode=requested_mode,
            chunks=results,
            translated_map=translated_map,
            discovered_terms=all_terms,
            fallback_chunks=fallback_chunks,
            total_critic_patches=total_patches,
        )
