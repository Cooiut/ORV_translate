"""corpus_miner.py 单元测试（Step A4-1）。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from orv_local.corpus_miner import (
    ProofExample,
    align_paragraphs_dp,
    bigram_dice_similarity,
    classify_scene_type,
    detect_rewrite_signals,
    extract_main_story_anchors,
    extract_proof_pairs,
    is_pure_term_swap,
    normalize_proof_symbols_for_exemplar,
    parse_xhtml_paragraphs,
    select_exemplars_for_scene,
)


def test_bigram_dice_similarity() -> None:
    assert bigram_dice_similarity("我的心跳开始加速。", "我的心跳开始加速。") == 1.0
    assert bigram_dice_similarity("毫无交集的一句话", "完全不相同的内容") == 0.0
    sim = bigram_dice_similarity("我的心跳瞬间开始剧烈加速。", "我的心跳开始加速。")
    assert 0.5 < sim < 0.9


def test_align_paragraphs_dp_one_to_one_and_merge_split() -> None:
    draft = [
        "我们在地铁站台静静等待任务开始。",
        "完全无关的多余过渡句子。",
        "我紧握着受损的竹杖站在最前方，",
        "而身旁的郑熙媛则谨慎地环顾着黑暗隧道四周。",
        "刘众赫缓慢抬起黑天魔剑，凌厉的剑气瞬间劈开了前方弥漫的浓雾并一举逼退了扑来的怪物群。",
    ]
    proof = [
        "众人站在地铁站台等待任务启动。",
        "我紧握竹杖站在前方，郑熙媛谨慎环顾四周的黑暗隧道。",
        "刘众赫抬起黑天魔剑。",
        "凌厉剑气劈开前方浓雾，一举逼退了扑来的怪物群。",
    ]

    pairs = align_paragraphs_dp(draft, proof, min_sim=0.25)
    assert ([0], [0]) in pairs
    assert ([2, 3], [1]) in pairs
    assert ([4], [2, 3]) in pairs
    # 被删除的孤立段落不应出现在任何配对中
    assert all(1 not in di for di, _ in pairs)


def test_is_pure_term_swap_and_signals() -> None:
    # 1. 纯名词替换应被过滤
    assert is_pure_term_swap("怀里的碧流正好奇地看着我。", "怀里的譬喻正好奇地看着我。") is True

    # 2. 系统敬称修正必须保留并打标
    d_sys = "[星座‘水瓶座的盛放百合’正注视着你。]"
    p_sys = "[星座‘水瓶座的盛放百合’注视着您。]"
    assert is_pure_term_swap(d_sys, p_sys) is False
    sigs_sys = detect_rewrite_signals(d_sys, p_sys, "1:1")
    assert "system_honorific_fix" in sigs_sys

    # 3. 去 AI 腔缩句必须保留并打标
    d_ai = "我的心跳瞬间开始剧烈加速，周围泛起滔天杀气。"
    p_ai = "我的心跳开始加速，四周弥漫着杀意。"
    assert is_pure_term_swap(d_ai, p_ai) is False
    sigs_ai = detect_rewrite_signals(d_ai, p_ai, "1:1")
    assert "ai_cliche_trimmed" in sigs_ai


def test_normalize_proof_symbols_for_exemplar() -> None:
    raw = (
        '[星座‘救赎的魔王’正注视着 &lt;星星直播&gt;，赞助了 100 coin。]'
        '详见注 [1] 与 [NOTE 2]，"快走吧"。'
    )
    norm = normalize_proof_symbols_for_exemplar(raw)
    assert "［星座‘救赎的魔王’正注视着 〈星星直播〉，赞助了 100 Coin。］" in norm
    assert "注 [1]" in norm
    assert "[NOTE 2]" in norm
    assert "“快走吧”" in norm


def test_classify_scene_type_and_select_exemplars() -> None:
    assert classify_scene_type("「“你……究竟是谁？”」") == "memory_playback"
    assert classify_scene_type("［主线任务#1　证明价值已开始。］") == "system_panel"
    assert classify_scene_type("［老夫再替你们撑住一阵。］") == "constellation_dialogue"
    assert classify_scene_type("破天剑罡劈碎了魔力护盾，鲜血四溅。") == "combat"
    assert classify_scene_type("“大叔，别慌，慢慢呼吸。”") == "banter_monologue"

    pool = [
        ProofExample(id="a", chapter=553, scene_type="combat", draft_zh="d1", proof_zh="p1", similarity=0.6, score=2.0),
        ProofExample(id="b", chapter=554, scene_type="system_panel", draft_zh="d2", proof_zh="p2", similarity=0.6, score=4.0),
        ProofExample(id="c", chapter=555, scene_type="system_panel", draft_zh="d3", proof_zh="p3", similarity=0.6, score=5.0),
        ProofExample(id="d", chapter=556, scene_type="banter_monologue", draft_zh="d4", proof_zh="p4", similarity=0.6, score=3.0),
    ]
    picked = select_exemplars_for_scene(pool, "system_panel", k=3)
    assert [e.id for e in picked] == ["c", "b", "d"]


def test_parse_xhtml_paragraphs() -> None:
    sample = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<h2>585 Title</h2><fieldset><h3>[道具资讯]</h3>'
        '<p>.</p><p>第一行\n  内容。</p></fieldset>'
        "</body></html>"
    )
    paras = parse_xhtml_paragraphs(sample)
    assert paras == ["[道具资讯]", "第一行 内容。"]


def test_extract_main_story_anchors_synthetic_epub(tmp_path: Path) -> None:
    epub_path = tmp_path / "orv_test.epub"
    xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        "<p>［星座‘隐密的谋略家’注视着您。］</p>"
        "<p>［您获得 500 Coin 赞助。］</p>"
        "<p>刘众赫冷冷开口说道：“闭嘴，按我说的做。”</p>"
        "<p>金独子叹了口气：“众赫啊，别这么凶嘛。”</p>"
        "</body></html>"
    )
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("OEBPS/ch_001.xhtml", xhtml.encode("utf-8"))

    out_json = tmp_path / "anchors.json"
    bundle = extract_main_story_anchors(
        epub_glob=str(tmp_path / "*.epub"),
        out_json=out_json,
    )
    assert out_json.exists()
    assert len(bundle.system_templates) == 2
    by_id = {a.character_id: a for a in bundle.character_anchors}
    assert "“闭嘴，按我说的做。”" in by_id["yoo_joonghyuk"].voice_snippets
    assert "“众赫啊，别这么凶嘛。”" in by_id["kim_dokja"].voice_snippets


def test_real_repo_proof_mining_smoke() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    if not (repo_root / ".git").exists():
        pytest.skip("Git repository not present")
    exemplars = extract_proof_pairs(
        repo_root=repo_root,
        chapter_range=(588, 590),
        proof_tag="v553-1057-proof590-20261213",
        eng_dir=repo_root / "orv_sequel_eng" / "OEBPS",
        max_examples=30,
    )
    assert len(exemplars) >= 5
    for ex in exemplars:
        # 绝不泄漏半角系统方括号（排除脚注）
        if "［" in ex.proof_zh:
            assert "注视着你" not in ex.proof_zh
