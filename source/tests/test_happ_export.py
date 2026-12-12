import base64
import json
import unittest
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

SOURCE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_DIR))

from happ_export import Candidate, CountryDatabase, replace_remark, render_subscription, select_nodes  # noqa: E402


class CountryDatabaseTests(unittest.TestCase):
    def test_lookup_ipv4_and_ipv6(self):
        db = CountryDatabase()
        db.v4_starts = [int.from_bytes(bytes([8, 8, 8, 0]), "big")]
        db.v4_ends = [int.from_bytes(bytes([8, 8, 8, 255]), "big")]
        db.v4_codes = ["US"]
        db.v6_starts = [int(__import__("ipaddress").ip_address("2001:4860::"))]
        db.v6_ends = [int(__import__("ipaddress").ip_address("2001:4860::ffff"))]
        db.v6_codes = ["US"]
        self.assertEqual(db.lookup("8.8.8.8"), "US")
        self.assertEqual(db.lookup("2001:4860::1"), "US")
        self.assertIsNone(db.lookup("127.0.0.1"))


class RemarkTests(unittest.TestCase):
    def test_vless_remark_is_url_encoded(self):
        uri = "vless://00000000-0000-0000-0000-000000000000@example.com:443?security=tls#old"
        result = replace_remark(uri, "🔥 НИДЕРЛАНДЫ · 42мс")
        self.assertTrue(result.startswith(uri.split("#", 1)[0] + "#"))
        self.assertIn("%F0%9F%94%A5", result)

    def test_vmess_remark_updates_json_name(self):
        payload = base64.b64encode(json.dumps({"v": "2", "add": "example.com", "port": "443", "id": "id", "ps": "old"}).encode()).decode()
        result = replace_remark("vmess://" + payload, "🔥 НИДЕРЛАНДЫ")
        decoded = base64.b64decode(result[len("vmess://"):]).decode()
        self.assertEqual(json.loads(decoded)["ps"], "🔥 НИДЕРЛАНДЫ")

    def test_subscription_metadata_and_sections(self):
        main = Candidate("vless://u@example.com:443?security=tls", 1, "example.com", 443, 42.0, "8.8.8.8", "NL")
        bypass = Candidate("trojan://p@example.net:443", 30, "example.net", 443, 55.0, "1.1.1.1", "US")
        text = render_subscription([main], [bypass])
        self.assertIn("#profile-title: Pulse VPN", text)
        self.assertIn("#profile-update-interval: 1", text)
        self.assertIn("ОСНОВНЫЕ СЕРВЕРЫ VPN", text)
        self.assertIn("ОБХОД БС", text)
        self.assertEqual(sum(line.startswith(("vless://", "vmess://", "trojan://", "ss://")) for line in text.splitlines()), 2)

    @patch("happ_export.MAX_PROXY_GET_TESTS", 10)
    @patch("happ_export.NODE_COUNT", 2)
    @patch("happ_export.MAX_TRIES_PER_COUNTRY", 2)
    @patch("happ_export.proxy_get")
    def test_failed_proxy_get_falls_back_to_next_fast_candidate(self, mocked_get):
        first = Candidate("vless://first@example.com:443", 1, "example.com", 443, 10.0, "8.8.8.8", "NL")
        second = Candidate("vless://second@example.com:443", 1, "example.com", 443, 15.0, "8.8.8.8", "NL")
        third = Candidate("vless://third@example.net:443", 2, "example.net", 443, 20.0, "1.1.1.1", "US")

        def fake_proxy_get(line, timeout=None):
            return SimpleNamespace(alive=("second" in line or "third" in line), reason="test failure")

        mocked_get.side_effect = fake_proxy_get
        with patch("happ_export.to_xray_config", return_value={"protocol": "vless"}):
            chosen = select_nodes([first, second, third], "test")

        self.assertEqual([item.line for item in chosen], [second.line, third.line])
        self.assertEqual(mocked_get.call_count, 3)


if __name__ == "__main__":
    unittest.main()
