"""配置加载与校验（DESIGN_SPEC.md 4.2①）。

Pydantic v2 模型定义 + ``load_config``：相对路径一律以配置文件所在目录
（即 ``pipeline/``）为基准解析为绝对 ``Path``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "PathsConfig",
    "LLMProfile",
    "LLMConfig",
    "PunctuationPolicy",
    "ChunkConfig",
    "ModeBConfig",
    "QAConfig",
    "GitConfig",
    "PipelineConfig",
    "load_config",
]


class _StrictModel(BaseModel):
    """所有配置模型共用：拒绝未知键，防止配置拼写错误静默失效。"""

    model_config = ConfigDict(extra="forbid")


class PathsConfig(_StrictModel):
    """仓库级目录布局（相对路径在 load_config 中解析为绝对路径）。"""

    eng_dir: Path
    zh_dir: Path
    agents_glossary_dir: Path
    main_story_epub_glob: str
    validator_script: Path
    python_executable: Path
    data_dir: Path
    prompts_dir: Path
    build_dir: Path
    staging_dir: Path
    meta_dir: Path
    reports_dir: Path


class LLMProfile(_StrictModel):
    """单个推理 Pass 的采样参数。"""

    temperature: float = Field(ge=0.0, le=2.0)
    min_p: float = Field(ge=0.0, le=1.0)
    top_p: float = Field(gt=0.0, le=1.0)
    repeat_penalty: float = Field(ge=0.0)
    max_tokens: int = Field(ge=1)
    enable_thinking: bool = False


class LLMConfig(_StrictModel):
    """本地 llama.cpp server（OpenAI 兼容接口）连接与调度配置。"""

    base_url: str
    api_key: str = "sk-local"
    model: str
    concurrency: int = Field(ge=1, description="单槽串行，强制 >= 1")
    n_ctx: int = Field(ge=1024)
    timeout_sec: int = Field(ge=1)
    cache_prompt: bool = True
    pass1: LLMProfile
    critic: LLMProfile
    extractor: LLMProfile


class PunctuationPolicy(_StrictModel):
    """全书唯一符号标准（对齐官方中文本传）。"""

    dialogue: str = "“”"
    inner_quote: str = "‘’"
    monologue: str = "「」"
    allow_nested_memory_dialogue: bool = True
    system_brackets: str = "［］"
    nebula_brackets: str = "〈〉"
    book_brackets: str = "《》"
    outer_god_brackets: str = "『』"
    true_voice_brackets: str = "【】"
    midday_tryst_prefix: str = "——"
    ellipsis: str = "……"
    coin_canonical: str = "Coin"
    system_honorific_you: str = "您"
    preserve_footnote_brackets: bool = True


class ChunkConfig(_StrictModel):
    """场景级切块参数（黄金上下文窗口控制）。"""

    target_tokens: int = Field(ge=1)
    max_tokens: int = Field(ge=1)
    overlap_blocks: int = Field(ge=0)
    br_noise_ratio_threshold: float = Field(gt=0.0, le=1.0)

    @model_validator(mode="after")
    def _max_ge_target(self) -> "ChunkConfig":
        if self.max_tokens < self.target_tokens:
            raise ValueError("chunking.max_tokens 必须 >= target_tokens")
        return self


class ModeBConfig(_StrictModel):
    """Mode B 反锚定与 Critic 精校配置。"""

    anti_anchor_health_threshold: float = Field(ge=0.0, le=1.0)
    enable_critic: bool = True
    max_repair_retries: int = Field(ge=0)


class QAConfig(_StrictModel):
    """12 项确定性 QA 的阈值与词表。"""

    en_whitelist: list[str] = Field(default_factory=list)
    length_ratio_min: float = Field(gt=0.0)
    length_ratio_max: float = Field(gt=0.0)
    short_block_word_threshold: int = Field(ge=0)
    repeat_ngram_min_len: int = Field(ge=2)
    repeat_ngram_min_count: int = Field(ge=2)
    ai_cliche_words: list[str] = Field(default_factory=list)
    ai_cliche_max_per_1k_chars: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _ratio_order(self) -> "QAConfig":
        if self.length_ratio_min >= self.length_ratio_max:
            raise ValueError(
                "qa.length_ratio_min 必须严格小于 qa.length_ratio_max"
            )
        return self


class GitConfig(_StrictModel):
    """精校基准 git 标签与全局改词提交过滤阈值。"""

    proof_tag: str
    global_ctrl_f_file_threshold: int = Field(ge=1)


class PipelineConfig(_StrictModel):
    """顶层配置。"""

    paths: PathsConfig
    llm: LLMConfig
    punctuation_policy: PunctuationPolicy
    chunking: ChunkConfig
    mode_b: ModeBConfig
    qa: QAConfig
    git: GitConfig


# PathsConfig 中需要按配置文件目录解析为绝对路径的字段
_PATH_FIELDS: tuple[str, ...] = (
    "eng_dir",
    "zh_dir",
    "agents_glossary_dir",
    "validator_script",
    "python_executable",
    "data_dir",
    "prompts_dir",
    "build_dir",
    "staging_dir",
    "meta_dir",
    "reports_dir",
)


def _resolve(base: Path, value: str) -> Path:
    """将相对路径稳健解析为基于 ``base`` 的绝对路径（不要求路径已存在）。"""
    p = Path(value)
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def load_config(path: Path) -> PipelineConfig:
    """加载并校验 YAML 配置；相对路径以配置文件所在目录为基准解析。"""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件顶层必须是映射: {path}")

    base = path.resolve().parent
    paths = dict(raw.get("paths") or {})
    for key in _PATH_FIELDS:
        if key in paths and paths[key]:
            paths[key] = str(_resolve(base, str(paths[key])))
    glob_value = paths.get("main_story_epub_glob")
    if glob_value:
        glob_path = Path(str(glob_value))
        if not glob_path.is_absolute():
            paths["main_story_epub_glob"] = str((base / glob_path).resolve())
    raw["paths"] = paths

    return PipelineConfig.model_validate(raw)
