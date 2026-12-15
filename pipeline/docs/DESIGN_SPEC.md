# ORV 外传本地翻译与分级精校工具链 · V2 工程设计规范

> 版本：V2.0（全面对齐官方中文本传规范 + 本地分级构建 + `opencode + qwen4` 任务卸载版）  
> 目标工作区：`orv_translate/`（直接对接 `orv_sequel_eng/OEBPS`、`orv_sequel/OEBPS`、`script/validator.py` 与 `build_epub.ps1`）

---

## 1. 项目背景与仓库实证基线

本规范基于对工作区全量文件的实证统计与 `git log` 历史挖掘制定，拒绝脱离仓库现状的纸面假设：

### 1.1 章节存量与任务模式（Mode B + Mode C）
* **英文源文**（`orv_sequel_eng/OEBPS/`）：共 512 个文件，含 505 篇正文章节（`ch_553.xhtml`–`ch_1057.xhtml`），另含 `intro.xhtml`、`afterword.xhtml` 等辅助文件。
* **中文译文**（`orv_sequel/OEBPS/`）：共 513 个文件，505 篇章节当前均为中文。
  * **已精校基准集（`proof` 标签）**：截至 `git tag v553-1057-proof590-20261213`，**`ch_553`–`ch_590`（共 38 章）** 为人工精校定稿。
  * **Mode B（存量二润/重译）**：`ch_591`–`ch_1057`（共 467 章），现有初翻存在 AI 腔堆砌、前后人称/术语分裂、符号混杂等问题，需以英文源文为唯一语义基准进行反锚定二润。
  * **Mode C（增量新翻）**：未来新增的 `ch_1058+` 章节，直接由本地模型从英文翻译并进入同一套后处理与质检流水线。
* **历史维护痕迹**：仓库累计 221 次提交（Cooiut 132 次、Armariris 89 次），其中含 99 条改词/修正类提交（如 `恶意辩者>邪恶诡辩家`、`碧流>譬喻`、`恶灵>心魔`、`星辰遗物>星遗物`、`（技能）激活>发动`）。

### 1.2 英文源文三代译者断层（韩→英漂移）
扫描全部 505 篇 `orv_sequel_eng/OEBPS/ch_*.xhtml`，英文源文存在至少 3 个明显译者断层：
1. **`ch_553`–`ch_649`**：存在大量超长省略号 `....`（`550+` 桶 434 次、`600+` 桶 44 次，共 478 次）、弯引号 `“`（237 次）、密集 `<fieldset>` 面板（144 处），`br/p ≈ 0.01`。
2. **`ch_650`–`ch_999`**：`br/p = 0.00`，半角 `"` 与长破折号 `—` 密集，罗马音拼写与词选出现切换（如 `Cheon`/`Jeon`、`Dansoo`/`Dansu`、`Story`/`Fable`）。
3. **`ch_1000`–`ch_1057`**：段间机械噪声 `<br/>` 飙升（`1000+` 桶 `br/p = 0.13`，`1050+` 桶 `br/p = 0.98`，几乎每两段之间强插一个 `<br/>`），且高频出现 `「"..."」` 嵌套（`1000–1057` 共 991 次）。

### 1.3 真实 HTML 标签统计（推翻行内占位符假设）
统计全部 505 篇英文源章的标签分布：
* `p`：94,292 | `br`：2,384 | `hr`：1,897 | `a`：556 | `img`：514 | `html/head/title/body/h2/section`：各 505 | `fieldset`：314 | `h3`：89 | `aside`：51
* **`<b>` / `<strong>` / `<i>` / `<em>` / `<span>` 出现次数为 0**。
* 因此 `source_codec` 无需开发无用的行内样式占位符，必须聚焦：**`<fieldset>`/`<h3>` 面板、`<aside>`/`<section>` 与 `<a href>` 脚注、`&lt;...&gt;` 实体、机械噪声 `<br/>` 清洗、以及译文 `<head>` 中 `<link href="style.css">` 与 `<title>` 补全**。

### 1.4 现有仓库资产与环境基线
* **术语源**：`.agents/glossary/*.md` 共 9 个文件（`core.md`、`characters.md`、`modifiers.md`、`skills_attrs.md`、`items.md`、`locations.md`、`scenarios.md`、`monsters.md`、`misc.md`），合计 588 条，含 1 处重复键 `Wansanju`（`locations.md` 与 `misc.md`）。
* **官方本传锚点**：`books/全知读者视角1-10 (싱숑(sing N song)) (Z-Library).epub`、`books/全知读者视角11 - 싱숑（sing N song）.epub`、`books/全知读者视角12 - 싱숑（sing N song）.epub`。
* **打包与校验工具**：`venv/`（Python 3.13.13，已含 `epubcheck 5.1.0`、`fonttools 4.63.0`）、`script/validator.py`、`build_epub.ps1`。

---

## 2. 唯一符号与文本规范（全面对齐官方中文本传）

实测 `books/全知读者视角*.epub` 官方中文本传与 `proof` 精校章，确立全书唯一终极符号与文体规范，并明确区分**Python 后处理确定性强制**与**LLM 语义层把控**职责：

| 语义类别 | 唯一标准符号 / 格式 | 权威示例（对齐官方本传） | 强制保障层 |
|---|---|---|---|
| **直接对话** | 全角双引号 `“ ”` | `“怎么了，大叔？”` | Python 后处理（配对与全角化） |
| **对话内引语 / 星座名号 / 技能与故事内嵌名 / 专名强调** | 全角单引号 `‘ ’` | `［星座‘隐密的谋略家’在〈星星直播〉上推荐您的任务故事。］` | LLM 语义 + Python 禁用半角 `'` |
| **系统提示 / 技能框 / 鬼怪台词 / 星座当面对话** | **全角方括号 `［ ］`** | `［主线任务#3　紧急防卫战已结束。］`、`［那、那么大家好好发挥吧！］` | Python 后处理（排除 `Note [1]` 后全量转 `［］`） |
| **任务标题 / 属性面板标题 / 星云 / 阵营 / 轮次标注** | **全角单书名号 `〈 〉`** | `〈星星直播〉`、`〈金独子集团〉`、`〈主线任务 #1　证明价值〉`、`回归者〈第1,864次〉` | Python 后处理（文本节点 `&lt;...&gt;` / `<...>` 转 `〈〉`） |
| **书名 / 小说标题** | 全角双书名号 `《 》` | `《灭活法》`、`《全知读者视角》` | LLM + QA 校验 |
| **深刻思考 / 内心独白 / 第四面墙 / 记忆故事记录** | 直角单引号 `「 」` | `「我现在晕倒了。」`；若记忆重放内含人物对话，规范保留 **`「“……”」`**（如 `「“依然有许多读者在等待着您的故事呢，作者大人。”」`） | LLM 语义 + Python 配对校验 |
| **外神传音 / 跨维高格位故事传音** | 双直角括号 `『 』` | `『让我看看。终于都聚齐了。』` | LLM 语义（禁止误用于普通书名） |
| **真言（True Voice）/ 强制意志广播** | 黑双括号 `【 】` | `【你的努力只是徒劳。】`（严禁用于普通星座对话） | LLM 语义 + Critic 复核 |
| **白日幽会（Midday Tryst）私聊** | 行首双破折号 `——` | `——没什么。`（不加任何引号或括号） | LLM 语义 + Python 清理句首包裹破折号 |
| **省略号 / 叹号 / 问号** | 全角 `……`（6点）、`！`、`？`、`！？`、`？！` | `……难道是真的！？` | Python 后处理 100% 强制转换 |
| **货币单位 `Coin`** | 首字母大写 **`Coin`**，无复数 `s`，与数字间留 1 空格 | `500 Coin`、`1,000,000 Coin` | Python 后处理正则强制归一化 |
| **系统播报人称与官方句式** | 主角敬称 **“您”**，去冗余“正”字 | `［星座‘……’注视着您。］`、`［您获得 100 Coin 赞助。］`；用`专用技能`、`道具资讯`、`人物资讯`、`登场人物浏览`、`发动`（禁用`激活`） | LLM Prompt + Python 系统框正则修正 + QA W2 |
| **韩文/汉字括号元文本** | 原样保留源文括号注释 | `(遺物)`、`(意態)`、`(학 학(鶴)에 날 현(翾).)` | LLM + QA E7 强制比对源文 |

### 存量精校章（`ch_553`–`ch_590`）无损迁移策略
`ch_553`–`ch_590` 当前在 git 中按早先提交 `3a82a38` 使用了半角 `[ ]`、HTML 实体 `&lt;...&gt;`、小写 `coin` 及少量残余半角 `"`（28 处）。工具链提供独立子命令 `orv migrate-punct --chapters 553-590`：
* **只运行纯确定性 `postprocess` 标点/符号/Entity 对齐，不调用 LLM，不改动任何正文译文措辞**；
* 输出至 `pipeline/work/staging/` 并生成 diff 报告，人工确认后通过 `orv promote` 一次性统一全书格式。

---

## 3. 本地分级构建架构（Staged Local Build）

采用 **四级隔离构建**，确保推理过程、中间状态、审阅暂存与最终发布目录完全解耦，任何中断或故障都不会污染 `orv_sequel/OEBPS/`。

```text
[Stage 0: Freeze]           [Stage 1: Build (-np 1)]         [Stage 2: Stage & Review]      [Stage 3: Promote & EPUB]
.agents/glossary/ ──┐       ir.json (归一化源文+切块)          work/staging/ch_XXXX.xhtml     orv_sequel/OEBPS/ch_XXXX.xhtml
git log (99条改词) ─┼─> data/ ─> Pass 1 (Mode B/C)            work/meta/ch_XXXX.meta.json ─> script/validator.py (XML校验)
proof tag (553-590) ┤        └─> Pass 2 (Critic 补丁)         work/reports/qa_summary.md     build_epub.ps1 (EPUB打包验收)
books/本传 EPUB ────┘        └─> Pass 3 (确定性后处理)        work/reports/diff/*_diff.html
                             └─> Pass 4 (12项QA+定点自修)     data/term_candidates.md
```

### 3.1 四级阶段定义
1. **Stage 0（Freeze / 基线冻结）**：运行 `orv init` 与 `orv mine`，从 `.agents/glossary/`、`git log`、`proof` 标签与官方本传 EPUB 构建只读真源基线：`data/glossary.json`、`data/style_rules_core.md`、`data/proof_exemplars.json`、`data/main_story_anchors.json`、`data/characters.json`。
2. **Stage 1（Build / 单槽多阶段推理）**：严格以 `concurrency = 1`（单槽 `-np 1`）按章节号顺序推进，确保跨章记忆顺滑传递与显存稳定。每章产物落在 `pipeline/work/build/ch_XXXX/`（含 `ir.json`、`pass1_chunks.json`、`critic_patches.json`、`assembled.xhtml`、`qa_report.json`），支持 chunk 级断点续传。
3. **Stage 2（Stage & Review / 门禁暂存与审阅）**：仅当 `qa_errors == 0`（或显式 `--allow-errors` 降级标记）时，以 `.tmp` + `os.replace` 原子写入 `pipeline/work/staging/ch_XXXX.xhtml` 与 `pipeline/work/meta/ch_XXXX.meta.json`，同步更新全局 `qa_summary.md`、三栏可视化 `ch_XXXX_diff.html` 与 `data/term_candidates.md`。
4. **Stage 3（Promote & Package / 晋升合入与打包）**：经人工审阅或抽检后，运行 `orv promote --chapters <range>` 将已通过门禁的 `staging/` 文件原子复制至 `orv_sequel/OEBPS/`，并自动调用 `.\venv\Scripts\python script\validator.py` 进行全量 XML 合法性检查，确认无误后可直接执行 `build_epub.ps1` 生成 EPUB。

### 3.2 内容寻址增量缓存（`ch_XXXX.meta.json`）
为避免“修改一条只出现于第 900 章的新术语却触发全书 500 章重跑”，缓存哈希**按本章实际命中的术语子集计算**：
```json
{
  "chapter": 591,
  "mode": "B",
  "source_sha256": "...",
  "prev_draft_sha256": "...",
  "hit_glossary_ids": ["stigma_01", "constellation_01"],
  "glossary_hit_sha256": "...",
  "style_sha256": "...",
  "prompt_version": "v2.0",
  "model_id": "qwen4-35b-q6_k",
  "qa_errors": 0,
  "qa_warns": 1,
  "draft_fallback_chunks": [2],
  "promoted_at": null
}
```
重跑判定规则：仅当 `source_sha256`、`prev_draft_sha256`、`glossary_hit_sha256`、`style_sha256`、`prompt_version` 完全一致且 `qa_errors == 0` 时自动跳过；当某词条发生译名修改或新增 `forbidden` 时，工具仅检索命中该词条的受影响章节并重跑。

---

## 4. 目录结构与核心模块精确契约

### 4.1 仓库级目录布局
```text
orv_translate/
├── .agents/                         # 上游人类规则与 9 份词表（审批后同步更新）
├── orv_sequel_eng/OEBPS/            # 只读英文源文
├── orv_sequel/OEBPS/                # 主中文译文目录（仅由 promote 更新）
├── books/                           # 官方本传 EPUB + 打包产物
├── script/                          # 现有校验与打包脚本
└── pipeline/                        # 新增工具链根目录
    ├── pyproject.toml
    ├── config.example.yaml
    ├── config.yaml                  # 本地激活配置（gitignore 可选）
    ├── docs/
    │   ├── DESIGN_SPEC.md
    │   └── OPENCODE_TASKS.md
    ├── prompts/
    │   ├── system_core.md
    │   ├── pass1_mode_b.md
    │   ├── pass1_mode_c.md
    │   └── pass2_critic.md
    ├── data/
    │   ├── glossary.json
    │   ├── glossary_audit.md
    │   ├── term_candidates.md
    │   ├── style_rules_core.md
    │   ├── proof_exemplars.json
    │   ├── main_story_anchors.json
    │   ├── characters.json
    │   └── memory/
    │       ├── chapters/            # ch_XXXX.json
    │       └── episodes/            # ep_XXX.md（人工可读可改）
    ├── work/
    │   ├── build/                   # ch_XXXX/ 中间断点文件
    │   ├── staging/                 # 门禁通过待 promote 的 XHTML
    │   ├── meta/                    # ch_XXXX.meta.json
    │   └── reports/
    │       ├── qa_summary.md
    │       └── diff/                # ch_XXXX_diff.html
    ├── src/orv_local/
    │   ├── __init__.py
    │   ├── config.py
    │   ├── glossary.py
    │   ├── corpus_miner.py
    │   ├── source_codec.py
    │   ├── character_state.py
    │   ├── engine.py
    │   ├── postprocess.py
    │   ├── qa.py
    │   ├── diff_review.py
    │   └── cli.py
    └── tests/
        ├── golden/                  # 从 553-590 抽取 5 章回归基准
        └── test_*.py
```

### 4.2 模块级数据结构与接口契约

#### ① `config.py`
* **Models**: `PathsConfig`, `LLMProfile(temperature, min_p, repeat_penalty, top_p, max_tokens, enable_thinking)`, `LLMConfig(base_url, api_key, model, concurrency, n_ctx, timeout_sec, cache_prompt, pass1, critic, extractor)`, `PunctuationPolicy`, `ChunkConfig`, `ModeBConfig`, `QAConfig`, `PipelineConfig`.
* **Functions**:
  * `load_config(path: Path) -> PipelineConfig`（支持相对 `pipeline/` 根目录的路径解析与校验）。

#### ② `glossary.py`
* **Models**:
  * `ForbiddenRule(term: str, scope: Literal["hard", "context"], en_trigger: list[str] = [])`
  * `GlossaryEntry(id: str, en: str, en_variants: list[str], zh: str, forbidden: list[ForbiddenRule], category: str, strict: bool = True, official_ref: str = "", note: str = "")`
  * `GitRename(commit: str, old_zh: str, new_zh: str, commit_msg: str)`
  * `TermCandidate(en: str, suggested_zh: str, category: str, chapters: list[int], sample_en: str, status: Literal["pending", "approved", "rejected"] = "pending")`
* **Key Implementation Details**:
  * **纯 Python 最长匹配优先词形匹配器（`GlossaryMatcher`）**：基于词长降序 Trie / 编译正则（附带英文词边界 `\b` 与 `'s` / `-` 归一化），避免依赖 Windows C 编译器构建 `pyahocorasick` 扩展。
  * **双源融合**：解析 `.agents/glossary/*.md` 全部 9 份词表（自动清洗 `Wansanju` 等重复项、展开 `/` 别名、剥离 `*(...)*` 注释至 `note`），并结合 `mine_git_renames()` 从 99 条历史修正提交中抽取 `old_zh > new_zh`。能自动通过 `new_zh` 关联的写入 `forbidden`，无法唯一关联的写入 `data/glossary_audit.md` 供人工 10 分钟确认。
  * **双层禁用词作用域**：`hard` 词条（如 `星辰遗物`、`恶意辩者`、`脱发义兵长`）全书报 `ERROR`；`context` 词条（如 `激活`、`原著`、`恶灵`）仅在对应英文块命中 `en_trigger` 时报警，防止误报海啸。
* **Public API**:
  * `import_agents_glossary(glossary_dir: Path) -> tuple[list[GlossaryEntry], list[str]]`
  * `mine_git_renames(repo_root: Path) -> list[GitRename]`
  * `build_glossary(agents_dir: Path, repo_root: Path, out_json: Path, audit_md: Path) -> list[GlossaryEntry]`
  * `GlossaryMatcher(entries: list[GlossaryEntry]).match_text(en_text: str) -> list[GlossaryEntry]`
  * `compute_hit_glossary_hash(entries: list[GlossaryEntry]) -> str`
  * `discover_candidates(chapter: int, en_blocks: list[str], zh_blocks: list[str], matcher: GlossaryMatcher) -> list[TermCandidate]`
  * `apply_approved_candidates(candidates_md: Path, glossary_json: Path, agents_dir: Path) -> list[GlossaryEntry]`

#### ③ `corpus_miner.py`
* **Core Logic**:
  * 从 `git tag v553-1057-proof590-20261213` 范围（`ch_553`–`ch_590`）识别每章的精校提交，**过滤掉单次改动 >5 个章节文件的全局 `Ctrl+F` 批量改词提交**，精准取出每章真实的 `(before_proof, after_proof)` 文本对。
  * 使用**单调动态规划对齐**（支持 `1:1`、`1:2`、`2:1` 段落合并与拆分，评分结合字符长度比 + 词干/汉字 bigram Dice 相似度），过滤纯名词替换，提取“去 AI 腔、语序重排、系统句式对齐、角色口吻修正”的高质量样本至 `data/proof_exemplars.json`，并自动标注 5 类场景：`system_panel`、`banter_monologue`、`combat`、`constellation_dialogue`、`memory_playback`。
  * 扫描 `books/全知读者视角*.epub`，提取核心角色台词标本与官方系统播报模板至 `data/main_story_anchors.json`。
* **Public API**:
  * `extract_proof_pairs(repo_root: Path, chapter_range: tuple[int, int]) -> list[ProofExample]`
  * `align_paragraphs_dp(draft_blocks: list[str], proof_blocks: list[str]) -> list[tuple[list[int], list[int]]]`
  * `extract_main_story_anchors(epub_glob: str, out_json: Path) -> dict`

#### ④ `source_codec.py`
* **Models**:
  * `BlockItem(id: str, tag: str, kind: Literal["narration", "dialogue", "memory_dialogue", "system", "heading", "panel_title", "panel_line", "footnote", "hr", "img_only"], text: str, attrs: dict[str, str], parent_group: str | None = None, translatable: bool = True)`
  * `ChapterIR(chapter: int, head_title: str, blocks: list[BlockItem], raw_skeleton_meta: dict)`
  * `ChunkPacket(chunk_id: int, chapter: int, scene_type: str, overlap_en: list[str], overlap_zh: list[str], blocks: list[BlockItem])`
* **Core Logic**:
  * `SourceNormalizer`：若某章段间孤立 `<br/>` 与 `<p>` 比值 `> 0.4`（如 `ch_1050+`），剥离段间机械噪声 `<br/>`，**严格保留** `<br/><hr/><br/>` 场景分隔与 `<p>` 内部 `<br/>`；将 `....` / `......` 归整为 `...`；识别 `「"..."」` 标注为 `memory_dialogue`；把 `<fieldset>` 内部 `<h3>` 与 `<p>` 绑定为 `parent_group` 原子块；锁定 `<aside>`/`<section>`/`<a href>`/`<img>` 的属性与位置。
  * `SceneChunker`：优先在 `<hr/>` 与 `<fieldset>` 边界切块；目标块长 **1,200–2,000 源 tokens（约 25–45 个 `<p>`）**，**严禁在连续双引号/直角引号对话中间切断**；每块附带前 **6–8 个已译块**作为只读上文窗口。
  * `WireCodec`：采用极简行协议（彻底放弃易被 Q4 写坏的嵌套 JSON）：
    ```text
    [P01] 译文内容……
    [P02] 译文内容……
    ```
    严格校验返回 ID 数量、顺序、非空性；失败时触发重试或自动二分拆块降级。
  * `XHTMLRenderer`：按原文档骨架重建合法 XHTML，自动确保 `<head>` 含有 `<link rel="stylesheet" href="style.css" type="text/css" />`，并将 `<title>` 精确同步为译后 `<h2>` 文本。

#### ⑤ `character_state.py`
* **Models**:
  * `CharacterVoiceCard(id: str, names_en: list[str], zh: str, round_variants: dict[str, str], persona_rules: list[str], address_matrix: dict[str, str], voice_samples: list[str])`
  * `ChapterState(chapter: int, episode: str, location: str, present_chars: list[str], active_disguises: dict[str, str], key_events: list[str], tail_en: str, tail_zh: str)`
  * `ChapterMeta`（见 3.2 节）。
* **Functions**:
  * `select_active_characters(en_text: str, chapter: int, cards: list[CharacterVoiceCard], max_chars: int = 8) -> list[CharacterVoiceCard]`
  * `load_memory_context(chapter: int, memory_dir: Path) -> tuple[ChapterState | None, str | None]`（读取 L1 上章末尾 500 字 + L2 上章状态 JSON + L3 所属 Episode Markdown 摘要）
  * `save_chapter_state(...)`、`should_skip_chapter(...)`。

#### ⑥ `engine.py`
* **Mode B 反锚定机制（Anti-Anchoring）**：
  * 对存量现有中文块计算 `draft_health_score(en_blocks, old_zh_blocks)`（评估段落数量偏差、英文残留、乱码、异常长度比、标点崩溃率）。
  * 若评分 `< 0.65`，**自动将该 chunk 降级切为 Mode C（无参考盲翻）**，避免模型被劣质初翻带偏；正常分块则以 `EN 为唯一真值，旧译作为待批判草稿` 输入。
* **两阶段串行推理**：
  * **Pass 1（主生成 / 二润）**：`thinking=off`（或 `eval` 对比 `low`），`temperature=0.35`, `min_p=0.05`, `repeat_penalty=1.05`, `cache_prompt=true`。
  * **Pass 2（Critic 精校官）**：`thinking=on`, `temperature=0.15`。以独立审阅视角核对 `EN + Pass 1 译文 + 出场声纹卡 + 命中术语`，仅输出存在 **AI 水词加戏 / 角色 OOC / 漏误译 / 系统模板偏差** 的稀疏修改补丁：
    ```text
    [P07] 手上再次狠狠一刺。 | 原因: 删去多余的"我"与"爆发出一声"AI加戏
    ```
  * **Pass 4（QA 触发局部自修）**：若某 chunk 在后处理与 QA 中触发 `ERROR`，携带具体报错回炉重修该 chunk（上限 2 次；仍失败则二分拆块重译）。

#### ⑦ `postprocess.py`
100% 确定性 Python 规则管道（按顺序幂等执行，彻底剥离 LLM 的标点负担）：
1. **文本节点与标签隔离**：仅作用于文本节点/块内容，绝不碰 HTML 标签属性与结构。
2. **空白与省略号/叹号/问号**：连续 3 个以上英文点 `...` / `......` → `……`；中文句内半角 `!`/`?` → 全角 `！`/`？`（保留纯英文 URL/编号除外）。
3. **ASCII 引号配对全角化**：将残留半角 `"` / `'` 按栈配对转为 `“ ”` / `‘ ’`（保留英文缩写如 `It's`、`I'm` 若在白名单中，正常中文语境全转）。
4. **系统方括号全角化**：将 `[...]` 转为 `［...］`，**严格豁免脚注锚点** `Note [1]`、`[NOTE 1]`、`注 [1]`、`注[1]`。
5. **星云/任务单书名号**：将文本内容中的 `&lt;...&gt;` 或 `<...>`（如 `<星星直播>`、`&lt;Main Scenario #1&gt;` 等非 HTML 标签）统一转为全角 `〈...〉`（完美规避 XML 转义风险）。
6. **句首冗余破折号清理**：清除对话或独白开头的包裹型破折号（如 `“——` → `“`、`「——` → `「`），**严格保留**句尾打断/拉长 `——`（如 `“我——”`）以及行首独立白日幽会私聊 `——`。
7. **`Coin` 规范化**：将 `\bcoins?\b`（大小写不敏感，排除普通英文句子白名单外）统一转为 `Coin`，并在中文字符/数字与 `Coin` 之间规范化空格（如 `500Coin` → `500 Coin`、`获得100 Coin` → `获得 100 Coin`）。
8. **系统框句式微调**：在 `［...］` 内部将 `正注视着` → `注视着`、`注视着你` → `注视着您`、`获得了` 后的 `你` 视常见官方模板修正为 `您`。
9. **`<title>` 同步**：强制同步 `<head><title>` 与译后 `<h2>` 一致。

#### ⑧ `qa.py` & `diff_review.py`
**12 项确定性检查（8 `ERROR` + 4 `WARN`）**：
* **ERROR（阻断级，必须自动修复或人工介入）**：
  * `E1` DOM 与 XML 合法性（复用 `script/validator.py` 逻辑，校验 `<fieldset>`/`<aside>`/`<a>`/`<img>` 数量与关键属性零丢失）
  * `E2` `strict=true` 命中术语未出现指定中文译名
  * `E3` `hard` 级禁用词回归（扫描译文全文）
  * `E4` 英文残留（连续 ≥ 3 个拉丁词，排除白名单 `Coin`、`ORV`、`Steam`、`NEP`、`BE`、`DF`、`SS` 等）
  * `E5` 长度比异常（非极短句块 `zh_chars / en_words` 超出 `[0.8, 3.8]`）与 n-gram 复读死循环检测
  * `E6` 引号/括号成对平衡校验（`“”`、`‘’`、`「」`、`『』`、`［］`、`【】`、`〈〉`、`《》`，允许合法的 `「“……”」`）
  * `E7` 源文括号内汉字/韩文元文本保留检查（如 `遺物`、`意態`、韩文注释）
  * `E8` `<title>` 与 `<h2>` 缺失或不一致
* **WARN（告警级，汇总抽检）**：
  * `W1` `context` 级禁用词告警（仅当对应英文块命中 `en_trigger` 时触发）
  * `W2` 系统框 `［...］` 内残留第二人称 `你`（未用 `您`）
  * `W3` AI 水词密度告警（统计 `瞬间`、`剧烈`、`滔天`、`面若寒霜`、`宛如`、`极其`、`猛然`、`令人窒息` 等每千字出现频次）
  * `W4` 同章内同一角色出现多种别名分裂

**三栏审阅页（`diff_review.py`）**：
为每章生成零外部依赖的自包含静态 HTML（`work/reports/diff/ch_XXXX_diff.html`），并排展示 **英文源文 | 旧初翻 | 新精校**，标注 Critic 修改段落与理由、QA 告警徽章，支持按告警过滤跳转。

#### ⑨ `cli.py`
基于 `typer` 提供统一 CLI：
* `orv init`：构建 `glossary.json` + `glossary_audit.md` + 目录初始化
* `orv mine`：挖掘 `proof` 标签精校范例与官方本传台词锚点
* `orv migrate-punct --chapters 553-590`：无损标点对齐官方本传
* `orv eval [--model ...] [--chapters ...]`：跑黄金 5 章并输出模型/量化对比表
* `orv run --mode B|C --chapters 591-650 [--force]`：单槽运行构建流水线
* `orv qa [--chapters ...]`：重跑 QA 与汇总报告
* `orv terms list|apply`：查看与审批 `term_candidates.md` 回写双词表
* `orv promote --chapters ...`：将 `staging/` 合入 `orv_sequel/OEBPS/` 并运行 `script/validator.py`

---

## 5. Prompt 架构与防漂移 Token 预算表

严格将每次请求的输入上下文锁定在 **6,000–11,000 tokens** 的黄金注意力区间（远低于 24k `n_ctx`，彻底杜绝 256k 长上下文规则遗忘），并保持前缀静态以命中 `llama.cpp` KV Cache：

| 层次 | 内容构成 | 缓存特性 | Token 上限 |
|---|---|---|---|
| **Prefix（静态）** | `system_core.md`（角色定位 + `[P01]` 线协议 + `style_rules_core.md` 硬红线） | 全局 KV Cache 跨章复用 | **≤ 1,500** |
| **Suffix-1** | 本章命中术语表（仅注入 `GlossaryMatcher` 命中的 `en -> zh` + 对应 `forbidden`） | 按章稳定 | ≤ 800 |
| **Suffix-2** | 本章出场角色声纹卡（仅注入出场的 3–8 名角色） | 按章/块稳定 | ≤ 600 |
| **Suffix-3** | 动态检索的场景范例（3–4 条来自 `proof_exemplars.json` 的 bad→good 对照） | 按块动态 | ≤ 500 |
| **Suffix-4** | L1 跨章末尾 + L2 上章状态 + L3 Episode 摘要 + 上文只读窗口（6–8 块） | 按块滑动 | ≤ 1,500 |
| **Suffix-5** | 待处理核心块（Mode C 为 EN；Mode B 为 EN + 待批判旧译） | 按块变化 | 1,500–4,500 |
| **合计总输入** | — | — | **~6,400–9,400** |

### 核心 Prompt 骨架约定
* **Pass 1 (Mode C)**：要求仅输出 `[Pxx] 译文`；禁止合并或丢失段落编号；遇到 `<fieldset>` / `memory_dialogue` 块保持对应括号语境；遇到未入库专名暂译并在末尾可选附加 `[TERM] EN -> ZH`（不污染正文块）。
* **Pass 1 (Mode B 反锚定)**：明确告知模型「旧译为有缺陷的初翻草稿，仅作词汇参考；**英文源文为唯一语义真值**，必须果断删去旧译中的“瞬间/剧烈/宛如/滔天”等 AI 堆砌废话，按角色声纹卡重写失真台词」。
* **Pass 2 (Critic)**：仅返回需要修改的 `[Pxx] 改写后正文 | 原因: ...`；若某块已自然贴合且无 OOC/错漏，直接跳过输出 `NO_CHANGE`。

---

## 6. 硬件推理配置与模型评测方案

### 6.1 硬件特征与 `llama-server` 推荐参数
硬件：**AMD RX 9070 XT (16GB VRAM) + Ryzen 7 9800X3D + 48GB DDR5 RAM**（合计 64GB 内存预算，时间成本不敏感）。
* **核心原则**：**坚决关闭多槽并发（`-np 1`）**，**主动把上下文压到 `24576`（24k）**，配合量化 KV Cache（`q8_0`），将全部 16GB 显存优先喂给**高量化精度或更大参数量的模型权重**与注意力层，热专家放 VRAM、其余专家借助 `--n-cpu-moe` 走 DDR5。
* **推荐 `llama-server` 启动模板**：
  ```powershell
  llama-server.exe -m <model_path.gguf> `
    --port 8080 -np 1 -c 24576 -fa on `
    --cache-type-k q8_0 --cache-type-v q8_0 `
    --n-cpu-moe <N_tuned_for_16GB_VRAM> `
    --slot-prompt-similarity 0.5
  ```

### 6.2 模型与量化选型评测（`orv eval`）
从 `ch_553`–`ch_590` 中挑选 **5 章黄金基准集**（覆盖：系统面板密集章 `ch_556` / `ch_585`、喜剧吐槽与脚注章 `ch_553`、高密战斗章 `ch_589`、记忆嵌套与多线交互章 `ch_590`），对以下候选配置跑盲测，结合 QA 自动打分 + 人工审阅 `diff_review.html` 拍板：
1. **对照组 A1**：`qwen4-35b-Q4_K_L`（当前基线，观察 Q4 在长句润色与复读上的底线）。
2. **优先升级组 A2（强烈推荐）**：`qwen4-35b-Q6_K`（~29GB）或 `Q8_0`（~37GB）。在 16GB+48GB 硬件上完全游刃有余，能显著降低 Q4 的词汇贫乏、套话复读与偶发漏翻。
3. **高阶上限组 B**：70B 级稠密模型 `Q4_K_M`（~42–48GB）或 80B–120B 级大 MoE 模型 `Q4_K_M`（通过 `--n-cpu-moe` 跑 10–25 t/s，检验复杂韩式隐喻与角色性格张力的天花板）。
4. **Thinking 消融测试**：对比 `Pass 1 (thinking=off vs low)` 与 `Pass 2 Critic (thinking=on)` 的文笔流畅度与改写精准度。

---

## 7. 依赖清单与分阶段落地顺序

### 7.1 运行环境依赖（直接安装进现有 `venv/`）
```text
lxml>=5.2
pydantic>=2.7
pyyaml>=6.0
httpx>=0.27
typer>=0.12
rich>=13.7
pytest>=8.0
pytest-asyncio>=0.23
```
> 注：故意不引入需要 MSVC C 编译器的 `pyahocorasick` 原生包，由 `glossary.py` 内置纯 Python 词长降序 Trie/正则匹配器，保证 Windows + Python 3.13 零编译痛点。

### 7.2 分阶段实施路线
1. **阶段 1（基建与规则后处理，可卸载 `opencode + qwen4`）**：完成脚手架 `config.py`、`postprocess.py`、`source_codec.py`、`glossary.py` 及对应单元测试。
2. **阶段 2（质检、可视化与记忆状态，可卸载 `opencode + qwen4`）**：完成 `qa.py`、`diff_review.py`、`character_state.py`、`cli.py`。
3. **阶段 3（核心算法与提示词工程，强模型主导）**：编写 `prompts/` 4 份提示词与 `data/style_rules_core.md`、核定核心 15 角色 `characters.json`、实现 `corpus_miner.py` 与 `engine.py`。
4. **阶段 4（试跑与选型验收）**：运行 `orv init` → `orv mine` → `orv eval`（5 章盲测选模型）→ `orv migrate-punct --chapters 553-590` → 试跑 `ch_591`–`ch_600` 人工精审微调 → 挂机批跑全书 `ch_591`–`ch_1057` 与后续 `ch_1058+`。
