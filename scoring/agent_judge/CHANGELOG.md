# BidBench 评标引擎版本演进与改动日志（`scoring/agent_judge`）

本文件记录评标引擎各正式与校准迭代版本的改动背景、涉及文件、解决的问题及实测副作用复盘。所有版本切换均绑定 `PIPELINE_RELEASE_VERSION` 与代码/提示词/Schema SHA-256 承诺指纹，由 `verify_run_bundle.py` 强制执行零信任一致性校验。

---

## `v4.2.3`（`cross_panel_v4` · 2026-12-29）——云端轻量 Release 证据包 `manifests/` 页图边界离线复核闭环修复

### 改动背景与内容
- 在 `wangxiaoshao1998-hue/bidbench` 首次 GitHub Actions 全链路真机实测（`CAL_2026-12-29_SMOKE01`）后下载 Release 归档包离线复核时发现：`judge.yml` 为将 `judging-evidence-bundle.tar.gz` 控制在轻量级体积（剔除数百 MB 的 `pages/*.jpg`），未拷入 `manifests/` 目录，且 `orchestrator.py` 的 `evidence_index()` 仅扫描物理 `pages/*.jpg` 而未在 `pages/` 被精简剥离时回退读取 `manifests/{aid}_manifest.json`（及 `tender_manifest.json`）中的 `rendered_page_count`，导致外部下载轻量证据包离线校验 `visual_observation` 视觉观察引文时误报 `missing page image`。
- **最小修复**：① `judge.yml` 打包 `judging-evidence-bundle.tar.gz` 时一并收入 `manifests` 目录；② `evidence_index()` 在 `pages/` 目录不存在的轻量归档包模式下精确从 `manifests/{aid}_manifest.json` 与 `tender_manifest.json` 恢复渲染页号集合（在线跑分 `pages/` 存在时仍 100% 强制校验物理 `.jpg` 文件），版本号升至 `v4.2.3`。

---

## `v4.2.2`（`cross_panel_v4` · 2026-12-29）——正式赛云端统一采用纯 OpenAI `GPT-6.3 Astra max` 独立多席位（`codex,codex`）

### 改动背景与内容
- 结合 4 场 16 份标书实测统计（`GPT-6.3 Astra max` 独立双席位非重合补盲率 `18.8%` 高于异构副席位 `6.6%~12.5%`，且无需引入第二套云端 API 密钥与额外第三方 CLI 依赖），正式赛季云端公开流水线统一收敛为 **100% 纯 OpenAI `gpt-6.3-astra @ max` 物理隔离多席位盲评（`probe_backends="codex,codex"`）**，由单一专用 ChatGPT Pro 订阅（`CODEX_AUTH_JSON_B64`）零新增成本驱动。
- **最小改动清单**：
  1. `orchestrator.py` 默认 `probe_backends` 由 `codex,pi-neon` 切换为 `codex,codex`，版本号升至 `v4.2.2`（6 份角色提示词与 5 份 Schema 零改动）；
  2. `workflows/lock-rubric.yml`、`workflows/judge.yml` 与 `codex_sub_helper.py` 默认裁判模型统一升级至 `gpt-6.3-astra @ max`（`@openai/codex@0.180.0`），显式锁定 `--probe-backends "codex,codex"` 并挂载跨仓续期同步密钥 `AUTH_SYNC_MASTER_KEY`。

---

## `v4.2.1`（`cross_panel_v4` · 2026-12-29）——引文分词器百分号换行接列表序号边界修正

### 改动背景与内容
- 在东莞科学馆校准场（`CAL_2026-12-23_HIST01`）实测中发现：当原文上一行以百分号结尾、换行紧接带括号数字序号时（如 `（3）动力设施维修及时率100%；\n（4）电梯困人到场处理时间小于 3 分钟；`），`orchestrator.py` 的 `normalize_for_quote_match` 原拆分正则 `(?<=\d)[^\w+.%≤≥<>-]+(?=\d)` 因 `%` 非数字而未切开边界，将 `100%` 与下一行序号 `4` 粘连为 `100%4`，进而导致 `quote_term_matches` 的左数字边界断言误拒带行首 `（4）` 的逐字原文引用。
- **最小修复**：仅将 `normalize_for_quote_match` 拆分前瞻由 `(?<=\d)` 扩充 1 字符为 `(?<=[\d%])`，版本号升至 `v4.2.1`，并在 `test_judge.py` 的 `test_real_list_and_table_numeric_boundaries` 中补充回归断言（6 份角色提示词与 5 份 Schema 零改动）。

---

## `v4.2`（`cross_panel_v4` · 2026-12-21）——母法还原去过拟合与扣分证据汇总补漏

### 改动目标
在不改变 `v4.1` 已验证有效的 5 步流程骨架、切块统计、并发机制与 Stage 4 收权边界的前提下：
1. 彻底清除提示词中针对前期两道校准题（昆明施工题、黑龙江音视频包装题）留下的个案过拟合解释词，恢复源自国家招投标/政府采购法规与 132 份真实财政行政裁决逐案校准的完整 4 条通用 `P0` 母法；
2. 修复最终报告汇总时漏装评委 `counter_quotes`（扣分/反面铁证引文）及 Stage 4 跨卷混塞无关撞页引文两处确定性机械疏漏；
3. 引入显式发行版本号 `v4.2` 并纳入离线复核门禁。

### 具体改动清单
1. **`agents/{probe,cross_scorer,cross_compliance,cross_verifier}.md`（提示词母法还原与去过拟合）**：
   - 4 个评审角色统一恢复完整 4 条通用 `P0` 母法（含中立宽严、分档达标制与列明缺陷扣分制区分、跨计分项独立核对本项条件不连带扣分、从采购需求逐项反查漏答、技术错漏按原稿认严禁猜原意代改、同一对象/阶段/条件下前后冲突或通过附条件/免责/转责及后文具体安排实质削弱原承诺按实际可证程度认定、三层后果独立、同一尺度与等效路径，以及匿名评测必需的私密留白/脱敏重排免扣与原版页图优先准则）；
   - 保留 `v4` 法源顺位升级（`以 tender/ 招标文件原件为准，效力高于 locked_rubric.json 的概括`），并剔除旧版 `P0` 中早期实测留下的`（含……格式/书签问题）`个案括号；
   - 删除 `cross_scorer.md` 与 `cross_verifier.md`《交卷要求》中针对昆明施工题的`“工艺时长、资源产能与作业时间窗……关键工序时长、进撤场窗口或产能按自身方案无法执行的不得评入要求完整可行的中高分档”`越表封顶词、针对黑龙江提前交付题的`“最终达标移交日未实际提前则提前交付计 0 分，不得因排期矛盾已在保障项扣分而仍按函面加分”`判例词，以及 `cross_verifier.md` 撞页括号中的`“或图文错配”`个案词。
2. **`agents/{rubric_extractor,rubric_arbitrator}.md`（提表准则去冗余补丁）**：
   - 删除第 3 条末尾冗余套娃括号`（原条款同时明定赔偿责任与响应无效的除外）`，保留通用的“无明示响应无效或废标后果的单纯违约金/评分扣分条款禁止借总则套话跨章升格为整标否决规则”。
3. **`orchestrator.py` & `verify_run_bundle.py` & `test_judge.py`（确定性汇总补漏与版本门禁）**：
   - 新增 `PIPELINE_RELEASE_VERSION = "v4.2"`，写入 `pipeline_version.json`、`final_summary.json`、`rubric_prelock_commitment.json`、厂商 `scorecard.json`、Markdown 报告头部及流水线代码承诺哈希，并由 `verify_run_bundle.py` 强制核验；
   - `finalize_panel` 与 `resolve_cross_rule` 将已通过原文页窗验真的 `counter_quotes`（标记 `quote_role="counter"`，在 Markdown 报告标为 `[扣分反证]`）一并纳入最终报告证据栏，扣分项优先展示反面扣分铁证；
   - `cross` 构建 Stage 4 `sheet["evidence"]` 时改为仅按每份标书自身的 `rel_shared[c]` 扩展撞页关联项引文，不再跨卷混塞其他标书的撞页引文；
   - `test_judge.py` 新增去过拟合词静态门禁、`CHANGELOG.md` 版本门禁、`release_version` 防篡改测试与 `counter_quotes` 汇总测试。

### 实测回归验证结果（2026-12-21）
- **离线门禁**：`test_judge.py` **34/34 通过**；`scrub-check` **23/23 通过**；6 份角色提示词均保持 `9~17` 行（`<= 18` 行）且零个案补丁词。
- **昆明校准场（`km_v4_2_controlled_20261221`）**：`verify_run_bundle.py` 核验 **27 个独立会话 100% 通过**（引文 `1,023/1,023 = 100%`，完整收录 243 条 `[扣分反证]`），消除 `v4.1` 人工封顶词导致的 `T1/T3/T5` 跨项压档，两卷回到良好/优秀合理区间（`28.83/40` 与 `28.50/40`，第 299 页空鼓标准冲突经双钥核为 `存疑 D04`）。
- **黑龙江校准场（`m001_v4_2_controlled_20261221`）**：`verify_run_bundle.py` 核验 **64 个独立会话 100% 通过**（引文 `3,796/3,796 = 100%`，跨卷标准误 `se_100` 由 `1.62` 收敛至 `1.10`）；删除个案补丁后仅凭通用 `P0` 母法，空头提前交付函仍 `3:0` 全票归零，此前误扣的归档/设备清退项（`T5.3`）`3:0` 恢复满分，合规审查同步补齐 `D06/D07` 技术 `★` 红牌。

---

## `v4.1`（`cross_panel_v4` 二轮收权版 `v4_r2` · 2026-12-18）——Stage 4 精准收权与视觉线索贯通

### 改动背景
针对 `v4.0` 首轮双模型（`Gemini` + `GPT-6.3 Astra max`）双盲评估暴露的“Stage 4 全科复核员越权推翻 `3:0` 面板扣分、漏看 Stage 2 视觉假图简报、主观题虚高及空头提前交付函误得满分”问题进行靶向修复。

### 具体改动与实测复盘
- **`orchestrator.py` & `verify_run_bundle.py`**：
  1. `review_sheet` 将连续主观分档题（`allowed_scores is None and not is_objective`）彻底移出 Stage 4，直接采用 Stage 3 三评均值；客观公式题不参与 `shared_pages` 撞页合并；
  2. `finalize_panel` 锁死本卷无跨组撞页的离散/客观 `3:0` 全票共识（`cross_panel_unanimous`），防止其他标书进入 Stage 4 时连带推翻本卷全票结论；
  3. 新增 `verifier_batches` 将 Stage 4 大复核单拆分为每包 `<= max(1, 30 // N)` 项的小批量会话，并向 Stage 4 同步挂载 `contestant_briefs.json`（Stage 2 双模型无分事实与视觉线索）。
- **实测结果与遗留不足**：在昆明、黑龙江两场二轮双盲评估中，双模型一致判定 `v4.1` 整体反超 `v3.0`（黑龙江 5 卷中有 3 卷与人工逐页复评零误差，空头提前交付函 `3:0` 归零）；但《交卷要求》临时加入的施工产能封顶词引发昆明主观题局部压分偏重，且最终报告漏收 `counter_quotes`（已在 `v4.2` 修正）。

---

## `v4.0`（`cross_panel_v4` 初版 · 2026-12-17 ~ 2026-12-18）——跨卷同台盲评与异构双探针架构

### 改动内容与实测复盘
- 废除 `v3.0` 的 `3A checklist_builder` 与 `4A docket_builder` 中间转述层，升级为 **Stage 1（`GPT-6.3 Astra max` + `Gemini 4 Neon xhigh` 异构双提表 + 仲裁锁表）→ Stage 2（每卷 `Astra max` + 本地客户端内置 Antigravity `Gemini 4 Neon xhigh` 只读沙盒双探针取证）→ Stage 3（`3+3 Astra max` 跨卷同台盲评，席位乱序重映射 `CAND-xx`）→ Stage 4（双钥复核）→ Stage 5（配对置换方差 `cross_stats` 与离线回放验真）**。
- **首轮实测教训**：改写提示词时将 `v3.0` 原本 784 字的 4 条 `P0` 过度压缩为 198 字摘要，且 Stage 4 复核范围过大（93%～100% 题目涌入同一对复核员且不可见 Stage 2 视觉简报），首轮双盲评估技术分准确度落后于 `v3.0`。

---

## `v3.0`（`panel_dual_key_v3` · 2026-12-16）——单卷多评委面板与双钥核验基线

### 核心特征
- 确立经国家招投标/政府采购法规与 132 份财政行政裁决（160 个争点）校准的 4 条 `P0` 评审母法、全部静态零 `description` 证据前置 JSON Schema（`support_quotes → counter_quotes → why → score`）、单卷 3 技术评委 + 2 合规评委面板、封闭案卷双钥核验及基于原始三票的合并卷内标准误计算。
