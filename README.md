# crate/

A local-first, record-shop interface for cataloguing authorised music links and
pressing them to verified MP3 files.

## Requirements

- Python 3.10 or newer
- FFmpeg and FFprobe on `PATH`
- Internet access for metadata and media sources
- Optional Spotify Developer credentials for Spotify metadata

## Setup

Run the setup script from the project directory:

**Windows 10/11**

```powershell
py -3 setup.py
```

**Ubuntu / Debian**

```bash
python3 setup.py
```

**macOS**

```bash
python3 setup.py
```

The setup script:

1. Checks Python compatibility.
2. Creates `.venv`.
3. Installs `requirements.txt`.
4. Checks FFmpeg and FFprobe.
5. Attempts an OS-appropriate FFmpeg installation.
6. Optionally asks for Spotify Client Credentials.
7. Creates a protected `.env` file without replacing existing credentials.
8. Writes a portable launcher.
9. Imports the server and compiles the Python files.
10. Offers to launch crate/.

If automatic FFmpeg installation is unavailable, install FFmpeg manually and
ensure both `ffmpeg` and `ffprobe` are on `PATH`.

### Spotify credentials

Spotify metadata requires a Spotify Developer app using Client Credentials.
The setup script writes:

```text
SPOTIPY_CLIENT_ID=...
SPOTIPY_CLIENT_SECRET=...
```

The `.env` file is ignored by Git and is protected on Unix systems. Existing
credential values are never replaced by setup.

## Run

- Windows: double-click `run.bat`
- macOS / Linux: `./run.sh`
- Any platform: `.venv/bin/python server.py` or
  `.venv\Scripts\python.exe server.py`

The application opens at `http://127.0.0.1:8765`. It binds only to the local
loopback interface.

## Supported links

- Spotify tracks, albums and playlists
- YouTube videos and playlists
- YouTube Music videos and playlists
- SoundCloud tracks and collections
- Bandcamp releases and collections

Spotify supplies metadata only. Audio resolution for Spotify tracks uses
yt-dlp search; no Spotify audio is downloaded. Other platforms use yt-dlp flat
extraction for track discovery and actual media extraction only when pressing
the collection to disk.

## Storage

- SQLite database: `~/.crate/crate.sqlite3`
- MP3 output: `~/Music/musicvault/<platform>/<collection>/`
- Existing database records are migrated in place.

The database persists collection labels, track metadata, verified download
state, and job state. Interrupted jobs are marked failed when the application
restarts.

## Safety and privacy

- The server listens exclusively on `127.0.0.1`.
- URLs are strictly validated against supported hosts.
- Private, loopback, link-local and reserved media hosts are rejected.
- Filesystem names are sanitized and output paths are confined to the music
  directory.
- yt-dlp is invoked without a shell and never receives arbitrary shell input.
- Spotify credentials stay in `.env` and are never exposed to frontend code.
- No authentication or cloud service is added.

Use crate/ only for audio you own, have permission to save, or that is
otherwise legally available for download. Respect platform terms and
copyright.

## Tests

Run the automated suite from the project directory:

```bash
python -m unittest discover -s tests -v
```

The tests use temporary databases and mocked external metadata/media services.
They do not require Spotify credentials or copyrighted media downloads.

## External-service limitations

Live Spotify, YouTube, YouTube Music, SoundCloud and Bandcamp behaviour depends
on those services and yt-dlp compatibility. Automated tests verify request
shapes and failure handling with mocks; live extraction may still change when a
platform changes its public response or anti-bot rules.
