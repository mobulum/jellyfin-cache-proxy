import importlib.util
import os
import pathlib
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(module_name, filename):
    path = REPO_ROOT / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dlna_proxy = load_module("jellyfin_dlna_proxy", "jellyfin-dlna-proxy.py")
prewarm = load_module("jellyfin_cache_prewarm", "jellyfin-cache-prewarm.py")
ssdp = load_module("jellyfin_proxy_ssdp", "jellyfin-proxy-ssdp.py")


class TestJellyfinCacheProxy(unittest.TestCase):
    def test_dlna_normalize_container(self):
        self.assertEqual(dlna_proxy.normalize_container("mov,mp4,m4a,3gp,3g2,mj2", ""), "m4a")
        self.assertEqual(dlna_proxy.normalize_container("mp4", ""), "m4a")
        self.assertEqual(dlna_proxy.normalize_container("mov,mp4", "/music/track.FLAC"), "flac")
        self.assertEqual(dlna_proxy.normalize_container("", "/music/song.mp3"), "mp3")
        self.assertEqual(dlna_proxy.normalize_container("", ""), "flac")

    def test_dlna_rewrite_public_urls(self):
        raw = (
            b"<DIDL-Lite>"
            b"<res>http://127.0.0.1:8095/dlna/audio/1/stream.flac</res>"
            b"<res>http://127.0.0.1/dlna/audio/2/stream.flac</res>"
            b"<res>http://10.0.0.5:8095/dlna/audio/3/stream.flac</res>"
            b"<res>http://10.0.0.20/Items/abc/Images/Primary</res>"
            b"</DIDL-Lite>"
        )
        rewritten = dlna_proxy.rewrite_public_urls(
            raw,
            public_base="http://10.0.0.20:8096",
            origin_base="http://10.0.0.5:8095",
        ).decode("utf-8")
        self.assertIn("http://10.0.0.20:8096/dlna/audio/1/stream.flac", rewritten)
        self.assertIn("http://10.0.0.20:8096/dlna/audio/2/stream.flac", rewritten)
        self.assertIn("http://10.0.0.20:8096/dlna/audio/3/stream.flac", rewritten)
        self.assertIn("http://10.0.0.20:8096/Items/abc/Images/Primary", rewritten)

    def test_dlna_build_item_xml_profile_optional(self):
        track = {
            "id": "0123456789abcdef0123456789abcdef",
            "uuid": "01234567-89ab-cdef-0123-456789abcdef",
            "title": "Test Track",
            "date": "2024-01-01",
            "genres": ["Rock"],
            "artists": ["Artist"],
            "album_artist": "Artist",
            "album": "Album",
            "track_num": 1,
            "duration_ticks": 1800000000,
            "container": "flac",
            "size": 12345678,
            "bitrate": 900000,
            "channels": 2,
            "sample_rate": 44100,
            "etag": "etag123",
            "img_item_id": "fedcba9876543210fedcba9876543210",
            "img_tag": "imgtag1",
        }

        orig_profile = dlna_proxy.DEVICE_PROFILE_ID
        try:
            dlna_proxy.DEVICE_PROFILE_ID = ""
            xml_no_profile = dlna_proxy.build_item_xml(track, "parent123")
            self.assertNotIn("DeviceProfileId=", xml_no_profile)
            self.assertIn("Static=true", xml_no_profile)
            self.assertIn("Tag=etag123", xml_no_profile)

            dlna_proxy.DEVICE_PROFILE_ID = "myprofile123"
            xml_with_profile = dlna_proxy.build_item_xml(track, "parent123")
            self.assertIn("DeviceProfileId=myprofile123", xml_with_profile)
        finally:
            dlna_proxy.DEVICE_PROFILE_ID = orig_profile

    def test_dlna_build_description_xml(self):
        raw = dlna_proxy.build_description_xml(
            server_id="0123456789abcdef0123456789abcdef",
            device_uuid="11111111-2222-3333-4444-555555555555",
            friendly_name="My Proxy",
            public_base="http://10.0.0.20:8096",
        )
        root = ET.fromstring(raw)
        text = raw.decode("utf-8")
        self.assertIn("urn:schemas-upnp-org:device:MediaServer:1", text)
        self.assertIn("<friendlyName>My Proxy</friendlyName>", text)
        self.assertIn("<UDN>uuid:11111111-2222-3333-4444-555555555555</UDN>", text)
        self.assertIn("/dlna/01234567-89ab-cdef-0123-456789abcdef/contentdirectory/control", text)
        self.assertEqual(dlna_proxy.local_name(root.tag), "root")

    def test_dlna_parse_soap_browse(self):
        musiccast_xml = (
            b'<?xml version="1.0"?>'
            b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            b'<s:Body><m:Browse xmlns:m="urn:schemas-upnp-org:service:ContentDirectory:1">'
            b'<ObjectID>abc123</ObjectID>'
            b'<BrowseFlag>BrowseDirectChildren</BrowseFlag>'
            b'<Filter>*</Filter>'
            b'<StartingIndex>8</StartingIndex>'
            b'<RequestedCount>8</RequestedCount>'
            b'<SortCriteria>+upnp:originalTrackNumber,+dc:title</SortCriteria>'
            b'</m:Browse></s:Body></s:Envelope>'
        )
        parsed = dlna_proxy.parse_soap_browse(
            musiccast_xml, '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'
        )
        self.assertEqual(parsed["object_id"], "abc123")
        self.assertEqual(parsed["starting_index"], 8)
        self.assertEqual(parsed["requested_count"], 8)
        self.assertEqual(parsed["sort_criteria"], "+upnp:originalTrackNumber,+dc:title")

        wiim_xml = musiccast_xml.replace(b"m:Browse", b"u:Browse").replace(b"xmlns:m=", b"xmlns:u=")
        parsed_wiim = dlna_proxy.parse_soap_browse(
            wiim_xml, '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'
        )
        self.assertEqual(parsed_wiim, parsed)

    def test_ssdp_endpoint_and_uuid_parity(self):
        ip, port = ssdp.resolve_server_endpoint("http://10.0.0.20:8096", None, None)
        self.assertEqual((ip, port), ("10.0.0.20", 8096))

        ip2, port2 = ssdp.resolve_server_endpoint("http://10.0.0.20:8096", "10.0.0.99", "9090")
        self.assertEqual((ip2, port2), ("10.0.0.99", 9090))

        self.assertEqual(ssdp.parse_unicast_targets(" 10.0.0.1 , , 10.0.0.2 "), ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(ssdp.parse_unicast_targets(""), [])

        location = "http://10.0.0.20:8096/jellyfin-proxy/description.xml"
        self.assertEqual(
            ssdp.resolve_device_uuid(location, ""),
            dlna_proxy.default_device_uuid("http://10.0.0.20:8096"),
        )
        self.assertEqual(
            ssdp.resolve_device_uuid(location, "abcdef"),
            "uuid:abcdef",
        )

    def test_prewarm_format_uuid(self):
        self.assertEqual(
            prewarm.format_uuid("0123456789ABCDEF0123456789ABCDEF"),
            "01234567-89ab-cdef-0123-456789abcdef",
        )

    def test_no_hardcoded_private_values(self):
        forbidden = [
            "a886de1ed45e483c86baf352686091be",
            "192.168.2.251",
            "192.168.2.14",
            "f55425f5082d43ca9c7ebdd37467f76f",
            "ed35ce66e68a5d6b5134dc880761abed",
            "a69460b5-5dc7-4a6c-8a64-56a32efb9bad",
            "b70571c6-6ed8-5b7d-9b75-b7a43efc0cbe",
            "fix-m3u-case",
        ]
        targets = [
            "jellyfin-dlna-proxy.py",
            "jellyfin-cache-prewarm.py",
            "jellyfin-proxy-ssdp.py",
            "nginx-jellyfin-cache.conf",
            "docker/nginx-jellyfin-cache.conf.template",
            "docker/entrypoint.sh",
            "docker-compose.yml",
            ".env.example",
            "Dockerfile",
            "README.md",
        ]
        for rel in targets:
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for secret in forbidden:
                self.assertNotIn(secret, content, f"Found forbidden value {secret!r} in {rel}")

    def test_nginx_template_placeholders(self):
        tmpl = (REPO_ROOT / "docker/nginx-jellyfin-cache.conf.template").read_text(encoding="utf-8")
        for token in (
            "${JELLYFIN_ORIGIN_URL}",
            "${DLNA_PROXY_URL}",
            "${JELLYFIN_PUBLIC_HOST}",
            "${CACHE_MAX_SIZE}",
            "${CACHE_INACTIVE}",
            "${CACHE_VALID_TTL}",
            "location = /healthz",
            "$host",
            "$upstream_cache_status",
            "/jellyfin-proxy/description.xml",
        ):
            self.assertIn(token, tmpl)
        self.assertNotIn("proxy_pass ${JELLYFIN_ORIGIN_URL}/;", tmpl)


if __name__ == "__main__":
    unittest.main()
