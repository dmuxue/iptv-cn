#!/usr/bin/env bash
set -euo pipefail

# CentOS cron 维护包装脚本：flock 防重入 + 真实测速 + 仅变更时提交推送 + 日志轮转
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
echo "==== [$(date '+%F %T')] IPTV 自动维护启动 ===="

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[skip] 上一轮任务仍在运行，跳过本次"
    exit 0
fi

# 清空环境变量代理，确保真实直连测速
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy || true

cd "$REPO_DIR"

# 拉取远端最新代码（若有冲突则不硬覆盖）
if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE"
fi

BACKUP_DIR="/tmp/iptv-cn-backup-$(date '+%Y%m%d-%H%M%S')"
mkdir -p "$BACKUP_DIR"
if [[ -d playlists ]]; then
    cp -a playlists "$BACKUP_DIR/"
fi

if ! "$PYTHON_BIN" scripts/iptv_maintain.py \
    --repo-dir "$REPO_DIR" \
    --max-workers "${IPTV_WORKERS:-32}" \
    --timeout "${IPTV_TIMEOUT:-4.0}" \
    --probe-env "centos-jiangsu-telecom"; then
    echo "[warn] 探测/生成失败，保持现有播放列表不变"
    rm -rf "$BACKUP_DIR"
    exit 1
fi

rm -rf "$BACKUP_DIR"

# 同步检测内网 udpxy 专线（独立输出 playlists/udpxy.{m3u,txt}，失败不阻塞公网列表推送）
if [[ "${IPTV_PROBE_UDPXY:-1}" == "1" ]] && [[ -f scripts/probe_udpxy.py ]]; then
    if ! "$PYTHON_BIN" scripts/probe_udpxy.py \
        --repo-dir "$REPO_DIR" \
        --udpxy "${UDPXY_BASE:-http://10.0.0.1:8888}" \
        --proto rtp \
        --workers 1 \
        --gap 0.15 \
        --retries 0 \
        --timeout 2.8 \
        --export-local /data/iptv/udpxy.m3u; then
        echo "[warn] udpxy 探测未完成，保留旧 playlists/udpxy.*"
    fi
fi

# 同步生成并原子上传 xg.325218.xyz/iptv.html 数据文件（失败不阻塞 GitHub 推送）
if [[ "${IPTV_SYNC_XG:-1}" == "1" ]] && [[ -f scripts/export_xg_json.py ]]; then
    if "$PYTHON_BIN" scripts/export_xg_json.py --repo-dir "$REPO_DIR" --out "$REPO_DIR/web/iptv_data.json"; then
        HK_KEY="${HK_SSH_KEY:-/root/.ssh/id_hk129}"
        HK_HOST="${HK_SSH_HOST:-129.226.191.86}"
        HK_PORT="${HK_SSH_PORT:-57228}"
        HK_DIR="${HK_WEB_DIR:-/home/wwwroot/3DCEList}"
        if [[ -f "$HK_KEY" ]]; then
            rm -f /tmp/iptv_hk_upload.err
            if scp -q -i "$HK_KEY" -P "$HK_PORT" -o StrictHostKeyChecking=no -o ConnectTimeout=10 \
                "$REPO_DIR/web/iptv_data.json" "root@${HK_HOST}:${HK_DIR}/.iptv_data.json.tmp" 2>/tmp/iptv_hk_upload.err \
               && scp -q -i "$HK_KEY" -P "$HK_PORT" -o StrictHostKeyChecking=no -o ConnectTimeout=10 \
                "$REPO_DIR/web/iptv.html" "root@${HK_HOST}:${HK_DIR}/.iptv.html.tmp" 2>>/tmp/iptv_hk_upload.err \
               && ssh -i "$HK_KEY" -p "$HK_PORT" -o StrictHostKeyChecking=no -o ConnectTimeout=10 \
                "root@${HK_HOST}" "chmod 644 '${HK_DIR}/.iptv_data.json.tmp' '${HK_DIR}/.iptv.html.tmp' && mv -f '${HK_DIR}/.iptv_data.json.tmp' '${HK_DIR}/iptv_data.json' && mv -f '${HK_DIR}/.iptv.html.tmp' '${HK_DIR}/iptv.html'"; then
                echo "[ok] 已同步 xg.325218.xyz/iptv.html"
            else
                echo "[warn] 同步 xg.325218.xyz 失败: $(head -n 2 /tmp/iptv_hk_upload.err 2>/dev/null || true)"
            fi
            rm -f /tmp/iptv_hk_upload.err
        fi
    else
        echo "[warn] export_xg_json.py 执行失败"
    fi
fi

# 检查播放列表是否有变化
if git diff --quiet playlists/ status.json report.md README.md udpxy_status.json udpxy_report.md; then
    echo "[ok] 无实质变更，无需推送"
    exit 0
fi

git config user.name "${GIT_AUTHOR_NAME:-dmuxue}"
git config user.email "${GIT_AUTHOR_EMAIL:-dmuxue@gmail.com}"
git add playlists/ status.json report.md README.md udpxy_status.json udpxy_report.md

# 若只改了更新时间而播放列表没变，也可按需提交（此处保留完整状态追踪）
COMMIT_MSG="chore: auto update playlists ($(date '+%Y-%m-%d %H:%M CST'))"
git commit -m "$COMMIT_MSG"

if [[ -n "${GH_TOKEN:-}" && -n "${GH_REPO:-}" ]]; then
    # 通过临时 header 传凭据，绝不把 token 写入 git remote config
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
