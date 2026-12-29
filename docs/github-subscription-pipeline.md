# BidBench 专用 ChatGPT Pro 订阅号 × GitHub Actions 零信任公开评标全流程手册

- **适用阶段**：首期正式赛季（纯体系一：严格依据招标文件原评分办法计分与排名，统一折算为 100 分制保留 1 位小数同分并列，并列披露触发废标项；一周约 2 场、一月约 8 场）。
- **核心代码组件**：
  - 开赛前 5 家专号余额冗余硬门禁（`>= 2 本` 水位）：[`sampling/preflight_balance_gate.py`](../sampling/preflight_balance_gate.py)
  - 裁判规则集（6 个单职责独立 `AGENTS.md`，`cross_panel_v4 · v4.2.2`）：[`scoring/agent_judge/agents/`](../scoring/agent_judge/agents/)
  - 对称多阶段盲评调度器：[`scoring/agent_judge/orchestrator.py`](../scoring/agent_judge/orchestrator.py)
  - 专用订阅号隔离登录、令牌续期回写与防凭证泄漏门禁：[`scoring/agent_judge/codex_sub_helper.py`](../scoring/agent_judge/codex_sub_helper.py)
  - 参评原件交卷锁证生成器：[`scoring/agent_judge/lock_submissions.py`](../scoring/agent_judge/lock_submissions.py)
  - 离线零信任六重硬核验器：[`scoring/agent_judge/verify_run_bundle.py`](../scoring/agent_judge/verify_run_bundle.py)
  - 首轮有效成绩防覆盖归档与排行榜同步器：[`scoring/agent_judge/publish_verified_run.py`](../scoring/agent_judge/publish_verified_run.py)
  - 《外部未公开新题挑战榜》基线快照锁定与预警引擎：[`scoring/external_challenge.py`](../scoring/external_challenge.py)
  - GitHub 云端工作流 1（零参评稿物理隔离锁表）：[`.github/workflows/lock-rubric.yml`](../.github/workflows/lock-rubric.yml)
  - GitHub 云端工作流 2（交卷自动触发盲评与首轮唯一入榜）：[`.github/workflows/judge.yml`](../.github/workflows/judge.yml)
  - 新公开仓库一键初始化脚本：[`scoring/agent_judge/init_public_github_repo.sh`](../scoring/agent_judge/init_public_github_repo.sh)

---

## 一、全链路时序闭环（竞品零信任可验证）

每场正式评测（`#001, #002...`）严格执行以下不可逆公开时序（注：喜鹊标书AI（喜鹊AI）是千里马投资并控股的公司的产品，所有步骤均在外部公有云留存密码学哈希与透明账本记录，彻底杜绝私改规则、挑场次或暗塞提示词）：

0. **开奖前自检（Pre-Flight）· 排除账号欠费与未登录 + 公开登记加密承诺**
   - 开奖前通过 `sampling/preflight_balance_gate.py` 确认 5 家测试账号登录在线且额度充足（账号欠费与未登录在开奖前排除，事后绝不作为免责事由；v2.0 已取消固定专号跨场余额首尾闭合硬门禁）；
   - 开奖前先在公网登记本场唯一连续场号（`#001, #002...`）、评委代码 Commit 版本号、候选池加密哈希承诺与未来 `drand` 开奖期号。
1. **Step 1 · 开奖后 20 分钟内直播发起首次任务与 120 分钟完赛窗口**
   - 开奖出题后 20 分钟内直播完成 5 家附件上传与首次点击生成（该首次任务即为唯一正式交卷任务），每款软件从平台实际受理任务起独立享有 120 分钟生成时限；在交卷指纹锁定（或到达结算截止时点）前，官网与公开仓库暂不挂出明文题名、招标原件与评分表；
   - 到点即结算：产品自身报错或满 120 分钟超时记 `0.0` 分（属正式得分）；喜鹊未在时限内交出有效文稿无论何种原因一律记 `0.0` 分（零免责）；其余 4 家非关联产品若确因主办方操作失误、明确拒测或原因不明受限未交卷，按规则单列为无分。
2. **Step 2 · 交卷纯指纹入链、揭题、零参评稿云端双盲锁表（`lock-rubric.yml`）与交卷锁证（`lock_submissions.py`）**
   - 5 家 `.docx` 导出后，先通过 `seal_and_dispatch_cloud.py` 在 Phase A 生成并推送纯文本指纹清单 `raw-exports-manifest.json`（仅含 SHA-256、字节数、任务号，**不含 `.docx` 原件**）与揭题报告；云端 `lock-rubric.yml` 强制核验 `submissions/` 零成稿后，先将 `raw-exports-manifest.json` 与五家导出 SHA-256 锚定写入 **Sigstore Rekor**，再按招标原件双盲提取并锁定《本题评分表与判档说明》，彻底杜绝锁表后偷换任意一家标书；
   - 拉取云端锁定评分表后，Phase B 运行 `lock_submissions.py` 校验本地 `.docx` 与 Rekor 锁表前指纹分毫不差并推送 `submissions-lock.json` 与 `.docx` 原件。
3. **Step 3 · 自动起评、首轮有效成绩唯一入榜与异地镜像归档（`judge.yml`）**
   - `cases/**/submissions-lock.json` 推送至 `main` 分支后自动触发 **`BidBench Step 2: Official Zero-Trust Blind Agent Judging`**（已移除 `publish_to_repo` 手动逃逸开关）；
   - 云端裸机按序完成：
     - **`Lock 1`（硬门禁校验 + 锁表前指纹对账 + 只读空白 `CODEX_HOME` 直连断言 + 起跑签入 Rekor）**：核对 `submissions-lock.json` 与云端锁表 Release 的评分表及 Rekor 锚定的五家锁表前导出指纹 100% 闭合；在 `/dev/shm` 创建全新空白配置目录并明文断言无 `config.toml`、无 `base_url` / `model_providers` 端点覆盖或代理变量；若传 `amend_issue` 须在起跑前校验 `amend_reason` 非空且公开 Issue 真实存在；随后将起跑锚点签入 **Sigstore Rekor**（中途失败或人工点取消均自动签发 `aborted-run-receipt.json`，人工点取消不构成重跑理由）；
     - **`Lock 2`（物理隔离对称盲评）**：运行公开 `orchestrator.py`（全流程统一 `gpt-6.3-astra @ max` 物理隔离多席位 `codex,codex`）；
     - **`Lock 3`（离线核验、首轮防覆盖锁、Sigstore 签章与双平台归档）**：通过 `verify_run_bundle.py` 与 `scrub-check` 后，将全量 JSONL 对话证据包签入 **Sigstore Rekor**，归档至 GitHub Release；`publish_verified_run.py` 自动将首轮有效成绩锁定入榜（代码物理禁止后续重跑覆盖首轮成绩；若仅推送失败可传 `republish_release_tag` 幂等重发原签名包而不重调 AI；赛后仅受理可客观核验的事实或算术错误，须传 `--amend-issue` 并永久并列保留首轮原成绩 `judge_v2_original_first_run/`）；配置 `CNB_MIRROR_TOKEN` Secret 后，末尾自动将本场完整提交与证据标签异地镜像推送至独立 CNB 公开仓库（`github-mirror-main`）。

---

## 二、专用 ChatGPT Pro 订阅号安全配置（公网仓库禁用 `--device-auth` 防抢登）

> **安全红线**：公开 GitHub Actions 日志对全网实时可见，因此云端工作流**物理禁用 `--device-auth` 设备码模式**（防止外部观察者抢先在浏览器填入日志中的 8 位设备码注入自有账号操控评标），仅允许读取加密 Secret `CODEX_AUTH_JSON_B64`（`secret_only`，默认）或 `OPENAI_API_KEY`（`api_key`）。

### 1. 本机一次性隔离登录并写入 `CODEX_AUTH_JSON_B64`
在本机终端运行以下单条命令（使用独立目录 `~/.bidbench_codex_sub`，**不会覆盖或触碰个人日常 `~/.codex` 登录态**）：

```bash
/Users/wjb/.venv/bin/python3 scoring/agent_judge/codex_sub_helper.py login-dedicated --copy
```

- 按提示登录**评标专用订阅号**后，脚本自动完成 `gpt-6.3-astra` 连通性预检，并将 Base64 编码凭证复制进 macOS 剪贴板（终端零明文回显）；
- 将其配置为 GitHub 仓库 Actions Secret **`CODEX_AUTH_JSON_B64`**（或执行 `gh secret set CODEX_AUTH_JSON_B64 --repo <ORG>/<REPO> < <(pbpaste)`）。

### 2. 配置 `GH_SECRET_ROTATION_PAT` 实现长效自动续期（推荐）
- 生成一枚仅授予本评标仓库 `Actions Secrets: Read and write` 最小权限的 Fine-grained Personal Access Token，配置为仓库 Secret **`GH_SECRET_ROTATION_PAT`**；
- 每次云端工作流结束清理前，`codex_sub_helper.py maybe-rotate-secret` 会自动检测 `/dev/shm` 中的 `auth.json` 是否在本次运行中完成了 OAuth 刷新；一旦刷新，自动加密更新 `CODEX_AUTH_JSON_B64` Secret，避免单次消费型 `refresh_token` 失效。

---

## 三、初始化全新公开 GitHub 仓库操作指令

当在 GitHub 建好仓库（需在仓库 `Settings → Actions → General → Workflow permissions` 勾选 **Read and write permissions**）后，执行：

```bash
# 1. 一键生成零历史脏数据、自带双工作流与按场次 Git LFS 规则的纯净仓库目录
bash scoring/agent_judge/init_public_github_repo.sh ~/Documents/bidbench_public_repo https://github.com/<ORG>/<REPO>.git

# 2. 首次推送上线
cd ~/Documents/bidbench_public_repo
git add -A
git commit -m "chore: initialize hardened v2 zero-trust benchmark repository"
git push -u origin main
```

---

## 四、第三方 / 竞品离线一键复核指令

任何参评厂商或外部观察者从某场 **GitHub Release（`match-<CASE_ID>-run-<RUN_ID>`）** 下载永久归档的 `judging-evidence-bundle.tar.gz` 后，在任意本地电脑执行两条命令即可独立验证 Sigstore 硬件签名与六重防作弊闭环：

```bash
# 1. 验证该证据包确由 GitHub 官方服务器按当期公开代码哈希生成（非本地私跑伪造）
gh attestation verify judging-evidence-bundle.tar.gz --repo <ORG>/<REPO>

# 2. 离线重算加盐盲号承诺、零品牌/免责页泄漏、多阶段独立物理会话唯一性、100分制算分双射与 90%+ 原文逐字引文回查
mkdir -p /tmp/verify_match && tar -xzf judging-evidence-bundle.tar.gz -C /tmp/verify_match
python3 scoring/agent_judge/verify_run_bundle.py --out-dir /tmp/verify_match --min-quote-hit-rate 90.0
```
