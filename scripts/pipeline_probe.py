#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPTV 真源检测 + 分组（移植自 ubantu pipeline.py）"""
import re, json, os, time, socket
from collections import OrderedDict, Counter

BASE = "https://iptv.cqshushu.com"
import concurrent.futures
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
CHROME = "/usr/bin/google-chrome"
OUTDIR = os.path.expanduser("~/iptv/output")
TYPES = ["hotel", "multicast", "migu", "other"]
TOO_FREQ = "访问过于频繁"

# ============ 分组规则（与 group.py 一致） ============
CCTV_PREFIX = ("CCTV", "CGTN", "CETV", "CEV", "央广", "中国教育", "中国交通",
               "中国天气", "中央新影", "新影")
SPORT_KW = ("NBA", "CBA", "WCBA", "乒超", "斯诺克", "BWF", "全国青少年三大球",
            "动感地带", "东亚超级联赛", "意超杯", "浙BA", "WTCC", "24小时城市联赛",
            "体坛名栏汇", "赛事最经典", "体育赛事", "体育竞技", "体育休闲", "乒羽",
            "足球", "电竞联赛", "篮球联赛", "咪咕体育")
PAID_KW = ("CHC", "华数", "百事通", "bestv", "风云足球", "风云剧场", "风云音乐",
           "高尔夫网球", "高网", "第一剧场", "怀旧剧场", "女性时尚", "央视文化精品",
           "央视台球", "世界地理", "兵器科技", "求索", "发现之旅", "环球奇观",
           "环球旅游", "华语影院", "动作影院", "喜剧影院", "星光院线", "每日影院",
           "红色影院", "经典电影", "经典香港电影", "超清电影", "峨眉电影", "新片放映厅",
           "全球大片", "爱电影", "爱大剧", "爱上", "绚影", "天翼高清", "超清",
           "热门剧场", "热播剧场", "都市剧场", "欢笑剧场", "幸福剧场", "调解剧场",
           "谍战剧场", "经典剧场", "IPTV热播", "IPTV谍战", "IPTV经典", "IPTV相声",
           "IPTV法治", "IPTV野外", "IPTV魅力", "海看", "iHOT", "动漫秀场", "游戏风云",
           "电竞", "GTV", "网络棋牌", "棋牌", "天元围棋", "先锋乒羽", "魅力足球",
           "麻辣体育", "爱体育", "四海钓鱼", "快乐垂钓", "来钓鱼吧", "汽摩", "车迷",
           "极速汽车", "茶频道", "收藏天下", "文物宝库", "陶瓷", "墨宝", "书画", "国学",
           "书法", "武术世界", "高清纪实", "欢乐动漫", "青春动漫", "新动漫", "聚鲨",
           "魅力时尚", "生活时尚", "风尚", "靓妆", "美妆", "美食", "美人", "爱宠",
           "宠物", "云看熊猫", "熊猫频道", "卡酷", "乐游", "金鹰纪实", "天翼",
           "乐享", "私享家", "视界")
KID_KW = ("卡通", "动画", "少儿", "宝宝", "儿童", "优漫", "嘉佳", "哈哈炫动",
          "金鹰卡通", "亲子", "早教", "三角英语", "好学生", "百变课堂", "优优宝贝")
SHOP_KW = ("购物", "好享", "央广购物", "快乐购", "家有购物", "家家购物", "优购物",
           "中视购物", "东方购物", "欢腾购物", "山东居家", "湖北购物", "四川星空", "特产")
OPERA_KW = ("戏曲", "秦腔", "梨园", "豫剧")
MUSIC_KW = ("音乐", "MV", "ChannelV")
SAT_KW = ("卫视", "星空卫视", "凤凰", "国际")
GUIDE_KW = ("导视", "指南", "直播室", "九画面", "九屏", "测试", "预估", "推荐",
            "收视", "看天下", "精选", "未知", "未识别", "现场直播", "节目")
FIN_KW = ("财经", "财富", "理财", "第一财经", "东方财", "家庭理", "经济与科技", "财*")
LAW_KW = ("法治", "法制")
VARIETY_KW = ("综艺", "娱乐", "快乐生活", "悦美", "爱综艺", "爱生活", "最强综艺",
              "综艺咖秀", "热门综艺")
MILITARY_KW = ("军事", "国防")
MOVIE_KW = ("影视", "光影", "精彩影视", "影院", "剧场")
NEWS_KW = ("新闻综合", "公共新闻", "新闻")
EDU_KW = ("中学生", "教育", "学堂", "课堂")
FASHION_KW = ("时尚", "美妆", "美人", "魅力")
DOC_KW = ("纪实", "纪录", "地理", "科学", "健康", "养生", "乐龄学堂", "金色学堂",
          "探索", "求索", "老故事", "文物", "考古", "生态", "环境")
PROVINCE_CITY = {
    "河南": ["郑州", "洛阳", "南阳", "信阳", "驻马店", "漯河", "平顶山", "焦作",
             "三门峡", "许昌", "开封", "安阳", "濮阳", "新乡", "商丘", "周口",
             "济源", "巩义", "新密", "新郑", "登封", "中牟", "孟津", "宜阳",
             "嵩县", "渑池", "陕州", "卢氏", "邓州", "郏县", "舞钢", "舞阳",
             "临颍", "西平", "淅川", "镇平", "禹州", "大象", "睛彩", "健康中原",
             "健康河南", "河南"],
    "山东": ["济南", "青岛", "淄博", "枣庄", "东营", "烟台", "潍坊", "济宁",
             "泰安", "威海", "日照", "临沂", "德州", "聊城", "滨州", "菏泽",
             "兖州", "单县", "冠县", "夏津", "宁津", "安丘", "巨野", "平阴",
             "平原", "平度", "定陶", "惠民", "无棣", "昌乐", "昌邑", "曲阜",
             "梁山", "栖霞", "桓台", "武城", "沾化", "荣成", "莘县", "蒙阴",
             "金乡", "长清", "阳信", "陵城", "青州", "齐河", "诸城", "邹城",
             "郓城", "五莲", "乳山", "文登", "寿光", "东明", "东平", "兰陵",
             "宁阳", "沂源", "新泰", "滕州", "牟平", "禹城", "莱西", "莒县",
             "茌平", "济阳", "山东"],
    "四川": ["成都", "自贡", "攀枝花", "泸州", "德阳", "广元", "内江", "乐山",
             "眉山", "宜宾", "雅安", "资阳", "凉山", "开州", "武隆", "爱乐山",
             "i成都", "四川", "大爱四川"],
    "浙江": ["杭州", "宁波", "温州", "绍兴", "衢州", "之江", "浙江"],
    "江苏": ["南京", "南通", "徐州", "泰州", "盐城", "镇江", "宿迁", "淮安",
             "连云港", "溧水", "宜兴", "江苏"],
    "河北": ["保定", "石家庄", "河北"],
    "山西": ["太原", "大同", "朔州", "阳泉", "清徐", "阳曲", "晋能", "古交", "山西"],
    "辽宁": ["辽宁", "大连", "沈阳"], "吉林": ["吉林", "延边"], "黑龙江": ["黑龙江"],
    "安徽": ["安徽"], "福建": ["厦门", "海峡", "福建"], "江西": ["江西"],
    "湖北": ["湖北", "武汉"], "湖南": ["湖南"],
    "广东": ["广东", "深圳", "大湾区", "南方影视"], "广西": ["广西"],
    "海南": ["海南", "三沙"], "贵州": ["贵州"], "云南": ["云南"],
    "陕西": ["陕西", "农林"], "甘肃": ["甘肃"], "青海": ["青海"],
    "宁夏": ["宁夏"], "新疆": ["新疆"], "内蒙古": ["内蒙古"],
    "西藏": ["西藏", "康巴"], "北京": ["北京", "BTV", "BRTV"],
    "天津": ["天津", "蓟州", "静海", "滨海", "大港"], "上海": ["上海", "上视"],
    "重庆": ["重庆"],
}
CCTV_DROP_DESC = {"综合", "财经", "综艺", "体育", "体育赛事", "电影", "国防军事",
                  "电视剧", "纪录", "科教", "戏曲", "社会与法", "新闻", "少儿",
                  "音乐", "农业农村", "中文国际", "国际", "奥林匹克", "高清", "4K"}
CCTV_PAID_KW = ("风云", "第一剧场", "怀旧剧场", "女性时尚", "央视文化精品", "央视台球",
                "世界地理", "兵器科技", "高尔夫网球")


def normalize(name):
    n = name.strip()
    m = re.match(r"^CCTV[\s\-—·]*(\d+)([+＋]?)(.*)$", n, re.I)
    if m:
        num, plus, rest = m.group(1), m.group(2), m.group(3)
        rest = re.sub(r"[\s\-—·]*(4K|4k|HD|SD|LD|高清|超清|标清)[\s\-—·]*$", "", rest)
        rest = rest.strip(" -—·")
        rest = re.sub(r"^[Kk]$", "", rest).strip()
        rest = re.sub(r"^中文国际", "", rest).strip(" -—·")
        base = f"CCTV{num}+" if plus else f"CCTV-{num}"
        if rest in CCTV_DROP_DESC:
            return base
        return (base + " " + rest).strip() if rest else base
    n2 = n
    for _ in range(3):
        n3 = re.sub(r"[\s\-—·]*(4K|4k|HD|SD|LD|高清|超清|标清)[\s\-—·]*$", "", n2, flags=re.I).strip()
        if n3 == n2:
            break
        n2 = n3
    return n2 or n


def classify(name):
    if name.startswith("CCTV") and any(k in name for k in CCTV_PAID_KW):
        return "付费"
    if name.startswith(CCTV_PREFIX):
        return "央视"
    if name.startswith("4K") and name[2:] and not name[2].isdigit():
        return "付费"
    if any(k in name for k in SPORT_KW): return "体育"
    if any(k in name for k in PAID_KW): return "付费"
    if any(k in name for k in KID_KW): return "少儿"
    if any(k in name for k in SHOP_KW): return "购物"
    if any(k in name for k in OPERA_KW): return "戏曲"
    if any(k in name for k in MUSIC_KW): return "音乐"
    if any(k in name for k in SAT_KW): return "卫视"
    for prov, cities in PROVINCE_CITY.items():
        for c in cities:
            if name.startswith(c):
                return f"地方·{prov}"
    if any(k in name for k in GUIDE_KW): return "导视"
    if any(k in name for k in FIN_KW): return "财经"
    if any(k in name for k in LAW_KW): return "法治"
    if any(k in name for k in VARIETY_KW): return "综艺"
    if any(k in name for k in MILITARY_KW): return "军事"
    if any(k in name for k in MOVIE_KW): return "影视"
    if any(k in name for k in NEWS_KW): return "新闻"
    if any(k in name for k in EDU_KW): return "教育"
    if any(k in name for k in FASHION_KW): return "时尚"
    if any(k in name for k in DOC_KW): return "纪录"
    return "其他"

def test_reachable(urls, timeout=3, max_test=5):
    n = 0
    for _, u in urls:
        if n >= max_test:
            break
        n += 1
        m = re.search(r"https?://([^/:]+)(?::(\d+))?", u)
        if not m:
            continue
        host, port = m.group(1), int(m.group(2) or 80)
        try:
            s = socket.create_connection((host, port), timeout=timeout)
            s.close()
            return True
        except Exception:
            continue
    return False


# ============ 候选池读取 / 渲染 ============
import argparse
import datetime as dt
import sys
import urllib.parse
from pathlib import Path
from collections import defaultdict

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import iptv_maintain as im


def load_exclude(rules):
    en = [re.compile(p, re.IGNORECASE) for p in rules.get("exclude_name_patterns", [])]
    eu = [re.compile(p, re.IGNORECASE) for p in rules.get("exclude_url_patterns", [])]
    return en, eu


def parse_candidates(path):
    """解析标准 m3u，返回 (name, url, group_raw, tvg_id, tvg_logo, ua, referer)。"""
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    i = 0
    while i < len(lines):
        l = lines[i].strip()
        if l.startswith("#EXTINF"):
            url = lines[i + 1].strip() if i + 1 < len(lines) else ""
            i += 2
            if not url.startswith("http"):
                continue
            name = l.split(",", 1)[-1].strip()
            g = re.search(r'group-title="([^"]*)"', l)
            tid = re.search(r'tvg-id="([^"]*)"', l)
            logo = re.search(r'tvg-logo="([^"]*)"', l)
            out.append({
                "name": name, "url": url,
                "group_raw": g.group(1) if g else "",
                "tvg_id": tid.group(1) if tid else "",
                "tvg_logo": logo.group(1) if logo else "",
                "ua": "", "referer": "",
            })
        else:
            i += 1
    return out


def host_port(url):
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return None
        return (p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except Exception:
        return None


def detect_alive(entries, timeout=3, max_test=5, workers=120):
    """pipeline.py 规则：按 host:port 聚合，抽前 max_test 条做 TCP 连通，任一通=整组可观看。"""
    groups = defaultdict(list)
    for e in entries:
        hp = host_port(e["url"])
        if hp:
            groups[hp].append(e)
    alive = []
    done = 0
    total = len(groups)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(test_reachable, [(x["name"], x["url"]) for x in chans], timeout, max_test): hp
                for hp, chans in groups.items()}
        for fut in concurrent.futures.as_completed(futs):
            hp = futs[fut]
            done += 1
            try:
                ok = fut.result()
            except Exception:
                ok = False
            if ok:
                alive.extend(groups[hp])
            if done % 200 == 0 or done == total:
                print(f"[detect] {done}/{total} 主机组 | 可观看 {len(alive)} 条", flush=True)
    return alive


def make_entry(name, url, group):
    e = im.ChannelEntry(name=name, url=url, source="pipeline")
    e.display_name = name
    e.subgroup = group
    e.region = "mainland"
    e.alive = True
    e.ttfb_ms = 0
    e.speed_kbps = 0.0
    e.norm_key = f"{group}|{im.make_norm_key(name)}"
    return e


HMT_KW = ("香港", "澳门", "台湾", "港台", "翡翠", "明珠", "亚视", "TVB", "RTHK", "HOY", "NOW", "中视", "华视", "台视", "公视", "东森", "三立", "民视")
OVERSEAS_KW = ("海外", "新加坡", "马来西亚", "美国", "加拿大", "澳洲", "英国", "日本", "韩国", "法国", "德国", "东南亚")


def region_of(name):
    if any(k in name for k in HMT_KW):
        return "hmt"
    if any(k in name for k in OVERSEAS_KW):
        return "overseas"
    return "mainland"


def main(argv=None):
    ap = argparse.ArgumentParser(description="pipeline.py 检测+分组（读候选池）")
    ap.add_argument("--repo-dir", default=str(REPO_DIR))
    ap.add_argument("--candidates", default="candidates/iptv.m3u")
    ap.add_argument("--out-dir", default="playlists")
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--max-test", type=int, default=5)
    ap.add_argument("--workers", type=int, default=120)
    ap.add_argument("--probe-env", default="centos-pipeline-tcp")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    repo_dir = Path(args.repo_dir).resolve()
    rules = json.loads((repo_dir / "config" / "channel_rules.json").read_text(encoding="utf-8"))
    sources_cfg = json.loads((repo_dir / "sources.json").read_text(encoding="utf-8"))
    epg_urls = sources_cfg.get("epg_urls", [])
    en, eu = load_exclude(rules)

    cand = Path(args.candidates)
    if not cand.is_absolute():
        cand = repo_dir / cand
    raw = parse_candidates(cand)
    # 级前排除（保留 channel_rules.json 全部规则）
    entries = [e for e in raw if not (any(rx.search(e["name"]) or rx.search(e["group_raw"]) for rx in en)
                                      or any(rx.search(e["url"]) for rx in eu))]
    print(f"[pipeline] 候选 {len(raw)} -> 级前排除 {len(raw)-len(entries)} -> 待检 {len(entries)}", flush=True)

    t0 = time.monotonic()
    alive = detect_alive(entries, args.timeout, args.max_test, args.workers)
    print(f"[pipeline] TCP 抽测可观看 {len(alive)}/{len(entries)} | 耗时 {time.monotonic()-t0:.1f}s", flush=True)
    if not alive:
        print("[pipeline] 错误：0 条可观看，拒绝覆盖", file=sys.stderr)
        return 4

    # normalize + classify + 同名多线路模糊合并（pipeline.py 原逻辑）
    grouped = OrderedDict()
    for e in alive:
        nn = normalize(e["name"])
        g = classify(nn)
        if g in ("购物", "导视"):
            continue
        grouped.setdefault((g, nn), []).append(e)

    FIXED = ["央视", "卫视", "体育", "付费", "少儿", "戏曲", "音乐", "纪录",
             "财经", "法治", "综艺", "军事", "影视", "新闻", "教育", "时尚"]
    def gkey(g):
        if g in FIXED:
            return (0, FIXED.index(g))
        if g.startswith("地方·"):
            return (1, g)
        return (2, g)

    selected = []
    for (g, nn) in sorted(grouped.keys(), key=lambda x: (gkey(x[0]), x[1])):
        for e in grouped[(g, nn)]:
            selected.append(make_entry(nn, e["url"], g))
    print(f"[pipeline] 分组合并完成：{len(selected)} 条线路 / {len(grouped)} 个频道", flush=True)

    # 兼容订阅文件切分
    hmt_list = [e for e in selected if region_of(e.display_name) == "hmt"]
    overseas_list = [e for e in selected if region_of(e.display_name) == "overseas"]
    mainland_list = [e for e in selected if region_of(e.display_name) == "mainland"]
    combined_main = im.sort_entries(hmt_list + mainland_list, rules.get("subgroup_order", []))
    fast_all = []
    seen_nk = set()
    for e in combined_main:
        if e.norm_key not in seen_nk:
            seen_nk.add(e.norm_key)
            fast_all.append(e)

    stat = Counter(e.subgroup for e in selected)
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    status = {
        "version": im.VERSION,
        "updated_at": now_str,
        "probe_env": args.probe_env,
        "candidates": len(raw),
        "stage1_alive": len(entries),
        "alive_total": len(alive),
        "pass_rate": round(len(alive) * 100.0 / max(len(raw), 1), 1),
        "avg_ttfb_ms": 0,
        "avg_speed_kbps": 0.0,
        "counts": {
            "hmt_channels": len({e.norm_key for e in hmt_list}),
            "hmt_lines": len(hmt_list),
            "mainland_channels": len({e.norm_key for e in mainland_list}),
            "mainland_lines": len(mainland_list),
            "overseas_channels": len({e.norm_key for e in overseas_list}),
            "overseas_lines": len(overseas_list),
            "combined_lines": len(combined_main),
            "fast_lines": len(fast_all),
        },
        "group_stats": dict(stat),
        "sources": {"candidates-m3u": {"status": "ok", "raw": len(raw), "kept": len(entries)}},
        "top_errors": {},
    }
    print(f"[pipeline] 汇总：候选 {len(raw)} -> 排除 {len(raw)-len(entries)} -> TCP可观看 {len(alive)} -> 精选 {len(selected)}", flush=True)
    for g, n in sorted(stat.items(), key=lambda x: -x[1]):
        print(f"  {g}: {n}", flush=True)

    if args.dry_run:
        print("[pipeline] dry-run，未写入文件")
        return 0

    pl_dir = repo_dir / args.out_dir
    im.atomic_write(pl_dir / "iptv.m3u", im.render_m3u(selected, epg_urls))
    im.atomic_write(pl_dir / "iptv.txt", im.render_txt(selected))
    im.atomic_write(pl_dir / "fast.m3u", im.render_m3u(fast_all, epg_urls))
    im.atomic_write(pl_dir / "hmt.m3u", im.render_m3u(hmt_list, epg_urls))
    im.atomic_write(pl_dir / "hmt.txt", im.render_txt(hmt_list))
    im.atomic_write(pl_dir / "mainland.m3u", im.render_m3u(mainland_list, epg_urls))
    im.atomic_write(pl_dir / "mainland.txt", im.render_txt(mainland_list))
    im.atomic_write(pl_dir / "overseas_zh.m3u", im.render_m3u(overseas_list, epg_urls))
    im.atomic_write(pl_dir / "overseas_zh.txt", im.render_txt(overseas_list))
    if args.out_dir == "playlists":
        im.atomic_write(repo_dir / "status.json", json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        im.atomic_write(repo_dir / "report.md", im.build_report_md(status, combined_main, overseas_list, {}))
        im.update_readme_stats(repo_dir / "README.md", status)
    print(f"[pipeline] 已原子写入 {pl_dir}、status.json、report.md、README.md | 总耗时 {time.monotonic()-t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
