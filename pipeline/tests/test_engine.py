"""engine.py 单元测试（Step A4-2，全离线 MockTransport）。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from orv_local.config import load_config
from orv_local.engine import (
    ChunkInput,
    LlamaClient,
    PromptBundle,
    TranslationEngine,
    WireBlock,
    WireProtocolError,
    compute_draft_health_score,
    parse_critic_response,
    parse_wire_response,
)

PIPELINE_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = PIPELINE_DIR / "config.example.yaml"


def test_prompt_bundle_loads_real_templates_and_static_prefix() -> None:
    cfg = load_config(EXAMPLE_CONFIG)
    bundle = PromptBundle.from_config(cfg)
    assert "{{STYLE_RULES_CORE}}" not in bundle.static_system_prompt
    assert "［ ］" in bundle.static_system_prompt
    assert "〈 〉" in bundle.static_system_prompt

    chunk = ChunkInput(
        chunk_id=1,
        chapter=591,
        episode_title="Episode 7",
        blocks=[WireBlock(id="P01", kind="narration", en="Test line.", old_zh="测试。")],
    )
    rendered_c = bundle.render_pass1_mode_c(chunk)
    rendered_b = bundle.render_pass1_mode_b(chunk)
    rendered_critic = bundle.render_pass2_critic(chunk, {"P01": "测试。"})
    assert "[P01|narration] Test line." in rendered_c
    assert "OLD_ZH: 测试。" in rendered_b
    assert "CANDIDATE_ZH: 测试。" in rendered_critic


def test_parse_wire_response_strips_think_fences_and_terms() -> None:
    raw = (
        "<think>这里先分析一下语序。</think>\n"
        "```text\n"
        "[P01] 第一句译文。\n"
        "[P02|dialogue] “第二句译文。”\n"
        "[P03] 第三句前半，\n"
        "第三句后半。\n"
        "[TERMS]\n"
        "Phantom Prison -> 幻影监狱 | locations\n"
        "```\n"
    )
    out, terms = parse_wire_response(raw, ["P01", "P02", "P03"])
    assert out["P01"] == "第一句译文。"
    assert out["P02"] == "“第二句译文。”"
    assert out["P03"] == "第三句前半， 第三句后半。"
    assert len(terms) == 1
    assert terms[0].en == "Phantom Prison"
    assert terms[0].zh == "幻影监狱"
    assert terms[0].category == "locations"

    with pytest.raises(WireProtocolError) as exc_info:
        parse_wire_response("[P01] 只有第一句\n[P02]   ", ["P01", "P02", "P03"])
    assert exc_info.value.missing_ids == ["P03"]
    assert exc_info.value.empty_ids == ["P02"]


def test_parse_critic_response_no_change_and_patches() -> None:
    assert parse_critic_response("<think>ok</think>\nNO_CHANGE", {"P01"}) == []

    raw = (
        "[P02] 手上再次狠狠一刺。 | 原因: 删去多余AI加戏\n"
        "[P99] 无效编号 | 原因: 应被过滤\n"
    )
    patches = parse_critic_response(raw, {"P01", "P02"})
    assert len(patches) == 1
    assert patches[0].block_id == "P02"
    assert patches[0].revised_text == "手上再次狠狠一刺。"
    assert "AI" in patches[0].reason


def test_draft_health_score_anti_anchoring() -> None:
    healthy = [
        WireBlock(
            id="P01",
            en="Yoo Joonghyuk slowly drew his Black Heavenly Demon Sword.",
            old_zh="刘众赫缓缓拔出了黑天魔剑。",
        ),
        WireBlock(
            id="P02",
            en="He looked at me without saying a word.",
            old_zh="他一言不发地看着我。",
        ),
    ]
    assert compute_draft_health_score(healthy) >= 0.85

    broken = [
        WireBlock(
            id="P01",
            en="Yoo Joonghyuk slowly drew his Black Heavenly Demon Sword.",
            old_zh="This sentence was not translated into Chinese at all.",
        ),
        WireBlock(id="P02", en="Another line here.", old_zh=""),
    ]
    assert compute_draft_health_score(broken) < 0.50


@pytest.mark.asyncio
async def test_engine_mode_b_anti_anchor_fallback_critic_and_postprocess() -> None:
    cfg = load_config(EXAMPLE_CONFIG)
    recorded_calls: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_calls.append(body)
        user_msg = body["messages"][1]["content"]

        if "终审精校官" in body["messages"][0]["content"]:
            if "CANDIDATE_ZH: 我瞬间剧烈地看向他。" in user_msg:
                content = "[P01] 我看向他。 | 原因: 删去AI水词瞬间剧烈"
            else:
                content = "NO_CHANGE"
        elif "模式 B：反锚定精校二润任务" in user_msg:
            content = (
                "[P01] 我瞬间剧烈地看向他。\n"
                "[P02] [星座‘X’正注视着你。]\n"
                "[TERMS]\n"
                "Edge of Darkness -> 黑幕 | locations"
            )
        else:
            # Mode C 降级盲翻
            content = "[P03] 获得 100 coin。"

        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    chunk0 = ChunkInput(
        chunk_id=0,
        chapter=591,
        blocks=[
            WireBlock(
                id="P01",
                en="I looked at him across the platform.",
                old_zh="我朝站台对面望去。",
            ),
            WireBlock(
                id="P02",
                kind="system",
                en="[Constellation 'X' is looking at you.]",
                old_zh="[星座‘X’正注视着你。]",
            ),
        ],
    )
    chunk1 = ChunkInput(
        chunk_id=1,
        chapter=591,
        blocks=[
            WireBlock(
                id="P03",
                kind="system",
                en="[You acquired 100 coins.]",
                old_zh="Untranslated English garbage leaked into draft.",
            ),
        ],
    )

    transport = httpx.MockTransport(handler)
    async with LlamaClient(cfg, transport=transport, retry_delay_sec=0.0) as client:
        engine = TranslationEngine(cfg, client)
        res = await engine.translate_chapter([chunk0, chunk1], requested_mode="B")

    assert res.fallback_chunks == [1]
    assert res.total_critic_patches == 1
    assert res.translated_map["P01"] == "我看向他。"
    assert res.translated_map["P02"] == "［星座‘X’注视着您。］"
    assert res.translated_map["P03"] == "获得 100 Coin。"
    assert [t.en for t in res.discovered_terms] == ["Edge of Darkness"]

    # 验证 thinking 开关及上文窗口自动传递
    assert recorded_calls[0]["chat_template_kwargs"]["enable_thinking"] is False
    assert recorded_calls[1]["chat_template_kwargs"]["enable_thinking"] is True
    assert "我看向他。" in recorded_calls[2]["messages"][1]["content"]


@pytest.mark.asyncio
async def test_engine_binary_split_on_persistent_wire_failure() -> None:
    cfg = load_config(EXAMPLE_CONFIG)
    cfg.mode_b.enable_critic = False

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        # 4 块一起请求时故意返回缺漏协议，逼迫重试 3 次后触发二分拆块
        if "[P01|" in user_msg and "[P04|" in user_msg:
            content = "[P01] 漏了后面三块"
        elif "[P01|" in user_msg and "[P02|" in user_msg:
            content = "[P01] 第一句。\n[P02] 第二句。"
        else:
            content = "[P03] 第三句。\n[P04] 第四句。"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    chunk = ChunkInput(
        chunk_id=0,
        chapter=592,
        blocks=[
            WireBlock(id="P01", en="One."),
            WireBlock(id="P02", en="Two."),
            WireBlock(id="P03", en="Three."),
            WireBlock(id="P04", en="Four."),
        ],
    )
    transport = httpx.MockTransport(handler)
    async with LlamaClient(cfg, transport=transport, retry_delay_sec=0.0) as client:
        engine = TranslationEngine(cfg, client)
        res = await engine.translate_chunk(chunk, requested_mode="C")

    assert res.used_binary_split is True
    assert res.final_map == {
        "P01": "第一句。",
        "P02": "第二句。",
        "P03": "第三句。",
        "P04": "第四句。",
    }


@pytest.mark.asyncio
async def test_engine_qa_repair_loop_and_checkpoint_resume(tmp_path: Path) -> None:
    cfg = load_config(EXAMPLE_CONFIG)
    cfg.mode_b.enable_critic = False
    call_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        if "QA 阻断错误" in user_msg:
            content = "[P01] 他拿起了星遗物。"
        else:
            content = "[P01] 他拿起了星辰遗物。"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    def qa_check(text_map: dict[str, str], _: ChunkInput) -> list[str]:
        if "星辰遗物" in text_map.get("P01", ""):
            return ["E3 发现禁用词: 星辰遗物 -> 请改为 星遗物"]
        return []

    chunk = ChunkInput(
        chunk_id=0,
        chapter=593,
        blocks=[WireBlock(id="P01", en="He picked up the star relic.")],
    )
    ckpt_dir = tmp_path / "ch_0593"
    transport = httpx.MockTransport(handler)
    async with LlamaClient(cfg, transport=transport, retry_delay_sec=0.0) as client:
        engine = TranslationEngine(cfg, client, qa_validator=qa_check)
        first = await engine.translate_chunk(chunk, requested_mode="C", checkpoint_dir=ckpt_dir)
        assert first.repair_attempts == 1
        assert first.final_map["P01"] == "他拿起了星遗物。"
        assert call_count == 2

        # 断点续跑：不应再发起任何 HTTP 调用
        second = await engine.translate_chunk(chunk, requested_mode="C", checkpoint_dir=ckpt_dir)
        assert second.final_map == first.final_map
        assert call_count == 2
