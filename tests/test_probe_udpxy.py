#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe_udpxy.py 单元测试。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import probe_udpxy as pu


class TestProbeUdpxy(unittest.TestCase):
    def test_is_valid_ts(self):
        good = b"\xaa" * 12 + (b"\x47" + b"\x11" * 187) * 3
        self.assertTrue(pu.is_valid_ts(good))
        self.assertFalse(pu.is_valid_ts(b"<html>404</html>" * 30))
        self.assertFalse(pu.is_valid_ts(b"\x47" * 100))

    def test_parse_m3u_and_txt_mcast(self):
        m3u = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="1" tvg-name="CCTV1" tvg-logo="http://x/1.png" group-title="央视",CCTV1HD\n'
            "http://10.0.0.1:8888/rtp/239.49.8.19:9614\n"
            '#EXTINF:-1 group-title="其他",OtherMcast\n'
            "http://10.0.0.1:8888/rtp/239.50.1.1:8000\n"
        )
        res = pu.parse_m3u_mcast(m3u, "test", "239.49.")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].mcast, "239.49.8.19:9614")
        self.assertEqual(res[0].group, "大陆·央视")

        txt = "卫视频道,#genre#\n江苏卫视,rtp://239.49.8.16:9602\n"
        res2 = pu.parse_txt_mcast(txt, "txt", "239.49.")
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0].group, "大陆·卫视")

    def test_normalize_group_and_sort(self):
        c10 = pu.McastChannel("CCTV10HD", "239.49.8.54:9818", pu.normalize_group("CCTV10HD"), "t")
        c2 = pu.McastChannel("CCTV2HD", "239.49.8.50:9802", pu.normalize_group("CCTV2HD"), "t")
        cws = pu.McastChannel("江苏卫视HD", "239.49.8.16:9602", pu.normalize_group("江苏卫视HD"), "t")
        ordered = pu.sort_channels([cws, c10, c2])
        self.assertEqual([c.name for c in ordered], ["CCTV2HD", "CCTV10HD", "江苏卫视HD"])


if __name__ == "__main__":
    unittest.main()
