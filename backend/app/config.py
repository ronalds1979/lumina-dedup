import os
import re
from pathlib import Path
from dotenv import load_dotenv

# 🛡️ Sentinel: Restrict saved Gemini API keys to safe ASCII token characters (blocks Unicode line breaks, ${VAR} expansion, whitespace, and control chars)
_SAFE_API_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}$")

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = BASE_DIR / ".lumina_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

ENV_PATH = BASE_DIR / ".env"
load_dotenv(ENV_PATH, interpolate=False)

DB_PATH = DATA_DIR / "lumina_dedup.db"
THUMB_DIR = DATA_DIR / "thumbnails"
THUMB_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_QUARANTINE_DIR = BASE_DIR / ".lumina_quarantine"

PHOTO_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif",
    ".bmp", ".tiff", ".tif", ".gif", ".raw", ".cr2",
    ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".avif"
}

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv",
    ".webm", ".m4v", ".3gp", ".ts", ".mts", ".m2ts", ".mpg", ".mpeg"
}

ALL_MEDIA_EXTENSIONS = PHOTO_EXTENSIONS | VIDEO_EXTENSIONS


def get_gemini_api_key() -> str:
    load_dotenv(ENV_PATH, override=True, interpolate=False)
    return os.getenv("GEMINI_API_KEY", "").strip()


def save_gemini_api_key(api_key: str) -> None:
    api_key = api_key.strip()
    if api_key and not _SAFE_API_KEY_RE.fullmatch(api_key):
        raise ValueError("Invalid API key format.")
    if ENV_PATH.is_symlink():
        raise ValueError("Refusing to write API key to a symbolic link.")
    os.environ["GEMINI_API_KEY"] = api_key
    lines = []
    if ENV_PATH.exists():
        # 🛡️ Sentinel: Split only on LF/CRLF rather than str.splitlines() so Unicode line breaks cannot split injected .env lines
        lines = [
            line.rstrip("\r")
            for line in ENV_PATH.read_text(encoding="utf-8").split("\n")
            if line.rstrip("\r") and not line.startswith("GEMINI_API_KEY=")
        ]
    if api_key:
        lines.append(f"GEMINI_API_KEY={api_key}")
    ENV_PATH.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
