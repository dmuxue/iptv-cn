#!/usr/bin/env bash
set -euo pipefail

# CentOS cron 两级真流探测脚本：flock 防重入 + 直连出口 + 仅变更时提交推送
# 分工：GitHub Actions 抓取合并去重分组 -> candidates/；本脚本只读 candidates/
#       第一级 IPTV Checker 风格快检 -> 第二级严格拉流探测 -> playlists/
REPO_DIR="${IPTV_REPO_DIR:-/opt/iptv-cn}"
PYTHON_BIN="${IPTV_PYTHON:-/root/miniconda3/bin/python3}"
LOG_FILE="${IPTV_LOG:-/var/log/iptv-cn-maintain.log}"
LOCK_FILE="/tmp/iptv-cn-maintain.lock"
ENV_FILE="/etc/iptv-cn.env"   # 0600 存放 GH_TOKEN / GH_USER，禁止入库

# 日志超过 2MB 自动截断保留最后 500 行
if [[ -f "$LOG_FILE" ]] && [[ $(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0) -gt 2097152 ]]; then
    tail -n 500 "$LOG_FILE" > "${LOG_FILE}.tmp" && mv "${LOG_FILE}.tmp" "$LOG_FILE"
fi

exec >>"$LOG_FILE" 2>&1
echo "==== [$(date '+%F %T')] IPTV 两级真流探测启动 (直连出口) ===="

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[skip] 上一轮任务仍在运行，跳过本次"
    exit 0
fi

cd "$REPO_DIR"

if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE"
fi

# 拉取 GitHub 最新候选池与代码（若有冲突则不硬覆盖）
if [[ -n "${GH_TOKEN:-}" && -n "${GH_REPO:-}" ]]; then
    AUTH_B64=$(printf "x-access-token:%s" "$GH_TOKEN" | base64 -w 0)
    git -c http.extraheader="AUTHORIZATION: basic ${AUTH_B64}" fetch origin main || true
    git rebase origin/main || { echo "[warn] rebase 失败，中止本轮"; exit 1; }
fi

if [[ ! -f candidates/iptv.m3u ]]; then
    echo "[warn] 候选池 candidates/iptv.m3u 不存在，等待 GitHub Actions 产出"
    exit 1
fi

BACKUP_DIR="/tmp/iptv-cn-backup-$(date '+%Y%m%d-%H%M%S')"
mkdir -p "$BACKUP_DIR"
if [[ -d playlists ]]; then
    cp -a playlists "$BACKUP_DIR/"
fi

if ! "$PYTHON_BIN" scripts/two_stage_probe.py \
    --repo-dir "$REPO_DIR" \
    --candidates candidates/iptv.m3u \
    --out-dir playlists \
    --stage1-workers "${IPTV_S1_WORKERS:-200}" \
    --stage1-timeout "${IPTV_S1_TIMEOUT:-5.0}" \
    --stage2-workers "${IPTV_S2_WORKERS:-40}" \
    --stage2-timeout "${IPTV_S2_TIMEOUT:-4.0}" \
    --max-ttfb-ms "${IPTV_MAX_TTFB_MS:-2000}" \
    --min-speed-kbps "${IPTV_MIN_SPEED:-100.0}" \
    --max-lines "${IPTV_MAX_LINES:-12}" \
    --probe-env "centos-two-stage-direct"; then
    echo "[warn] 两级探测/生成失败，保持现有播放列表不变"
    rm -rf "$BACKUP_DIR"
    exit 1
fi

rm -rf "$BACKUP_DIR"

# 检查播放列表是否有变化
if git diff --quiet playlists/ status.json report.md README.md; then
    echo "[ok] 无实质变更，无需推送"
    exit 0
fi

git config user.name "${GIT_AUTHOR_NAME:-dmuxue}"
git config user.email "${GIT_AUTHOR_EMAIL:-dmuxue@gmail.com}"
git add playlists/ status.json report.md README.md

COMMIT_MSG="chore: auto two-stage probe playlists ($(date '+%Y-%m-%d %H:%M CST'))"
git commit -m "$COMMIT_MSG"

if [[ -n "${GH_TOKEN:-}" && -n "${GH_REPO:-}" ]]; then
    AUTH_B64=$(printf "x-access-token:%s" "$GH_TOKEN" | base64 -w 0)
    for i in 1 2 3; do
        if git -c http.extraheader="AUTHORIZATION: basic ${AUTH_B64}" push "https://github.com/${GH_REPO}.git" main; then
            echo "[ok] 已推送到 GitHub (${GH_REPO})"
            exit 0
        fi
        echo "[warn] 推送失败，第 ${i} 次重试..."
        sleep 15
    done
    echo "[error] 推送 3 次均失败"
    exit 2
else
    echo "[warn] 未配置 /etc/iptv-cn.env 中的 GH_TOKEN/GH_REPO，仅完成本地提交"
fi
