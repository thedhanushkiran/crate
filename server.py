#!/usr/bin/env python3
"""Local-only FastAPI server for crate/."""

import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
import uvicorn


ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "index.html"


def load_env() -> None:
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(
                key.strip(),
                value.strip().strip('"').strip("'"),
            )


load_env()

import musicvault as mv


mv.initialize_database()
mv.recover_jobs()

app = FastAPI(title="crate/", docs_url=None, redoc_url=None)
jobs_lock = threading.RLock()
running_links: set[int] = set()
cancel_events: dict[int, threading.Event] = {}


class NewLink(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    label: str | None = Field(default=None, max_length=100)


class RenameLink(BaseModel):
    label: str = Field(min_length=1, max_length=100)


def link_row(lid: int) -> dict | None:
    con = mv.db()
    try:
        row = con.execute(
            "SELECT id,url,platform,label,created_at,updated_at "
            "FROM links WHERE id=?",
            (lid,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def set_job(lid: int, **changes) -> dict:
    with jobs_lock:
        event = cancel_events.get(lid)
        if event and event.is_set() and changes.get("state") != "cancelled":
            return mv.job_snapshot(lid)
        return mv.update_job(lid, changes)


def finish_worker(lid: int) -> None:
    with jobs_lock:
        running_links.discard(lid)
        cancel_events.pop(lid, None)


def run_sync(lid: int) -> None:
    try:
        set_job(
            lid,
            state="syncing",
            done=0,
            total=0,
            current="Opening the sleeve…",
            error="",
            start_time=mv.now_iso(),
            completion_time=None,
        )
        row = link_row(lid)
        if not row:
            raise RuntimeError("This link is no longer in the crate.")
        if row["platform"] == "spotify":
            found = mv.spotify_tracks(row["url"])
        else:
            found = mv.ytdlp_tracks(row["url"])
        with jobs_lock:
            event = cancel_events.get(lid)
        if event and event.is_set():
            set_job(lid, state="cancelled", current="", error="Cancelled by user.")
            return
        set_job(
            lid,
            total=len(found),
            done=0,
            current="Saving track list…",
        )
        mv.replace_tracks(lid, found)
        set_job(
            lid,
            state="completed",
            done=len(found),
            total=len(found),
            current="",
            error="",
        )
    except Exception as exc:
        set_job(
            lid,
            state="failed",
            current="",
            error=str(exc)[:400] or "Track discovery failed.",
        )
    finally:
        finish_worker(lid)


def run_download(lid: int) -> None:
    try:
        set_job(
            lid,
            state="downloading",
            done=0,
            total=0,
            current="Preparing the press…",
            error="",
            start_time=mv.now_iso(),
            completion_time=None,
        )
        row = link_row(lid)
        if not row:
            raise RuntimeError("This link is no longer in the crate.")
        con = mv.db()
        try:
            tracks = con.execute(
                """
                SELECT id,position,artist,title,duration,src,album,artwork
                FROM tracks
                WHERE link_id=? AND downloaded=0
                ORDER BY position
                """,
                (lid,),
            ).fetchall()
        finally:
            con.close()

        folder = mv.safe_output_folder(
            mv.OUT_DIR,
            row["platform"],
            row["label"],
        )
        folder.mkdir(parents=True, exist_ok=True)
        total = len(tracks)
        set_job(lid, total=total, done=0, current="")
        completed = 0
        failed = []
        with jobs_lock:
            event = cancel_events.get(lid)

        for track in tracks:
            if event and event.is_set():
                set_job(
                    lid,
                    state="cancelled",
                    current="",
                    error="Cancelled by user.",
                )
                return
            artist = track["artist"] or ""
            title = track["title"] or "Untitled"
            current = f"{artist} — {title}" if artist else title
            set_job(lid, current=current)
            stem = mv.safe(
                f"{track['position']:03d} - {artist} - {title}"
            )
            target = folder / (stem + ".mp3")
            metadata = {
                "platform": row["platform"],
                "artist": artist,
                "title": title,
                "album": track["album"] or "",
                "artwork": track["artwork"] or "",
                "position": track["position"],
            }
            try:
                mv.download_track(
                    track["src"],
                    metadata,
                    target,
                    cancel_event=event,
                )
                if event and event.is_set():
                    set_job(
                        lid,
                        state="cancelled",
                        current="",
                        error="Cancelled by user.",
                    )
                    return
                mv.mark_downloaded(lid, track["id"], target)
                completed += 1
                set_job(lid, done=completed)
            except mv.CancelledError:
                set_job(
                    lid,
                    state="cancelled",
                    current="",
                    error="Cancelled by user.",
                )
                return
            except Exception as exc:
                failed.append(f"{title}: {str(exc)[:180]}")
                set_job(lid, done=completed)

        if failed:
            message = "\n".join(failed[:6])
            set_job(
                lid,
                state="failed",
                done=completed,
                total=total,
                current="",
                error=f"{len(failed)} track(s) could not be pressed.\n{message}",
            )
        else:
            set_job(
                lid,
                state="completed",
                done=completed,
                total=total,
                current="",
                error="",
            )
    except Exception as exc:
        set_job(
            lid,
            state="failed",
            current="",
            error=str(exc)[:400] or "The press failed.",
        )
    finally:
        finish_worker(lid)


def start_job(lid: int, worker, state: str) -> dict:
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    with jobs_lock:
        if lid in running_links:
            raise HTTPException(
                status_code=409,
                detail="This record is already working.",
            )
        current = mv.job_snapshot(lid)
        if current["state"] in {"syncing", "downloading"}:
            raise HTTPException(
                status_code=409,
                detail="This record is already working.",
            )
        running_links.add(lid)
        cancel_events[lid] = threading.Event()
        mv.update_job(
            lid,
            {
                "state": state,
                "done": 0,
                "total": 0,
                "current": "",
                "error": "",
                "start_time": mv.now_iso(),
                "completion_time": None,
            },
        )
    try:
        threading.Thread(
            target=worker,
            args=(lid,),
            daemon=True,
            name=f"crate-{state}-{lid}",
        ).start()
    except Exception:
        with jobs_lock:
            running_links.discard(lid)
            cancel_events.pop(lid, None)
        mv.update_job(
            lid,
            {
                "state": "failed",
                "current": "",
                "error": "Could not start the background job.",
            },
        )
        raise HTTPException(
            status_code=500,
            detail="Could not start the background job.",
        )
    return {"ok": True, "state": state}


def cancel_job(lid: int) -> dict:
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    with jobs_lock:
        job = mv.job_snapshot(lid)
        event = cancel_events.get(lid)
        if job["state"] not in {"syncing", "downloading"} or event is None:
            raise HTTPException(
                status_code=409,
                detail="There is no active operation to cancel.",
            )
        event.set()
        mv.update_job(
            lid,
            {
                "state": "cancelled",
                "current": "",
                "error": "Cancelled by user.",
            },
        )
    return {"ok": True, "state": "cancelled"}


@app.middleware("http")
async def limit_request_size(request: Request, call_next):
    raw_length = request.headers.get("content-length")
    try:
        length = int(raw_length) if raw_length else 0
    except ValueError:
        return JSONResponse(
            status_code=413,
            content={"detail": "Request body is too large."},
        )
    if length > 16384:
        return JSONResponse(
            status_code=413,
            content={"detail": "Request body is too large."},
        )
    return await call_next(request)


@app.get("/")
def home():
    return FileResponse(INDEX)


@app.get("/api/config")
def config():
    return {
        "spotify": bool(
            os.getenv("SPOTIPY_CLIENT_ID")
            and os.getenv("SPOTIPY_CLIENT_SECRET")
        ),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "out": str(mv.OUT_DIR),
    }


@app.get("/api/links")
def list_links():
    con = mv.db()
    try:
        rows = con.execute(
            """
            SELECT l.id,l.platform,l.label,l.url,l.created_at,l.updated_at,
                   COUNT(t.id) AS total,
                   COALESCE(SUM(t.downloaded),0) AS downloaded
            FROM links l
            LEFT JOIN tracks t ON t.link_id=l.id
            GROUP BY l.id
            ORDER BY l.created_at DESC,l.id DESC
            """
        ).fetchall()
    finally:
        con.close()
    result = []
    for row in rows:
        item = dict(row)
        item["job"] = mv.job_snapshot(item["id"])
        result.append(item)
    return result


@app.post("/api/links")
def add_link(body: NewLink):
    url = body.url.strip()
    try:
        platform = mv.validate_url(url)
        label = body.label.strip() if body.label else platform
        if not label:
            raise ValueError("Enter a collection name.")
        item, duplicate = mv.insert_link(url, label, platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "id": item["id"],
        "platform": item["platform"],
        "duplicate": duplicate,
    }


@app.patch("/api/links/{lid}")
def rename(lid: int, body: RenameLink):
    label = body.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="Enter a collection name.")
    try:
        item = mv.rename_link(lid, label)
    except LookupError:
        raise HTTPException(status_code=404, detail="Link not found.")
    return item


@app.delete("/api/links/{lid}")
def remove_link(lid: int):
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    with jobs_lock:
        event = cancel_events.get(lid)
        job = mv.job_snapshot(lid)
        if job["state"] in {"syncing", "downloading"} and event:
            event.set()
            mv.update_job(
                lid,
                {
                    "state": "cancelled",
                    "current": "",
                    "error": "Cancelled by user.",
                },
            )
    con = mv.db()
    try:
        cur = con.execute("DELETE FROM links WHERE id=?", (lid,))
        con.commit()
    finally:
        con.close()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Link not found.")
    return {"ok": True}


@app.get("/api/links/{lid}/tracks")
def link_tracks(lid: int):
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    con = mv.db()
    try:
        rows = con.execute(
            """
            SELECT id,position,artist,title,duration,src,album,artwork,
                   downloaded,file_path,downloaded_at
            FROM tracks
            WHERE link_id=?
            ORDER BY position
            """,
            (lid,),
        ).fetchall()
    finally:
        con.close()
    return [dict(row) for row in rows]


@app.get("/api/links/{lid}/job")
def get_job(lid: int):
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    return mv.job_snapshot(lid)


@app.post("/api/links/{lid}/sync")
def sync(lid: int):
    return start_job(lid, run_sync, "syncing")


@app.post("/api/links/{lid}/download")
def download(lid: int):
    if not link_row(lid):
        raise HTTPException(status_code=404, detail="Link not found.")
    con = mv.db()
    try:
        count = con.execute(
            "SELECT COUNT(*) FROM tracks WHERE link_id=?",
            (lid,),
        ).fetchone()[0]
    finally:
        con.close()
    if not count:
        raise HTTPException(
            status_code=400,
            detail="Read this record's track list before pressing it to disk.",
        )
    return start_job(lid, run_download, "downloading")


@app.post("/api/links/{lid}/cancel")
def cancel(lid: int):
    return cancel_job(lid)


@app.post("/api/open")
def open_folder():
    mv.OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.startfile(mv.OUT_DIR)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(mv.OUT_DIR)])
        else:
            subprocess.Popen(["xdg-open", str(mv.OUT_DIR)])
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not open folder: {exc}",
        )
    return {"ok": True}


if __name__ == "__main__":
    threading.Timer(
        1.0,
        lambda: webbrowser.open("http://127.0.0.1:8765"),
    ).start()
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8765,
        log_level="warning",
        access_log=False,
    )
