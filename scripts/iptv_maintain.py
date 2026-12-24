#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPTV 中文直播源收集、分类、真流探测、测速与维护脚本（零第三方依赖）。"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import ipaddress
import json
import os
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

VERSION = "1.1.1"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MAX_SOURCE_BYTES = 16 * 1024 * 1024   # 上游源列表上限 16MB
MAX_MANIFEST_BYTES = 512 * 1024       # HLS m3u8 清单上限 512KB
MAX_PROBE_BYTES = 192 * 1024          # 单路探测最多读取 192KB
MAX_PROBE_READ_SEC = 3.5              # 单路流数据读取窗口上限
MIN_DIRECT_BYTES = 8192               # HTTP/TS 直连至少收到 8KB 有效数据
MIN_HLS_SEG_BYTES = 2048              # HLS 分片至少收到 2KB 有效数据
MAX_REDIRECTS = 5

MULTI_URL_SPLIT_RE = re.compile(r",(?=(?:https?|rtp|rtsp)://)", re.IGNORECASE)
NAME_CLEAN_RE = re.compile(
    r"\s*(?:\(\d+[pi]\)|\[(?:Geo-blocked|Not 24/7|HD|SD|FHD|UHD|4K)\]|"
    r"\(\d+ms\)|@\w+)\s*",
    re.IGNORECASE,
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
HTML_ERR_RE = re.compile(
    rb"^\s*(?:<!doctype\s+html|<html|<head|<body|<\?xml|\{\s*\"(?:error|message|code)\")",
    re.IGNORECASE,
)
CCTV_DIGIT_RE = re.compile(r"^CCTV[\s-]*(\d+\+?)(?=\D|$)", re.IGNORECASE)

# 禁止探测/写入公开仓库的内网/保留网段
BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain"}

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """逐跳校验重定向目标，拦截内网/回环/非 http(s) 地址。"""

    def __init__(self) -> None:
        super().__init__()
        self.redirects = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.redirects += 1
        if self.redirects > MAX_REDIRECTS:
            raise urllib.error.HTTPError(newurl, code, "too many redirects", headers, fp)
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not is_public_http_url(abs_url):
            raise urllib.error.HTTPError(abs_url, 403, "blocked redirect target", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def build_opener(use_insecure_ssl: bool = True, proxy: str = "") -> urllib.request.OpenerDirector:
    """默认显式禁用环境变量代理；仅当显式传入 proxy 时走指定出口。"""
    handlers = [
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _SafeRedirectHandler(),
    ]
    if use_insecure_ssl:
        handlers.append(urllib.request.HTTPSHandler(context=_SSL_CTX))
    return urllib.request.build_opener(*handlers)


def is_public_http_url(url: str) -> bool:
    """仅允许公网 http/https URL；字面量 IP 拒绝私有/回环/链路本地/组播/保留地址。"""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in BLOCKED_HOSTNAMES or host.endswith(".local"):
        return False
    # 拒绝无点号主机名（如内网短名）
    if "." not in host and ":" not in host:
        return False
    # 尝试解析 IP（含十进制/十六进制简写）
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        # 检查纯数字十进制 IPv4 绕过（如 http://167772161/）
        if host.isdigit():
            return False
    return True


def strip_control_chars(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


def split_extinf_line(line: str) -> Tuple[Dict[str, str], str]:
    """按引号状态解析 #EXTINF 属性与频道名，修复 UA 含逗号导致的截断 bug。"""
    rest = line.strip()
    if rest.startswith("#EXTINF:"):
        rest = rest[len("#EXTINF:") :]
    in_quotes = False
    comma_idx = -1
    for i, ch in enumerate(rest):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            comma_idx = i
            break
    if comma_idx == -1:
        attr_part, name_part = rest, ""
    else:
        attr_part, name_part = rest[:comma_idx], rest[comma_idx + 1 :]
    attrs = {k.lower(): strip_control_chars(v) for k, v in ATTR_RE.findall(attr_part)}
    return attrs, strip_control_chars(name_part)


def split_multi_urls(raw: str) -> List[str]:
    """拆分 aptv_ready.m3u 等逗号拼接的多线路 URL，保留不含协议的逗号参数。"""
    raw = raw.strip()
    if not raw:
        return []
    parts = MULTI_URL_SPLIT_RE.split(raw)
    out: List[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if "$" in p:
            p = p.split("$", 1)[0].strip()
        out.append(p)
    return out


@dataclass
class ChannelEntry:
    name: str
    url: str
    source: str
    group_raw: str = ""
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    user_agent: str = ""
    referer: str = ""
    hint_region: str = "auto"
    isp_note: str = ""
    region: str = ""          # hmt / mainland / overseas
    subgroup: str = ""        # e.g. 港澳台·香港 / 大陆·央视
    display_name: str = ""
    norm_key: str = ""
    # 探测结果
    alive: bool = False
    ttfb_ms: int = 999999
    speed_kbps: float = 0.0
    score: float = 9999999.0
    stream_type: str = ""
    bytes_read: int = 0
    error: str = ""


def parse_m3u_text(
    text: str, source_name: str, hint_region: str = "auto"
) -> List[ChannelEntry]:
    entries: List[ChannelEntry] = []
    pending_attrs: Optional[Dict[str, str]] = None
    pending_name = ""
    pending_ua = ""
    pending_ref = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            pending_attrs, pending_name = split_extinf_line(line)
            pending_ua = pending_attrs.get("http-user-agent", "")
            pending_ref = pending_attrs.get("http-referrer", "")
            continue
        if line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:") :]
            if opt.lower().startswith("http-user-agent="):
                pending_ua = opt.split("=", 1)[1].strip()
            elif opt.lower().startswith("http-referrer="):
                pending_ref = opt.split("=", 1)[1].strip()
            continue
        if line.startswith("#"):
            continue
        if pending_attrs is not None:
            # 正确按协议边界拆分
            isp_note = ""
            if "$" in line and not MULTI_URL_SPLIT_RE.search(line):
                line_url, isp_note = line.split("$", 1)
                urls = [line_url.strip()]
                isp_note = isp_note.strip()
            else:
                urls = split_multi_urls(line)
            for u in urls:
                if not u.lower().startswith(("http://", "https://")):
                    continue
                display = pending_name or pending_attrs.get("tvg-name", "") or "未知频道"
                entries.append(
                    ChannelEntry(
                        name=display,
                        url=u,
                        source=source_name,
                        group_raw=pending_attrs.get("group-title", ""),
                        tvg_id=pending_attrs.get("tvg-id", ""),
                        tvg_name=pending_attrs.get("tvg-name", "") or display,
                        tvg_logo=pending_attrs.get("tvg-logo", ""),
                        user_agent=pending_ua,
                        referer=pending_ref,
                        hint_region=hint_region,
                        isp_note=isp_note,
                    )
                )
            pending_attrs = None
            pending_name = ""
            pending_ua = ""
            pending_ref = ""
    return entries


def parse_txt_text(
    text: str, source_name: str, hint_region: str = "auto"
) -> List[ChannelEntry]:
    entries: List[ChannelEntry] = []
    current_group = "未分类"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ",#genre#" in line:
            current_group = strip_control_chars(line.split(",", 1)[0]) or "未分类"
            continue
        if "," not in line:
            continue
        ch_name, right = line.split(",", 1)
        ch_name = strip_control_chars(ch_name)
        isp_note = ""
        if "$" in right and not MULTI_URL_SPLIT_RE.search(right):
            right, isp_note = right.split("$", 1)
            isp_note = isp_note.strip()
        for u in split_multi_urls(right):
            if not u.lower().startswith(("http://", "https://")):
                continue
            entries.append(
                ChannelEntry(
                    name=ch_name,
                    url=u,
                    source=source_name,
                    group_raw=current_group,
                    tvg_name=ch_name,
                    hint_region=hint_region,
                    isp_note=isp_note,
                )
            )
    return entries


def parse_source_content(
    text: str, source_name: str, hint_region: str = "auto"
) -> List[ChannelEntry]:
    if "#EXTINF:" in text[:8192] or text.lstrip().startswith("#EXTM3U"):
        return parse_m3u_text(text, source_name, hint_region)
    return parse_txt_text(text, source_name, hint_region)


def _kw_match(kw: str, text_low: str) -> bool:
    """关键词匹配：短 ASCII 词使用词边界，避免 'tvb' 误命中 'ETVBeats'/'NKTVBangla'/'wedotvBig'。"""
    k = kw.lower().strip()
    if not k:
        return False
    if k.startswith(".") and k.endswith("@"):
        return k in text_low
    if all(ord(c) < 128 for c in k) and re.search(r"[a-z0-9]", k):
        # ASCII 词用非字母数字边界匹配
        return re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", text_low) is not None
    return k in text_low


def _is_non_chinese_id(tvg_id: str, rules: dict) -> bool:
    tid = (tvg_id or "").lower()
    if not tid:
        return False
    return any(suf in tid for suf in rules.get("non_chinese_id_suffixes", []))


def is_chinese_candidate(entry: ChannelEntry, rules: dict) -> bool:
    if _is_non_chinese_id(entry.tvg_id, rules) and not CJK_RE.search(entry.name):
        return False
    hay = f"{entry.name} {entry.tvg_id} {entry.tvg_name} {entry.group_raw}".lower()
    if CJK_RE.search(entry.name) or CJK_RE.search(entry.tvg_name):
        return True
    if any(k in hay for k in (".cn@", ".hk@", ".mo@", ".tw@")):
        return True
    for kw in ("cctv", "cgtn", "tvb", "phoenix", "viutv", "rthk", "hoy tv", "hoy infotainment"):
        if _kw_match(kw, hay):
            return True
    for kw in rules.get("hk_keywords", []) + rules.get("mo_keywords", []) + rules.get("tw_keywords", []):
        if _kw_match(kw, hay):
            return True
    return False


def normalize_display_name(raw_name: str, name_aliases: Dict[str, str]) -> str:
    # 清理上游已损坏的 UA 残留前缀（如 'like Gecko) Chrome/... group-title="...",内蒙古卫视'）
    if "group-title=" in raw_name and "," in raw_name:
        raw_name = raw_name.rsplit(",", 1)[-1]
    cleaned = NAME_CLEAN_RE.sub(" ", raw_name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|•")
    # 精确匹配别名
    if cleaned in name_aliases:
        return name_aliases[cleaned]
    lower_aliases = {k.lower(): v for k, v in name_aliases.items()}
    if cleaned.lower() in lower_aliases:
        return lower_aliases[cleaned.lower()]
    # 标准化 CCTV 名称（如 CCTV-1 / CCTV 1 / CCTV1HD -> CCTV1）
    m = CCTV_DIGIT_RE.match(cleaned)
    if m and "4k" not in cleaned.lower() and "8k" not in cleaned.lower() and "欧洲" not in cleaned and "美洲" not in cleaned and "europe" not in cleaned.lower() and "america" not in cleaned.lower():
        return f"CCTV{m.group(1)}"
    # 去掉尾部多余 HD/FHD（仅限中文电视台名）
    if CJK_RE.search(cleaned):
        cleaned = re.sub(r"(?:FHD|HD)$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = cleaned.replace("台台", "台")
    return cleaned or raw_name.strip()


def make_norm_key(display_name: str) -> str:
    s = display_name.lower()
    s = s.replace("臺", "台").replace("衛", "卫").replace("視", "视").replace("新", "新")
    s = s.replace("電視", "电视").replace("頻道", "频道").replace("體育", "体育")
    s = s.replace("新聞", "新闻").replace("綜藝", "综艺").replace("電影", "电影")
    s = s.replace("音樂", "音乐").replace("財經", "财经").replace("綜合", "综合")
    s = re.sub(r"(?:频道|电视台|高清|超清|标清|4ksdr|4k\(hdr\)|4k\(sdr\)|fhd|uhd|hd|sd)$", "", s)
    s = re.sub(r"[\s\-_·•()（）\[\]【】]", "", s)
    return s or display_name.lower()


def classify_entry(entry: ChannelEntry, rules: dict) -> bool:
    """分类到 港澳台地区 / 大陆地区 / 海外中文；若被黑名单命中返回 False。"""
    name_aliases = rules.get("name_aliases", {})
    exclude_name_res = [re.compile(p, re.IGNORECASE) for p in rules.get("exclude_name_patterns", [])]
    exclude_url_res = [re.compile(p, re.IGNORECASE) for p in rules.get("exclude_url_patterns", [])]

    if not is_public_http_url(entry.url):
        return False
    if _is_non_chinese_id(entry.tvg_id, rules) and not CJK_RE.search(entry.name):
        return False
    for rx in exclude_name_res:
        if rx.search(entry.name) or rx.search(entry.group_raw):
            return False
    for rx in exclude_url_res:
        if rx.search(entry.url):
            return False

    display = normalize_display_name(entry.name, name_aliases)
    entry.display_name = display
    entry.norm_key = make_norm_key(display)

    hay = f"{entry.name} {display} {entry.tvg_id} {entry.tvg_name} {entry.group_raw}".lower()
    tvg_id_low = entry.tvg_id.lower()

    # 显式海外非港澳台非大陆标签（先判）
    is_overseas = any(_kw_match(kw, hay) for kw in rules.get("overseas_keywords", []))
    is_cn_id = ".cn@" in tvg_id_low or ".cn@" in hay
    is_hk_id = ".hk@" in tvg_id_low
    is_mo_id = ".mo@" in tvg_id_low
    is_tw_id = ".tw@" in tvg_id_low

    # 修正：CGTN/CCTV 及 .cn@ 频道归属大陆，继续走下面的大陆细分分类
    force_mainland = ("cctv" in hay or "cgtn" in hay or is_cn_id) and "凤凰" not in hay and "phoenix" not in hay

    # 明确海外华语/非港澳台非大陆频道
    if not force_mainland and any(_kw_match(k, hay) for k in ("ntd", "新唐人", "voa", "美国之音", "abn china", "tv brics", "angel tv", "peace tv", "god stands", "creatv", "babyfirst", "love nature", "mewatch", "china en vivo", "chine merveille", "close-up china", "discovering china", "china travel", "dha")):
        entry.region = "overseas"
        entry.subgroup = "海外·中文"
        return True

    if not force_mainland:
        # 1) 优先按 tvg-id 国家后缀 / 源 hint_region 精确判定
        if is_tw_id or entry.hint_region == "tw":
            entry.region = "hmt"
            entry.subgroup = "港澳台·台湾"
            return True
        if is_mo_id or entry.hint_region == "mo":
            entry.region = "hmt"
            entry.subgroup = "港澳台·澳门"
            return True
        if is_hk_id or entry.hint_region == "hk":
            entry.region = "hmt"
            entry.subgroup = "港澳台·香港"
            return True

        # 2) 再按关键词判定（词边界精确匹配，台湾先于香港）
        is_tw = any(_kw_match(kw, hay) for kw in rules.get("tw_keywords", []))
        is_mo = any(_kw_match(kw, hay) for kw in rules.get("mo_keywords", []))
        is_hk = any(_kw_match(kw, hay) for kw in rules.get("hk_keywords", []))

        if is_tw:
            entry.region = "hmt"
            entry.subgroup = "港澳台·台湾"
            return True
        if is_mo:
            entry.region = "hmt"
            entry.subgroup = "港澳台·澳门"
            return True
        if is_hk:
            entry.region = "hmt"
            entry.subgroup = "港澳台·香港"
            return True
        if is_overseas:
            entry.region = "overseas"
            entry.subgroup = "海外·中文"
            return True

        # 3) 按原 group_title 里的「港澳台/港台」标识兜底归入港澳台
        grp_low = entry.group_raw.lower()
        if any(g in grp_low for g in ("港澳台", "港·澳·台", "港台", "香港", "澳门", "澳門", "台湾", "台灣")):
            entry.region = "hmt"
            if any(g in grp_low for g in ("台湾", "台灣")):
                entry.subgroup = "港澳台·台湾"
            elif any(g in grp_low for g in ("澳门", "澳門")):
                entry.subgroup = "港澳台·澳门"
            else:
                entry.subgroup = "港澳台·香港"
            return True

        # 港澳台源（未细分子地区）
        if entry.hint_region == "hmt":
            entry.region = "hmt"
            entry.subgroup = "港澳台·香港"
            return True

    # 大陆地区细分
    entry.region = "mainland"
    grp = entry.group_raw.lower()
    dn = display.lower()
    if any(k in dn for k in ("cctv", "cgtn", "央视")) or "央视" in grp:
        entry.subgroup = "大陆·央视"
    elif "卫视" in dn and "国际" not in dn:
        entry.subgroup = "大陆·卫视"
    elif any(k in grp for k in ("sport", "体育")) or any(k in dn for k in ("体育", "足球", "台球", "高尔夫", "网球", "五星")):
        entry.subgroup = "大陆·体育"
    elif any(k in grp for k in ("kid", "少儿", "教育")) or any(k in dn for k in ("少儿", "卡通", "教育", "cetv", "中学生", "早期教育")):
        entry.subgroup = "大陆·少儿教育"
    elif any(k in grp for k in ("数字", "付费", "movie", "music", "cinema", "classic")) or any(
        k in dn
        for k in (
            "剧场", "影院", "电影", "chc", "风云", "兵器", "世界地理", "女性时尚",
            "电视指南", "怀旧", "卫生健康", "环球奇观", "书法", "国学", "发现之旅",
            "文化精品", "重温经典", "求索", "动漫", "汽摩", "茶", "戏曲",
        )
    ):
        entry.subgroup = "大陆·数字付费"
    elif any(
        k in dn
        for k in (
            "湖北", "江苏", "浙江", "湖南", "广东", "北京", "上海", "东方", "天津",
            "重庆", "山东", "山西", "河南", "河北", "辽宁", "吉林", "黑龙江", "四川",
            "贵州", "云南", "广西", "陕西", "甘肃", "青海", "宁夏", "新疆", "西藏",
            "安徽", "江西", "福建", "海南", "内蒙古", "青岛", "广州", "东莞", "潮州",
            "安顺", "白城", "楚雄", "荆门", "兰州", "四平", "通化", "延边", "宜昌",
            "海峡", "厦门", "康巴", "安多", "长沙", "杭州", "宁波", "温州", "湖州",
            "嘉兴", "绍兴", "金华", "台州", "丽水", "余姚", "余杭", "六安", "广元",
            "张掖", "文成", "武义", "永城", "汪清", "泸县", "云霄", "普陀", "松阳",
            "嵊泗", "名山", "太谷", "新野", "旺苍", "东丰", "九台", "双辽", "中国蓝",
            "综合", "新闻", "公共", "都市", "民生", "文旅", "生活", "法制", "科教",
            "财经", "乡村", "农业", "电视台",
        )
    ):
        entry.subgroup = "大陆·地方"
    else:
        entry.subgroup = "大陆·其他"
    return True


def is_valid_ts_stream(data: bytes) -> bool:
    """检查 MPEG-TS 同步字节 0x47 是否按 188 字节步长重复出现。"""
    if len(data) < 376:
        return False
    limit = min(len(data) - 188, 188)
    for i in range(limit):
        if data[i] == 0x47 and data[i + 188] == 0x47:
            return True
    return False


def is_valid_media_bytes(data: bytes, content_type: str) -> Tuple[bool, str]:
    """校验字节流确为真实音视频而非 HTML/JSON 错误页。"""
    if not data:
        return False, "empty"
    if HTML_ERR_RE.match(data[:256]):
        return False, "html_or_json"
    ct = (content_type or "").lower()
    if any(bad in ct for bad in ("text/html", "application/json", "text/xml", "application/xml")):
        return False, f"bad_ct:{ct}"
    if is_valid_ts_stream(data):
        return True, "ts"
    if data[:3] == b"FLV":
        return True, "flv"
    if len(data) >= 12 and data[4:8] in (b"ftyp", b"moof", b"styp", b"sidx", b"moov"):
        return True, "mp4"
    # AAC ADTS 帧头
    if len(data) >= 4 and data[0] == 0xFF and (data[1] & 0xF0) == 0xF0:
        return True, "aac"
    # MKV / WebM EBML
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True, "mkv"
    # 若 Content-Type 明确为视频/TS 且非文本，且体积达标
    if any(ok in ct for ok in ("video/", "audio/", "mp2t", "mpegurl", "octet-stream")):
        if len(data) >= 188 and data[0] == 0x47:
            return True, "ts_single"
        if "video/" in ct or "mp2t" in ct:
            return True, "video_ct"
    return False, f"unknown_magic:{data[:8].hex()}"


def read_capped(resp, max_bytes: int, max_seconds: float) -> Tuple[bytes, float]:
    """受控流式读取，避免整文件爆内存或长连接挂死。"""
    buf = bytearray()
    t0 = time.monotonic()
    while len(buf) < max_bytes:
        if time.monotonic() - t0 > max_seconds:
            break
        chunk = resp.read(min(16384, max_bytes - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
    elapsed = max(time.monotonic() - t0, 0.005)
    return bytes(buf), elapsed


def parse_m3u8_next_url(manifest_text: str, base_url: str) -> Tuple[Optional[str], bool]:
    """解析 m3u8：若为 master 清单返回 (variant_url, True)，若为媒体清单返回 (segment_url, False)。"""
    lines = [l.strip() for l in manifest_text.splitlines() if l.strip()]
    is_master = any(l.startswith("#EXT-X-STREAM-INF") for l in lines)
    if is_master:
        variants: List[Tuple[int, str]] = []
        pending_bw = 0
        for l in lines:
            if l.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", l)
                pending_bw = int(m.group(1)) if m else 0
            elif not l.startswith("#"):
                variants.append((pending_bw, urllib.parse.urljoin(base_url, l)))
                pending_bw = 0
        if not variants:
            return None, True
        # 选适中码率（优先 <= 6Mbps 中最高的一档，避免挑到超高码率 4K 卡死）
        preferred = [v for v in variants if v[0] <= 6_000_000]
        pick = max(preferred, key=lambda x: x[0]) if preferred else min(variants, key=lambda x: x[0])
        return pick[1], True

    # 媒体清单：找第一个非注释分片，或 #EXT-X-MAP init 分片
    for l in lines:
        if not l.startswith("#"):
            return urllib.parse.urljoin(base_url, l), False
    for l in lines:
        if l.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', l)
            if m:
                return urllib.parse.urljoin(base_url, m.group(1)), False
    return None, False


def _safe_url(url: str) -> str:
    """对非 ASCII URL 做百分号编码，等价于 .NET HttpWebRequest 自动编码。"""
    try:
        url.encode("ascii")
        return url
    except UnicodeEncodeError:
        p = urllib.parse.urlsplit(url)
        path = urllib.parse.quote(p.path, safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(p.query, safe="/%:@!$&'()*+,;=-._~?&=")
        return urllib.parse.urlunsplit((p.scheme, p.netloc, path, query, p.fragment))


def _make_request(url: str, user_agent: str = "", referer: str = "") -> urllib.request.Request:
    url = _safe_url(url)
    headers = {
        "User-Agent": user_agent or DEFAULT_UA,
        "Accept": "*/*",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer
    return urllib.request.Request(url, headers=headers)


def probe_entry(
    entry: ChannelEntry,
    timeout: float = 4.0,
    max_ttfb_ms: int = 4000,
    min_speed_kbps: float = 30.0,
    proxy: str = "",
) -> ChannelEntry:
    """真实探测单路直播流（支持 HLS 递归分片校验与 HTTP/TS/FLV 直连校验）。"""
    if not is_public_http_url(entry.url):
        entry.error = "blocked_url"
        return entry

    opener = build_opener(use_insecure_ssl=True, proxy=proxy)
    t_start = time.monotonic()

    try:
        req = _make_request(entry.url, entry.user_agent, entry.referer)
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                entry.error = f"http_{status}"
                return entry
            ct = (resp.headers.get("Content-Type") or "").lower()
            final_url = resp.geturl() or entry.url
            first_bytes, first_elapsed = read_capped(resp, 32768, min(timeout, 2.5))
            ttfb_ms = int((time.monotonic() - t_start) * 1000)

            is_hls = (
                "mpegurl" in ct
                or ".m3u8" in final_url.lower()
                or first_bytes.lstrip().startswith(b"#EXTM3U")
            )

            if is_hls:
                # 补齐 manifest（上限 512KB）
                if len(first_bytes) >= 32768:
                    extra, _ = read_capped(resp, MAX_MANIFEST_BYTES - len(first_bytes), 2.0)
                    manifest_bytes = first_bytes + extra
                else:
                    manifest_bytes = first_bytes
                manifest_text = manifest_bytes.decode("utf-8", errors="ignore")
                if "#EXTM3U" not in manifest_text:
                    entry.error = "bad_m3u8"
                    return entry
                return _probe_hls_chain(
                    opener, entry, manifest_text, final_url, t_start,
                    timeout, max_ttfb_ms, min_speed_kbps, depth=0,
                )

            # 直连流（TS / FLV / MP4 / udpxy RTP-over-HTTP）
            if len(first_bytes) < MAX_PROBE_BYTES:
                more, more_elapsed = read_capped(resp, MAX_PROBE_BYTES - len(first_bytes), MAX_PROBE_READ_SEC)
                data = first_bytes + more
                total_read_sec = first_elapsed + more_elapsed
            else:
                data = first_bytes
                total_read_sec = first_elapsed

            ok, kind = is_valid_media_bytes(data, ct)
            if not ok:
                entry.error = f"invalid_media:{kind}"
                return entry
            if len(data) < MIN_DIRECT_BYTES:
                entry.error = f"too_short:{len(data)}"
                return entry

            speed_kbps = (len(data) / 1024.0) / max(total_read_sec, 0.01)
            if ttfb_ms > max_ttfb_ms:
                entry.error = f"slow_ttfb:{ttfb_ms}ms"
                return entry
            if speed_kbps < min_speed_kbps:
                entry.error = f"slow_speed:{speed_kbps:.1f}kbps"
                return entry

            entry.alive = True
            entry.ttfb_ms = ttfb_ms
            entry.speed_kbps = round(speed_kbps, 1)
            entry.bytes_read = len(data)
            entry.stream_type = kind
            entry.score = round(ttfb_ms + 200000.0 / max(speed_kbps, 20.0), 1)
            return entry

    except urllib.error.HTTPError as e:
        entry.error = f"http_{e.code}"
    except urllib.error.URLError as e:
        entry.error = f"url_err:{str(e.reason)[:40]}"
    except TimeoutError:
        entry.error = "timeout"
    except Exception as e:
        entry.error = f"err:{type(e).__name__}"
    return entry


def _probe_hls_chain(
    opener: urllib.request.OpenerDirector,
    entry: ChannelEntry,
    manifest_text: str,
    base_url: str,
    t_start: float,
    timeout: float,
    max_ttfb_ms: int,
    min_speed_kbps: float,
    depth: int,
) -> ChannelEntry:
    if depth > 2:
        entry.error = "hls_depth"
        return entry
    next_url, is_master = parse_m3u8_next_url(manifest_text, base_url)
    if not next_url:
        entry.error = "hls_empty"
        return entry
    if not is_public_http_url(next_url):
        entry.error = "hls_blocked_target"
        return entry

    req = _make_request(next_url, entry.user_agent, entry.referer)
    with opener.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status not in (200, 206):
            entry.error = f"hls_http_{status}"
            return entry
        ct = (resp.headers.get("Content-Type") or "").lower()
        final_url = resp.geturl() or next_url
        if is_master:
            sub_bytes, _ = read_capped(resp, MAX_MANIFEST_BYTES, timeout)
            sub_text = sub_bytes.decode("utf-8", errors="ignore")
            if "#EXTM3U" not in sub_text:
                entry.error = "hls_bad_variant"
                return entry
            return _probe_hls_chain(
                opener, entry, sub_text, final_url, t_start,
                timeout, max_ttfb_ms, min_speed_kbps, depth=depth + 1,
            )

        # 读取真实视频分片
        seg_bytes, seg_elapsed = read_capped(resp, MAX_PROBE_BYTES, MAX_PROBE_READ_SEC)
        ttfb_ms = int((time.monotonic() - t_start - seg_elapsed) * 1000)
        ttfb_ms = max(ttfb_ms, 1)
        ok, kind = is_valid_media_bytes(seg_bytes, ct)
        if not ok:
            entry.error = f"hls_bad_seg:{kind}"
            return entry
        if len(seg_bytes) < MIN_HLS_SEG_BYTES:
            entry.error = f"hls_short_seg:{len(seg_bytes)}"
            return entry

        speed_kbps = (len(seg_bytes) / 1024.0) / max(seg_elapsed, 0.01)
        if ttfb_ms > max_ttfb_ms + 1500:
            entry.error = f"hls_slow_ttfb:{ttfb_ms}ms"
            return entry
        if speed_kbps < min_speed_kbps:
            entry.error = f"hls_slow_speed:{speed_kbps:.1f}kbps"
            return entry

        entry.alive = True
        entry.ttfb_ms = ttfb_ms
        entry.speed_kbps = round(speed_kbps, 1)
        entry.bytes_read = len(seg_bytes)
        entry.stream_type = f"hls_{kind}"
        entry.score = round(ttfb_ms + 200000.0 / max(speed_kbps, 20.0), 1)
        return entry


def fetch_remote_source(url: str, timeout: float = 15.0) -> str:
    if not is_public_http_url(url):
        raise ValueError(f"blocked source url: {url}")
    opener = build_opener(use_insecure_ssl=True)
    req = _make_request(url)
    with opener.open(req, timeout=timeout) as resp:
        raw, _ = read_capped(resp, MAX_SOURCE_BYTES, timeout)
    return raw.decode("utf-8", errors="replace")


def parse_candidate_m3u(path: Path) -> Tuple[List[ChannelEntry], Dict[str, dict]]:
    """读取已合并去重分组的候选 m3u，还原为 ChannelEntry（供国内探测阶段消费）。"""
    entries: List[ChannelEntry] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        return [], {"candidates-m3u": {"status": f"err:{type(e).__name__}", "raw": 0, "kept": 0}}
    cur_name = ""
    cur_group = ""
    cur_tvg_id = ""
    cur_tvg_name = ""
    cur_tvg_logo = ""
    cur_ua = ""
    cur_ref = ""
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
            cur_ref = ""
            cur_name = line.split(",", 1)[-1].strip() if "," in line else ""
        elif line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:"):]
            if opt.lower().startswith("http-referrer="):
                cur_ref = opt.split("=", 1)[1]
            elif opt.lower().startswith("http-user-agent=") and not cur_ua:
                cur_ua = opt.split("=", 1)[1]
        elif line.startswith("http") and cur_name:
            if cur_group.startswith("港澳台"):
                region = "hmt"
            elif cur_group.startswith("海外"):
                region = "overseas"
            else:
                region = "mainland"
            entries.append(ChannelEntry(
                name=cur_name, url=line, source="candidates",
                tvg_id=cur_tvg_id, tvg_name=cur_tvg_name, tvg_logo=cur_tvg_logo,
                user_agent=cur_ua, referer=cur_ref,
                region=region, subgroup=cur_group, display_name=cur_name,
                norm_key=f"{cur_group}|{cur_name}",
            ))
            cur_name = ""
    return entries, {"candidates-m3u": {"status": "ok", "raw": len(entries), "kept": len(entries)}}


def collect_candidates(sources_cfg: dict, rules: dict, include_local: bool = True, repo_dir: Optional[Path] = None) -> Tuple[List[ChannelEntry], Dict[str, dict]]:
    raw_entries: List[ChannelEntry] = []
    source_stats: Dict[str, dict] = {}

    if include_local:
        for src in sources_cfg.get("local_sources", []):
            name = src["name"]
            path = Path(src["path"])
            if not path.is_absolute() and repo_dir is not None:
                path = repo_dir / path
            if not path.exists():
                source_stats[name] = {"status": "missing", "raw": 0, "kept": 0}
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
                parsed = parse_source_content(text, name, src.get("hint_region", "auto"))
                if src.get("only_chinese"):
                    parsed = [e for e in parsed if is_chinese_candidate(e, rules)]
                raw_entries.extend(parsed)
                source_stats[name] = {"status": "ok", "raw": len(parsed), "kept": 0}
            except Exception as e:
                source_stats[name] = {"status": f"err:{type(e).__name__}", "raw": 0, "kept": 0}

    for src in sources_cfg.get("remote_sources", []):
        name = src["name"]
        url = src["url"]
        try:
            text = fetch_remote_source(url, timeout=18.0)
            parsed = parse_source_content(text, name, src.get("hint_region", "auto"))
            if src.get("only_chinese"):
                parsed = [e for e in parsed if is_chinese_candidate(e, rules)]
            raw_entries.extend(parsed)
            source_stats[name] = {"status": "ok", "raw": len(parsed), "kept": 0}
        except Exception as e:
            source_stats[name] = {"status": f"err:{str(e)[:60]}", "raw": 0, "kept": 0}

    # 分类 + URL 去重 + 每频道候选上限
    seen_urls = set()
    per_channel_count: Dict[str, int] = {}
    max_cand = int(rules.get("max_candidates_per_channel", 8))
    candidates: List[ChannelEntry] = []

    for e in raw_entries:
        if not classify_entry(e, rules):
            continue
        if e.url in seen_urls:
            continue
        seen_urls.add(e.url)
        key = f"{e.region}:{e.norm_key}"
        cnt = per_channel_count.get(key, 0)
        if cnt >= max_cand:
            continue
        per_channel_count[key] = cnt + 1
        candidates.append(e)
        if e.source in source_stats:
            source_stats[e.source]["kept"] += 1

    return candidates, source_stats


def _escape_attr(val: str) -> str:
    return strip_control_chars(val).replace('"', "'")


def render_m3u(entries: Sequence[ChannelEntry], epg_urls: Sequence[str]) -> str:
    epg_attr = ",".join(u for u in epg_urls if u.startswith(("http://", "https://")))
    lines = [f'#EXTM3U x-tvg-url="{_escape_attr(epg_attr)}"' if epg_attr else "#EXTM3U"]
    for e in entries:
        attrs = []
        if e.tvg_id:
            attrs.append(f'tvg-id="{_escape_attr(e.tvg_id)}"')
        attrs.append(f'tvg-name="{_escape_attr(e.display_name)}"')
        if e.tvg_logo and e.tvg_logo.startswith(("http://", "https://")):
            attrs.append(f'tvg-logo="{_escape_attr(e.tvg_logo)}"')
        attrs.append(f'group-title="{_escape_attr(e.subgroup)}"')
        if e.user_agent:
            attrs.append(f'http-user-agent="{_escape_attr(e.user_agent)}"')
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{e.display_name}")
        if e.user_agent:
            lines.append(f"#EXTVLCOPT:http-user-agent={strip_control_chars(e.user_agent)}")
        if e.referer:
            lines.append(f"#EXTVLCOPT:http-referrer={strip_control_chars(e.referer)}")
        lines.append(e.url)
    return "\n".join(lines) + "\n"


def render_txt(entries: Sequence[ChannelEntry]) -> str:
    groups: Dict[str, List[ChannelEntry]] = {}
    for e in entries:
        groups.setdefault(e.subgroup, []).append(e)
    lines: List[str] = []
    for g, items in groups.items():
        lines.append(f"{g},#genre#")
        for e in items:
            lines.append(f"{e.display_name},{e.url}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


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


def sort_entries(entries: List[ChannelEntry], subgroup_order: List[str]) -> List[ChannelEntry]:
    order_idx = {g: i for i, g in enumerate(subgroup_order)}

    def sort_key(e: ChannelEntry):
        g_idx = order_idx.get(e.subgroup, 999)
        m = CCTV_DIGIT_RE.match(e.display_name)
        if m:
            num_str = m.group(1)
            num = int(num_str.rstrip("+"))
            plus = 1 if num_str.endswith("+") else 0
            return (g_idx, 0, num, plus, e.display_name, e.score)
        return (g_idx, 1, 999, 0, e.display_name, e.score)

    return sorted(entries, key=sort_key)


def select_best_lines(alive: List[ChannelEntry], max_per_channel: int) -> List[ChannelEntry]:
    by_channel: Dict[Tuple[str, str], List[ChannelEntry]] = {}
    for e in alive:
        by_channel.setdefault((e.region, e.norm_key), []).append(e)
    selected: List[ChannelEntry] = []
    for _, items in by_channel.items():
        items.sort(key=lambda x: x.score)
        selected.extend(items[:max_per_channel])
    return selected


def update_readme_stats(readme_path: Path, status: dict) -> None:
    if not readme_path.exists():
        return
    txt = readme_path.read_text(encoding="utf-8")
    start_tag = "<!-- AUTO-STATS-START -->"
    end_tag = "<!-- AUTO-STATS-END -->"
    if start_tag not in txt or end_tag not in txt:
        return
    block = (
        f"{start_tag}\n"
        f"- 最近更新：`{status['updated_at']}`（探测节点：{status['probe_env']}）\n"
        f"- 候选线路：`{status['candidates']}` 条 → 可播通过：`{status['alive_total']}` 条（通过率 `{status['pass_rate']}%`）\n"
        f"- 港澳台地区：`{status['counts']['hmt_channels']}` 频道 / `{status['counts']['hmt_lines']}` 线路\n"
        f"- 大陆地区：`{status['counts']['mainland_channels']}` 频道 / `{status['counts']['mainland_lines']}` 线路\n"
        f"- 海外中文（独立文件）：`{status['counts']['overseas_channels']}` 频道 / `{status['counts']['overseas_lines']}` 线路\n"
        f"- 平均首包延迟：`{status['avg_ttfb_ms']} ms`｜平均探测带宽：`{status['avg_speed_kbps']} KB/s`\n"
        f"{end_tag}"
    )
    new_txt = re.sub(
        re.escape(start_tag) + r".*?" + re.escape(end_tag),
        lambda _: block,
        txt,
        flags=re.DOTALL,
    )
    if new_txt != txt:
        atomic_write(readme_path, new_txt)


def build_report_md(status: dict, selected_main: List[ChannelEntry], selected_overseas: List[ChannelEntry], err_counts: Dict[str, int]) -> str:
    lines = [
        "# IPTV 直播源自动检测报告",
        "",
        f"- 生成时间：`{status['updated_at']}`",
        f"- 脚本版本：`{VERSION}`",
        f"- 探测环境：`{status['probe_env']}`",
        f"- 候选总数：`{status['candidates']}`",
        f"- 实测可播：`{status['alive_total']}`（通过率 `{status['pass_rate']}%`）",
        f"- 港澳台地区：`{status['counts']['hmt_channels']}` 频道 / `{status['counts']['hmt_lines']}` 线路",
        f"- 大陆地区：`{status['counts']['mainland_channels']}` 频道 / `{status['counts']['mainland_lines']}` 线路",
        f"- 海外中文：`{status['counts']['overseas_channels']}` 频道 / `{status['counts']['overseas_lines']}` 线路",
        f"- 平均首包延迟：`{status['avg_ttfb_ms']} ms`",
        f"- 平均探测带宽：`{status['avg_speed_kbps']} KB/s`",
        "",
        "## 分类明细",
        "",
        "| 分组 | 频道数 | 线路数 | 平均延迟(ms) | 平均速度(KB/s) |",
        "|---|---:|---:|---:|---:|",
    ]
    grp_map: Dict[str, List[ChannelEntry]] = {}
    for e in selected_main + selected_overseas:
        grp_map.setdefault(e.subgroup, []).append(e)
    for g, items in grp_map.items():
        uniq_ch = len({x.norm_key for x in items})
        avg_ms = int(sum(x.ttfb_ms for x in items) / max(len(items), 1))
        avg_sp = round(sum(x.speed_kbps for x in items) / max(len(items), 1), 1)
        lines.append(f"| {g} | {uniq_ch} | {len(items)} | {avg_ms} | {avg_sp} |")

    lines += ["", "## 失败原因 Top 10", "", "| 原因 | 数量 |", "|---|---:|"]
    for reason, cnt in sorted(err_counts.items(), key=lambda x: -x[1])[:10]:
        lines.append(f"| `{reason}` | {cnt} |")

    lines += ["", "## 上游来源统计", "", "| 来源 | 状态 | 原始条数 | 入选候选 |", "|---|---|---:|---:|"]
    for name, st in status["sources"].items():
        lines.append(f"| `{name}` | {st['status']} | {st['raw']} | {st['kept']} |")

    lines += ["", "## 港澳台地区可用频道清单", "", "| 分组 | 频道 | 延迟(ms) | 速度(KB/s) | 类型 |", "|---|---|---:|---:|---|"]
    for e in selected_main:
        if e.region == "hmt":
            lines.append(f"| {e.subgroup} | {e.display_name} | {e.ttfb_ms} | {e.speed_kbps} | `{e.stream_type}` |")

    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="IPTV 中文直播源自动采集与真流测速维护工具")
    parser.add_argument("--repo-dir", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--max-workers", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=4.0)
    parser.add_argument("--limit", type=int, default=0, help="仅探测前 N 条候选（调试用）")
    parser.add_argument("--no-local", action="store_true", help="跳过本地 /data/iptv 种子源")
    parser.add_argument("--dry-run", action="store_true", help="只探测打印统计，不落盘覆盖")
    parser.add_argument("--force", action="store_true", help="忽略防误清空保护门槛")
    parser.add_argument("--min-alive-ratio", type=float, default=0.3, help="低于上次存活数该比例时拒绝覆盖")
    parser.add_argument("--probe-env", default="domestic-linux", help="探测环境标识")
    parser.add_argument("--proxy", default="", help="真流探测出口代理（如 http://10.0.0.204:8888），默认禁代理")
    parser.add_argument("--no-probe", action="store_true", help="跳过探测，抓取合并去重分组后直接输出（GitHub Actions 用）")
    parser.add_argument("--out-dir", default="playlists", help="输出 playlists 的子目录名（GitHub 用 candidates，避免覆盖探测版）")
    parser.add_argument("--from-candidates", default="", help="从已分组候选 m3u 读取（国内探测阶段用，跳过抓源）")
    args = parser.parse_args(argv)

    repo_dir = Path(args.repo_dir).resolve()
    sources_cfg = json.loads((repo_dir / "sources.json").read_text(encoding="utf-8"))
    rules = json.loads((repo_dir / "config" / "channel_rules.json").read_text(encoding="utf-8"))

    print(f"[iptv-cn v{VERSION}] 开始收集候选直播源...")
    if args.from_candidates:
        cand_path = Path(args.from_candidates)
        if not cand_path.is_absolute():
            cand_path = repo_dir / cand_path
        candidates, source_stats = parse_candidate_m3u(cand_path)
        print(f"[iptv-cn] 从候选池读取: {cand_path} -> {len(candidates)} 条")
    else:
        candidates, source_stats = collect_candidates(sources_cfg, rules, include_local=not args.no_local, repo_dir=repo_dir)
    if args.limit > 0:
        candidates = candidates[: args.limit]
    print(f"[iptv-cn] 清洗分类后候选线路: {len(candidates)} 条")
    if not candidates:
        print("[iptv-cn] 错误：未收集到任何有效候选源", file=sys.stderr)
        return 2

    max_workers = max(1, min(args.max_workers, 64))
    max_ttfb_ms = int(rules.get("max_ttfb_ms", 4000))
    min_speed_kbps = float(rules.get("min_speed_kbps", 30.0))

    alive: List[ChannelEntry] = []
    err_counts: Dict[str, int] = {}
    lock = threading.Lock()
    done = 0
    total = len(candidates)

    t0 = time.monotonic()
    if args.no_probe:
        print(f"[iptv-cn] --no-probe 模式：跳过探测，直接输出 {len(candidates)} 条候选（GitHub Actions）")
        alive = list(candidates)
    else:
        print(f"[iptv-cn] 开始并发真流探测 (workers={max_workers}, timeout={args.timeout}s, proxy={args.proxy or '直连'})...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(probe_entry, e, args.timeout, max_ttfb_ms, min_speed_kbps, args.proxy)
                for e in candidates
            ]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                with lock:
                    done += 1
                    if res.alive:
                        alive.append(res)
                    else:
                        bucket = (res.error or "unknown").split(":", 1)[0]
                        err_counts[bucket] = err_counts.get(bucket, 0) + 1
                    if done % 100 == 0 or done == total:
                        print(f"[iptv-cn] 进度 {done}/{total} | 可播 {len(alive)} | 耗时 {int(time.monotonic()-t0)}s", flush=True)

    # 防误清空保护
    status_path = repo_dir / "status.json"
    if status_path.exists() and not args.force and not args.dry_run and args.limit == 0 and not args.no_probe and not args.from_candidates:
        try:
            prev = json.loads(status_path.read_text(encoding="utf-8"))
            prev_alive = int(prev.get("alive_total", 0))
            if prev_alive >= 20 and len(alive) < int(prev_alive * args.min_alive_ratio):
                print(
                    f"[iptv-cn] 警告：本次仅可播 {len(alive)} 条，低于上次 {prev_alive} 条的 "
                    f"{int(args.min_alive_ratio*100)}%，已拒绝覆盖（可用 --force 强制覆盖）",
                    file=sys.stderr,
                )
                return 3
        except Exception:
            pass

    if not alive:
        print("[iptv-cn] 错误：0 条可播线路，拒绝覆盖", file=sys.stderr)
        return 4

    max_lines = 9999 if args.no_probe else int(rules.get("max_lines_per_channel", 2))
    subgroup_order = rules.get("subgroup_order", [])
    epg_urls = sources_cfg.get("epg_urls", [])

    selected_all = sort_entries(select_best_lines(alive, max_lines), subgroup_order)
    fast_all = sort_entries(select_best_lines(alive, 1), subgroup_order)

    hmt_list = [e for e in selected_all if e.region == "hmt"]
    mainland_list = [e for e in selected_all if e.region == "mainland"]
    overseas_list = [e for e in selected_all if e.region == "overseas"]
    combined_main = sort_entries(hmt_list + mainland_list, subgroup_order)
    fast_main = [e for e in fast_all if e.region in ("hmt", "mainland")]

    avg_ttfb = int(sum(e.ttfb_ms for e in combined_main) / max(len(combined_main), 1))
    avg_speed = round(sum(e.speed_kbps for e in combined_main) / max(len(combined_main), 1), 1)
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")

    status = {
        "version": VERSION,
        "updated_at": now_str,
        "probe_env": args.probe_env,
        "candidates": total,
        "alive_total": len(alive),
        "pass_rate": round(len(alive) * 100.0 / max(total, 1), 1),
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
        "sources": source_stats,
        "top_errors": dict(sorted(err_counts.items(), key=lambda x: -x[1])[:10]),
    }

    print(
        f"[iptv-cn] 汇总: 可播 {len(alive)}/{total} ({status['pass_rate']}%) | "
        f"港澳台 {status['counts']['hmt_channels']}ch/{status['counts']['hmt_lines']}条 | "
        f"大陆 {status['counts']['mainland_channels']}ch/{status['counts']['mainland_lines']}条 | "
        f"海外中文 {status['counts']['overseas_channels']}ch/{status['counts']['overseas_lines']}条 | "
        f"均延迟 {avg_ttfb}ms | 均速度 {avg_speed}KB/s"
    )

    if args.dry_run:
        print("[iptv-cn] dry-run 模式，未写入文件。")
        return 0

    pl_dir = repo_dir / args.out_dir
    atomic_write(pl_dir / "iptv.m3u", render_m3u(combined_main, epg_urls))
    atomic_write(pl_dir / "iptv.txt", render_txt(combined_main))
    atomic_write(pl_dir / "fast.m3u", render_m3u(fast_main, epg_urls))
    atomic_write(pl_dir / "hmt.m3u", render_m3u(hmt_list, epg_urls))
    atomic_write(pl_dir / "hmt.txt", render_txt(hmt_list))
    atomic_write(pl_dir / "mainland.m3u", render_m3u(mainland_list, epg_urls))
    atomic_write(pl_dir / "mainland.txt", render_txt(mainland_list))
    atomic_write(pl_dir / "overseas_zh.m3u", render_m3u(overseas_list, epg_urls))
    atomic_write(pl_dir / "overseas_zh.txt", render_txt(overseas_list))
    if args.out_dir == "playlists":
        atomic_write(status_path, json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        atomic_write(repo_dir / "report.md", build_report_md(status, combined_main, overseas_list, err_counts))
        update_readme_stats(repo_dir / "README.md", status)

    print(f"[iptv-cn] 已原子写入 {pl_dir}、status.json、report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
