#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""export_xg_json.py 单元测试。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import export_xg_json as ex


class TestExportXgJson(unittest.TestCase):
    def test_detect_proto(self):
        self.assertEqual(ex.detect_proto("http://10.0.0.1:8888/rtp/239.49.8.19:9614"), "RTP")
        self.assertEqual(ex.detect_proto("http://10.0.0.1:8888/udp/239.49.8.19:9614"), "UDP")
        self.assertEqual(ex.detect_proto("https://example.com/live/index.m3u8"), "HLS")
        self.assertEqual(ex.detect_proto("http://example.com/live/test.flv"), "FLV")

    def test_build_payload_and_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "playlists").mkdir()
            (root / "playlists" / "udpxy.m3u").write_text(
                '#EXTM3U\n#EXTINF:-1 tvg-name="CCTV1HD" group-title="央视",CCTV1HD\n'
                "http://10.0.0.1:8888/rtp/239.49.8.19:9614\n",
                encoding="utf-8",
            )
            (root / "playlists" / "hmt.m3u").write_text(
                '#EXTM3U\n#EXTINF:-1 tvg-name="HOY TV" tvg-logo="https://i.imgur.com/a.png" group-title="港澳台·香港",HOY TV\n'
                "https://hoytv-live-stream.hoy.tv/ch77/index.m3u8\n"
                '#EXTINF:-1 tvg-name="HOY TV" group-title="港澳台·香港",HOY TV\n'
                "https://backup.example.com/ch77.m3u8\n",
                encoding="utf-8",
            )
            (root / "udpxy_report.md").write_text(
                "| 央视 | CCTV1HD | `239.49.8.19:9614` | 46 | 959.4 | 262144 |\n",
                encoding="utf-8",
            )
            payload = ex.build_payload(root)
            by_id = {t["id"]: t for t in payload["tabs"]}
            self.assertEqual(by_id["hmt"]["channels"], 1)
            self.assertEqual(by_id["hmt"]["lines"], 2)
            self.assertEqual(by_id["udpxy"]["items"][0]["ms"], 46)
            self.assertEqual(by_id["udpxy"]["items"][0]["sp"], 959.4)


if __name__ == "__main__":
    unittest.main()
