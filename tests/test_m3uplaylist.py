#!/usr/bin/env python3
"""Unit tests for jiotv.py and m3u_tools.py (standard library unittest)."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import jiotv
import m3u_tools


SAMPLE_LAYOUT_A = """\
#EXTM3U x-tvg-url="https://example.com/epg.xml.gz"
#DATE: Wednesday, 23 December 2026 at 07:23:36 am
#EXTINF:-1 tvg-id="Sony Sports Ten 1 HD" tvg-name="Sony Sports Ten 1 HD" group-title="Sports" tvg-language=" English" tvg-logo="https://example.com/ten1.png",Sony Sports Ten 1 HD
#KODIPROP:inputstream.adaptive.license_type=com.clearkey.alpha
#KODIPROP:inputstream.adaptive.license_key=3cd96ce073bb51428a454251943143b8:9cf359bd8e323b05248caacc2b4da6c9
https://cdn.example.com/ten1/index.mpd?__hdnea__=st=1797980000~exp=1798000000~acl=/*~hmac=aaa|cookie=__hdnea__=st=1797980000~exp=1798000000&user-agent=TestUA

#EXTINF:-1 tvg-id="News One" tvg-name="News One" group-title="News" tvg-language=" Hindi" tvg-logo="https://example.com/news.png",News One
https://cdn.example.com/news/index.m3u8?__hdnea__=st=1797980000~exp=1798005000~acl=/*~hmac=bbb
"""

SAMPLE_LAYOUT_B = """\
#EXTM3U x-tvg-url="https://example.com/epg.xml.gz"
#DATE: Wednesday, 23 December 2026 at 08:00:00 am
#KODIPROP:inputstream.adaptive.license_type=com.clearkey.alpha
#KODIPROP:inputstream.adaptive.license_key={"keys":[{"kty":"oct","kid":"PNls4HO7UUKKRUJRlDFDuA","k":"nPNZvY4yOwUkjKrMK02myQ"}],"type":"temporary"}
#EXTVLCOPT:http-user-agent=plaYtv/7.1.4
#EXTHTTP:{"cookie":"__hdnea__=st=1797983000~exp=1798009999~acl=/*~hmac=ccc"}
#EXTINF:-1 tvg-id="Sony Sports Ten 1 HD" tvg-name="Sony Sports Ten 1 HD" group-title="Sports" tvg-language="English" tvg-logo="https://example.com/ten1.png",Sony Sports Ten 1 HD
https://cdn.example.com/ten1_b/index.mpd?__hdnea__=st=1797983000~exp=1798009999~acl=/*~hmac=ccc
"""


class TestCrypto(unittest.TestCase):
    def setUp(self) -> None:
        self.master_key = b"\x11" * 32

    def test_seal_and_open_round_trip(self) -> None:
        payload = b"hello jiotv playlist"
        token = jiotv.seal(payload, self.master_key)
        self.assertTrue(token.startswith(jiotv.PREFIX))
        self.assertEqual(jiotv.open_token(token, self.master_key), payload)

    def test_open_rejects_bad_prefix_or_short_token(self) -> None:
        with self.assertRaises(ValueError):
            jiotv.open_token("BAD.abc", self.master_key)
        with self.assertRaises(ValueError):
            jiotv.open_token("CFP1.AAAA", self.master_key)

    def test_decode_playlist_accepts_plaintext_and_sealed(self) -> None:
        self.assertEqual(jiotv.decode_playlist(SAMPLE_LAYOUT_A, self.master_key), SAMPLE_LAYOUT_A.strip())
        sealed = jiotv.seal(SAMPLE_LAYOUT_B.encode("utf-8"), self.master_key)
        self.assertTrue(jiotv.decode_playlist(sealed, self.master_key).startswith("#EXTM3U"))

    def test_load_key_restores_missing_padding(self) -> None:
        b64_unpadded = base64.b64encode(b"a" * 31).decode("ascii").rstrip("=")
        with mock.patch.dict(os.environ, {"JIOTV_KEY": b64_unpadded}, clear=False):
            self.assertEqual(jiotv.load_key_from_env(), b"a" * 31)

    def test_configured_urls_handles_gaps_and_sorts_numerically(self) -> None:
        env = {
            "JIOTV_URL10": "https://example.com/10",
            "JIOTV_URL1": "https://example.com/1",
            "JIOTV_URL3": "https://example.com/3",
            "JIOTV_URL2": "   ",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                jiotv.configured_urls(),
                [
                    ("jiotvplus", "https://example.com/1"),
                    ("jiotvplus3", "https://example.com/3"),
                    ("jiotvplus10", "https://example.com/10"),
                ],
            )


class TestM3UTools(unittest.TestCase):
    def test_parse_layout_a_and_b(self) -> None:
        pl_a = m3u_tools.parse_m3u(SAMPLE_LAYOUT_A, source_name="jiotvplus")
        self.assertEqual(len(pl_a.channels), 2)
        self.assertEqual(pl_a.channels[0].stream_type, "mpd")
        self.assertEqual(pl_a.channels[1].stream_type, "hls")
        # Whitespace inside tvg-language should be stripped.
        self.assertEqual(pl_a.channels[1].language, "Hindi")

        pl_b = m3u_tools.parse_m3u(SAMPLE_LAYOUT_B, source_name="jiotvplus3")
        self.assertEqual(len(pl_b.channels), 1)
        ch = pl_b.channels[0]
        self.assertEqual(ch.name, "Sony Sports Ten 1 HD")
        self.assertEqual(len(ch.directives), 4)
        self.assertEqual(ch.token_expiry, 1798009999)

    def test_parse_extinf_with_comma_in_quoted_attribute(self) -> None:
        dur, attrs, name = m3u_tools.parse_extinf(
            '#EXTINF:-1 tvg-id="1" group-title="News, Live" tvg-language="Hindi",My Channel'
        )
        self.assertEqual(dur, "-1")
        self.assertEqual(attrs["group-title"], "News, Live")
        self.assertEqual(name, "My Channel")

    def test_malformed_channel_without_url_does_not_leak_directives(self) -> None:
        raw = """\
#EXTM3U
#EXTINF:-1 tvg-id="Bad",Bad
#KODIPROP:inputstream.adaptive.license_type=com.clearkey.alpha
#EXTINF:-1 tvg-id="Good",Good
https://example.com/good.m3u8
"""
        pl = m3u_tools.parse_m3u(raw)
        self.assertEqual(len(pl.channels), 1)
        self.assertEqual(pl.channels[0].name, "Good")
        self.assertEqual(pl.channels[0].directives, [])

    def test_deduplicate_prefers_fresher_token(self) -> None:
        pl_a = m3u_tools.parse_m3u(SAMPLE_LAYOUT_A, source_name="a")
        pl_b = m3u_tools.parse_m3u(SAMPLE_LAYOUT_B, source_name="b")
        merged, dups = m3u_tools.deduplicate_channels(pl_a.channels + pl_b.channels)
        self.assertEqual(dups, 1)
        self.assertEqual(len(merged), 2)
        ten1 = next(ch for ch in merged if ch.name == "Sony Sports Ten 1 HD")
        self.assertEqual(ten1.source, "b")
        self.assertEqual(ten1.token_expiry, 1798009999)

    def test_clearkey_hex_and_jwk_round_trip(self) -> None:
        hex_line = (
            "#KODIPROP:inputstream.adaptive.license_key="
            "3cd96ce073bb51428a454251943143b8:9cf359bd8e323b05248caacc2b4da6c9"
        )
        jwk_line = m3u_tools.convert_clearkey_line(hex_line, "jwk")
        payload = json.loads(jwk_line.split("=", 1)[1])
        self.assertEqual(payload["type"], "temporary")
        self.assertEqual(len(payload["keys"]), 1)
        round_tripped = m3u_tools.convert_clearkey_line(jwk_line, "hex")
        self.assertEqual(round_tripped, hex_line)

    def test_filter_and_split_and_metadata_redaction(self) -> None:
        pl = m3u_tools.parse_m3u(SAMPLE_LAYOUT_A, source_name="jiotvplus")
        self.assertEqual(len(m3u_tools.filter_channels(pl.channels, hd_only=True)), 1)
        self.assertEqual(len(m3u_tools.filter_channels(pl.channels, languages={"hindi"})), 1)
        self.assertEqual(len(m3u_tools.filter_channels(pl.channels, stream_type="hls")), 1)
        meta = pl.channels[0].to_metadata()
        self.assertNotIn("url", meta)
        self.assertNotIn("directives", meta)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = m3u_tools.write_split_playlists(pl.channels, root / "channels", pl.header)
            self.assertEqual(index["hd"]["count"], 1)
            self.assertTrue((root / "channels" / "groups" / "sports.m3u").exists())
            self.assertTrue((root / "channels" / "languages" / "hindi.m3u").exists())

    def test_status_report_and_readme_update(self) -> None:
        pl = m3u_tools.parse_m3u(SAMPLE_LAYOUT_A, source_name="jiotvplus")
        fixed_now = datetime.fromtimestamp(1797990000, tz=timezone.utc)
        status = m3u_tools.build_status_report([pl], pl.channels, 0, now=fixed_now)
        self.assertEqual(status["tokens"]["active"], 2)
        self.assertEqual(status["tokens"]["expired"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            readme = Path(tmp) / "README.md"
            readme.write_text(
                f"# Title\n\n{m3u_tools.STATS_START}\nold\n{m3u_tools.STATS_END}\n\nFooter\n",
                encoding="utf-8",
            )
            self.assertTrue(m3u_tools.update_readme_stats(readme, status))
            content = readme.read_text(encoding="utf-8")
            self.assertIn("jiotvplus.m3u", content)
            self.assertIn("Footer", content)
            self.assertNotIn("\nold\n", content)

    def test_normalize_group_and_language_and_channel_attrs(self) -> None:
        self.assertEqual(m3u_tools.normalize_group("business"), "Business News")
        self.assertEqual(m3u_tools.normalize_group("  Business  "), "Business News")
        self.assertEqual(m3u_tools.normalize_group(""), "Uncategorized")
        self.assertEqual(m3u_tools.normalize_language("21"), "Unknown")
        self.assertEqual(m3u_tools.normalize_language("   "), "Unknown")
        self.assertEqual(m3u_tools.normalize_language(" Hindi "), "Hindi")

        ch = m3u_tools.Channel(
            name="Test Biz",
            url="https://example.com/biz.m3u8",
            attrs={"group-title": "Business", "tvg-language": "21"},
        )
        self.assertEqual(ch.group, "Business News")
        self.assertEqual(ch.language, "Unknown")
        norm = ch.normalize()
        self.assertEqual(norm.attrs["group-title"], "Business News")
        self.assertEqual(norm.attrs["tvg-language"], "Unknown")

    def test_write_split_playlists_prunes_stale_files(self) -> None:
        pl = m3u_tools.parse_m3u(SAMPLE_LAYOUT_A, source_name="jiotvplus")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "channels"
            (base / "groups").mkdir(parents=True)
            (base / "languages").mkdir(parents=True)
            stale_group = base / "groups" / "business.m3u"
            stale_lang = base / "languages" / "Test.m3u"
            stale_group.write_text("#EXTM3U\n", encoding="utf-8")
            stale_lang.write_text("#EXTM3U\n", encoding="utf-8")

            m3u_tools.write_split_playlists(pl.channels, base, pl.header)
            self.assertFalse(stale_group.exists())
            self.assertFalse(stale_lang.exists())
            self.assertTrue((base / "groups" / "sports.m3u").exists())
            self.assertTrue((base / "languages" / "hindi.m3u").exists())

    def test_proxy_route_redaction_default_and_opt_in(self) -> None:
        proxy = {"http": "http://1.2.3.4:8080", "https": "http://1.2.3.4:8080"}
        key_b64 = base64.b64encode(b"\x22" * 32).decode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            env = {"JIOTV_KEY": key_b64, "JIOTV_URL1": "https://example.com/pl"}
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(jiotv, "screen_transports", return_value=[proxy]),
                mock.patch.object(
                    jiotv,
                    "fetch_playlist",
                    return_value=(SAMPLE_LAYOUT_A, "CFP1.test", proxy, 1.25),
                ),
            ):
                rc = jiotv.main(["--dir", str(out_dir), "--status-json"])
                self.assertEqual(rc, 0)
                status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status["playlists"][0]["route"], "proxy")

                rc_raw = jiotv.main(["--dir", str(out_dir), "--status-json", "--include-route-ips"])
                self.assertEqual(rc_raw, 0)
                status_raw = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status_raw["playlists"][0]["route"], "http://1.2.3.4:8080")


if __name__ == "__main__":
    unittest.main()
