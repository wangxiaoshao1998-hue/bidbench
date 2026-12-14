# BidBench — AI 标书生成流程可审计公开评测基准（v2.0 冻结版）

BidBench 是面向中国真实公开招标场景、全流程留痕且支持逐页复核查错的 AI 技术标生成评测基准。

> **利益冲突与同源背景主动披露**：本评测由千里马运营；参评 5 款产品中的 **喜鹊标书AI（喜鹊AI）是千里马投资并控股的公司的产品**，且候选池取自千里马公开标讯库。正因存在控股关联与数据同源，BidBench 不宣称“主办方自测已 100% 证明绝对公平”，而是将「开奖前先挂唯一场号与候选池加密指纹 → 开奖后 20 分钟内直播发起首次任务 → 交卷指纹落地后云端隔离提表与首轮唯一入榜盲评 → Sigstore Rekor 公共透明账本签章与异地公开备份」全套代码与数据摊开接受审计，并同步开放不受主办方选样控制的 **《外部未公开新题挑战榜》**。

## 核心审计与离线复核入口

1. **公证盲抽摇号复算**：[`sampling/recheck.py`](sampling/recheck.py)（核验开奖前公开加密承诺与 RFC 3161 权威时间戳、`drand` 全球随机信标双节点签名及顺位无跳号验件记录）；
2. **云端隔离双盲锁表**：[`.github/workflows/lock-rubric.yml`](.github/workflows/lock-rubric.yml)（在零参评标书输入的独立云端沙盒中双盲提取本项目原评分表并签入 Sigstore Rekor）；
3. **参评原件交卷双向锁证与未交卷对称归因**：[`scoring/agent_judge/lock_submissions.py`](scoring/agent_judge/lock_submissions.py)（1:1 锁定 5 家首次任务号、附件清单、`.docx` 字节数与 SHA-256；喜鹊未交卷强制记 `0.0` 分零免责，非关联产品支持操作失误/拒测/访问受限无分单列与同题两两比较）；
4. **首轮有效成绩唯一入榜盲评与离线硬核验**：
   - 裁判规则集（7 个单职责独立 Agent 规则文件，运行时按环节唯一挂载为沙盒原生 `AGENTS.md`，零品牌词，自 `2026-12-11` 以 `v2.0` 冻结，后续变更须提前公示满 7 天）：[`scoring/agent_judge/agents/`](scoring/agent_judge/agents/)
   - 盲评调度器：[`scoring/agent_judge/orchestrator.py`](scoring/agent_judge/orchestrator.py)
   - 首轮成绩防覆盖归档器：[`scoring/agent_judge/publish_verified_run.py`](scoring/agent_judge/publish_verified_run.py)
   - 离线核验器：[`scoring/agent_judge/verify_run_bundle.py`](scoring/agent_judge/verify_run_bundle.py)
5. **《外部未公开新题挑战榜》基线快照锁定与预警计算引擎**：[`scoring/external_challenge.py`](scoring/external_challenge.py)
6. **全流程操作与第三方复核手册**：[`docs/github-subscription-pipeline.md`](docs/github-subscription-pipeline.md)
