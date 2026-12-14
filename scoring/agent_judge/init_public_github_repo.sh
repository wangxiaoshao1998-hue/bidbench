#!/usr/bin/env bash
# BidBench v2 全新公开 GitHub 仓库一键纯净初始化脚本（零旧数据残留、原生搭载加固版双流水线）。
# 用法:
#   bash scoring/agent_judge/init_public_github_repo.sh /path/to/new_public_repo [https://github.com/ORG/REPO.git]

set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH}"

if [ "$#" -lt 1 ]; then
  echo "用法: bash $0 <新仓库目标目录> [可选: GitHub 远程地址]" >&2
  exit 1
fi

SRC_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DST_ROOT="$1"
REMOTE_URL="${2:-}"

if [ -e "${DST_ROOT}" ] && [ -n "$(ls -A "${DST_ROOT}" 2>/dev/null || true)" ]; then
  echo "[ERROR] 目标目录 ${DST_ROOT} 非空！请传入一个全新空白目录以确保 100% 零旧数据初始化。" >&2
  exit 1
fi

mkdir -p "${DST_ROOT}/.github/workflows" \
         "${DST_ROOT}/scoring/agent_judge/agents" \
         "${DST_ROOT}/scoring/agent_judge/schemas" \
         "${DST_ROOT}/sampling" \
         "${DST_ROOT}/docs" \
         "${DST_ROOT}/cases" \
         "${DST_ROOT}/runs"

# 1. 部署唯一真源 GitHub Actions 公开公证流水线（不重复放置镜像目录，消除漂移风险）
cp "${SRC_ROOT}/scoring/agent_judge/workflows/lock-rubric.yml" "${DST_ROOT}/.github/workflows/lock-rubric.yml"
cp "${SRC_ROOT}/scoring/agent_judge/workflows/judge.yml"       "${DST_ROOT}/.github/workflows/judge.yml"

# 2. 部署纯净体系一零信任评标核心套件
for f in orchestrator.py doc_prep.py verify_run_bundle.py codex_sub_helper.py lock_submissions.py seal_and_dispatch_cloud.py publish_verified_run.py test_judge.py init_public_github_repo.sh; do
  cp "${SRC_ROOT}/scoring/agent_judge/${f}" "${DST_ROOT}/scoring/agent_judge/${f}"
done
chmod +x "${DST_ROOT}/scoring/agent_judge/init_public_github_repo.sh"
cp "${SRC_ROOT}/scoring/agent_judge/agents/"*.md "${DST_ROOT}/scoring/agent_judge/agents/"
cp "${SRC_ROOT}/scoring/agent_judge/schemas/"*.json "${DST_ROOT}/scoring/agent_judge/schemas/"

for f in brand_redaction.json doc_parser.py seo_taxonomy.py aggregate_leaderboard.py external_challenge.py; do
  cp "${SRC_ROOT}/scoring/${f}" "${DST_ROOT}/scoring/${f}"
done

# 3. 部署公证盲抽模块（含实时审计台 live_console.html，排除官网前端构建脚本 build_site_data.py 与 build_site.py）与架构契约文档
for f in "${SRC_ROOT}/sampling/"*.py "${SRC_ROOT}/sampling/"*.html; do
  [ -f "$f" ] || continue
  bn="$(basename "$f")"
  if [ "$bn" != "build_site_data.py" ] && [ "$bn" != "build_site.py" ]; then
    cp "$f" "${DST_ROOT}/sampling/${bn}"
  fi
done

for doc in SPEC_CONTRACT.md sampling-protocol.md pricing-protocol.md p0-checklist.md github-subscription-pipeline.md vendor-operation-mapping.md; do
  if [ -f "${SRC_ROOT}/docs/${doc}" ]; then
    cp "${SRC_ROOT}/docs/${doc}" "${DST_ROOT}/docs/${doc}"
  fi
done
if [ -f "${DST_ROOT}/docs/github-subscription-pipeline.md" ]; then
  python3 -c '
from pathlib import Path
p = Path("'"${DST_ROOT}"'/docs/github-subscription-pipeline.md")
txt = p.read_text(encoding="utf-8")
txt = txt.replace("scoring/agent_judge/workflows/", ".github/workflows/")
p.write_text(txt, encoding="utf-8")
'
fi

touch "${DST_ROOT}/cases/.gitkeep" "${DST_ROOT}/runs/.gitkeep"

# 4. 生成公开仓库顶层 README.md 与 MIT LICENSE（含合规关联关系主动披露）
cat > "${DST_ROOT}/README.md" <<'EOF'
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
EOF

cat > "${DST_ROOT}/LICENSE" <<'EOF'
MIT License

Copyright (c) 2026 BidBench Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
EOF

# 5. 写入大小写无关、全深度子目录与抽题实录视频全覆盖的 Git LFS 大文件追踪规则（杜绝 >100MB GH001 拒推）及凭证防误提 .gitignore
cat > "${DST_ROOT}/.gitattributes" <<'EOF'
cases/**/input/*.[pP][dD][fF] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[pP][dD][fF] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[zZ][iI][pP] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[zZ][iI][pP] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[dD][oO][cC] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[dD][oO][cC] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[dD][oO][cC][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[dD][oO][cC][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[xX][lL][sS] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[xX][lL][sS] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[xX][lL][sS][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[xX][lL][sS][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[rR][aA][rR] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[rR][aA][rR] filter=lfs diff=lfs merge=lfs -text
cases/**/input/*.[7][zZ] filter=lfs diff=lfs merge=lfs -text
cases/**/input/**/*.[7][zZ] filter=lfs diff=lfs merge=lfs -text
cases/**/submissions/*.[dD][oO][cC][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/submissions/**/*.[dD][oO][cC][xX] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/*.[mM][pP]4 filter=lfs diff=lfs merge=lfs -text
cases/**/videos/**/*.[mM][pP]4 filter=lfs diff=lfs merge=lfs -text
cases/**/videos/*.[wW][eE][bB][mM] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/**/*.[wW][eE][bB][mM] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/*.[mM][kK][vV] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/**/*.[mM][kK][vV] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/*.[mM][oO][vV] filter=lfs diff=lfs merge=lfs -text
cases/**/videos/**/*.[mM][oO][vV] filter=lfs diff=lfs merge=lfs -text
runs/*/*.[mM][pP]4 filter=lfs diff=lfs merge=lfs -text
runs/**/*.[mM][pP]4 filter=lfs diff=lfs merge=lfs -text
runs/*/*.[wW][eE][bB][mM] filter=lfs diff=lfs merge=lfs -text
runs/**/*.[wW][eE][bB][mM] filter=lfs diff=lfs merge=lfs -text
*.[tT][aA][rR].[gG][zZ] filter=lfs diff=lfs merge=lfs -text
EOF

cat > "${DST_ROOT}/.gitignore" <<'EOF'
# 严禁任何账号登录凭证或环境变量文件入库
auth.json
*auth.json*
*CODEX_AUTH*
.codex/
.bidbench_codex_sub/
.env
.env.*

# 盲抽未入选废件防膨胀（仅保留 SHA-256 指纹与中签 cases/*/input/ 原件）
runs/*/attachments/

# 临时运行产物
__pycache__/
*.py[cod]
.DS_Store
rubric_lock_output/
judging_output/
bundle_prep/
rubric_bundle/
prelock-start-anchor.json
prelock-uncompleted-receipt.json
start-anchor.json
aborted-run-receipt.json
*.tar.gz
EOF

# 6. 生成初始空白排行榜快照（0 场历史包袱）
PYTHON_BIN="${PYTHON_BIN:-python3}"
if [ -x "/Users/wjb/.venv/bin/python3" ]; then
  PYTHON_BIN="/Users/wjb/.venv/bin/python3"
fi
"${PYTHON_BIN}" "${DST_ROOT}/scoring/aggregate_leaderboard.py" \
  --cases-root "${DST_ROOT}/cases" \
  --out "${DST_ROOT}/scoring/leaderboard_snapshot.json"

# 7. 初始化 Git 仓库与独立自检
(
  cd "${DST_ROOT}"
  git init -b main >/dev/null
  if command -v git-lfs >/dev/null 2>&1; then
    git lfs install --local >/dev/null
  fi
  if [ -n "${REMOTE_URL}" ]; then
    git remote add origin "${REMOTE_URL}"
  fi
  "${PYTHON_BIN}" scoring/agent_judge/test_judge.py >/dev/null
  "${PYTHON_BIN}" scoring/agent_judge/codex_sub_helper.py scrub-check --dir "${DST_ROOT}"
)

echo "[INIT SUCCESS] 全新公开 GitHub 仓库已在 ${DST_ROOT} 就绪（0 旧数据、双工作流与防泄漏门禁自检 100% 通过）！"
