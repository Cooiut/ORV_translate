"""工单 T1 验收：config.py 加载与校验。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from orv_local.config import PipelineConfig, load_config

PIPELINE_DIR = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = PIPELINE_DIR / "config.example.yaml"


def _load_example_dict() -> dict:
    return yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))


def test_load_example_config_ok():
    cfg = load_config(EXAMPLE_CONFIG)
    assert isinstance(cfg, PipelineConfig)
    # 相对路径已解析为基于 pipeline/ 的绝对路径
    assert cfg.paths.eng_dir.is_absolute()
    assert cfg.paths.eng_dir == (PIPELINE_DIR / ".." / "orv_sequel_eng" / "OEBPS").resolve()
    assert cfg.paths.zh_dir == (PIPELINE_DIR / ".." / "orv_sequel" / "OEBPS").resolve()
    assert cfg.paths.data_dir == (PIPELINE_DIR / "data").resolve()
    assert cfg.paths.build_dir == (PIPELINE_DIR / "work" / "build").resolve()
    assert Path(cfg.paths.main_story_epub_glob).is_absolute()
    # 关键标量
    assert cfg.llm.concurrency == 1
    assert cfg.llm.n_ctx == 24576
    assert cfg.llm.pass1.enable_thinking is False
    assert cfg.llm.critic.enable_thinking is True
    assert cfg.punctuation_policy.dialogue == "“”"
    assert cfg.punctuation_policy.coin_canonical == "Coin"
    assert cfg.qa.length_ratio_min == 0.8
    assert cfg.qa.length_ratio_max == 3.8
    assert "Coin" in cfg.qa.en_whitelist
    assert cfg.git.proof_tag == "v553-1057-proof590-20261213"


def test_relative_paths_resolved_against_config_dir(tmp_path):
    data = _load_example_dict()
    data["paths"]["data_dir"] = "my_data"
    data["paths"]["build_dir"] = "./work/b"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    cfg = load_config(cfg_file)
    assert cfg.paths.data_dir == (tmp_path / "my_data").resolve()
    assert cfg.paths.build_dir == (tmp_path / "work" / "b").resolve()
    assert cfg.paths.eng_dir == (tmp_path / ".." / "orv_sequel_eng" / "OEBPS").resolve()


def test_invalid_concurrency_raises(tmp_path):
    data = _load_example_dict()
    data["llm"]["concurrency"] = 0
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(cfg_file)


def test_invalid_length_ratio_raises(tmp_path):
    data = _load_example_dict()
    data["qa"]["length_ratio_min"] = 3.8
    data["qa"]["length_ratio_max"] = 3.8
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(cfg_file)


def test_unknown_key_rejected(tmp_path):
    data = _load_example_dict()
    data["llm"]["concurrncy"] = 2  # 拼写错误
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(cfg_file)


def test_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")
