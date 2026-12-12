import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import musicvault as mv


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = mv.DB_PATH
        self.old_out = mv.OUT_DIR
        mv.DB_PATH = Path(self.temp.name) / "crate.sqlite3"
        mv.OUT_DIR = Path(self.temp.name) / "music"
        mv.initialize_database()

    def tearDown(self):
        mv.DB_PATH = self.old_db
        mv.OUT_DIR = self.old_out
        self.temp.cleanup()

    def test_url_validation_and_normalization(self):
        self.assertEqual(
            mv.detect("https://open.spotify.com/track/abc"),
            "spotify",
        )
        self.assertEqual(mv.detect("https://127.0.0.1/track"), "unknown")
        self.assertEqual(
            mv.normalize_url(
                "https://open.spotify.com/track/abc?si=tracking#fragment"
            ),
            "https://open.spotify.com/track/abc",
        )
        with self.assertRaises(ValueError):
            mv.validate_url("http://127.0.0.1:8765")
        with self.assertRaises(ValueError):
            mv.validate_url("https://open.spotify.com.evil.test/track/abc")

    def test_safe_filename_and_output_folder(self):
        self.assertEqual(mv.safe("../a:b?*"), "_a_b__")
        folder = mv.safe_output_folder(
            Path(self.temp.name) / "out",
            "..",
            "collection",
        )
        self.assertTrue(
            folder.is_relative_to((Path(self.temp.name) / "out").resolve())
        )

    def test_duplicate_link_and_track_refresh(self):
        item, duplicate = mv.insert_link(
            "https://youtube.com/watch?v=abc&si=one",
            "First",
            "youtube",
        )
        self.assertFalse(duplicate)
        item2, duplicate2 = mv.insert_link(
            "https://youtube.com/watch?v=abc&si=two",
            "Second",
            "youtube",
        )
        self.assertTrue(duplicate2)
        self.assertEqual(item["id"], item2["id"])
        mv.replace_tracks(
            item["id"],
            [
                {
                    "artist": "Artist",
                    "title": "Title",
                    "duration": 42,
                    "src": "https://www.youtube.com/watch?v=abc",
                    "album": "Album",
                    "artwork": "",
                }
            ],
        )
        con = mv.db()
        track_id = con.execute(
            "SELECT id FROM tracks WHERE link_id=?",
            (item["id"],),
        ).fetchone()["id"]
        con.close()
        mv.mark_downloaded(item["id"], track_id, Path(self.temp.name) / "x.mp3")
        mv.replace_tracks(
            item["id"],
            [
                {
                    "artist": "Artist",
                    "title": "Updated title",
                    "duration": 43,
                    "src": "https://www.youtube.com/watch?v=abc",
                    "album": "Album",
                    "artwork": "",
                }
            ],
        )
        con = mv.db()
        row = con.execute(
            "SELECT title,downloaded FROM tracks WHERE link_id=?",
            (item["id"],),
        ).fetchone()
        con.close()
        self.assertEqual(row["title"], "Updated title")
        self.assertEqual(row["downloaded"], 1)

    def test_persisted_job_state_and_recovery(self):
        item, _ = mv.insert_link(
            "https://youtube.com/watch?v=job",
            "Job",
            "youtube",
        )
        mv.update_job(
            item["id"],
            {
                "state": "downloading",
                "done": 2,
                "total": 5,
                "current": "Track",
                "start_time": mv.now_iso(),
            },
        )
        self.assertEqual(mv.job_snapshot(item["id"])["state"], "downloading")
        mv.recover_jobs()
        job = mv.job_snapshot(item["id"])
        self.assertEqual(job["state"], "failed")
        self.assertIn("restart", job["error"])

    def test_existing_database_migration_preserves_records(self):
        path = Path(self.temp.name) / "old.sqlite3"
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL,
                label TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                link_id INTEGER NOT NULL REFERENCES links(id) ON DELETE CASCADE,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                duration INTEGER NOT NULL DEFAULT 0,
                src TEXT NOT NULL,
                downloaded INTEGER NOT NULL DEFAULT 0,
                UNIQUE(link_id, artist, title)
            );
            INSERT INTO links(url,platform,label) VALUES
                ('https://youtube.com/watch?v=old','youtube','Old');
            INSERT INTO tracks(link_id,artist,title,duration,src,downloaded)
                VALUES (1,'Artist','Title',10,'https://youtube.com/watch?v=old',1);
            """
        )
        con.commit()
        con.close()
        mv.initialize_database(path)
        con = mv.db()
        self.assertEqual(
            con.execute("SELECT count(*) FROM links").fetchone()[0],
            1,
        )
        row = con.execute(
            "SELECT title,downloaded,position FROM tracks"
        ).fetchone()
        self.assertEqual(row["title"], "Title")
        self.assertEqual(row["downloaded"], 1)
        self.assertEqual(row["position"], 1)
        con.close()

    def test_spotify_metadata_mock(self):
        fake = unittest.mock.Mock()
        fake.track.return_value = {
            "name": "Track",
            "duration_ms": 123000,
            "artists": [{"name": "Artist"}],
            "album": {
                "name": "Album",
                "images": [{"url": "https://i.scdn.co/image/test"}],
            },
        }
        with patch.dict(
            os.environ,
            {
                "SPOTIPY_CLIENT_ID": "test-id",
                "SPOTIPY_CLIENT_SECRET": "test-secret",
            },
        ), patch("spotipy.Spotify", return_value=fake), patch(
            "spotipy.oauth2.SpotifyClientCredentials"
        ):
            tracks = mv.spotify_tracks(
                "https://open.spotify.com/track/abc"
            )
        self.assertEqual(tracks[0]["title"], "Track")
        self.assertEqual(tracks[0]["album"], "Album")
        self.assertEqual(tracks[0]["src"], "ytsearch1:Artist - Track")

    def test_ytdlp_flat_extraction_mock(self):
        class FakeYDL:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, *_args, **_kwargs):
                return {
                    "entries": [
                        {
                            "webpage_url": "https://www.youtube.com/watch?v=abc",
                            "title": "Title",
                            "uploader": "Artist",
                            "duration": 30,
                        }
                    ]
                }

        with patch("yt_dlp.YoutubeDL", return_value=FakeYDL()), patch.object(
            mv, "_resolve_public_host"
        ):
            tracks = mv.ytdlp_tracks(
                "https://youtube.com/watch?v=abc"
            )
        self.assertEqual(tracks[0]["title"], "Title")
        self.assertEqual(tracks[0]["artist"], "Artist")

    def test_download_pipeline_mock(self):
        target = Path(self.temp.name) / "track.mp3"

        class FakeYDL:
            def __init__(self, *_args, **_kwargs):
                self.info = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, *_args, **_kwargs):
                return {"title": "Source", "artist": "Source"}

            def process_info(self, info):
                self.info = info
                target.write_bytes(b"mock mp3")

        with patch("yt_dlp.YoutubeDL", FakeYDL), patch.object(
            mv, "validate_media_source", return_value="ytsearch1:test"
        ), patch.object(mv, "verify_mp3"):
            result = mv.download_track(
                "ytsearch1:test",
                {
                    "platform": "spotify",
                    "artist": "Artist",
                    "title": "Title",
                    "album": "Album",
                    "artwork": "",
                    "position": 1,
                },
                target,
            )
        self.assertEqual(result, target)
        self.assertTrue(target.exists())

    def test_missing_mp3_is_rejected(self):
        with self.assertRaises(mv.DownloadError):
            mv.verify_mp3(Path(self.temp.name) / "missing.mp3")


if __name__ == "__main__":
    unittest.main()
