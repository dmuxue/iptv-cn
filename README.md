# iptv-cn — 中文高速 IPTV 直播源（港澳台 / 大陆分类）

自动收集、去重、真流校验（非假 200）、测速排序并分类整理的中文 IPTV 直播源仓库。

> 严格排除内网私有地址（如 `10.0.0.1`、`192.168.x.x`）、成人内容、测试占位与失效链接；所有公开列表仅保留实测可播的公网音视频流。

## 实时统计

<!-- AUTO-STATS-START -->
- 最近更新：`2026-12-24 13:09:43 +08:00`（探测节点：centos-jiangsu-telecom）
- 候选线路：`2691` 条 → 可播通过：`454` 条（通过率 `16.9%`）
- 港澳台地区：`13` 频道 / `14` 线路
- 大陆地区：`330` 频道 / `401` 线路
- 海外中文（独立文件）：`1` 频道 / `1` 线路
- 平均首包延迟：`695 ms`｜平均探测带宽：`3181.5 KB/s`
<!-- AUTO-STATS-END -->

## 订阅地址（GitHub Raw）

| 列表 | 说明 | M3U（APTV / TiviMate / Kodi） | TXT（TVBox / 影视仓） |
|---|---|---|---|
| **合集（港澳台 + 大陆）** | 按地区分组，每频道最多保留 2 条最快线路 | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/iptv.m3u` | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/iptv.txt` |
| **极速单线版** | 每频道仅保留实测综合得分 #1 最快线路 | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/fast.m3u` | — |
| **港澳台地区** | 港澳台·香港 / 港澳台·澳门 / 港澳台·台湾 | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/hmt.m3u` | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/hmt.txt` |
| **大陆地区** | 央视 / 卫视 / 数字付费 / 体育 / 少儿教育 / 地方 / 其他 | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/mainland.m3u` | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/mainland.txt` |
| **海外中文** | 独立拆分的海外中文频道（不混入港澳台/大陆） | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/overseas_zh.m3u` | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/overseas_zh.txt` |
| **内网 udpxy 专线** | 仅限内网 `10.0.0.1:8888` 可播，独立文件不混入公网列表 | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/udpxy.m3u` | `https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists/udpxy.txt` |

- 详细检测报告：[report.md](report.md)
- 内网 udpxy 实测报告：[udpxy_report.md](udpxy_report.md)
- 结构化状态数据：[status.json](status.json)｜[udpxy_status.json](udpxy_status.json)

## 分类结构

- **港澳台地区**：`港澳台·香港`、`港澳台·澳门`、`港澳台·台湾`
- **大陆地区**：`大陆·央视`、`大陆·卫视`、`大陆·数字付费`、`大陆·体育`、`大陆·少儿教育`、`大陆·地方`、`大陆·其他`
- **海外中文（独立文件）**：`海外·中文`

## 自动检测与维护原理

- 入口脚本：[scripts/iptv_maintain.py](scripts/iptv_maintain.py)（纯 Python 3 标准库，零外部依赖）
  - **引号感知 `#EXTINF` 解析**：修复 `http-user-agent` 内含逗号（如 `KHTML, like Gecko`）导致的频道名截断问题
  - **多源聚合 + 清洗去重**：支持 `m3u`、`txt (#genre#)` 及逗号拼接多线路格式；自动剔除内网/回环/组播/成人/占位 URL
  - **真流媒体校验**：
    - HLS（`.m3u8`）：递归解析主清单/子清单，拉取真实视频分片校验 MPEG-TS（`0x47` 步长 188 字节同步头）、fMP4、AAC、FLV 字节特征
    - 直连流（HTTP/TS/FLV/udpxy）：流式读取上限 192KB，校验同步头与最小字节数，拒绝 HTML/JSON 假 200 错误页
  - **防误清空保护**：若本次可播数量低于上次 `30%` 且未显式 `--force`，自动拒绝覆盖现有播放列表
  - **原子写入**：临时文件 + `os.replace`，避免播放器拉到半截文件
- 定时任务包装：[scripts/update_and_push.sh](scripts/update_and_push.sh)
  - `flock` 防重入、自动备份、2MB 日志轮转
  - 仅在播放列表或状态变更时 `commit` + `push`
  - 凭据通过外部 `/etc/iptv-cn.env`（`0600`）注入，仓库不含任何密钥

## 本地运行与测试

```bash
# 单元测试
python3 -m unittest discover -s tests -v

# 仅探测不落盘（调试）
python3 scripts/iptv_maintain.py --dry-run --limit 100

# 全量检测并更新 playlists/
python3 scripts/iptv_maintain.py --max-workers 32 --timeout 4.0 --probe-env domestic-linux
```

## 说明

- 国内电信/联通组播中继源（udpxy）从海外 GitHub Actions runner 无法直连，因此主力维护由国内主机定时执行（每天自动探测并推送）。
- 港澳台部分官方源（如 HOY TV、港台电视等）存在地域限制（Geo-blocked），在香港出口环境下可播；若纯大陆直连无法播放，请结合自身网络环境选择线路。
