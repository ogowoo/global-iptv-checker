import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from check_iptv import (Channel, best_per_channel, build_china, categories,
                       country_code, dedupe, parse_hls, parse_m3u,
                       write_split_outputs)

SAMPLE = """#EXTM3U
#EXTINF:-1 tvg-id="NewsOne.us" tvg-logo="http://x/logo.png" group-title="News",News One
#EXTVLCOPT:http-user-agent=CustomUA/1.0
https://example.com/news.m3u8
#EXTINF:-1 group-title="Sports",Sports HD
http://example.com/sports.m3u8
"""


class ParseTest(unittest.TestCase):
    def test_parse_m3u(self):
        chans = parse_m3u(SAMPLE, "test")
        self.assertEqual(len(chans), 2)
        self.assertEqual(chans[0].tvg_id, "NewsOne.us")
        self.assertEqual(chans[0].group, "News")
        self.assertEqual(chans[0].user_agent, "CustomUA/1.0")
        self.assertEqual(chans[1].name, "Sports HD")

    def test_parse_hls_variants_and_segments(self):
        master = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720
hi/index.m3u8
"""
        hls = parse_hls(master, "https://cdn.example.com/live/master.m3u8")
        self.assertEqual(len(hls["variants"]), 2)
        self.assertEqual(hls["variants"][1]["url"],
                         "https://cdn.example.com/live/hi/index.m3u8")
        media = "#EXTM3U\n#EXTINF:6,\nseg1.ts\n#EXTINF:6,\nseg2.ts\n"
        hls = parse_hls(media, "https://cdn.example.com/live/hi/index.m3u8")
        self.assertEqual(hls["segments"][0],
                         "https://cdn.example.com/live/hi/seg1.ts")

    def test_dedupe_prefers_richer_metadata(self):
        a = Channel(name="A", url="https://x/1.m3u8")
        b = Channel(name="A", url="https://x/1.m3u8", tvg_id="A.us", group="News")
        out = dedupe([a, b])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].tvg_id, "A.us")

    def test_best_per_channel_picks_highest_score(self):
        a = Channel(name="A", url="https://x/1.m3u8", tvg_id="A.us", score=60)
        b = Channel(name="A", url="https://y/1.m3u8", tvg_id="A.us", score=90)
        c = Channel(name="B", url="https://x/2.m3u8", tvg_id="B.us", score=70)
        best = best_per_channel([a, b, c])
        self.assertEqual(len(best), 2)
        self.assertIn(b, best)


class SplitTest(unittest.TestCase):
    def test_country_code(self):
        self.assertEqual(country_code(Channel(name="A", url="u", tvg_id="NewsOne.us@SD")), "us")
        self.assertEqual(country_code(Channel(name="A", url="u", tvg_id="BBC.uk")), "uk")
        self.assertEqual(country_code(Channel(name="A", url="u", group="Italy")), "it")
        self.assertEqual(country_code(Channel(name="A", url="u", group="News")), "unknown")

    def test_categories(self):
        self.assertEqual(categories(Channel(name="A", url="u", group="Animation;Kids")),
                         ["animation", "kids"])
        self.assertEqual(categories(Channel(name="A", url="u", group="VOD Italy")), ["vod"])
        self.assertEqual(categories(Channel(name="A", url="u")), ["undefined"])

    def test_write_split_outputs(self):
        import tempfile
        chans = [
            Channel(name="US News", url="https://x/1.m3u8", tvg_id="A.us", group="News"),
            Channel(name="US Sport", url="https://x/2.m3u8", tvg_id="B.us", group="Sports"),
            Channel(name="UK News", url="https://x/3.m3u8", tvg_id="C.uk", group="News"),
        ]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            stats = write_split_outputs(out, chans, "")
            self.assertEqual(stats, {"countries": 2, "categories": 2})
            us = (out / "by-country" / "us.m3u").read_text()
            self.assertIn('group-title="News"', us)
            self.assertIn('group-title="Sports"', us)
            news = (out / "by-category" / "news.m3u").read_text()
            self.assertIn('group-title="US"', news)
            self.assertIn('group-title="UK"', news)
            self.assertTrue((out / "index.json").exists())

    def test_build_china_keeps_official_unverified(self):
        verified_cn = Channel(name="CCTV-2", url="https://x/cctv2.m3u8",
                              tvg_id="CCTV2.cn", group="Business",
                              status="online")
        verified_us = Channel(name="US News", url="https://x/us.m3u8",
                              tvg_id="A.us", group="News", status="online")
        official = Channel(name="浙江卫视", url="https://cztv.example/zj.m3u8",
                           tvg_id="ZhejiangSatellite.cn", group="卫视",
                           status="blocked", keep_unverified=True)
        dead = Channel(name="Dead CN", url="https://x/dead.m3u8",
                       tvg_id="Dead.cn", group="News", status="timeout")
        china = build_china([verified_cn, verified_us, official, dead],
                            [verified_cn, verified_us])
        self.assertEqual([c.name for c in china], ["浙江卫视", "CCTV-2"])

    def test_dedupe_preserves_keep_unverified(self):
        rich = Channel(name="A", url="https://x/a.m3u8", tvg_id="A.cn",
                       logo="l", group="News")
        curated = Channel(name="A", url="https://x/a.m3u8", group="卫视",
                          keep_unverified=True)
        (only,) = dedupe([rich, curated])
        self.assertTrue(only.keep_unverified)


if __name__ == "__main__":
    unittest.main()
