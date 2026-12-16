"""工单 T8 验收：cli.py 章节区间解析、子命令参数解析与
migrate-punct / promote / init / terms / qa / run / eval 端到端单测。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from orv_local.character_state import CharacterVoiceCard
from orv_local.cli import _format_cards, app, parse_chapter_range
from orv_local.engine import ChapterBuildResult, ChunkResult, CriticPatch, DiscoveredTerm

runner = CliRunner()

# ---------------------------------------------------------------------------
# 测试资产
# ---------------------------------------------------------------------------

ENG_XHTML = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>Old Title</title></head>
<body>
<h2>Episode 1</h2>
<p>“Hello there, my friend.”</p>
<p>［System: You have gained 100 coins.］</p>
<hr/>
<p>He watched the stars.</p>
</body>
</html>
"""

ZH_XHTML = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>第 1 話</title></head>
<body>
<h2>第 1 話</h2>
<p>“你好......朋友。” Note [1]</p>
<p>［系統：你獲得了 100coin。］</p>
<p>&lt;星星直播&gt;上推薦。</p>
</body>
</html>
"""

ZH_QA_XHTML = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>第 1 話</title></head>
<body>
<h2>第 1 話</h2>
<p>“你好，我的朋友。”</p>
<p>［系統：您獲得了 100 Coin。］</p>
<p>他望著群星。</p>
</body>
</html>
"""


def _llm_block() -> dict:
    profile = {
        "temperature": 0.35,
        "min_p": 0.05,
        "top_p": 0.9,
        "repeat_penalty": 1.05,
        "max_tokens": 4096,
        "enable_thinking": False,
    }
    return {
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "sk-local",
        "model": "qwen4-35b",
        "concurrency": 1,
        "n_ctx": 24576,
        "timeout_sec": 300,
        "cache_prompt": True,
        "pass1": dict(profile),
        "critic": dict(profile, enable_thinking=True),
        "extractor": dict(profile),
    }


def _write_config(tmp_path: Path) -> Path:
    """在沙盒目录写入完整 config.yaml（相对路径基于 tmp_path 解析）。"""
    data = {
        "paths": {
            "eng_dir": "eng",
            "zh_dir": "zh",
            "agents_glossary_dir": "agents",
            "main_story_epub_glob": "books/*.epub",
            "validator_script": "script/validator.py",
            "python_executable": sys.executable,
            "data_dir": "data",
            "prompts_dir": "prompts",
            "build_dir": "work/build",
            "staging_dir": "work/staging",
            "meta_dir": "work/meta",
            "reports_dir": "work/reports",
        },
        "llm": _llm_block(),
        "punctuation_policy": {},
        "chunking": {
            "target_tokens": 1600,
            "max_tokens": 2200,
            "overlap_blocks": 6,
            "br_noise_ratio_threshold": 0.4,
        },
        "mode_b": {
            "anti_anchor_health_threshold": 0.65,
            "enable_critic": True,
            "max_repair_retries": 2,
        },
        "qa": {
            "en_whitelist": ["Coin", "ORV"],
            "length_ratio_min": 0.8,
            "length_ratio_max": 3.8,
            "short_block_word_threshold": 4,
            "repeat_ngram_min_len": 6,
            "repeat_ngram_min_count": 4,
            "ai_cliche_words": ["瞬間"],
            "ai_cliche_max_per_1k_chars": 6.0,
        },
        "git": {
            "proof_tag": "v553-1057-proof590-20261213",
            "global_ctrl_f_file_threshold": 5,
        },
    }
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return cfg_path


def _write_meta(tmp_path: Path, chapter: int, qa_errors: int = 0) -> Path:
    meta = {
        "chapter": chapter,
        "mode": "B",
        "source_sha256": "s" * 64,
        "prev_draft_sha256": "p" * 64,
        "hit_glossary_ids": [],
        "glossary_hit_sha256": "g" * 64,
        "style_sha256": "t" * 64,
        "prompt_version": "v2.0",
        "model_id": "qwen4-35b",
        "qa_errors": qa_errors,
        "qa_warns": 0,
        "draft_fallback_chunks": [],
        "promoted_at": None,
    }
    path = tmp_path / "work" / "meta" / f"ch_{chapter:04d}.meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 章节区间解析器
# ---------------------------------------------------------------------------


def test_parse_single():
    assert parse_chapter_range("591") == [591]


def test_parse_range():
    assert parse_chapter_range("591-610") == list(range(591, 611))


def test_parse_mixed():
    assert parse_chapter_range("553,585,591-600") == [553, 585, *range(591, 601)]


def test_parse_dedupe_preserves_order():
    assert parse_chapter_range("591,591-592,590") == [591, 592, 590]


@pytest.mark.parametrize("spec", ["", "abc", "591-", "-600", "600-591", "0", "553,,585"])
def test_parse_invalid(spec):
    with pytest.raises(ValueError):
        parse_chapter_range(spec)


# ---------------------------------------------------------------------------
# --help 与参数解析
# ---------------------------------------------------------------------------


def test_help_lists_all_commands():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for name in (
        "init",
        "mine",
        "migrate-punct",
        "eval",
        "run",
        "qa",
        "terms",
        "promote",
    ):
        assert name in result.output


def test_invalid_chapters_bad_parameter():
    result = runner.invoke(app, ["migrate-punct", "--chapters", "abc"])
    assert result.exit_code == 2


def test_run_invalid_mode():
    result = runner.invoke(app, ["run", "--chapters", "553", "--mode", "X"])
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# migrate-punct 端到端（临时沙盒）
# ---------------------------------------------------------------------------


def test_migrate_punct_e2e(tmp_path):
    cfg_path = _write_config(tmp_path)
    zh = tmp_path / "zh"
    zh.mkdir()
    (zh / "ch_553.xhtml").write_text(ZH_XHTML, encoding="utf-8")

    result = runner.invoke(
        app, ["migrate-punct", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 0, result.output

    staged = tmp_path / "work" / "staging" / "ch_0553.xhtml"
    assert staged.is_file()
    out = staged.read_text(encoding="utf-8")
    # 省略号归整
    assert "......" not in out
    assert "……" in out
    # 脚注锚点豁免
    assert "Note [1]" in out
    # Coin 归一化
    assert "100 Coin" in out
    assert "100coin" not in out
    # 单书名号转换
    assert "〈星星直播〉" in out
    # 系统框保留全角
    assert "［系統" in out
    # diff 报告生成
    report = tmp_path / "work" / "reports" / "migrate_punct_diff.md"
    assert report.is_file()
    assert "ch_553" in report.read_text(encoding="utf-8")


def test_migrate_punct_missing_source_skips(tmp_path):
    cfg_path = _write_config(tmp_path)
    result = runner.invoke(
        app, ["migrate-punct", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 0
    assert not (tmp_path / "work" / "staging" / "ch_0553.xhtml").exists()


# ---------------------------------------------------------------------------
# promote 端到端（临时沙盒 + 假 validator）
# ---------------------------------------------------------------------------


def _write_fake_validator(tmp_path: Path) -> None:
    script = tmp_path / "script"
    script.mkdir()
    (script / "validator.py").write_text(
        "from pathlib import Path\n"
        "Path(__file__).parent.joinpath('marker.txt').write_text('ok')\n",
        encoding="utf-8",
    )


def test_promote_e2e(tmp_path):
    cfg_path = _write_config(tmp_path)
    _write_fake_validator(tmp_path)
    staging = tmp_path / "work" / "staging"
    staging.mkdir(parents=True)
    (staging / "ch_0553.xhtml").write_text("<p>晋升内容</p>", encoding="utf-8")
    _write_meta(tmp_path, 553, qa_errors=0)

    result = runner.invoke(
        app, ["promote", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 0, result.output

    dest = tmp_path / "zh" / "ch_553.xhtml"
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == "<p>晋升内容</p>"
    # validator 被真实调用
    assert (tmp_path / "script" / "marker.txt").read_text(encoding="utf-8") == "ok"
    # meta.promoted_at 已更新
    meta = json.loads(
        (tmp_path / "work" / "meta" / "ch_0553.meta.json").read_text(encoding="utf-8")
    )
    assert meta["promoted_at"] is not None


def test_promote_gate_blocks_on_errors(tmp_path):
    cfg_path = _write_config(tmp_path)
    _write_fake_validator(tmp_path)
    staging = tmp_path / "work" / "staging"
    staging.mkdir(parents=True)
    (staging / "ch_0553.xhtml").write_text("<p>x</p>", encoding="utf-8")
    _write_meta(tmp_path, 553, qa_errors=2)

    result = runner.invoke(
        app, ["promote", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 1
    assert not (tmp_path / "zh" / "ch_553.xhtml").exists()

    # --allow-errors 降级放行
    result = runner.invoke(
        app,
        ["promote", "--chapters", "553", "--allow-errors", "--config", str(cfg_path)],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "zh" / "ch_553.xhtml").is_file()


def test_promote_missing_meta_fails(tmp_path):
    cfg_path = _write_config(tmp_path)
    staging = tmp_path / "work" / "staging"
    staging.mkdir(parents=True)
    (staging / "ch_0553.xhtml").write_text("<p>x</p>", encoding="utf-8")

    result = runner.invoke(
        app, ["promote", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 1
    assert not (tmp_path / "zh" / "ch_553.xhtml").exists()


# ---------------------------------------------------------------------------
# init 端到端
# ---------------------------------------------------------------------------


def test_init_builds_glossary_and_dirs(tmp_path):
    cfg_path = _write_config(tmp_path)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "core.md").write_text(
        "* King of No Killing -> 無上的殺意 *(官方譯名)*\n"
        "* Star Stream -> 星流\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output

    glossary_json = tmp_path / "data" / "glossary.json"
    assert glossary_json.is_file()
    entries = json.loads(glossary_json.read_text(encoding="utf-8"))
    assert {e["en"] for e in entries} == {"King of No Killing", "Star Stream"}
    assert (tmp_path / "data" / "glossary_audit.md").is_file()
    # 目录骨架
    for d in (
        "data/memory/chapters",
        "data/memory/episodes",
        "work/build",
        "work/staging",
        "work/meta",
        "work/reports/diff",
    ):
        assert (tmp_path / d).is_dir()


# ---------------------------------------------------------------------------
# terms list / apply
# ---------------------------------------------------------------------------


def test_terms_apply_and_list(tmp_path):
    cfg_path = _write_config(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    agents = tmp_path / "agents"
    agents.mkdir()
    (data / "term_candidates.md").write_text(
        "- [x] Absurd Dream -> 荒誕之夢 (category=items; ch=600)\n"
        "- [ ] Pending Term -> 待定 (category=misc; ch=601)\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["terms", "apply", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output
    entries = json.loads((data / "glossary.json").read_text(encoding="utf-8"))
    assert any(e["en"] == "Absurd Dream" and e["zh"] == "荒誕之夢" for e in entries)
    assert (agents / "items.md").read_text(encoding="utf-8").strip().endswith(
        "* Absurd Dream -> 荒誕之夢"
    )

    result = runner.invoke(app, ["terms", "list", "--config", str(cfg_path)])
    assert result.exit_code == 0
    assert "Absurd Dream" in result.output
    assert "已批准" in result.output
    assert "待审" in result.output


# ---------------------------------------------------------------------------
# qa 端到端
# ---------------------------------------------------------------------------


def test_qa_e2e(tmp_path):
    cfg_path = _write_config(tmp_path)
    eng = tmp_path / "eng"
    eng.mkdir()
    (eng / "ch_553.xhtml").write_text(ENG_XHTML, encoding="utf-8")
    zh = tmp_path / "zh"
    zh.mkdir()
    (zh / "ch_553.xhtml").write_text(ZH_QA_XHTML, encoding="utf-8")

    result = runner.invoke(app, ["qa", "--chapters", "553", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output

    report_json = tmp_path / "work" / "build" / "ch_0553" / "qa_report.json"
    assert report_json.is_file()
    report = json.loads(report_json.read_text(encoding="utf-8"))
    assert report["chapter"] == 553
    summary = tmp_path / "work" / "reports" / "qa_summary.md"
    assert summary.is_file()
    assert "ch_0553" in summary.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# run / eval（假引擎，验证胶水层编排）
# ---------------------------------------------------------------------------


class _FakeEngine:
    """替身引擎：返回确定性译文，记录调用。"""

    def __init__(self):
        self.calls: list[tuple[int, str]] = []

    async def translate_chapter(self, chunks, requested_mode, build_dir=None):
        self.calls.append((len(chunks), requested_mode))
        tmap = {b.id: "譯文測試內容足夠長" for c in chunks for b in c.blocks}
        return ChapterBuildResult(
            chapter=chunks[0].chapter,
            requested_mode=requested_mode,
            chunks=[],
            translated_map=tmap,
        )


def test_run_e2e_and_cache_skip(tmp_path, monkeypatch):
    cfg_path = _write_config(tmp_path)
    eng = tmp_path / "eng"
    eng.mkdir()
    (eng / "ch_553.xhtml").write_text(ENG_XHTML, encoding="utf-8")
    fake = _FakeEngine()
    monkeypatch.setattr("orv_local.cli._make_engine", lambda cfg: fake)

    result = runner.invoke(
        app, ["run", "--chapters", "553", "--mode", "C", "--config", str(cfg_path)]
    )
    assert result.exit_code == 0, result.output
    assert fake.calls and fake.calls[0][1] == "C"

    assert (tmp_path / "work" / "staging" / "ch_0553.xhtml").is_file()
    assert (tmp_path / "work" / "meta" / "ch_0553.meta.json").is_file()
    assert (tmp_path / "work" / "build" / "ch_0553" / "qa_report.json").is_file()
    assert (tmp_path / "work" / "reports" / "diff" / "ch_0553_diff.html").is_file()

    # 二次运行：哈希一致且 qa_errors==0 → 缓存命中跳过
    result2 = runner.invoke(
        app, ["run", "--chapters", "553", "--mode", "C", "--config", str(cfg_path)]
    )
    assert result2.exit_code == 0, result2.output
    assert "缓存命中" in result2.output
    assert len(fake.calls) == 1  # 未重复推理

    # --force 强制重跑
    result3 = runner.invoke(
        app,
        ["run", "--chapters", "553", "--mode", "C", "--force", "--config", str(cfg_path)],
    )
    assert result3.exit_code == 0, result3.output
    assert len(fake.calls) == 2


def test_eval_e2e(tmp_path, monkeypatch):
    cfg_path = _write_config(tmp_path)
    eng = tmp_path / "eng"
    eng.mkdir()
    (eng / "ch_553.xhtml").write_text(ENG_XHTML, encoding="utf-8")
    fake = _FakeEngine()
    monkeypatch.setattr("orv_local.cli._make_engine", lambda cfg: fake)

    result = runner.invoke(
        app, ["eval", "--chapters", "553", "--config", str(cfg_path)]
    )
    assert result.exit_code == 0, result.output
    assert "ch_553" in result.output
    assert fake.calls and fake.calls[0][1] == "C"


def test_format_cards_includes_persona_address_and_samples():
    card = CharacterVoiceCard(
        id="yoo_joonghyuk",
        names_en=["Yoo Joonghyuk"],
        zh="刘众赫",
        round_variants={"41": "冷酷寡言"},
        persona_rules=["极简短句", "省略主语"],
        address_matrix={"kim_dokja": "金独子"},
        voice_samples=["“闭嘴。”"],
    )
    text = _format_cards([card])
    assert "刘众赫" in text
    assert "极简短句" in text
    assert "kim_dokja->金独子" in text
    assert "“闭嘴。”" in text


def test_migrate_punct_then_promote_e2e(tmp_path):
    cfg_path = _write_config(tmp_path)
    _write_fake_validator(tmp_path)
    zh = tmp_path / "zh"
    zh.mkdir()
    (zh / "ch_553.xhtml").write_text(ZH_XHTML, encoding="utf-8")

    res1 = runner.invoke(app, ["migrate-punct", "--chapters", "553", "--config", str(cfg_path)])
    assert res1.exit_code == 0, res1.output
    meta_path = tmp_path / "work" / "meta" / "ch_0553.meta.json"
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["mode"] == "migrate"
    assert meta["qa_errors"] == 0

    res2 = runner.invoke(app, ["promote", "--chapters", "553", "--config", str(cfg_path)])
    assert res2.exit_code == 0, res2.output
    assert (tmp_path / "zh" / "ch_553.xhtml").is_file()


def test_run_multi_chapter_writes_memory_critic_and_terms(tmp_path, monkeypatch):
    cfg_path = _write_config(tmp_path)
    eng = tmp_path / "eng"
    eng.mkdir()
    (eng / "ch_553.xhtml").write_text(ENG_XHTML, encoding="utf-8")
    (eng / "ch_554.xhtml").write_text(ENG_XHTML, encoding="utf-8")

    class _RichFakeEngine:
        def __init__(self):
            self.qa_validator = None
            self.closed = False
            self.client = self

        async def aclose(self):
            self.closed = True

        async def translate_chapter(self, chunks, requested_mode, build_dir=None):
            tmap = {b.id: "译文测试内容足够长" for c in chunks for b in c.blocks}
            return ChapterBuildResult(
                chapter=chunks[0].chapter,
                requested_mode=requested_mode,
                chunks=[
                    ChunkResult(
                        chunk_id=0,
                        effective_mode=requested_mode,
                        pass1_map=tmap,
                        critic_patches=[
                            CriticPatch(block_id="P02", revised_text="译文测试内容足够长", reason="去AI水词")
                        ],
                        final_map=tmap,
                    )
                ],
                translated_map=tmap,
                discovered_terms=[DiscoveredTerm(en="Phantom Prison", zh="幻影监狱", category="locations")],
                total_critic_patches=1,
            )

    fake = _RichFakeEngine()
    monkeypatch.setattr("orv_local.cli._make_engine", lambda cfg: fake)

    res = runner.invoke(
        app, ["run", "--chapters", "553-554", "--mode", "C", "--config", str(cfg_path)]
    )
    assert res.exit_code == 0, res.output
    assert fake.qa_validator is not None
    assert fake.closed is True
    assert (tmp_path / "data" / "memory" / "chapters" / "ch_0553.json").is_file()
    assert (tmp_path / "data" / "memory" / "chapters" / "ch_0554.json").is_file()
    diff_html = (tmp_path / "work" / "reports" / "diff" / "ch_0553_diff.html").read_text(encoding="utf-8")
    assert "去AI水词" in diff_html
    cand_md = (tmp_path / "data" / "term_candidates.md").read_text(encoding="utf-8")
    assert "Phantom Prison -> 幻影监狱" in cand_md


if __name__ == "__main__":
    raise SystemExit(runner.invoke(app, ["--help"]).exit_code)
