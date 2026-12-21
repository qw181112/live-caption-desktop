"""
Pure-stdlib automated test suite for Live Caption Desktop.
Runs cross-platform (Windows local & GitHub Actions Linux) with zero extra dependencies.
"""

from __future__ import annotations

import glob
import json
import os
import py_compile
import re
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestSyntaxAndPackaging(unittest.TestCase):
    def test_all_python_files_compile(self):
        py_files = sorted(glob.glob(os.path.join(ROOT_DIR, "*.py")))
        self.assertGreater(len(py_files), 5, "Expected core Python modules in root directory")
        for path in py_files:
            with self.subTest(file=os.path.basename(path)):
                py_compile.compile(path, doraise=True)

    def test_bat_files_are_ascii_and_crlf(self):
        bat_files = sorted(glob.glob(os.path.join(ROOT_DIR, "*.bat")))
        self.assertGreater(len(bat_files), 0, "Expected at least one .bat launcher")
        for path in bat_files:
            with self.subTest(file=os.path.basename(path)):
                with open(path, "rb") as f:
                    raw = f.read()
                try:
                    raw.decode("ascii")
                except UnicodeDecodeError as exc:
                    self.fail(f"{os.path.basename(path)} contains non-ASCII bytes: {exc}")
                # Verify no bare LF without preceding CR
                cleaned = raw.replace(b"\r\n", b"")
                self.assertNotIn(
                    b"\n",
                    cleaned,
                    f"{os.path.basename(path)} must use CRLF line endings for cmd.exe compatibility",
                )

    def test_chrome_extension_manifest_and_assets(self):
        ext_dir = os.path.join(ROOT_DIR, "chrome_sync_bridge")
        manifest_path = os.path.join(ext_dir, "manifest.json")
        self.assertTrue(os.path.isfile(manifest_path))
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest.get("manifest_version"), 3)
        self.assertRegex(str(manifest.get("version", "")), r"^\d+\.\d+\.\d+$")
        sw = manifest.get("background", {}).get("service_worker", "")
        self.assertTrue(os.path.isfile(os.path.join(ext_dir, sw)), f"Missing service worker: {sw}")
        for cs in manifest.get("content_scripts", []):
            for js_file in cs.get("js", []):
                self.assertTrue(os.path.isfile(os.path.join(ext_dir, js_file)), f"Missing content script: {js_file}")
        popup = manifest.get("action", {}).get("default_popup", "")
        if popup:
            self.assertTrue(os.path.isfile(os.path.join(ext_dir, popup)), f"Missing popup: {popup}")

    def test_glossaries_are_valid_utf8_json(self):
        glossary_files = sorted(glob.glob(os.path.join(ROOT_DIR, "glossaries", "*.json")))
        self.assertGreater(len(glossary_files), 0, "Expected at least one glossary JSON file")
        for path in glossary_files:
            with self.subTest(file=os.path.basename(path)):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertIsInstance(data, dict)

    def test_no_hardcoded_api_keys_in_tracked_sources(self):
        patterns = [
            re.compile(r"AIzaSy[0-9A-Za-z_-]{20,}"),
        ]
        targets = (
            glob.glob(os.path.join(ROOT_DIR, "*.py"))
            + glob.glob(os.path.join(ROOT_DIR, "*.bat"))
            + glob.glob(os.path.join(ROOT_DIR, "chrome_sync_bridge", "*.js"))
            + glob.glob(os.path.join(ROOT_DIR, "chrome_sync_bridge", "*.json"))
        )
        for path in targets:
            with self.subTest(file=os.path.relpath(path, ROOT_DIR)):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    text = f.read()
                for pat in patterns:
                    self.assertIsNone(
                        pat.search(text),
                        f"Potential hardcoded API key detected in {os.path.relpath(path, ROOT_DIR)}",
                    )


class TestSyncBridgeServerIfAvailable(unittest.TestCase):
    def test_status_and_client_log_endpoint(self):
        try:
            import urllib.request
            from sync_bridge_server import LocalSyncBridgeServer, SyncBridgeState
        except Exception as exc:
            self.skipTest(f"Optional runtime dependencies not installed in CI: {exc}")

        state = SyncBridgeState()
        server = LocalSyncBridgeServer(state, port=0)
        # Bind directly on an ephemeral free port via ThreadingHTTPServer
        server.port = 18798
        started = server.start()
        if not started:
            self.skipTest("Test port 18798 unavailable")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open("http://127.0.0.1:18798/status", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertIn("active_video_id", payload)

            req = urllib.request.Request(
                "http://127.0.0.1:18798/client_log",
                data=json.dumps(
                    {
                        "events": [
                            {
                                "level": "INFO",
                                "ver": "2.3.5",
                                "vid": "yt_unittest",
                                "t": 1.5,
                                "event": "unittest",
                                "msg": "ok",
                            }
                        ]
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data.get("written"), 1)
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
