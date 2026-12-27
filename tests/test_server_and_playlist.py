import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from tgstream_lite.config import (
    ChannelConfig,
    Settings,
    parse_channel_id_set,
    parse_channels,
)
from tgstream_lite.hls import HLSStreamSession
from tgstream_lite.server import (
    StreamRegistry,
    _format_uptime,
    build_m3u_playlist,
    build_xmltv_guide,
    create_app,
)


async def _asgi_get(app, path: str, host: str = "192.168.1.50:8080"):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"host", host.encode("ascii"))],
        "client": ("127.0.0.1", 12345),
        "server": ("192.168.1.50", 8080),
    }
    status = 500
    headers = {}
    body_parts = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status, headers
        if message["type"] == "http.response.start":
            status = message["status"]
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))

    await app(scope, receive, send)
    return status, headers, b"".join(body_parts)


class TestServerAndPlaylist(unittest.IsolatedAsyncioTestCase):
    def test_parse_channels_unlimited_and_named(self):
        parsed = parse_channels("-1001:News,-1002,-1003:Sports,-1001:Duplicate")
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], ChannelConfig(-1001, "News"))
        self.assertEqual(parsed[1], ChannelConfig(-1002, "Channel -1002"))
        self.assertEqual(parsed[2], ChannelConfig(-1003, "Sports"))

    def test_parse_channel_ids_reject_positive_ids(self):
        with self.assertRaisesRegex(ValueError, "Invalid channel ID"):
            parse_channels("1001:Invalid")
        with self.assertRaisesRegex(ValueError, "Invalid channel ID"):
            parse_channel_id_set("0")

    def test_build_m3u_playlist(self):
        channels = [
            ChannelConfig(-1001, "Movies"),
            ChannelConfig(-1002, "Music"),
        ]
        m3u = build_m3u_playlist(channels, "http://192.168.1.10:8080/")
        self.assertTrue(
            m3u.startswith(
                '#EXTM3U url-tvg="http://192.168.1.10:8080/epg.xml" '
                'x-tvg-url="http://192.168.1.10:8080/epg.xml"\n'
            )
        )
        self.assertIn(
            '#EXTINF:-1 tvg-id="-1001" tvg-name="Movies" tvg-chno="1" '
            'group-title="TGStream-Lite",Movies',
            m3u,
        )
        self.assertIn('tvg-chno="2"', m3u)
        self.assertIn("http://192.168.1.10:8080/hls/-1001/index.m3u8", m3u)
        self.assertIn("http://192.168.1.10:8080/hls/-1002/index.m3u8", m3u)

    def test_build_xmltv_guide_uses_cached_tracks_and_wraps_playlist(self):
        channel = ChannelConfig(-1001, "Movies")
        now = 1_700_000_000.0
        posts = [
            SimpleNamespace(
                cid=-1001,
                msg_id=1,
                file_name="Current Film.mp4",
                file_size=2 * 1024 * 1024,
                duration_sec=120.0,
            ),
            SimpleNamespace(
                cid=-1001,
                msg_id=2,
                file_name="Next Episode.mkv",
                file_size=0,
                duration_sec=30.0,
            ),
        ]
        runner = SimpleNamespace(
            playlist=posts,
            track_metadata={(post.cid, post.msg_id): post for post in posts},
            current_msg_id=1,
            current_index=0,
            current_elapsed_sec=60.0,
            current_duration_sec=120.0,
            current_started_at=now - 60.0,
        )

        body = build_xmltv_guide(
            [channel],
            {channel.cid: runner},
            {channel.cid},
            "https://tv.example.com",
            now_epoch=now,
            upcoming_count=2,
        )
        root = ET.fromstring(body)
        channel_node = root.find("channel")
        self.assertEqual(channel_node.attrib["id"], str(channel.cid))
        self.assertEqual(channel_node.findtext("display-name"), "Movies")
        self.assertEqual(
            channel_node.find("icon").attrib["src"],
            "https://tv.example.com/channel/-1001/logo",
        )

        programmes = root.findall("programme")
        self.assertEqual(len(programmes), 3)
        self.assertEqual(programmes[0].findtext("title"), "Current Film")
        self.assertEqual(programmes[0].attrib["start"], "20231114221220 +0000")
        self.assertEqual(programmes[0].attrib["stop"], "20231114221420 +0000")
        self.assertIn("Track 1/2", programmes[0].findtext("desc"))
        self.assertEqual(programmes[1].findtext("title"), "Next Episode")
        self.assertEqual(programmes[2].findtext("title"), "Current Film")

        runner.current_msg_id = 2
        runner.current_index = 1
        runner.current_started_at = now - 10.0
        runner.current_elapsed_sec = 10.0
        runner.current_duration_sec = 30.0
        runner.settings = SimpleNamespace(hls_loop_all=False)
        non_looping_root = ET.fromstring(
            build_xmltv_guide(
                [channel],
                {channel.cid: runner},
                set(),
                "https://tv.example.com",
                now_epoch=now,
                upcoming_count=2,
            )
        )
        self.assertEqual(len(non_looping_root.findall("programme")), 1)

    def test_build_xmltv_guide_uses_remaining_duration_when_paused(self):
        channel = ChannelConfig(-1001, "Movies")
        now = 1_700_000_000.0
        posts = [
            SimpleNamespace(
                cid=channel.cid,
                msg_id=1,
                file_name="Current Film.mp4",
                file_size=0,
                duration_sec=120.0,
            ),
            SimpleNamespace(
                cid=channel.cid,
                msg_id=2,
                file_name="Next Film.mp4",
                file_size=0,
                duration_sec=60.0,
            ),
        ]
        runner = SimpleNamespace(
            playlist=posts,
            track_metadata={(post.cid, post.msg_id): post for post in posts},
            current_msg_id=1,
            current_index=0,
            current_elapsed_sec=60.0,
            current_duration_sec=120.0,
            current_started_at=now - 60.0,
            paused_idle=True,
        )

        root = ET.fromstring(
            build_xmltv_guide(
                [channel],
                {channel.cid: runner},
                set(),
                "https://tv.example.com",
                now_epoch=now,
                upcoming_count=1,
            )
        )
        programmes = root.findall("programme")

        self.assertEqual(programmes[0].attrib["start"], "20231114221320 +0000")
        self.assertEqual(programmes[0].attrib["stop"], "20231114221420 +0000")
        self.assertEqual(programmes[1].attrib["start"], "20231114221420 +0000")

    async def test_playlist_endpoint_uses_base_url_and_syncs_names(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                channels=[ChannelConfig(-1001, "Channel -1001"), ChannelConfig(-1002, "Music")],
                base_url="https://tv.example.com",
                hls_output_dir=tmpdir,
            )
            registry = StreamRegistry(settings)
            registry.update_channel_name(-1001, "Cinema")
            registry.set_channel_logo(-1001, b"\xff\xd8\xff\xe0fakejpeg")
            session = HLSStreamSession(-1001, output_root=tmpdir, pace_realtime=False)
            session.running = True
            session.latest_playlist = "#EXTM3U\n#EXT-X-VERSION:3\n"
            registry.hls_sessions[-1001] = session

            app = create_app(registry)

            status, _, body = await _asgi_get(app, "/playlist.m3u")
            self.assertEqual(status, 200)
            text = body.decode("utf-8")
            self.assertIn('tvg-logo="https://tv.example.com/channel/-1001/logo"', text)
            self.assertNotIn("channel/-1002/logo", text)
            self.assertIn("https://tv.example.com/hls/-1001/index.m3u8", text)
            self.assertIn("https://tv.example.com/hls/-1002/index.m3u8", text)
            self.assertIn('url-tvg="https://tv.example.com/epg.xml"', text)
            self.assertIn(",Cinema\n", text)

            status, headers, logo_body = await _asgi_get(app, "/channel/-1001/logo")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("content-type"), "image/jpeg")
            self.assertEqual(logo_body, b"\xff\xd8\xff\xe0fakejpeg")

            for epg_path in ("/epg.xml", "/api/v1/epg.xml"):
                status, headers, epg_body = await _asgi_get(app, epg_path)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("content-type"), "application/xml; charset=utf-8")
                epg_root = ET.fromstring(epg_body)
                self.assertEqual(
                    [node.attrib["id"] for node in epg_root.findall("channel")],
                    ["-1001", "-1002"],
                )

            status, _, hls_body = await _asgi_get(app, "/hls/-1001/index.m3u8")
            self.assertEqual(status, 200)
            self.assertIn("#EXTM3U", hls_body.decode("utf-8"))

            status, _, health_body = await _asgi_get(app, "/health")
            self.assertEqual(status, 200)
            payload = json.loads(health_body)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(len(payload["channels"]), 2)
            self.assertTrue(payload["channels"][0]["active"])

            status, _, status_body = await _asgi_get(app, "/status")
            self.assertEqual(status, 200)
            status_payload = json.loads(status_body)
            self.assertEqual(status_payload["status"], "ok")
            self.assertIn("uptime", status_payload)
            self.assertEqual(_format_uptime(7272), "2h 1m 12s")
            self.assertEqual(_format_uptime(3600), "1h")
            self.assertEqual(_format_uptime(123), "2m 3s")
            self.assertEqual(_format_uptime(120), "2m")
            self.assertEqual(_format_uptime(50), "50s")
            self.assertEqual(_format_uptime(0), "0s")
            self.assertIn("config", status_payload)
            self.assertIn("telegram", status_payload)
            self.assertEqual(len(status_payload["channels"]), 2)
            self.assertTrue(status_payload["channels"][0]["has_logo"])
            self.assertTrue(status_payload["channels"][0]["hls"]["active"])
            self.assertIsNotNone(status_payload["channels"][0]["runner"]["last_viewer_ago"])
            self.assertIsNone(status_payload["channels"][1]["runner"]["last_viewer_ago"])

            status, _, refresh_body = await _asgi_get(app, "/refresh")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(refresh_body)["status"], "ok")

            # Path traversal rejected
            status, _, _ = await _asgi_get(app, "/hls/..%2Fsecret/index.m3u8")
            self.assertEqual(status, 400)

    def test_hls_mode_from_env(self):
        import os
        from unittest.mock import patch

        cases = [
            ("", "loop", True, False),
            ("loop", "loop", True, False),
            ("shuffle", "shuffle", False, True),
            ("loop,shuffle", "loop,shuffle", True, True),
            ("LOOP_SHUFFLE", "loop", True, False),
            ("none", "none", False, False),
            ("once", "none", False, False),
            ("loop,invalid", "loop", True, False),
        ]
        for raw, expected_mode, expected_loop, expected_shuffle in cases:
            with patch.dict(os.environ, {"HLS_MODE": raw}, clear=False):
                s = Settings.from_env(env_path="__nonexistent__.env")
                self.assertEqual(s.hls_mode, expected_mode)
                self.assertEqual(s.hls_loop_all, expected_loop)
                self.assertEqual(s.hls_shuffle, expected_shuffle)
