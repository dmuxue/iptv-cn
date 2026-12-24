#!/usr/bin/env python3
"""两级 IPTV 真流探测（CentOS 直连出口）。

第一级：IPTV Checker 2.1 风格快速检测（GET + 前 2049 字节错误页判定）
        -> 3068 条候选池约 36s 收敛到 ~813 条
第二级：对第一级存活条目做严格拉流探测（复用 iptv_maintain.probe_entry，
        含 HLS 分片链、TTFB、带宽校验）
        -> ~813 条约 56s 收敛到 ~537 条真流
输出与 iptv_maintain.py --out-dir playlists 完全一致的播放列表 + status.json
+ report.md + README.md，供 update_and_push.sh 提交推送。
"""
import argparse
import concurrent.futures
import datetime as dt
import json
import re
import socket
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import iptv_maintain as im
import quick_check as qc


def organize_entries(entries: List[im.ChannelEntry], rules: dict) -> Tuple[List[im.ChannelEntry], List[str]]:
    """整理频道：规范显示名、清理脏名与垃圾 tvg-id、重算 norm_key。

    返回 (整理后条目, 剔除记录)。
    """
    aliases = rules.get("name_aliases", {})
    exclude_name_res = [re.compile(pat, re.IGNORECASE) for pat in rules.get("exclude_name_patterns", [])]
    exclude_url_res = [re.compile(pat, re.IGNORECASE) for pat in rules.get("exclude_url_patterns", [])]
    kept: List[im.ChannelEntry] = []
    dropped: List[str] = []
    for e in entries:
        name = e.display_name.strip()
        # 规则层保险：排除非直播/点播/慢直播等（候选池未重跑时立即生效）
        if (any(rx.search(e.name) or rx.search(e.group_raw) for rx in exclude_name_res)
                or any(rx.search(e.url) for rx in exclude_url_res)):
            dropped.append(f"{name} (excluded)")
            continue
        # 剔除明显脏频道名：CCTV 后跟 4 位以上数字（如 CCTV20241 伪直播流）
        if re.match(r"^CCTV\s*-?\s*\d{4,}", name, re.IGNORECASE):
            dropped.append(f"{name} (bad_cctv_num)")
            continue
        # 规范化显示名（统一 CCTV 编号、去多余 HD/FHD、去别名）
        norm_name = im.normalize_display_name(name, aliases)
        if norm_name != name:
            e.display_name = norm_name
            e.name = norm_name
            e.tvg_name = norm_name if e.tvg_name else ""
        # 用规范化后的名字重算 norm_key，合并 CGTN 英语 / CGTN英语 等同类写法
        e.norm_key = f"{e.subgroup}|{im.make_norm_key(norm_name)}"
        # 清理垃圾 tvg-id：纯数字、"20"/"1"/"6140" 之类无意义 ID
        if e.tvg_id and (e.tvg_id.isdigit() or len(e.tvg_id) < 2):
            e.tvg_id = ""
        kept.append(e)
    return kept, dropped


def stage2_probe(entry: im.ChannelEntry, timeout: float, max_ttfb_ms: int, min_speed_kbps: float) -> im.ChannelEntry:
    """对第一级存活条目做严格拉流探测。

    注意：probe_entry 的失败分支只设 error 不重置 alive，而第一级已把 alive=True，
    因此必须在此显式重置探测结果字段。
    """
    entry.alive = False
    entry.ttfb_ms = 999999
    entry.speed_kbps = 0.0
    entry.score = 9999999.0
    entry.bytes_read = 0
    entry.stream_type = ""
    entry.error = ""
    try:
        im.probe_entry(entry, timeout=timeout, max_ttfb_ms=max_ttfb_ms, min_speed_kbps=min_speed_kbps)
    except Exception as e:
        entry.alive = False
        entry.error = type(e).__name__
    return entry


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="两级 IPTV 真流探测")
    ap.add_argument("--repo-dir", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--candidates", default="candidates/iptv.m3u")
    ap.add_argument("--out-dir", default="playlists")
    ap.add_argument("--stage1-timeout", type=float, default=5.0)
    ap.add_argument("--stage1-workers", type=int, default=200)
    ap.add_argument("--stage2-timeout", type=float, default=4.0)
    ap.add_argument("--stage2-workers", type=int, default=40)
    ap.add_argument("--max-ttfb-ms", type=int, default=2000, help="stage2 首包延迟上限(ms)")
    ap.add_argument("--min-speed-kbps", type=float, default=100.0, help="stage2 最低带宽(KB/s)")
    ap.add_argument("--max-lines", type=int, default=3, help="每频道最多保留线路数")
    ap.add_argument("--probe-env", default="centos-two-stage-direct")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    repo_dir = Path(args.repo_dir).resolve()
    rules = json.loads((repo_dir / "config" / "channel_rules.json").read_text(encoding="utf-8"))
    sources_cfg = json.loads((repo_dir / "sources.json").read_text(encoding="utf-8"))
    subgroup_order = rules.get("subgroup_order", [])
    epg_urls = sources_cfg.get("epg_urls", [])
    max_ttfb_ms = args.max_ttfb_ms
    min_speed_kbps = args.min_speed_kbps

    cand = Path(args.candidates)
    if not cand.is_absolute():
        cand = repo_dir / cand
    entries = qc.parse_candidate_m3u_full(cand)
    # 级前过滤：按排除规则剔除慢直播/点播/非直播，避免浪费两级探测
    _en = [re.compile(pat, re.IGNORECASE) for pat in rules.get("exclude_name_patterns", [])]
    _eu = [re.compile(pat, re.IGNORECASE) for pat in rules.get("exclude_url_patterns", [])]
    _pre = [e for e in entries if not (any(rx.search(e.name) or rx.search(e.group_raw) for rx in _en)
                                       or any(rx.search(e.url) for rx in _eu))]
    _excluded = len(entries) - len(_pre)
    if _excluded:
        print(f"[two-stage] 级前排除非直播/点播 {_excluded} 条", flush=True)
    entries = _pre
    if not entries:
        print("[two-stage] 错误：候选池为空", file=sys.stderr)
        return 2
    print(f"[two-stage] 候选池 {len(entries)} 条 | stage1={args.stage1_workers}线程/{args.stage1_timeout}s | "
          f"stage2={args.stage2_workers}线程/{args.stage2_timeout}s", flush=True)

    socket.setdefaulttimeout(args.stage1_timeout)
    t0 = time.monotonic()
    # ---------- 第一级：IPTV Checker 风格快检（直连） ----------
    s1_alive: List[im.ChannelEntry] = []
    s1_err: Dict[str, int] = {}
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.stage1_workers) as ex:
        futs = [ex.submit(qc.check_entry, e, args.stage1_timeout, "", 1) for e in entries]
        for fut in concurrent.futures.as_completed(futs):
            e = fut.result()
            done += 1
            if e.alive:
                s1_alive.append(e)
            else:
                s1_err[e.error] = s1_err.get(e.error, 0) + 1
            if done % 500 == 0 or done == len(entries):
                print(f"[stage1] {done}/{len(entries)} | 快检通过 {len(s1_alive)} | {time.monotonic()-t0:.1f}s", flush=True)
    t1 = time.monotonic()
    print(f"[stage1] 完成：{len(s1_alive)}/{len(entries)} ({100*len(s1_alive)/len(entries):.1f}%) 耗时 {t1-t0:.1f}s", flush=True)
    if not s1_alive:
        print("[two-stage] 错误：第一级 0 条通过，拒绝覆盖", file=sys.stderr)
        return 4

    # ---------- 第二级：严格拉流探测（直连） ----------
    socket.setdefaulttimeout(args.stage2_timeout)
    alive: List[im.ChannelEntry] = []
    err_counts: Dict[str, int] = dict(s1_err)
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.stage2_workers) as ex:
        futs = [ex.submit(stage2_probe, e, args.stage2_timeout, max_ttfb_ms, min_speed_kbps) for e in s1_alive]
        for fut in concurrent.futures.as_completed(futs):
            e = fut.result()
            done += 1
            if e.alive:
                alive.append(e)
            else:
                bucket = (e.error or "unknown").split(":", 1)[0]
                err_counts[bucket] = err_counts.get(bucket, 0) + 1
            if done % 200 == 0 or done == len(s1_alive):
                print(f"[stage2] {done}/{len(s1_alive)} | 真流可播 {len(alive)} | {time.monotonic()-t1:.1f}s", flush=True)
    elapsed = time.monotonic() - t0
    print(f"[stage2] 完成：{len(alive)}/{len(s1_alive)} | 总耗时 {elapsed:.1f}s", flush=True)
    if not alive:
        print("[two-stage] 错误：第二级 0 条可播，拒绝覆盖", file=sys.stderr)
        return 4

    alive, dropped = organize_entries(alive, rules)
    if dropped:
        print(f"[two-stage] 整理剔除脏频道名 {len(dropped)} 条: {dropped[:10]}", flush=True)
    selected_all = im.sort_entries(im.select_best_lines(alive, args.max_lines), subgroup_order)
    fast_all = im.sort_entries(im.select_best_lines(alive, 1), subgroup_order)
    hmt_list = [e for e in selected_all if e.region == "hmt"]
    mainland_list = [e for e in selected_all if e.region == "mainland"]
    overseas_list = [e for e in selected_all if e.region == "overseas"]
    combined_main = im.sort_entries(hmt_list + mainland_list, subgroup_order)
    fast_main = [e for e in fast_all if e.region in ("hmt", "mainland")]

    avg_ttfb = int(sum(e.ttfb_ms for e in combined_main) / max(len(combined_main), 1))
    avg_speed = round(sum(e.speed_kbps for e in combined_main) / max(len(combined_main), 1), 1)
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    status = {
        "version": im.VERSION,
        "updated_at": now_str,
        "probe_env": args.probe_env,
        "candidates": len(entries),
        "stage1_alive": len(s1_alive),
        "alive_total": len(alive),
        "pass_rate": round(len(alive) * 100.0 / max(len(entries), 1), 1),
        "avg_ttfb_ms": avg_ttfb,
        "avg_speed_kbps": avg_speed,
        "counts": {
            "hmt_channels": len({e.norm_key for e in hmt_list}),
            "hmt_lines": len(hmt_list),
            "mainland_channels": len({e.norm_key for e in mainland_list}),
            "mainland_lines": len(mainland_list),
            "overseas_channels": len({e.norm_key for e in overseas_list}),
            "overseas_lines": len(overseas_list),
            "combined_lines": len(combined_main),
            "fast_lines": len(fast_main),
        },
        "sources": {"candidates-m3u": {"status": "ok", "raw": len(entries), "kept": len(entries)}},
        "top_errors": dict(sorted(err_counts.items(), key=lambda x: -x[1])[:10]),
    }
    print(f"[two-stage] 汇总：候选 {len(entries)} → 快检 {len(s1_alive)} → 真流 {len(alive)} | "
          f"精选 {len(combined_main)} | 港澳台 {status['counts']['hmt_lines']} 大陆 {status['counts']['mainland_lines']} | "
          f"均延迟 {avg_ttfb}ms 均速 {avg_speed}KB/s", flush=True)

    if args.dry_run:
        print("[two-stage] dry-run，未写入文件")
        return 0

    pl_dir = repo_dir / args.out_dir
    im.atomic_write(pl_dir / "iptv.m3u", im.render_m3u(combined_main, epg_urls))
    im.atomic_write(pl_dir / "iptv.txt", im.render_txt(combined_main))
    im.atomic_write(pl_dir / "fast.m3u", im.render_m3u(fast_main, epg_urls))
    im.atomic_write(pl_dir / "hmt.m3u", im.render_m3u(hmt_list, epg_urls))
    im.atomic_write(pl_dir / "hmt.txt", im.render_txt(hmt_list))
    im.atomic_write(pl_dir / "mainland.m3u", im.render_m3u(mainland_list, epg_urls))
    im.atomic_write(pl_dir / "mainland.txt", im.render_txt(mainland_list))
    im.atomic_write(pl_dir / "overseas_zh.m3u", im.render_m3u(overseas_list, epg_urls))
    im.atomic_write(pl_dir / "overseas_zh.txt", im.render_txt(overseas_list))
    if args.out_dir == "playlists":
        im.atomic_write(repo_dir / "status.json", json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        im.atomic_write(repo_dir / "report.md", im.build_report_md(status, combined_main, overseas_list, err_counts))
        im.update_readme_stats(repo_dir / "README.md", status)
    print(f"[two-stage] 已原子写入 {pl_dir}、status.json、report.md、README.md | 总耗时 {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
