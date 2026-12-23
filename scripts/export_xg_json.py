#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成供 xg.325218.xyz/iptv.html 使用的静态 JSON 数据文件（零第三方依赖）。"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

VERSION = "1.0.0"

RAW_BASE = "https://raw.githubusercontent.com/dmuxue/iptv-cn/main/playlists"
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
UDPXY_ROW_RE = re.compile(
    r"^\|\s*[^|]+\|\s*[^|]+\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*([\d.]+)\s*\|"
)

TAB_SPECS = [
    {
        "id": "iptv",
        "label": "合集",
        "title": "合集（港澳台 + 大陆）",
        "desc": "公网实测可播合集，按地区分组，每频道最多保留 2 条最快可用线路。",
        "file": "iptv.m3u",
        "m3u_url": f"{RAW_BASE}/iptv.m3u",
        "txt_url": f"{RAW_BASE}/iptv.txt",
        "lan_url": "",
        "lan_only": False,
    },
    {
        "id": "fast",
        "label": "极速单线",
        "title": "极速单线版",
        "desc": "每个频道仅保留实测综合得分 #1 的最快可用线路，适合快速换台。",
        "file": "fast.m3u",
        "m3u_url": f"{RAW_BASE}/fast.m3u",
        "txt_url": "",
        "lan_url": "",
        "lan_only": False,
    },
    {
        "id": "hmt",
        "label": "港澳台",
        "title": "港澳台地区",
        "desc": "香港 / 澳门 / 台湾中文频道（部分官方源带地区限制，香港出口可达）。",
        "file": "hmt.m3u",
        "m3u_url": f"{RAW_BASE}/hmt.m3u",
        "txt_url": f"{RAW_BASE}/hmt.txt",
        "lan_url": "",
        "lan_only": False,
    },
    {
        "id": "mainland",
        "label": "大陆",
        "title": "大陆地区",
        "desc": "央视 / 卫视 / 数字付费 / 体育 / 少儿教育 / 地方台，公网实测可播。",
        "file": "mainland.m3u",
        "m3u_url": f"{RAW_BASE}/mainland.m3u",
        "txt_url": f"{RAW_BASE}/mainland.txt",
        "lan_url": "",
        "lan_only": False,
    },
    {
        "id": "overseas_zh",
        "label": "海外中文",
        "title": "海外中文频道",
        "desc": "独立拆分的海外华语频道，不混入港澳台与大陆主列表。",
        "file": "overseas_zh.m3u",
        "m3u_url": f"{RAW_BASE}/overseas_zh.m3u",
        "txt_url": f"{RAW_BASE}/overseas_zh.txt",
        "lan_url": "",
        "lan_only": False,
    },
    {
        "id": "udpxy",
        "label": "内网 udpxy",
        "title": "内网 udpxy 专线（江苏电信）",
        "desc": "经 10.0.0.1:8888 转发的江苏电信组播频道，零卡顿低延迟，仅限家庭内网播放。",
        "file": "udpxy.m3u",
        "m3u_url": f"{RAW_BASE}/udpxy.m3u",
        "txt_url": f"{RAW_BASE}/udpxy.txt",
        "lan_url": "http://10.0.0.5:8081/udpxy.m3u",
        "lan_only": True,
    },
]


def split_extinf(line: str) -> Tuple[Dict[str, str], str]:
    rest = line.strip()
    if rest.startswith("#EXTINF:"):
        rest = rest[len("#EXTINF:") :]
    in_q = False
    comma = -1
    for i, ch in enumerate(rest):
        if ch == '"':
            in_q = not in_q
        elif ch == "," and not in_q:
            comma = i
            break
    if comma == -1:
        attr_part, name_part = rest, ""
    else:
        attr_part, name_part = rest[:comma], rest[comma + 1 :]
    attrs = {k.lower(): v.strip() for k, v in ATTR_RE.findall(attr_part)}
    return attrs, name_part.strip()


def detect_proto(url: str) -> str:
    low = url.lower()
    if "/rtp/" in low:
        return "RTP"
    if "/udp/" in low:
        return "UDP"
    if ".m3u8" in low or ".m3u" in low:
        return "HLS"
    if ".flv" in low:
        return "FLV"
    return "HTTP"


def parse_udpxy_metrics(report_path: Path) -> Dict[str, Tuple[int, float]]:
    metrics: Dict[str, Tuple[int, float]] = {}
    if not report_path.exists():
        return metrics
    for line in report_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = UDPXY_ROW_RE.match(line.strip())
        if m:
            mcast, ttfb, spd = m.group(1), int(m.group(2)), float(m.group(3))
            metrics[mcast] = (ttfb, spd)
    return metrics


def parse_playlist(path: Path, udpxy_metrics: Optional[Dict[str, Tuple[int, float]]] = None) -> List[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    items: List[dict] = []
    pending: Optional[Tuple[Dict[str, str], str]] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            pending = split_extinf(line)
            continue
        if line.startswith("#"):
            continue
        if pending is not None and line.lower().startswith(("http://", "https://")):
            attrs, name = pending
            display = name or attrs.get("tvg-name", "") or "未知频道"
            logo = attrs.get("tvg-logo", "")
            if not logo.startswith(("http://", "https://")):
                logo = ""
            rec: dict = {
                "n": display,
                "g": attrs.get("group-title", "未分类") or "未分类",
                "u": line,
                "p": detect_proto(line),
            }
            if logo:
                rec["l"] = logo
            if udpxy_metrics:
                m = re.search(r"((?:22[4-9]|23\d)\.\d+\.\d+\.\d+:\d+)", line)
                if m and m.group(1) in udpxy_metrics:
                    ttfb, spd = udpxy_metrics[m.group(1)]
                    rec["ms"] = ttfb
                    rec["sp"] = spd
            items.append(rec)
        pending = None
    return items


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_json_safe(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def build_payload(repo_dir: Path) -> dict:
    pl_dir = repo_dir / "playlists"
    pub_status = load_json_safe(repo_dir / "status.json")
    udpxy_status = load_json_safe(repo_dir / "udpxy_status.json")
    udpxy_metrics = parse_udpxy_metrics(repo_dir / "udpxy_report.md")

    tabs = []
    for spec in TAB_SPECS:
        items = parse_playlist(
            pl_dir / spec["file"],
            udpxy_metrics if spec["id"] == "udpxy" else None,
        )
        # 按组统计顺序
        grp_counts: Dict[str, int] = {}
        uniq_names = set()
        for it in items:
            grp_counts[it["g"]] = grp_counts.get(it["g"], 0) + 1
            uniq_names.add(it["n"])
        groups = [{"name": g, "count": c} for g, c in grp_counts.items()]
        tabs.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "title": spec["title"],
                "desc": spec["desc"],
                "m3u_url": spec["m3u_url"],
                "txt_url": spec["txt_url"],
                "lan_url": spec["lan_url"],
                "lan_only": spec["lan_only"],
                "lines": len(items),
                "channels": len(uniq_names),
                "groups": groups,
                "items": items,
            }
        )

    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    return {
        "version": VERSION,
        "generated_at": now_str,
        "repo_url": "https://github.com/dmuxue/iptv-cn",
        "schedule": "每天 04:30 / 16:30 自动检测维护",
        "public_status": {
            "updated_at": pub_status.get("updated_at", ""),
            "candidates": pub_status.get("candidates", 0),
            "alive_total": pub_status.get("alive_total", 0),
            "pass_rate": pub_status.get("pass_rate", 0),
            "avg_ttfb_ms": pub_status.get("avg_ttfb_ms", 0),
            "avg_speed_kbps": pub_status.get("avg_speed_kbps", 0),
            "probe_env": pub_status.get("probe_env", ""),
        },
        "udpxy_status": {
            "updated_at": udpxy_status.get("updated_at", ""),
            "candidates": udpxy_status.get("candidates", 0),
            "alive": udpxy_status.get("alive", 0),
            "dead": udpxy_status.get("dead", 0),
            "pass_rate": udpxy_status.get("pass_rate", 0),
            "avg_ttfb_ms": udpxy_status.get("avg_ttfb_ms", 0),
            "avg_speed_kbps": udpxy_status.get("avg_speed_kbps", 0),
            "udpxy": udpxy_status.get("udpxy", ""),
        },
        "tabs": tabs,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="导出 xg.325218.xyz/iptv.html 数据 JSON")
    ap.add_argument("--repo-dir", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--out", default="", help="输出路径，默认 <repo>/web/iptv_data.json")
    args = ap.parse_args(argv)

    repo_dir = Path(args.repo_dir).resolve()
    out_path = Path(args.out).resolve() if args.out else repo_dir / "web" / "iptv_data.json"
    payload = build_payload(repo_dir)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    atomic_write(out_path, text)
    total_tabs = ", ".join(f"{t['id']}={t['channels']}ch/{t['lines']}条" for t in payload["tabs"])
    print(f"[export_xg_json] 已写入 {out_path} ({len(text)}B) | {total_tabs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
