import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        env = os.environ.copy()
        env["CRATE_DB_PATH"] = str(Path(cls.temp.name) / "crate.sqlite3")
        env["CRATE_OUT_DIR"] = str(Path(cls.temp.name) / "music")
        cls.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "server:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(cls.port),
                "--log-level",
                "warning",
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            if cls.process.poll() is not None:
                raise RuntimeError("API server exited during startup.")
            try:
                with urllib.request.urlopen(cls.base + "/api/config", timeout=1) as response:
                    if response.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("API server did not become ready.")

    @classmethod
    def tearDownClass(cls):
        cls.process.terminate()
        try:
            cls.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.process.kill()
            cls.process.wait(timeout=5)
        cls.temp.cleanup()

    def request(self, path, method="GET", body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = response.read()
                return response.status, json.loads(payload) if payload else {}
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            exc.close()
            return exc.code, json.loads(payload) if payload else {}

    def setUp(self):
        status, links = self.request("/api/links")
        self.assertEqual(status, 200)
        for link in links:
            status, _ = self.request(f"/api/links/{link['id']}", "DELETE")
            self.assertEqual(status, 200)

    def test_startup_and_config(self):
        status, data = self.request("/api/config")
        self.assertEqual(status, 200)
        self.assertIn("spotify", data)
        self.assertIn("ffmpeg", data)

    def test_link_lifecycle_duplicate_and_rename(self):
        status, item = self.request(
            "/api/links",
            "POST",
            {
                "url": "https://youtube.com/watch?v=abc&si=one",
                "label": "Test record",
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(item["duplicate"])
        lid = item["id"]

        status, duplicate = self.request(
            "/api/links",
            "POST",
            {
                "url": "https://youtube.com/watch?v=abc&si=two",
                "label": "Different label",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], lid)

        status, links = self.request("/api/links")
        self.assertEqual(status, 200)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["label"], "Test record")

        status, renamed = self.request(
            f"/api/links/{lid}",
            "PATCH",
            {"label": "Renamed record"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(renamed["label"], "Renamed record")

        status, tracks = self.request(f"/api/links/{lid}/tracks")
        self.assertEqual(status, 200)
        self.assertEqual(tracks, [])

        status, _ = self.request(f"/api/links/{lid}", "DELETE")
        self.assertEqual(status, 200)
        status, links = self.request("/api/links")
        self.assertEqual(status, 200)
        self.assertEqual(links, [])

    def test_invalid_and_private_urls_are_rejected(self):
        status, _ = self.request(
            "/api/links",
            "POST",
            {"url": "https://open.spotify.com.evil.test/track/abc"},
        )
        self.assertEqual(status, 400)
        status, _ = self.request(
            "/api/links",
            "POST",
            {"url": "http://127.0.0.1:8765"},
        )
        self.assertEqual(status, 400)

    def test_cancel_without_active_job_returns_conflict(self):
        status, item = self.request(
            "/api/links",
            "POST",
            {"url": "https://youtube.com/watch?v=cancel"},
        )
        self.assertEqual(status, 200)
        status, _ = self.request(
            f"/api/links/{item['id']}/cancel",
            "POST",
        )
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main()
