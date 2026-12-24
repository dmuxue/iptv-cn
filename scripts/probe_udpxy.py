#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内网 udpxy 组播直播源实测脚本（零第三方依赖）。

专门用于测试局域网 udpxy（如 http://10.0.0.1:8888）转发的江苏电信等组播频道，
输出独立的 playlists/udpxy.m3u 与 playlists/udpxy.txt，不污染公网播放列表。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import glob
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

VERSION = "1.0.1"

DEFAULT_UDPXY = "http://10.0.0.1:8888"
DEFAULT_REMOTE_RTP = (
    "https://raw.githubusercontent.com/kakaxi-1/zubo/main/rtp/"
    + urllib.parse.quote("江苏电信.txt")
)
EPG_URLS = [
    "http://epg.51zmt.top:8000/e.xml",
    "https://epg.pw/xmltv/epg_CN.xml",
]

MAX_PROBE_BYTES = 256 * 1024
MAX_READ_SEC = 3.5
MIN_TS_BYTES = 16384

MCAST_RE = re.compile(r"((?:22[4-9]|23\d)\.\d+\.\d+\.\d+:\d+)")
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
CCTV_NUM_RE = re.compile(r"^CCTV[\s-]*(\d+\+?)(?=\D|$)", re.IGNORECASE)

GROUP_ORDER = ["大陆·央视", "大陆·卫视", "大陆·地方", "大陆·少儿教育", "大陆·数字付费", "大陆·体育", "大陆·其他"]

_GROUP_STD = {
    "央视": "大陆·央视",
    "卫视": "大陆·卫视",
    "地方": "大陆·地方",
    "少儿": "大陆·少儿教育",
    "教育": "大陆·少儿教育",
    "数字付费": "大陆·数字付费",
    "购物": "大陆·其他",
    "其他": "大陆·其他",
}


@dataclass
class McastChannel:
    name: str
    mcast: str
    group: str
    source: str
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    url: str = ""
    alive: bool = False
    ttfb_ms: int = 999999
    speed_kbps: float = 0.0
    bytes_read: int = 0
    error: str = ""


def build_opener() -> urllib.request.OpenerDirector:
    """显式禁用代理，确保直连内网 udpxy。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_valid_ts(data: bytes) -> bool:
    if len(data) < 376:
        return False
    limit = min(len(data) - 188, 188)
    for i in range(limit):
        if data[i] == 0x47 and data[i + 188] == 0x47:
            return True
    return False


def normalize_group(name: str, raw_group: str = "") -> str:
    rg = (raw_group or "").strip()
    if rg in _GROUP_STD:
        return _GROUP_STD[rg]
    n = name.upper()
    if "CCTV" in n or "CGTN" in n or "央视" in n:
        return "大陆·央视"
    if "卫视" in name and "教育" not in name:
        return "大陆·卫视"
    if any(k in name for k in ("卡通", "少儿", "优漫", "金鹰卡通", "卡酷")):
        return "大陆·少儿教育"
    if any(k in name for k in ("CETV", "教育")):
        return "大陆·少儿教育"
    if any(k in name for k in ("购物", "风尚", "环球购物")):
        return "大陆·其他"
    if any(
        k in name
        for k in ("江苏城市", "江苏综艺", "江苏体育", "江苏影视", "江苏新闻", "南京", "南通", "苏州", "无锡")
    ):
        return "大陆·地方"
    if any(
        k in name
        for k in (
            "剧场", "财经", "纪实", "法治", "生活时尚", "垂钓", "梨园", "武术",
            "文物", "睛彩", "茶", "天气", "动漫", "乐游", "游戏风云", "魅力足球",
            "风云", "兵器", "地理", "怀旧", "女性时尚", "电视指南",
        )
    ):
        return "大陆·数字付费"
    if "央行" in name or "央视" in rg:
        return "大陆·央视"
    if "卫视" in rg:
        return "大陆·卫视"
    if "数字" in rg:
        return "大陆·数字付费"
    return "大陆·其他"


def split_extinf(line: str) -> Tuple[Dict[str, str], str]:
    rest = line.strip()[len("#EXTINF:") :]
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


def parse_m3u_mcast(text: str, source: str, prefix_filter: str = "") -> List[McastChannel]:
    out: List[McastChannel] = []
    pending_attrs: Optional[Dict[str, str]] = None
    pending_name = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            pending_attrs, pending_name = split_extinf(line)
            continue
        if line.startswith("#"):
            continue
        m = MCAST_RE.search(line)
        if m and pending_attrs is not None:
            mcast = m.group(1)
            if prefix_filter and not mcast.startswith(prefix_filter):
                pending_attrs = None
                continue
            name = pending_name or pending_attrs.get("tvg-name", "") or mcast
            grp = normalize_group(name, pending_attrs.get("group-title", ""))
            out.append(
                McastChannel(
                    name=name,
                    mcast=mcast,
                    group=grp,
                    source=source,
                    tvg_id=pending_attrs.get("tvg-id", ""),
                    tvg_name=pending_attrs.get("tvg-name", "") or name,
                    tvg_logo=pending_attrs.get("tvg-logo", ""),
                )
            )
        pending_attrs = None
        pending_name = ""
    return out


def parse_txt_mcast(text: str, source: str, prefix_filter: str = "") -> List[McastChannel]:
    out: List[McastChannel] = []
    cur_grp = "其他"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ",#genre#" in line:
            cur_grp = line.split(",", 1)[0].strip() or "其他"
            continue
        if "," not in line:
            continue
        name, right = line.split(",", 1)
        m = MCAST_RE.search(right)
        if not m:
            continue
        mcast = m.group(1)
        if prefix_filter and not mcast.startswith(prefix_filter):
            continue
        name = name.strip()
        out.append(
            McastChannel(
                name=name,
                mcast=mcast,
                group=normalize_group(name, cur_grp),
                source=source,
                tvg_name=name,
            )
        )
    return out


def collect_mcast_candidates(
    local_live_m3u: str,
    local_glob: str,
    remote_rtp_url: str,
    prefix_filter: str,
) -> Tuple[List[McastChannel], Dict[str, int]]:
    all_items: List[McastChannel] = []
    stats: Dict[str, int] = {}

    if local_live_m3u and os.path.exists(local_live_m3u):
        txt = Path(local_live_m3u).read_text(encoding="utf-8", errors="ignore")
        parsed = parse_m3u_mcast(txt, "local-live.m3u", prefix_filter)
        all_items.extend(parsed)
        stats["local-live.m3u"] = len(parsed)

    for p in sorted(glob.glob(local_glob)):
        txt = Path(p).read_text(encoding="utf-8", errors="ignore")
        src = os.path.basename(p)
        parsed = (
            parse_m3u_mcast(txt, src, prefix_filter)
            if "#EXTINF:" in txt[:4096]
            else parse_txt_mcast(txt, src, prefix_filter)
        )
        all_items.extend(parsed)
        stats[src] = len(parsed)

    if remote_rtp_url:
        try:
            op = build_opener()
            req = urllib.request.Request(remote_rtp_url, headers={"User-Agent": "Mozilla/5.0"})
            with op.open(req, timeout=12) as resp:
                txt = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            parsed = parse_txt_mcast(txt, "kakaxi-jiangsu-rtp", prefix_filter)
            all_items.extend(parsed)
            stats["kakaxi-jiangsu-rtp"] = len(parsed)
        except Exception as e:
            stats[f"kakaxi-jiangsu-rtp (ERR:{str(e)[:30]})"] = 0

    # 按组播地址去重，优先保留带 tvg-id / tvg-logo 的 local-live.m3u 元数据
    by_mcast: Dict[str, McastChannel] = {}
    for ch in all_items:
        if ch.mcast not in by_mcast:
            by_mcast[ch.mcast] = ch
        else:
            prev = by_mcast[ch.mcast]
            if not prev.tvg_id and ch.tvg_id:
                prev.tvg_id = ch.tvg_id
            if not prev.tvg_logo and ch.tvg_logo:
                prev.tvg_logo = ch.tvg_logo
    return list(by_mcast.values()), stats


def probe_one(
    ch: McastChannel,
    udpxy_base: str,
    proto: str,
    timeout: float,
) -> McastChannel:
    base = udpxy_base.rstrip("/")
    ch.url = f"{base}/{proto}/{ch.mcast}"
    op = build_opener()
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(ch.url, headers={"Connection": "close"})
        with op.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                ch.error = f"http_{resp.status}"
                return ch
            buf = bytearray()
            ttfb_ms = None
            t_read0 = time.monotonic()
            while len(buf) < MAX_PROBE_BYTES:
                if time.monotonic() - t_read0 > MAX_READ_SEC:
                    break
                chunk = resp.read(min(16384, MAX_PROBE_BYTES - len(buf)))
                if not chunk:
                    break
                if ttfb_ms is None:
                    ttfb_ms = int((time.monotonic() - t0) * 1000)
                buf.extend(chunk)
            elapsed = max(time.monotonic() - t_read0, 0.01)
            data = bytes(buf)
            if len(data) < MIN_TS_BYTES:
                ch.error = f"short:{len(data)}B"
                return ch
            if not is_valid_ts(data):
                ch.error = "bad_ts_sync"
                return ch
            ch.alive = True
            ch.ttfb_ms = ttfb_ms if ttfb_ms is not None else int((time.monotonic() - t0) * 1000)
            ch.bytes_read = len(data)
            ch.speed_kbps = round((len(data) / 1024.0) / elapsed, 1)
            return ch
    except urllib.error.HTTPError as e:
        ch.error = f"http_{e.code}"
    except urllib.error.URLError as e:
        ch.error = f"url_err:{str(e.reason)[:30]}"
    except TimeoutError:
        ch.error = "timeout"
    except Exception as e:
        ch.error = f"err:{type(e).__name__}"
    return ch


def sort_channels(items: List[McastChannel]) -> List[McastChannel]:
    g_idx = {g: i for i, g in enumerate(GROUP_ORDER)}

    def key(c: McastChannel):
        m = CCTV_NUM_RE.match(c.name)
        if m:
            ns = m.group(1)
            return (g_idx.get(c.group, 99), 0, int(ns.rstrip("+")), 1 if ns.endswith("+") else 0, c.name)
        return (g_idx.get(c.group, 99), 1, 999, 0, c.name)

    return sorted(items, key=key)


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


def render_m3u(items: Sequence[McastChannel]) -> str:
    epg = ",".join(EPG_URLS)
    lines = [f'#EXTM3U x-tvg-url="{epg}"']
    for c in items:
        attrs = []
        if c.tvg_id:
            attrs.append(f'tvg-id="{c.tvg_id}"')
        tvg_name = c.tvg_name or c.name
        attrs.append(f'tvg-name="{tvg_name}"')
        if c.tvg_logo and c.tvg_logo.startswith(("http://", "https://")):
            attrs.append(f'tvg-logo="{c.tvg_logo}"')
        attrs.append(f'group-title="{c.group}"')
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{c.name}")
        lines.append(c.url)
    return "\n".join(lines) + "\n"


def render_txt(items: Sequence[McastChannel]) -> str:
    groups: Dict[str, List[McastChannel]] = {}
    for c in items:
        groups.setdefault(c.group, []).append(c)
    lines: List[str] = []
    for g, chs in groups.items():
        lines.append(f"{g},#genre#")
        for c in chs:
            lines.append(f"{c.name},{c.url}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_report(
    now_str: str,
    udpxy_base: str,
    proto: str,
    src_stats: Dict[str, int],
    all_res: List[McastChannel],
    alive: List[McastChannel],
    dead: List[McastChannel],
) -> str:
    avg_ttfb = int(sum(c.ttfb_ms for c in alive) / max(len(alive), 1))
    avg_spd = round(sum(c.speed_kbps for c in alive) / max(len(alive), 1), 1)
    lines = [
        "# 内网 udpxy 组播直播源实测报告",
        "",
        f"- 检测时间：`{now_str}`",
        f"- udpxy 地址：`{udpxy_base}/{proto}/...`",
        f"- 候选总数：`{len(all_res)}`（按组播地址去重）",
        f"- 实测可播：`{len(alive)}`（通过率 `{round(len(alive)*100.0/max(len(all_res),1), 1)}%`）",
        f"- 不可播：`{len(dead)}`",
        f"- 平均首包延迟：`{avg_ttfb} ms`",
        f"- 平均实测速率：`{avg_spd} KB/s`",
        "",
        "## 候选来源",
        "",
        "| 来源 | 原始条数 |",
        "|---|---:|",
    ]
    for k, v in src_stats.items():
        lines.append(f"| `{k}` | {v} |")

    lines += [
        "",
        "## 可播频道明细",
        "",
        "| 分组 | 频道 | 组播地址 | 首包延迟(ms) | 速率(KB/s) | 实测字节 |",
        "|---|---|---|---:|---:|---:|",
    ]
    for c in alive:
        lines.append(f"| {c.group} | {c.name} | `{c.mcast}` | {c.ttfb_ms} | {c.speed_kbps} | {c.bytes_read} |")

    if dead:
        lines += [
            "",
            "## 不可播清单",
            "",
            "| 分组 | 频道 | 组播地址 | 原因 |",
            "|---|---|---|---|",
        ]
        for c in dead:
            lines.append(f"| {c.group} | {c.name} | `{c.mcast}` | `{c.error}` |")
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="内网 udpxy 组播直播源实测工具")
    ap.add_argument("--repo-dir", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--udpxy", default=DEFAULT_UDPXY)
    ap.add_argument("--proto", choices=("rtp", "udp"), default="rtp")
    ap.add_argument("--prefix", default="239.49.", help="组播网段前缀过滤（默认江苏电信 239.49.）")
    ap.add_argument("--local-live", default="/data/iptv/live.m3u")
    ap.add_argument("--local-glob", default="/data/iptv/iptv_segments/*江苏*.m3u")
    ap.add_argument("--remote-rtp", default=DEFAULT_REMOTE_RTP)
    ap.add_argument("--workers", type=int, default=1, help="并发探测数（默认 1，避免 iKuai udpxy/IGMP 抢占误超时）")
    ap.add_argument("--gap", type=float, default=0.15, help="串行切台间隔秒数")
    ap.add_argument("--retries", type=int, default=1, help="timeout 自动重试次数")
    ap.add_argument("--timeout", type=float, default=4.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--export-local", default="", help="可选：额外复制 udpxy.m3u 到该路径")
    args = ap.parse_args(argv)

    repo_dir = Path(args.repo_dir).resolve()
    candidates, src_stats = collect_mcast_candidates(
        args.local_live, args.local_glob, args.remote_rtp, args.prefix
    )
    print(f"[udpxy v{VERSION}] 收集去重后候选: {len(candidates)} 条 | 来源: {src_stats}", flush=True)
    if not candidates:
        print("[udpxy] 错误：未收集到任何组播候选", file=sys.stderr)
        return 2

    workers = max(1, min(args.workers, 4))
    results: List[McastChannel] = []
    lock = threading.Lock()
    done = 0
    alive_cnt = 0
    t0 = time.monotonic()

    def _run_with_retry(ch: McastChannel) -> McastChannel:
        res = probe_one(ch, args.udpxy, args.proto, args.timeout)
        tries = 0
        while not res.alive and res.error == "timeout" and tries < args.retries:
            tries += 1
            time.sleep(0.5)
            res = probe_one(ch, args.udpxy, args.proto, args.timeout)
        if workers == 1 and args.gap > 0:
            time.sleep(args.gap)
        return res

    if workers == 1:
        for ch in candidates:
            r = _run_with_retry(ch)
            done += 1
            results.append(r)
            if r.alive:
                alive_cnt += 1
            if done % 15 == 0 or done == len(candidates):
                print(
                    f"[udpxy] 进度 {done}/{len(candidates)} | 可播 {alive_cnt} | 耗时 {int(time.monotonic()-t0)}s",
                    flush=True,
                )
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_with_retry, c) for c in candidates]
            for fut in concurrent.futures.as_completed(futs):
                r = fut.result()
                with lock:
                    done += 1
                    results.append(r)
                    if r.alive:
                        alive_cnt += 1
                    if done % 15 == 0 or done == len(candidates):
                        print(
                            f"[udpxy] 进度 {done}/{len(candidates)} | 可播 {alive_cnt} | 耗时 {int(time.monotonic()-t0)}s",
                            flush=True,
                        )

    alive = sort_channels([r for r in results if r.alive])
    dead = sort_channels([r for r in results if not r.alive])
    avg_ttfb = int(sum(c.ttfb_ms for c in alive) / max(len(alive), 1))
    avg_spd = round(sum(c.speed_kbps for c in alive) / max(len(alive), 1), 1)
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")

    print(
        f"[udpxy] 汇总: 可播 {len(alive)}/{len(results)} ({round(len(alive)*100.0/max(len(results),1),1)}%) | "
        f"不可播 {len(dead)} | 均延迟 {avg_ttfb}ms | 均速率 {avg_spd}KB/s"
    )

    if args.dry_run:
        print("[udpxy] dry-run 模式，未写入文件。")
        return 0

    if not alive:
        print("[udpxy] 错误：0 条可播，拒绝覆盖现有文件", file=sys.stderr)
        return 3

    m3u_text = render_m3u(alive)
    txt_text = render_txt(alive)
    status = {
        "version": VERSION,
        "updated_at": now_str,
        "udpxy": f"{args.udpxy.rstrip('/')}/{args.proto}",
        "prefix": args.prefix,
        "candidates": len(results),
        "alive": len(alive),
        "dead": len(dead),
        "pass_rate": round(len(alive) * 100.0 / max(len(results), 1), 1),
        "avg_ttfb_ms": avg_ttfb,
        "avg_speed_kbps": avg_spd,
        "sources": src_stats,
    }
    atomic_write(repo_dir / "playlists" / "udpxy.m3u", m3u_text)
    atomic_write(repo_dir / "playlists" / "udpxy.txt", txt_text)
    atomic_write(repo_dir / "udpxy_status.json", json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    atomic_write(repo_dir / "udpxy_report.md", render_report(now_str, args.udpxy.rstrip("/"), args.proto, src_stats, results, alive, dead))
    if args.export_local:
        atomic_write(Path(args.export_local), m3u_text)
    print(f"[udpxy] 已原子写入 playlists/udpxy.m3u, udpxy.txt, udpxy_report.md, udpxy_status.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
