#!/usr/bin/env python3
"""Reliable cross-platform setup for crate/."""

import getpass
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
WINDOWS = os.name == "nt"
PYTHON = VENV / ("Scripts/python.exe" if WINDOWS else "bin/python")


def run(command, check=True, cwd=None) -> subprocess.CompletedProcess:
    print("  $", " ".join(map(str, command)))
    return subprocess.run(
        list(map(str, command)),
        check=check,
        cwd=cwd,
    )


def check_python() -> None:
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 or newer is required.")
    print(f"  Python {sys.version.split()[0]} is compatible.")


def setup_python() -> None:
    print("[1/5] Creating an isolated Python environment")
    check_python()
    if not PYTHON.is_file():
        run([sys.executable, "-m", "venv", VENV])
    run([PYTHON, "-m", "pip", "install", "--upgrade", "pip"])
    run([PYTHON, "-m", "pip", "install", "-r", ROOT / "requirements.txt"])


def ffmpeg_ready() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def install_ffmpeg() -> None:
    print("\n[2/5] Checking FFmpeg and FFprobe")
    if ffmpeg_ready():
        print("  FFmpeg and FFprobe are ready.")
        return

    system = platform.system()
    if system == "Windows" and shutil.which("winget"):
        print("  Attempting Windows package installation with winget…")
        run(
            [
                "winget",
                "install",
                "--id",
                "Gyan.FFmpeg",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            check=False,
        )
    elif system == "Darwin" and shutil.which("brew"):
        print("  Attempting macOS package installation with Homebrew…")
        run(["brew", "install", "ffmpeg"], check=False)
    elif system == "Linux":
        manager = next(
            (
                name
                for name in ("apt-get", "dnf", "pacman", "zypper")
                if shutil.which(name)
            ),
            None,
        )
        commands = {
            "apt-get": ["apt-get", "install", "-y", "ffmpeg"],
            "dnf": ["dnf", "install", "-y", "ffmpeg"],
            "pacman": ["pacman", "-S", "--needed", "--noconfirm", "ffmpeg"],
            "zypper": ["zypper", "--non-interactive", "install", "ffmpeg"],
        }
        if manager:
            command = commands[manager]
            if shutil.which("sudo") and os.geteuid() != 0:
                command = ["sudo", *command]
            print(f"  Attempting Linux package installation with {manager}…")
            run(command, check=False)

    if ffmpeg_ready():
        print("  FFmpeg and FFprobe are ready.")
    else:
        print("  Automatic FFmpeg installation did not complete.")
        print("  Install FFmpeg manually from https://ffmpeg.org/download.html")
        print("  and ensure both ffmpeg and ffprobe are on PATH.")


def read_env() -> dict[str, str]:
    env_file = ROOT / ".env"
    values = {}
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def protect_env(env_file: Path) -> None:
    if WINDOWS:
        user = os.environ.get("USERNAME")
        if user:
            run(
                [
                    "icacls",
                    env_file,
                    "/inheritance:r",
                    "/grant:r",
                    f"{user}:(R,W)",
                ],
                check=False,
            )
    else:
        env_file.chmod(0o600)


def setup_spotify() -> None:
    print("\n[3/5] Spotify API credentials (optional)")
    env_file = ROOT / ".env"
    if env_file.is_file():
        protect_env(env_file)
    existing = read_env()
    client_id = existing.get("SPOTIPY_CLIENT_ID", "").strip()
    secret = existing.get("SPOTIPY_CLIENT_SECRET", "").strip()
    if client_id and secret:
        print("  Existing Spotify credentials found; leaving them unchanged.")
        return

    print("  Spotify links need a Spotify Developer app for metadata.")
    if not client_id:
        client_id = input("  Spotify Client ID (press Enter to skip): ").strip()
    if not secret:
        secret = getpass.getpass("  Spotify Client Secret: ").strip()
    if not client_id or not secret:
        print("  Spotify setup skipped. Other platforms remain available.")
        return

    existing["SPOTIPY_CLIENT_ID"] = client_id
    existing["SPOTIPY_CLIENT_SECRET"] = secret
    env_file.write_text(
        "".join(f"{key}={value}\n" for key, value in existing.items()),
        encoding="utf-8",
    )
    protect_env(env_file)
    print("  Credentials saved in the protected .env file.")


def write_launcher() -> None:
    print("\n[4/5] Writing a portable launcher")
    if WINDOWS:
        launcher = ROOT / "run.bat"
        launcher.write_text(
            "@echo off\r\n"
            "cd /d \"%~dp0\"\r\n"
            "if not exist \".venv\\Scripts\\python.exe\" (\r\n"
            "  echo Run python setup.py first.& exit /b 1\r\n"
            ")\r\n"
            "\".venv\\Scripts\\python.exe\" \"server.py\"\r\n",
            encoding="utf-8",
        )
        print("  Created run.bat")
    else:
        launcher = ROOT / "run.sh"
        launcher.write_text(
            "#!/bin/sh\n"
            "cd \"$(dirname \"$0\")\" || exit 1\n"
            "exec \".venv/bin/python\" \"server.py\"\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        print("  Created run.sh")


def validate_installation() -> bool:
    print("\n[5/5] Validating the installation")
    python_ok = True
    try:
        run(
            [
                PYTHON,
                "-c",
                "import fastapi,uvicorn,yt_dlp,spotipy,mutagen; "
                "import server",
            ],
            check=True,
            cwd=ROOT,
        )
    except subprocess.CalledProcessError:
        python_ok = False
    try:
        run(
            [PYTHON, "-m", "py_compile", "server.py", "musicvault.py", "setup.py"],
            cwd=ROOT,
        )
    except subprocess.CalledProcessError:
        python_ok = False
    tools_ok = ffmpeg_ready()
    if python_ok:
        print("  Python dependencies and server imports are ready.")
    else:
        print("  Python validation failed.")
    if tools_ok:
        print("  FFmpeg and FFprobe are ready.")
    else:
        print("  FFmpeg or FFprobe is missing; downloads cannot be verified.")
    return python_ok and tools_ok


def main() -> None:
    print("crate/ setup")
    print(f"  OS: {platform.system()} {platform.release()}")
    setup_python()
    install_ffmpeg()
    setup_spotify()
    write_launcher()
    ready = validate_installation()
    if ready:
        print("\ncrate/ is ready.")
    else:
        print("\ncrate/ setup completed with limitations.")
    choice = input("Launch crate/ now? [Y/n] ").strip().lower()
    if choice not in ("n", "no"):
        run([PYTHON, ROOT / "server.py"])
    else:
        print("Start later with run.bat (Windows) or ./run.sh (macOS/Linux).")


if __name__ == "__main__":
    main()
