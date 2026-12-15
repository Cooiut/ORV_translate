# `opencode + qwen4` 任务卸载与分工执行手册

> 本手册明确划分 **Tier A（强模型/人工把关）** 与 **Tier B（安全卸载给 `opencode + qwen4` 执行）** 的边界，并为每一个 Tier B 工单提供隔离上下文、文件白名单、精确契约与确定性 `pytest` 验收指令，防止本地模型因上下文膨胀产生幻觉或破坏既有仓库文件。

---

## 一、Tier A vs Tier B 分工总表

### Tier A：保留给强模型 / 人工（高耦合、强语义、无单测可完全覆盖）
| 编号 | 模块 / 资产 | 不卸载的原因 |
|---|---|---|
| **A1** | `docs/DESIGN_SPEC.md` 与总体接口契约 | 已完成，作为全局唯一设计真源 |
| **A2** | `prompts/*.md` 与 `data/style_rules_core.md` | 文学语感、反锚定指令与 1500 token 极致压缩极其吃推理与文笔审美 |
| **A3** | 核心 15 名角色声纹卡 `data/characters.json` | 需结合 ORV 本传与外传（第41轮 vs 第1864轮、千仁浩马甲、雪原金独子）精准刻画 |
| **A4** | `src/orv_local/corpus_miner.py`、`src/orv_local/engine.py` | 涉及动态规划跨段对齐与异步 LLM 重试/Critic 补丁融合状态机，联调后执行 `orv eval` |

### Tier B：卸载给 `opencode + qwen4`（边界清晰、纯确定性逻辑、100% pytest 验真）
| 工单 | 目标模块 | 依赖前置 | 并发组 |
|---|---|---|---|
| **T1** | `pyproject.toml` + `src/orv_local/config.py` + `tests/test_config.py` | 无 | 第 1 批（独立起点） |
| **T2** | `src/orv_local/postprocess.py` + `tests/test_postprocess.py` | T1 | 第 2 批（可与 T3/T4/T7 并行） |
| **T3** | `src/orv_local/source_codec.py` + `tests/test_source_codec.py` | T1 | 第 2 批（可并行） |
| **T4** | `src/orv_local/glossary.py` + `tests/test_glossary.py` | T1 | 第 2 批（可并行） |
| **T5** | `src/orv_local/qa.py` + `tests/test_qa.py` | T1, T3, T4 | 第 3 批（可与 T6 并行） |
| **T6** | `src/orv_local/diff_review.py` + `tests/test_diff_review.py` | T1 | 第 3 批（可与 T5 并行） |
| **T7** | `src/orv_local/character_state.py` + `tests/test_character_state.py` | T1 | 第 2 批（可并行） |
| **T8** | `src/orv_local/cli.py` + `tests/test_cli.py` | T2–T7 | 第 4 批（收口） |

---

## 二、给 `opencode` 的全局铁律（每次派单必附）

1. **严禁修改 `pipeline/` 之外的任何仓库文件**（严禁碰 `orv_sequel/`、`orv_sequel_eng/`、`.agents/`、`script/`、`books/`）。
2. **严禁吞并或更改 `DESIGN_SPEC.md` 已定死的 Pydantic 字段名、函数签名或符号标准**；若发现无法自洽之处，立刻停止并向用户汇报，不得擅自更改 Schema。
3. **每次只做一个工单，只读取手册指定的文件切片**，不要让 `qwen4` 一次性通读全仓或所有 505 章。
4. **测试驱动验收**：必须使用项目现有的 `..\venv\Scripts\python.exe -m pytest` 跑通对应单测，全部绿灯才算完成。

---

## 三、Tier B 工单详细拆解（T1–T8）

### 工单 T1：项目脚手架与配置模块 `config.py`
* **前置依赖**：无
* **允许写入文件**：
  * `pipeline/pyproject.toml`
  * `pipeline/src/orv_local/__init__.py`
  * `pipeline/src/orv_local/config.py`
  * `pipeline/tests/test_config.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 4.1、4.2①、7.1 节，以及 `pipeline/config.example.yaml`。
* **核心要求**：
  * `pyproject.toml` 配置 `src` 布局与控制台入口 `orv = "orv_local.cli:app"`，依赖按 `DESIGN_SPEC.md` 7.1 列出。
  * `config.py` 使用 Pydantic v2 定义 `PathsConfig`、`LLMProfile`、`LLMConfig`、`PunctuationPolicy`、`ChunkConfig`、`ModeBConfig`、`QAConfig`、`PipelineConfig`，并实现 `load_config(path: Path) -> PipelineConfig`，能将相对路径稳健解析为基于配置文件所在目录（`pipeline/`）的绝对 `Path`。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pip install -e . --no-deps
  ..\venv\Scripts\python.exe -m pytest tests/test_config.py -v
  ```
* **Done 定义**：成功加载 `config.example.yaml`，校验非法配置（如 `concurrency < 1` 或 `length_ratio_min >= length_ratio_max`）能抛出 `ValidationError`，单测全绿。

---

### 工单 T2：官方本传确定性后处理器 `postprocess.py`
* **前置依赖**：T1
* **允许写入文件**：
  * `pipeline/src/orv_local/postprocess.py`
  * `pipeline/tests/test_postprocess.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 2 节、第 4.2⑦ 节。
* **核心要求与必测边界条件**：
  * 实现 `postprocess_text_block(text: str, policy: PunctuationPolicy, block_kind: str = "narration") -> str` 与 `postprocess_xhtml(xhtml: str, policy: PunctuationPolicy) -> str`（用于 `migrate-punct` 对整篇 XHTML 做无损标点对齐）。
  * **边界 1（绝不破坏 HTML 结构）**：只处理文本节点，`<p class="...">`、`&amp;`、`href="#note1"` 等标签与属性严禁被引号/尖括号替换误伤。
  * **边界 2（脚注免误伤）**：`Note [1]`、`[NOTE 1]`、`注 [1]`、`注[1]` 必须保留半角 `[1]`，不得变成 `［1］`；其余系统框 `[...]` 转为 `［...］`。
  * **边界 3（单书名号转换）**：文本节点中的 `&lt;星星直播&gt;` / `<金独子集团>` 转为 `〈星星直播〉` / `〈金独子集团〉`。
  * **边界 4（嵌套引号保留）**：合法记忆台词 `「“依然有许多读者……”」` 必须原样保留，不得剥离内层 `“”` 或外层 `「」`。
  * **边界 5（破折号区分）**：`“——你好”` → `“你好”`（清除句首包裹破折号）；`“我——”` 保留句尾打断；独立行首 `——是我。`（白日幽会）完整保留。
  * **边界 6（`Coin` 归一化）**：`100coin` / `500 coins` / `1,000,000 coin` → `100 Coin` / `500 Coin` / `1,000,000 Coin`；且保证幂等性（连续运行两次结果完全相同）。
  * **边界 7（系统框敬称与“正”字）**：仅在 `［...］` 内部将 `正注视着` → `注视着`、`注视着你` → `注视着您`。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_postprocess.py -v
  ```
* **Done 定义**：覆盖上述全部 7 个边界的单元测试 + 幂等性测试全部通过，并在 `ch_553.xhtml` 与 `ch_585.xhtml` 的 dry-run 测试中 XML 解析零报错。

---

### 工单 T3：源文归一化、场景切块与 `[P01]` 编解码器 `source_codec.py`
* **前置依赖**：T1
* **允许写入文件**：
  * `pipeline/src/orv_local/source_codec.py`
  * `pipeline/tests/test_source_codec.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 1.2–1.3 节、第 4.2④ 节；对照只读样本 `orv_sequel_eng/OEBPS/ch_553.xhtml`（前 100 行 + 末尾 `aside`）、`ch_585.xhtml`（`fieldset` 片段）、`ch_1057.xhtml`（前 60 行高频 `<br/>` 与 `「"..."」`）。
* **核心要求与必测边界条件**：
  * 使用 `lxml.etree`（严格 XML/XHTML 解析）实现：
    * `parse_chapter_ir(xhtml_path: Path, chapter: int, br_noise_threshold: float = 0.4) -> ChapterIR`
    * `chunk_ir(ir: ChapterIR, target_tokens: int = 1600, max_tokens: int = 2200, overlap_blocks: int = 6) -> list[ChunkPacket]`
    * `encode_wire_blocks(blocks: list[BlockItem]) -> str` / `decode_wire_blocks(raw_text: str, expected_ids: list[str]) -> dict[str, str]`
    * `render_xhtml(ir: ChapterIR, translated_map: dict[str, str]) -> str`
  * **边界 1（机械 `<br/>` 清洗）**：`ch_1057` 段间孤立 `<br/>` 被自动剥离，但 `<br/><hr/><br/>` 场景分隔符与 `<p>` 内部 `<br/>` 必须原样保留。
  * **边界 2（`<fieldset>` / `<aside>` / `<a>`）**：`fieldset` 内的 `<h3>` 和 `<p>` 同属一个 `parent_group`；`<aside id="note1" epub:type="footnote">` 与 `<a href="#note1">` 的属性严禁丢弃；译文输出自动包含 `<link rel="stylesheet" href="style.css" type="text/css" />` 且 `<title>` 同步译后 `<h2>`。
  * **边界 3（不拦腰截断对话）**：切块遇到连续对话段落时向前后滑窗寻找叙述句或 `<hr/>` 边界。
  * **边界 4（`WireCodec` 容错与校验）**：能处理模型偶尔在译文前加说明废话的情况（提取 `[P01]`..`[Pnn]`），但若缺号、重号或空译文则抛出明确的 `WireDecodeError`。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_source_codec.py -v
  ```
* **Done 定义**：用真实 `ch_553`、`ch_585`、`ch_1057` 完成解析 → 原样回填渲染的往返测试（Round-trip XML parity）全部通过。

---

### 工单 T4：双源术语库管理与匹配器 `glossary.py`
* **前置依赖**：T1
* **允许写入文件**：
  * `pipeline/src/orv_local/glossary.py`
  * `pipeline/tests/test_glossary.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 4.2② 节；只读 `.agents/glossary/core.md` 与 `modifiers.md`。
* **核心要求**：
  * 实现 `import_agents_glossary()`：解析 9 份 `.md` 文件，按 `->` 拆分，展开 `/` 多别名到 `en_variants`，自动提取 `*(...)*` 注释到 `note`，自动去重 `Wansanju`（合并注解并记录冲突报告）。
  * 实现 `mine_git_renames()`：调用 `git log --format=%H|%s` 扫描含 `>` 的提交，拆解 `A>B`、`A、B -> C` 模式为 `GitRename` 列表。
  * 实现 `build_glossary()`：合并两者，输出 `data/glossary.json` 与待人工确认未归属改名项的 `data/glossary_audit.md`。
  * 实现纯 Python 最长匹配优先 `GlossaryMatcher`（支持大小写敏感开关、`en_variants`、复数 `s`/`es` 及 `'s` 所有格，长词如 `King of No Killing` 必须压制短词 `King`）。
  * 实现 `compute_hit_glossary_hash()`、`discover_candidates()` 与 `apply_approved_candidates()`。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_glossary.py -v
  ```
* **Done 定义**：对真实 `.agents/glossary/` 588 行零报错解析，准确抓取历史改名记录，长短词抢占测试与候选词写回测试全绿。

---

### 工单 T5：12 项确定性 QA 引擎 `qa.py`
* **前置依赖**：T1, T3, T4
* **允许写入文件**：
  * `pipeline/src/orv_local/qa.py`
  * `pipeline/tests/test_qa.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 4.2⑧ 节。
* **核心要求**：
  * 实现全部 8 项 `ERROR`（`E1`–`E8`）与 4 项 `WARN`（`W1`–`W4`）检查函数及统一入口 `run_chapter_qa(...) -> QAReport`。
  * 实现 `write_qa_report_json()` 与全书汇总表生成器 `write_qa_summary_md(reports, out_md)`（按 `error_count` 降序、`warn_count` 降序排列）。
  * 重点边界：
    * `E4` 英文残留必须排除白名单与 XML 属性/标签内部拉丁字母；
    * `E5` 长度比异常跳过源词数 `< 4` 的极短叹词块（如 `"And."` -> `“然后。”`），n-gram 复读检测应能精准抓出 4+ 次连续重复短语；
    * `E7` 源文 `(...)` 内含汉字（`\u4e00-\u9fff`）或韩文（`\uac00-\ud7af`）时，核对译文是否保留；
    * `W1` `context` 禁用词仅在对应区块英文命中 `en_trigger` 时才触发。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_qa.py -v
  ```
* **Done 定义**：12 条规则各自有正例（PASS）与反例（命中）单元测试，并能直接对 `ch_585.xhtml` 跑出完整 `QAReport`。

---

### 工单 T6：三栏可视化审阅页生成器 `diff_review.py`
* **前置依赖**：T1
* **允许写入文件**：
  * `pipeline/src/orv_local/diff_review.py`
  * `pipeline/tests/test_diff_review.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 3.2、4.2⑧ 节。
* **核心要求**：
  * 生成纯自包含、零外部 CDN 依赖的静态单文件 HTML（内嵌精简 CSS + JS 过滤器）。
  * 三栏并排展示：`Block ID + 类型 | 英文源文 | 旧中文初翻（Mode C 时显示为空） | 新精校译文（字符级 diff 高亮增删）`。
  * 顶部展示本章 QA 汇总徽章（`ERROR` / `WARN` 计数及跳转锚点），每段可展示 `Critic` 修改原因卡片。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_diff_review.py -v
  ```
* **Done 定义**：生成 HTML 可被 `lxml.html` 合法解析，特殊字符 `<`、`>`、`&` 正确转义，无 XSS/标签断裂。

---

### 工单 T7：角色声纹卡与三层记忆缓存模块 `character_state.py`
* **前置依赖**：T1
* **允许写入文件**：
  * `pipeline/src/orv_local/character_state.py`
  * `pipeline/tests/test_character_state.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 3.2 节、第 4.2⑤ 节。
* **核心要求**：
  * 定义 Pydantic 模型 `CharacterVoiceCard`、`ChapterState`、`ChapterMeta`。
  * 实现 `select_active_characters(en_text, chapter, cards, max_chars=8)`：按匹配频次与角色权重选出本章出场核心角色，并在 `round_variants` 中根据章节范围提示当前轮回/马甲状态（例如第 41 轮 vs 第 1864 轮刘众赫、千仁浩马甲）。
  * 实现 L1/L2/L3 记忆读写（`data/memory/chapters/ch_XXXX.json` 与 `episodes/ep_XXX.md`）以及内容寻址增量判断 `should_skip_chapter(meta, current_hashes, force)`。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_character_state.py -v
  ```
* **Done 定义**：单测覆盖按章人数截断（≤8 人）、缓存命中跳过与命中术语变更精准失效逻辑。

---

### 工单 T8：统一 CLI 胶水层 `cli.py`
* **前置依赖**：T2–T7（注：`mine`、`eval`、`run` 若在 A4 完成前尚未就绪，先挂载清晰的占位检查并提示待 Tier A 接入；`init`、`migrate-punct`、`qa`、`terms`、`promote` 必须完整可用）
* **允许写入文件**：
  * `pipeline/src/orv_local/cli.py`
  * `pipeline/tests/test_cli.py`
* **只读上下文**：`pipeline/docs/DESIGN_SPEC.md` 第 3、4.2⑨ 节。
* **核心要求**：
  * 基于 `typer` + `rich` 实现章节区间解析器（支持 `591`、`591-610`、`553,585,591-600`）。
  * `promote` 命令必须检查 `staging/` 目标文件 `qa_errors == 0`，以原子拷贝写入 `orv_sequel/OEBPS/`，并在最后自动调用 `script/validator.py`（通过子进程运行 `..\venv\Scripts\python.exe`）。
* **验收命令**：
  ```powershell
  cd pipeline
  ..\venv\Scripts\python.exe -m pytest tests/test_cli.py -v
  ..\venv\Scripts\python.exe -m orv_local.cli --help
  ```
* **Done 定义**：`--help` 正常输出，全部子命令参数解析、章节解析与在临时沙盒目录模拟的 `migrate-punct` / `promote` 端到端单测全部绿灯。

---

## 四、复制即用的 `opencode` 标准派单 Prompt 模板

每次在 `opencode` 中让本地 `qwen4` 领一个 Tier B 工单时，直接复制以下模板并替换 `<TX>` 部分：

```text
请严格执行工单 <TX>（见 pipeline/docs/OPENCODE_TASKS.md）。

硬性执行边界：
1. 你只允许阅读 pipeline/docs/DESIGN_SPEC.md 中工单 <TX> 指定的章节，以及该工单列出的只读样例切片。禁止全仓扫描。
2. 你只允许创建或修改工单 <TX> 名单内的文件，绝对禁止修改 orv_sequel/、orv_sequel_eng/、.agents/、script/ 下的任何文件。
3. 所有 Pydantic 模型字段名、函数签名、标点规则必须 100% 遵循 DESIGN_SPEC.md，不得擅自重命名或删改。若发现接口矛盾，立即停止并向我报告。
4. 写完代码与测试后，必须使用 `..\venv\Scripts\python.exe -m pytest <test_file> -v` 在 pipeline/ 目录下运行测试并确认全部通过后再回复。
```
