#!/usr/bin/env python3
"""Storage, URL validation, metadata, and media helpers for crate/."""

import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


HOME = Path.home()
DB_PATH = Path(os.getenv("CRATE_DB_PATH", HOME / ".crate" / "crate.sqlite3")).expanduser()
OUT_DIR = Path(os.getenv("CRATE_OUT_DIR", HOME / "Music" / "musicvault")).expanduser()

PLATFORMS = {
    "open.spotify.com": "spotify",
    "music.youtube.com": "ytmusic",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "soundcloud.com": "soundcloud",
    "bandcamp.com": "bandcamp",
}
PLATFORM_HOSTS = {
    platform: tuple(host for host, name in PLATFORMS.items() if name == platform)
    for platform in set(PLATFORMS.values())
}
JOB_STATES = {"idle", "syncing", "downloading", "completed", "failed", "cancelled"}
TRACKING_PARAMS = {
    "ab_channel",
    "app",
    "fbclid",
    "feature",
    "pp",
    "si",
    "utm_campaign",
    "utm_content",
    "utm_medium",
    "utm_source",
    "utm_term",
}


class MetadataError(RuntimeError):
    """A user-facing metadata extraction failure."""


class DownloadError(RuntimeError):
    """A user-facing media download failure."""


class CancelledError(RuntimeError):
    """A download cancelled by the user."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def detect(url: str) -> str:
    """Return the supported platform for a strict, well-formed URL."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host:
            return "unknown"
        if parsed.username or parsed.password:
            return "unknown"
        for domain, platform in PLATFORMS.items():
            if _host_matches(host, domain):
                return platform
    except (TypeError, ValueError):
        return "unknown"
    return "unknown"


def validate_url(url: str) -> str:
    """Validate a user supplied link and return its platform."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Enter a complete http:// or https:// link.")
    if any(char in url for char in "\r\n\t") or any(char.isspace() for char in url):
        raise ValueError("Links cannot contain whitespace or control characters.")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise ValueError("Enter a valid link.")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter a complete http:// or https:// link.")
    if parsed.username or parsed.password:
        raise ValueError("Links cannot contain usernames or passwords.")
    if port not in (None, 80, 443):
        raise ValueError("Only standard HTTP and HTTPS ports are supported.")
    platform = detect(url)
    if platform == "unknown":
        raise ValueError(
            "Supported links: Spotify, YouTube, YouTube Music, SoundCloud and Bandcamp."
        )
    path = parsed.path.strip("/")
    if platform == "spotify":
        parts = path.split("/")
        if not any(part in {"track", "album", "playlist"} for part in parts):
            raise ValueError("That Spotify URL must point to a track, album or playlist.")
    elif platform in {"youtube", "ytmusic"}:
        if not (parsed.query or path):
            raise ValueError("That YouTube URL does not identify a video or playlist.")
    elif platform == "soundcloud":
        if not path:
            raise ValueError("That SoundCloud URL does not identify a track or collection.")
    elif platform == "bandcamp":
        if not path:
            raise ValueError("That Bandcamp URL does not identify a release or collection.")
    return platform


def normalize_url(url: str) -> str:
    """Canonicalize supported URLs so tracking parameters do not create duplicates."""
    platform = validate_url(url)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    scheme = parsed.scheme.lower()
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in TRACKING_PARAMS or lowered.startswith("utm_"):
            continue
        if platform in {"youtube", "ytmusic"} and lowered not in {"v", "list", "index"}:
            continue
        query.append((key, value))
    query.sort()
    return urlunsplit((scheme, host, parsed.path or "/", urlencode(query), ""))


def safe(name: str) -> str:
    """Create a conservative single-component filename."""
    text = unicodedata.normalize("NFKC", str(name))
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = "untitled"
    if text.upper() in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        text += "_"
    text = text[:120].rstrip(" .")
    return text or "untitled"


def safe_output_folder(root: Path, *parts: str) -> Path:
    """Resolve a safe output directory beneath root."""
    root = root.expanduser().resolve()
    candidate = root.joinpath(*(safe(part) for part in parts))
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise DownloadError("A filesystem path escaped the crate output directory.")
    return resolved


def _resolve_public_host(host: str) -> None:
    try:
        records = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise DownloadError(f"Could not resolve media host {host}.") from exc
    addresses = {record[4][0] for record in records}
    if not addresses:
        raise DownloadError(f"Could not resolve media host {host}.")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise DownloadError(f"Media host {host} is not publicly reachable.")


def validate_media_source(source: str, platform: str) -> str:
    """Validate a metadata-provided media source before yt-dlp receives it."""
    if source.startswith("ytsearch1:"):
        return source
    if platform not in PLATFORM_HOSTS:
        raise DownloadError("Unknown media platform.")
    platform_value = validate_url(source)
    compatible = platform_value == platform
    if platform == "ytmusic" and platform_value == "youtube":
        compatible = True
    if platform == "youtube" and platform_value == "ytmusic":
        compatible = True
    if not compatible:
        raise DownloadError("The media source does not belong to its collection platform.")
    parsed = urlsplit(source)
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = list(PLATFORM_HOSTS[platform])
    if platform == "ytmusic":
        allowed.extend(PLATFORM_HOSTS["youtube"])
    if platform == "youtube":
        allowed.extend(PLATFORM_HOSTS["ytmusic"])
    if not any(_host_matches(host, domain) for domain in allowed):
        raise DownloadError("The media source host is not allowed.")
    _resolve_public_host(host)
    return source


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    return _connect(DB_PATH)


def _create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL UNIQUE,
            platform TEXT NOT NULL,
            label TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link_id INTEGER NOT NULL REFERENCES links(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            artist TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            duration INTEGER NOT NULL DEFAULT 0,
            src TEXT NOT NULL,
            album TEXT NOT NULL DEFAULT '',
            artwork TEXT NOT NULL DEFAULT '',
            downloaded INTEGER NOT NULL DEFAULT 0,
            file_path TEXT NOT NULL DEFAULT '',
            downloaded_at TEXT,
            UNIQUE(link_id, position)
        );
        CREATE TABLE IF NOT EXISTS jobs (
            link_id INTEGER PRIMARY KEY REFERENCES links(id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'idle',
            done INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            current TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            start_time TEXT,
            completion_time TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_links_created ON links(created_at DESC);
        """
    )


def _migrate_tracks(con: sqlite3.Connection) -> None:
    columns = {row["name"]: row for row in con.execute("PRAGMA table_info(tracks)").fetchall()}
    required = {
        "id",
        "link_id",
        "position",
        "artist",
        "title",
        "duration",
        "src",
        "album",
        "artwork",
        "downloaded",
        "file_path",
        "downloaded_at",
    }
    table_sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='tracks'"
    ).fetchone()
    old_constraint = table_sql and "UNIQUE(link_id, artist, title)" in (table_sql[0] or "")
    if required.issubset(columns) and not old_constraint:
        return

    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DROP TABLE IF EXISTS tracks_migrate")
        con.execute(
            """
            CREATE TABLE tracks_migrate (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                link_id INTEGER NOT NULL REFERENCES links(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                duration INTEGER NOT NULL DEFAULT 0,
                src TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                artwork TEXT NOT NULL DEFAULT '',
                downloaded INTEGER NOT NULL DEFAULT 0,
                file_path TEXT NOT NULL DEFAULT '',
                downloaded_at TEXT,
                UNIQUE(link_id, position)
            )
            """
        )
        position = "position" if "position" in columns else "id"
        album = "album" if "album" in columns else "''"
        artwork = "artwork" if "artwork" in columns else "''"
        file_path = "file_path" if "file_path" in columns else "''"
        downloaded_at = "downloaded_at" if "downloaded_at" in columns else "NULL"
        con.execute(
            f"""
            INSERT INTO tracks_migrate (
                id,link_id,position,artist,title,duration,src,album,artwork,
                downloaded,file_path,downloaded_at
            )
            SELECT id,link_id,{position},artist,title,duration,src,
                   COALESCE({album},''),COALESCE({artwork},''),
                   COALESCE(downloaded,0),COALESCE({file_path},''),{downloaded_at}
            FROM tracks
            """
        )
        con.execute("DROP TABLE tracks")
        con.execute("ALTER TABLE tracks_migrate RENAME TO tracks")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.execute("PRAGMA foreign_keys=ON")


def _migrate_links(con: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in con.execute("PRAGMA table_info(links)").fetchall()
    }
    if "updated_at" not in columns:
        con.execute(
            "ALTER TABLE links ADD COLUMN updated_at TEXT"
        )
        con.execute(
            "UPDATE links SET updated_at=COALESCE(updated_at,created_at)"
        )


def initialize_database(path: Path | str | None = None) -> None:
    """Create or migrate the SQLite database while preserving existing records."""
    global DB_PATH
    if path is not None:
        DB_PATH = Path(path).expanduser()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = _connect(DB_PATH)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        _create_schema(con)
        _migrate_links(con)
        con.commit()
        _migrate_tracks(con)
        con.execute(
            "INSERT OR IGNORE INTO jobs(link_id) SELECT id FROM links"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_link ON tracks(link_id, position)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_links_created ON links(created_at DESC)"
        )
        con.commit()
    finally:
        con.close()


def insert_link(url: str, label: str, platform: str) -> tuple[dict, bool]:
    normalized = normalize_url(url)
    con = db()
    try:
        cur = con.execute(
            "INSERT OR IGNORE INTO links(url,platform,label) VALUES (?,?,?)",
            (normalized, platform, safe(label)),
        )
        duplicate = cur.rowcount == 0
        con.execute(
            "INSERT OR IGNORE INTO jobs(link_id) "
            "SELECT id FROM links WHERE url=?",
            (normalized,),
        )
        con.commit()
        row = con.execute(
            "SELECT id,url,platform,label,created_at,updated_at FROM links WHERE url=?",
            (normalized,),
        ).fetchone()
        if not row:
            raise RuntimeError("Could not save the link.")
        return dict(row), duplicate
    finally:
        con.close()


def rename_link(lid: int, label: str) -> dict:
    con = db()
    try:
        cur = con.execute(
            "UPDATE links SET label=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (safe(label), lid),
        )
        con.commit()
        if cur.rowcount == 0:
            raise LookupError("Link not found.")
        row = con.execute(
            "SELECT id,url,platform,label,created_at,updated_at FROM links WHERE id=?",
            (lid,),
        ).fetchone()
        return dict(row)
    finally:
        con.close()


def replace_tracks(lid: int, tracks: list[dict]) -> None:
    """Replace a collection's track list while preserving verified downloads."""
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        existing = {
            row["src"]: row
            for row in con.execute(
                "SELECT src,downloaded,file_path,downloaded_at FROM tracks "
                "WHERE link_id=? ORDER BY position",
                (lid,),
            ).fetchall()
        }
        con.execute("DELETE FROM tracks WHERE link_id=?", (lid,))
        for position, track in enumerate(tracks, 1):
            prior = existing.get(track["src"])
            con.execute(
                """
                INSERT INTO tracks(
                    link_id,position,artist,title,duration,src,album,artwork,
                    downloaded,file_path,downloaded_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    lid,
                    position,
                    track.get("artist", ""),
                    track.get("title", "Untitled"),
                    int(track.get("duration") or 0),
                    track["src"],
                    track.get("album", ""),
                    track.get("artwork", ""),
                    int(prior["downloaded"]) if prior else 0,
                    prior["file_path"] if prior else "",
                    prior["downloaded_at"] if prior else None,
                ),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def mark_downloaded(lid: int, track_id: int, file_path: Path) -> None:
    con = db()
    try:
        con.execute(
            "UPDATE tracks SET downloaded=1,file_path=?,downloaded_at=? "
            "WHERE id=? AND link_id=?",
            (str(file_path), now_iso(), track_id, lid),
        )
        con.commit()
    finally:
        con.close()


def update_job(lid: int, changes: dict) -> dict:
    allowed = {
        "state",
        "done",
        "total",
        "current",
        "error",
        "start_time",
        "completion_time",
    }
    fields = {key: value for key, value in changes.items() if key in allowed}
    if not fields:
        return job_snapshot(lid)
    state = fields.get("state")
    if state and state not in JOB_STATES:
        raise ValueError("Invalid job state.")
    if state in {"completed", "failed", "cancelled"}:
        fields.setdefault("completion_time", now_iso())
    fields["updated_at"] = now_iso()
    assignments = ",".join(f"{key}=?" for key in fields)
    values = list(fields.values())
    con = db()
    try:
        if not con.execute("SELECT 1 FROM links WHERE id=?", (lid,)).fetchone():
            return job_snapshot(lid)
        con.execute(
            "INSERT OR IGNORE INTO jobs(link_id,state) VALUES (?, 'idle')",
            (lid,),
        )
        con.execute(
            f"UPDATE jobs SET {assignments} WHERE link_id=?",
            (*values, lid),
        )
        con.commit()
    finally:
        con.close()
    return job_snapshot(lid)


def job_snapshot(lid: int) -> dict:
    con = db()
    try:
        row = con.execute(
            """
            SELECT state,done,total,current,error,start_time,completion_time,updated_at
            FROM jobs WHERE link_id=?
            """,
            (lid,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        result = {
            "state": "idle",
            "done": 0,
            "total": 0,
            "current": "",
            "error": "",
            "start_time": None,
            "completion_time": None,
            "updated_at": None,
        }
    else:
        result = dict(row)
    total = int(result["total"] or 0)
    done = int(result["done"] or 0)
    result["percentage"] = round(done / total * 100, 1) if total else 0
    return result


def recover_jobs() -> None:
    con = db()
    try:
        con.execute(
            """
            UPDATE jobs SET state='failed',current='',error=?,
                   completion_time=?,updated_at=?
            WHERE state IN ('syncing','downloading')
            """,
            (
                "Interrupted by application restart.",
                now_iso(),
                now_iso(),
            ),
        )
        con.commit()
    finally:
        con.close()


def spotify_tracks(url: str) -> list[dict]:
    """Read Spotify metadata. Spotify is never used as an audio source."""
    if not os.getenv("SPOTIPY_CLIENT_ID") or not os.getenv("SPOTIPY_CLIENT_SECRET"):
        raise MetadataError("Spotify API credentials are missing.")
    import spotipy
    from spotipy.exceptions import SpotifyException
    from spotipy.oauth2 import SpotifyClientCredentials

    try:
        sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials())
        parts = urlsplit(url).path.strip("/").split("/")
        kind = next((part for part in parts if part in {"track", "album", "playlist"}), "")
        index = parts.index(kind) if kind else -1
        item_id = parts[index + 1] if index >= 0 and len(parts) > index + 1 else ""
        if kind == "playlist":
            results = sp.playlist_items(
                item_id, additional_types=("track",), limit=100
            )
            items = list(results.get("items") or [])
            while results.get("next"):
                results = sp.next(results)
                items.extend(results.get("items") or [])
            source_tracks = [item.get("track") for item in items]
            album = ""
            artwork = ""
        elif kind == "album":
            album_info = sp.album(item_id)
            album = album_info.get("name") or ""
            artwork = (
                (album_info.get("images") or [{}])[0].get("url", "")
                if album_info.get("images")
                else ""
            )
            results = sp.album_tracks(item_id, limit=50)
            source_tracks = list(results.get("items") or [])
            while results.get("next"):
                results = sp.next(results)
                source_tracks.extend(results.get("items") or [])
        elif kind == "track":
            source_tracks = [sp.track(item_id)]
            album = ""
            artwork = ""
            if source_tracks[0]:
                album_info = source_tracks[0].get("album") or {}
                album = album_info.get("name") or ""
                artwork = (
                    (album_info.get("images") or [{}])[0].get("url", "")
                    if album_info.get("images")
                    else ""
                )
        else:
            raise MetadataError(
                "That Spotify URL must point to a track, album or playlist."
            )
    except SpotifyException as exc:
        status = getattr(exc, "http_status", None)
        if status == 401:
            raise MetadataError(
                "Spotify authentication failed. Check the API credentials."
            ) from exc
        if status == 429:
            raise MetadataError("Spotify rate limit reached. Try again later.") from exc
        if status == 404:
            raise MetadataError(
                "That Spotify item is unavailable or private."
            ) from exc
        raise MetadataError(f"Spotify metadata request failed ({status or 'unknown'}).") from exc
    except (OSError, RuntimeError) as exc:
        raise MetadataError(f"Spotify metadata request failed: {exc}") from exc

    output = []
    for track in source_tracks:
        if not track:
            continue
        artists = track.get("artists") or []
        artist = ", ".join(
            item.get("name", "") for item in artists if item.get("name")
        )
        title = track.get("name") or "Untitled"
        query = f"{artist} - {title}".strip(" -")
        track_album = album
        track_artwork = artwork
        if not track_album:
            track_album = (track.get("album") or {}).get("name") or ""
        if not track_artwork:
            images = (track.get("album") or {}).get("images") or []
            track_artwork = images[0].get("url", "") if images else ""
        output.append(
            {
                "artist": artist,
                "title": title,
                "duration": int(track.get("duration_ms") or 0) // 1000,
                "src": "ytsearch1:" + query,
                "album": track_album,
                "artwork": track_artwork,
            }
        )
    if not output:
        raise MetadataError("Spotify returned no available tracks.")
    return output


def ytdlp_tracks(url: str) -> list[dict]:
    """Use flat extraction to discover tracks without downloading media."""
    import yt_dlp

    platform = validate_url(url)
    opts = {
        "extract_flat": "in_playlist",
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        message = str(exc)
        lowered = message.lower()
        if "429" in lowered or "rate" in lowered:
            raise MetadataError("The platform rate limit was reached. Try again later.") from exc
        if "private" in lowered or "unavailable" in lowered or "deleted" in lowered:
            raise MetadataError("That item is private, deleted or unavailable.") from exc
        if "unsupported" in lowered:
            raise MetadataError("That URL is not supported by yt-dlp.") from exc
        raise MetadataError(f"Could not read that link: {message[:240]}") from exc

    entries = info.get("entries") if isinstance(info, dict) else None
    if entries is None:
        entries = [info]
    else:
        entries = list(entries)

    output = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        source = entry.get("webpage_url") or entry.get("url") or ""
        if source and not source.startswith(("http://", "https://", "ytsearch")):
            if entry.get("ie_key", "").lower() in {"youtube", "youtubeplaylist"}:
                source = "https://www.youtube.com/watch?v=" + source
        if not source:
            continue
        try:
            source = validate_media_source(source, platform)
        except DownloadError:
            continue
        title = entry.get("title") or "Untitled"
        artist = (
            entry.get("artist")
            or entry.get("creator")
            or entry.get("uploader")
            or entry.get("channel")
            or ""
        )
        thumbnails = entry.get("thumbnails") or []
        artwork = entry.get("thumbnail") or (
            thumbnails[0].get("url", "") if thumbnails else ""
        )
        output.append(
            {
                "artist": artist,
                "title": title,
                "duration": int(entry.get("duration") or 0),
                "src": source,
                "album": entry.get("album") or entry.get("playlist_title") or "",
                "artwork": artwork,
            }
        )
    if not output:
        raise MetadataError("No available track entries were found.")
    return output


def verify_mp3(path: Path) -> None:
    """Verify that a completed file is a readable MP3 with a positive duration."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise DownloadError("The MP3 output file was not created.")
    try:
        from mutagen.mp3 import MP3

        audio = MP3(path)
        if not audio.info.length or audio.info.length <= 0:
            raise DownloadError("The MP3 output has no readable duration.")
    except Exception as exc:
        if isinstance(exc, DownloadError):
            raise
        raise DownloadError("The MP3 output could not be read.") from exc
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise DownloadError("ffprobe is not available.")
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=format_name,duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DownloadError("ffprobe could not verify the MP3 output.") from exc
    if completed.returncode != 0:
        raise DownloadError("ffprobe rejected the MP3 output.")
    try:
        data = json.loads(completed.stdout)
        duration = float(data["format"]["duration"])
        format_name = data["format"]["format_name"]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise DownloadError("ffprobe returned invalid MP3 information.") from exc
    if duration <= 0 or "mp3" not in format_name:
        raise DownloadError("The output file is not a valid MP3.")


def cleanup_temp_files(folder: Path, stem: str) -> None:
    """Remove only temporary files belonging to a specific track stem."""
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        if path.is_file() and path.name.startswith(stem):
            if path.name.endswith((".part", ".ytdl", ".tmp", ".temp")):
                try:
                    path.unlink()
                except OSError:
                    pass


def download_track(
    source: str,
    metadata: dict,
    output_path: Path,
    cancel_event=None,
) -> Path:
    """Download and post-process one authorised source into a verified MP3."""
    import yt_dlp

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    stem = output_path.stem
    if output_path.exists():
        verify_mp3(output_path)
        return output_path

    source = validate_media_source(source, metadata["platform"])

    def check_cancel(*_args, **_kwargs):
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Download cancelled.")

    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(output_path.parent / (stem + ".%(ext)s")),
        "writethumbnail": True,
        "writeinfojson": False,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ignoreerrors": False,
        "overwrites": False,
        "continuedl": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "restrictfilenames": True,
        "windowsfilenames": True,
        "progress_hooks": [check_cancel],
        "postprocessor_hooks": [check_cancel],
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            },
            {
                "key": "FFmpegMetadata",
                "add_metadata": True,
                "add_chapters": True,
            },
            {
                "key": "EmbedThumbnail",
                "already_have_thumbnail": False,
            },
        ],
        "postprocessor_args": {
            "FFmpegExtractAudio": ["-vn", "-ar", "48000", "-ac", "2"],
            "EmbedThumbnail": ["-id3v2_version", "3"],
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source, download=False)
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Download cancelled.")
            info["title"] = metadata["title"]
            info["track"] = metadata["title"]
            info["artist"] = metadata["artist"]
            info["album"] = metadata.get("album", "")
            info["track_number"] = metadata.get("position", 1)
            if metadata.get("artwork"):
                info["thumbnail"] = metadata["artwork"]
                info["thumbnails"] = [{"url": metadata["artwork"]}]
            ydl.process_info(info)
        check_cancel()
        verify_mp3(output_path)
        return output_path
    except CancelledError:
        cleanup_temp_files(output_path.parent, stem)
        raise
    except Exception as exc:
        cleanup_temp_files(output_path.parent, stem)
        if isinstance(exc, DownloadError):
            raise
        message = str(exc)
        lowered = message.lower()
        if "429" in lowered or "rate" in lowered:
            raise DownloadError("The platform rate limit was reached. Try again later.") from exc
        if "private" in lowered or "unavailable" in lowered or "deleted" in lowered:
            raise DownloadError("That source is private, deleted or unavailable.") from exc
        raise DownloadError(f"Could not download that track: {message[:240]}") from exc
