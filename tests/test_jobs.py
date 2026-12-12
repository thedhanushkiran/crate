import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import musicvault as mv


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = mv.DB_PATH
        self.old_out = mv.OUT_DIR
        mv.DB_PATH = Path(self.temp.name) / "crate.sqlite3"
        mv.OUT_DIR = Path(self.temp.name) / "music"
        mv.initialize_database()
        import server

        self.server = server
        self.server.running_links.clear()
        self.server.cancel_events.clear()

    def tearDown(self):
        self.server.running_links.clear()
        self.server.cancel_events.clear()
        mv.DB_PATH = self.old_db
        mv.OUT_DIR = self.old_out
        self.temp.cleanup()

    def add_link(self):
        item, _ = mv.insert_link(
            "https://youtube.com/watch?v=job",
            "Job",
            "youtube",
        )
        return item["id"]

    def wait_for_terminal(self, lid):
        deadline = time.time() + 3
        while time.time() < deadline:
            job = mv.job_snapshot(lid)
            if job["state"] in {"completed", "failed", "cancelled"}:
                return job
            time.sleep(0.02)
        self.fail("Background job did not reach a terminal state.")

    def test_background_job_state_persists(self):
        lid = self.add_link()

        def worker(link_id):
            self.server.set_job(
                link_id,
                state="completed",
                done=1,
                total=1,
                current="",
                error="",
            )
            self.server.finish_worker(link_id)

        self.server.start_job(lid, worker, "downloading")
        job = self.wait_for_terminal(lid)
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["done"], 1)

    def test_duplicate_job_is_rejected_and_cancel_is_persistent(self):
        lid = self.add_link()
        release = threading.Event()

        def worker(link_id):
            event = self.server.cancel_events[link_id]
            event.wait(2)
            self.server.set_job(link_id, state="completed")
            self.server.finish_worker(link_id)

        self.server.start_job(lid, worker, "downloading")
        with self.assertRaises(HTTPException) as raised:
            self.server.start_job(lid, worker, "downloading")
        self.assertEqual(raised.exception.status_code, 409)
        self.server.cancel_job(lid)
        job = self.wait_for_terminal(lid)
        self.assertEqual(job["state"], "cancelled")

    def test_sync_worker_uses_mocked_metadata(self):
        lid = self.add_link()
        tracks = [
            {
                "artist": "Artist",
                "title": "Title",
                "duration": 30,
                "src": "https://www.youtube.com/watch?v=job",
                "album": "",
                "artwork": "",
            }
        ]
        with patch.object(mv, "ytdlp_tracks", return_value=tracks), patch.object(
            mv, "replace_tracks"
        ) as replace:
            self.server.start_job(lid, self.server.run_sync, "syncing")
            job = self.wait_for_terminal(lid)
        self.assertEqual(job["state"], "completed")
        replace.assert_called_once_with(lid, tracks)

    def test_download_worker_uses_mocked_media(self):
        lid = self.add_link()
        mv.replace_tracks(
            lid,
            [
                {
                    "artist": "Artist",
                    "title": "Title",
                    "duration": 30,
                    "src": "https://www.youtube.com/watch?v=job",
                    "album": "",
                    "artwork": "",
                }
            ],
        )

        def fake_download(*_args, **_kwargs):
            return Path(self.temp.name) / "track.mp3"

        with patch.object(mv, "download_track", side_effect=fake_download), patch.object(
            mv, "mark_downloaded"
        ) as mark:
            self.server.start_job(lid, self.server.run_download, "downloading")
            job = self.wait_for_terminal(lid)
        self.assertEqual(job["state"], "completed")
        mark.assert_called_once()


if __name__ == "__main__":
    unittest.main()
