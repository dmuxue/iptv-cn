#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""iptv_maintain.py 单元测试（覆盖引号 bug、SSRF 拦截、分类、TS/HLS 校验、原子写入）。"""

import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import iptv_maintain as im


class TestIptvMaintain(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = {
            "max_lines_per_channel": 2,
            "max_candidates_per_channel": 8,
            "exclude_name_patterns": ["Disclaimer", r"^\d{4}-\d{2}-\d{2}", "adult"],
            "exclude_url_patterns": [r"Disclaimer\.mp4", r"\b10\.\d+\.\d+\.\d+"],
            "hk_keywords": [".hk@", "hong kong", "香港", "hoy tv", "rthk", "tvb", "凤凰"],
            "mo_keywords": [".mo@", "macau", "澳门", "lotus tv", "莲花"],
            "tw_keywords": [".tw@", "taiwan", "台湾", "tvbs", "dali tv", "大立"],
            "overseas_keywords": ["tv brics chinese", "abn china"],
            "name_aliases": {
                "Lotus TV": "澳门莲花卫视",
                "RTHK TV 31": "港台电视31",
                "HOY TV": "HOY TV",
            },
        }

    def test_extinf_comma_inside_user_agent(self):
        line = (
            '#EXTINF:-1 tvg-id="LotusTV.mo@SD" tvg-logo="https://i.imgur.com/7j8Lnog.png" '
            'http-user-agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36" '
            'group-title="General",Lotus TV (720p)'
        )
        attrs, name = im.split_extinf_line(line)
        self.assertEqual(name, "Lotus TV (720p)")
        self.assertEqual(attrs["tvg-id"], "LotusTV.mo@SD")
        self.assertIn("KHTML, like Gecko", attrs["http-user-agent"])

    def test_multi_url_split(self):
        raw = "http://1.2.3.4:8888/rtp/239.1.1.1:8000,https://example.com/a,b/index.m3u8"
        parts = im.split_multi_urls(raw)
        self.assertEqual(
            parts,
            ["http://1.2.3.4:8888/rtp/239.1.1.1:8000", "https://example.com/a,b/index.m3u8"],
        )

    def test_public_url_filter_ssrf(self):
        self.assertTrue(im.is_public_http_url("https://example.com/live.m3u8"))
        self.assertTrue(im.is_public_http_url("http://221.227.108.206:8800/rtp/239.49.8.19:9614"))
        for bad in (
            "http://127.0.0.1:8081/live.m3u",
            "http://10.0.0.1:8888/rtp/239.49.8.19:9614",
            "http://192.168.1.1/a.m3u8",
            "http://172.16.0.1/a.m3u8",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/live.m3u8",
            "http://2130706433/live.m3u8",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://[::1]/live.m3u8",
            "http://239.49.8.19:9614/",
        ):
            self.assertFalse(im.is_public_http_url(bad), f"should block {bad}")

    def test_classification_regions(self):
        e_hk = im.ChannelEntry(name="RTHK TV 31 (1080p)", url="https://rthktv31-live.akamaized.net/master.m3u8", source="t", tvg_id="RTHKTV31.hk@SD")
        self.assertTrue(im.classify_entry(e_hk, self.rules))
        self.assertEqual(e_hk.region, "hmt")
        self.assertEqual(e_hk.subgroup, "港澳台·香港")
        self.assertEqual(e_hk.display_name, "港台电视31")

        e_mo = im.ChannelEntry(name="Lotus TV (720p)", url="https://cdn4.skygo.mn/Lotus.m3u8", source="t", tvg_id="LotusTV.mo@SD")
        self.assertTrue(im.classify_entry(e_mo, self.rules))
        self.assertEqual(e_mo.region, "hmt")
        self.assertEqual(e_mo.subgroup, "港澳台·澳门")
        self.assertEqual(e_mo.display_name, "澳门莲花卫视")

        e_tw = im.ChannelEntry(name="TVBS-Asia (1080p)", url="http://38.64.72.148/playlist.m3u8", source="t", tvg_id="TVBSAsia.tw@SD")
        self.assertTrue(im.classify_entry(e_tw, self.rules))
        self.assertEqual(e_tw.region, "hmt")
        self.assertEqual(e_tw.subgroup, "港澳台·台湾")

        e_cctv = im.ChannelEntry(name="CCTV-1HD", url="http://221.227.108.206:8800/rtp/239.49.8.19:9614", source="t", group_raw="央视频道")
        self.assertTrue(im.classify_entry(e_cctv, self.rules))
        self.assertEqual(e_cctv.region, "mainland")
        self.assertEqual(e_cctv.subgroup, "大陆·央视")
        self.assertEqual(e_cctv.display_name, "CCTV1")

        e_ws = im.ChannelEntry(name="江苏卫视 (28ms)", url="http://114.227.172.103:8888/rtp/239.49.0.177:8000", source="t", group_raw="卫视频道")
        self.assertTrue(im.classify_entry(e_ws, self.rules))
        self.assertEqual(e_ws.region, "mainland")
        self.assertEqual(e_ws.subgroup, "大陆·卫视")

        e_ov = im.ChannelEntry(name="TV BRICS Chinese", url="https://chibrics.mediacdn.ru/cdn/brics/chinese/playlist.m3u8", source="t")
        self.assertTrue(im.classify_entry(e_ov, self.rules))
        self.assertEqual(e_ov.region, "overseas")

        # 永久屏蔽：新唐人 / NTD TV
        rules_block = dict(self.rules, exclude_name_patterns=self.rules["exclude_name_patterns"] + ["新唐人", r"\bntd\b", "ntdtv"])
        for ntd_name, ntd_url in [
            ("新唐人亚太台", "https://live.ntdtv.com/aplive200/playlist.m3u8"),
            ("NTD TV Asia-Pacific", "https://example.com/live.m3u8"),
        ]:
            e_ntd = im.ChannelEntry(name=ntd_name, url=ntd_url, source="t")
            self.assertFalse(im.classify_entry(e_ntd, rules_block), f"should block {ntd_name}")

        e_lan = im.ChannelEntry(name="CCTV1HD", url="http://10.0.0.1:8888/rtp/239.49.8.19:9614", source="t")
        self.assertFalse(im.classify_entry(e_lan, self.rules))

        e_disc = im.ChannelEntry(name="2026-12-21 06:02:40", url="http://kakaxi.indevs.in/LOGO/Disclaimer.mp4", source="t")
        self.assertFalse(im.classify_entry(e_disc, self.rules))

        e_anhui = im.ChannelEntry(name="Anhui TV", url="https://example.com/anhui.m3u8", source="t", tvg_id="AnhuiTV.cn@SD")
        e_anhui.name = "安徽卫视"
        self.assertTrue(im.classify_entry(e_anhui, self.rules))
        self.assertEqual(e_anhui.subgroup, "大陆·卫视")

        e_ph = im.ChannelEntry(name="凤凰卫视中文台", url="https://example.com/ph.m3u8", source="t", group_raw="数字频道")
        self.assertTrue(im.classify_entry(e_ph, self.rules))
        self.assertEqual(e_ph.region, "hmt")
        self.assertEqual(e_ph.subgroup, "港澳台·香港")

        # 回归测试：tvb 子串不得误命中印度/瑞士等非中文台
        rules_with_suffix = dict(self.rules, non_chinese_id_suffixes=[".in@", ".ch@"])
        for bad_name, bad_id in [
            ("ETV Beats (1080p)", "ETVBeats.in@HD"),
            ("NK TV Bangla (576p)", "NKTVBangla.in@SD"),
            ("wedotv Big Stories (1080p)", "wedotvBigStories.ch@INT"),
        ]:
            e_bad = im.ChannelEntry(name=bad_name, url="https://example.com/x.m3u8", source="t", tvg_id=bad_id)
            self.assertFalse(im.classify_entry(e_bad, rules_with_suffix), f"should reject {bad_name}")
            self.assertFalse(im.is_chinese_candidate(e_bad, rules_with_suffix))

        # 回归测试：无国家后缀但含 tvb 子串的英文台同样不得误入香港
        e_wedo = im.ChannelEntry(name="wedotv Big Stories", url="https://example.com/w.m3u8", source="t", tvg_id="wedotvBig.zz@SD")
        self.assertTrue(im.classify_entry(e_wedo, self.rules))
        self.assertNotEqual(e_wedo.region, "hmt")

        # 回归测试：上游已损坏的 UA 残留频道名清理
        dirty = ' like Gecko) Chrome/144.0.0.0 Safari/537.36" group-title="Undefined",内蒙古卫视'
        self.assertEqual(im.normalize_display_name(dirty, {}), "内蒙古卫视")

        # 回归测试：带“凤凰”字样的大陆剧集不误入香港
        rules_hmt = dict(self.rules, hk_keywords=["凤凰卫视", "凤凰中文", "凤凰资讯", "凤凰香港"])
        e_drama = im.ChannelEntry(name="特种兵之火凤凰", url="https://example.com/d.m3u8", source="t")
        self.assertTrue(im.classify_entry(e_drama, rules_hmt))
        self.assertEqual(e_drama.region, "mainland")

    def test_ts_and_html_validation(self):
        good_ts = b"\x00\x01" + (b"\x47" + b"\xaa" * 187) * 3
        ok, kind = im.is_valid_media_bytes(good_ts, "video/mp2t")
        self.assertTrue(ok)
        self.assertEqual(kind, "ts")

        bad_html = b"<!DOCTYPE html><html><body>403 Forbidden</body></html>"
        ok, _ = im.is_valid_media_bytes(bad_html, "text/html")
        self.assertFalse(ok)

        bad_json = b'{"error":"geo blocked"}'
        ok, _ = im.is_valid_media_bytes(bad_json, "application/json")
        self.assertFalse(ok)

    def test_m3u8_parser(self):
        master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2500000\n720p/index.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\n1080p/index.m3u8\n"
        url, is_master = im.parse_m3u8_next_url(master, "https://cdn.example.com/live/master.m3u8")
        self.assertTrue(is_master)
        self.assertEqual(url, "https://cdn.example.com/live/1080p/index.m3u8")

        media = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg001.ts\n"
        url, is_master = im.parse_m3u8_next_url(media, "https://cdn.example.com/live/1080p/index.m3u8")
        self.assertFalse(is_master)
        self.assertEqual(url, "https://cdn.example.com/live/1080p/seg001.ts")

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sub" / "test.m3u"
            im.atomic_write(p, "#EXTM3U\n")
            self.assertEqual(p.read_text(encoding="utf-8"), "#EXTM3U\n")


if __name__ == "__main__":
    unittest.main()
