#!/usr/bin/env python3
"""IPTV Checker 2.1 风格快速检测。

复刻 method_17 的核心判定：
  - HttpWebRequest GET，Timeout*1000 ms
  - DefaultWebProxy（默认直连；可 --proxy 指定出口）
  - Content-Type: application/x-www-form-urlencoded
  - KeepAlive=true, AllowAutoRedirect=true, DefaultConnectionLimit=500
  - User-Agent: 条目自带或默认 Firefox UA
  - GetResponse() 成功后只读响应流前 2049 字节 -> lower().strip()
  - 命中 html/found/authorized/bad /denied/allowed/error 任一即判死链，否则在线
不做完整拉流、不测带宽、不解析 HLS 分片链。
"""
import argparse
import concurrent.futures
import urllib.parse
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import iptv_maintain as im

# IPTV Checker 2.1 默认 UA
CHECKER_UA = "Mozilla/5.0 (Windows NT 6.2; Win64; x64;) Gecko/20100101 Firefox/20.0"
# method_17 黑名单关键词
ERROR_KEYWORDS = ("html", "found", "authorized", "bad ", "denied", "allowed", "error")
CONNECT_LIMIT = 500
READ_BYTES = 2049

_local = threading.local()


def _opener(proxy: str = ""):
    key = ("opener", proxy)
    op = getattr(_local, "op", None)
    if op is None or getattr(_local, "proxy", None) != proxy:
        op = im.build_opener(use_insecure_ssl=True, proxy=proxy)
        _local.op = op
        _local.proxy = proxy
    return op


def parse_candidate_m3u_full(path: Path) -> List[im.ChannelEntry]:
    """在 parse_candidate_m3u 基础上补回 http-user-agent / EXTVLCOPT http-referrer。"""
    entries: List[im.ChannelEntry] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        print(f"[ERR] 读取候选池失败: {e}", file=sys.stderr)
        return entries
    cur_name = cur_group = cur_tvg_id = cur_tvg_name = cur_tvg_logo = ""
    cur_ua = cur_ref = ""
    for line in lines:
        line = line.strip()
        if line.startswith("#EXTINF"):
            m_g = re.search(r'group-title="([^"]*)"', line)
            m_id = re.search(r'tvg-id="([^"]*)"', line)
            m_tn = re.search(r'tvg-name="([^"]*)"', line)
            m_logo = re.search(r'tvg-logo="([^"]*)"', line)
            m_ua = re.search(r'http-user-agent="([^"]*)"', line)
            cur_group = m_g.group(1) if m_g else "其他"
            cur_tvg_id = m_id.group(1) if m_id else ""
            cur_tvg_name = m_tn.group(1) if m_tn else ""
            cur_tvg_logo = m_logo.group(1) if m_logo else ""
            cur_ua = m_ua.group(1) if m_ua else ""
            cur_name = line.split(",", 1)[-1].strip() if "," in line else ""
            cur_ref = ""
        elif line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:"):]
            if opt.lower().startswith("http-referrer="):
                cur_ref = opt.split("=", 1)[1]
            elif opt.lower().startswith("http-user-agent=") and not cur_ua:
                cur_ua = opt.split("=", 1)[1]
        elif line.startswith("http") and cur_name:
            region = "hmt" if cur_group.startswith("港澳台") else ("overseas" if cur_group.startswith("海外") else "mainland")
            entries.append(im.ChannelEntry(
                name=cur_name, url=line, source="candidates",
                tvg_id=cur_tvg_id, tvg_name=cur_tvg_name, tvg_logo=cur_tvg_logo,
                user_agent=cur_ua, referer=cur_ref,
                region=region, subgroup=cur_group, display_name=cur_name,
                norm_key=f"{cur_group}|{cur_name}",
            ))
            cur_name = ""
    return entries


def safe_url(url: str) -> str:
    """对非 ASCII 字符做百分号编码，等价于 .NET HttpWebRequest 的自动编码。"""
    try:
        url.encode("ascii")
        return url
    except UnicodeEncodeError:
        p = urllib.parse.urlsplit(url)
        path = urllib.parse.quote(p.path, safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(p.query, safe="/%:@!$&'()*+,;=-._~?&=")
        return urllib.parse.urlunsplit((p.scheme, p.netloc, path, query, p.fragment))


def check_entry(entry: im.ChannelEntry, timeout: float, proxy: str, tries: int) -> im.ChannelEntry:
    """IPTV Checker method_17 等价检测。"""
    ua = entry.user_agent or CHECKER_UA
    err = ""
    url = safe_url(entry.url)
    for attempt in range(max(1, tries)):
        try:
            req = im._make_request(url, user_agent=ua, referer=entry.referer)
            # 复刻 Content-Type 头
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
            with _opener(proxy).open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status not in (200, 206):
                    err = f"http_{status}"
                    continue
                first = resp.read(READ_BYTES)
                if not first:
                    err = "empty"
                    continue
                head = first.decode("utf-8", errors="replace").lower().strip()
                if any(k in head for k in ERROR_KEYWORDS):
                    err = "error_page"
                    continue
                entry.alive = True
                entry.bytes_read = len(first)
                entry.stream_type = "ok"
                entry.error = ""
                return entry
        except Exception as e:
            err = type(e).__name__
            if isinstance(e, im.urllib.error.HTTPError):
                err = f"http_{e.code}"
        # 死链不重试（快速模式：一次失败即判死）
        break
    entry.alive = False
    entry.error = err
    return entry


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", default="candidates/iptv.m3u")
    ap.add_argument("--out-dir", default="quick_out")
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=200)
    ap.add_argument("--tries", type=int, default=1)
    ap.add_argument("--proxy", default="")
    ap.add_argument("--max-per-channel", type=int, default=12)
    args = ap.parse_args(argv)

    import json
    socket.setdefaulttimeout(args.timeout)
    repo_dir = Path(__file__).resolve().parent.parent
    rules = json.loads((repo_dir / "config" / "channel_rules.json").read_text(encoding="utf-8"))
    subgroup_order = rules.get("subgroup_order", [])

    cand = Path(args.candidates)
    # 从候选池首行提取 EPG
    epg_urls = []
    with cand.open(encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
    m_epg = re.search(r'x-tvg-url="([^"]*)"', first)
    if m_epg:
        epg_urls = [u.strip() for u in m_epg.group(1).split(",") if u.strip()]
    entries = parse_candidate_m3u_full(cand)
    print(f"[INFO] 候选池 {cand}: {len(entries)} 条 | timeout={args.timeout}s workers={args.workers} proxy={args.proxy or '直连'}", flush=True)

    t0 = time.time()
    alive: List[im.ChannelEntry] = []
    errs: Dict[str, int] = {}
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(check_entry, e, args.timeout, args.proxy, args.tries) for e in entries]
        for fut in concurrent.futures.as_completed(futs):
            e = fut.result()
            done += 1
            if e.alive:
                alive.append(e)
            else:
                errs[e.error] = errs.get(e.error, 0) + 1
            if done % 500 == 0 or done == len(entries):
                print(f"[PROG] {done}/{len(entries)}  alive={len(alive)}  elapsed={time.time()-t0:.1f}s", flush=True)

    elapsed = time.time() - t0
    selected = im.sort_entries(im.select_best_lines(alive, args.max_per_channel), subgroup_order)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    im.atomic_write(out / "iptv.m3u", im.render_m3u(selected, epg_urls))
    im.atomic_write(out / "iptv.txt", im.render_txt(selected))
    # 分地区
    for tag, pred in (("hmt", lambda e: e.region == "hmt"),
                      ("mainland", lambda e: e.region == "mainland"),
                      ("overseas_zh", lambda e: e.region == "overseas")):
        sub = [e for e in selected if pred(e)]
        im.atomic_write(out / f"{tag}.m3u", im.render_m3u(sub, epg_urls))
        im.atomic_write(out / f"{tag}.txt", im.render_txt(sub))
    fast = im.sort_entries(im.select_best_lines(alive, 1), subgroup_order)
    im.atomic_write(out / "fast.m3u", im.render_m3u(fast, epg_urls))

    # 分组统计
    gcnt: Dict[str, int] = {}
    for e in selected:
        gcnt[e.subgroup] = gcnt.get(e.subgroup, 0) + 1
    print(f"[DONE] 耗时 {elapsed:.1f}s | 在线 {len(alive)}/{len(entries)} ({100*len(alive)/max(1,len(entries)):.1f}%) | 精选 {len(selected)} 条", flush=True)
    print(f"[ERR] Top: {sorted(errs.items(), key=lambda x:-x[1])[:12]}", flush=True)
    print(f"[GROUP] {dict(sorted(gcnt.items()))}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
