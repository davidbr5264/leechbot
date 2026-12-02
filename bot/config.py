"""Configuration loaded from environment or .env."""
import os
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"
MiB = 1 << 20

try:
    for line in ENV_FILE.read_text().splitlines():
        k, eq, v = line.partition("=")
        if eq and (key := k.strip()) and not key.startswith("#"):
            os.environ.setdefault(key, v)
except OSError:
    pass


def _get(name: str) -> str:
    return os.environ.get(name, "").strip().strip("\"'").strip()


def _required(name: str, pattern: str) -> str:
    val = _get(name)
    if not re.fullmatch(pattern, val):
        sys.exit(f"{'Missing' if not val else 'Invalid'} {name}. Set it in {ENV_FILE} (or run: leechbot settings).")
    return val


def _num(name: str, default: int, low: int, high: int) -> int:
    if raw := _get(name):
        try:
            if low <= (n := int(raw)) <= high:
                return n
        except ValueError:
            pass
        print(f"warning: {name}={raw!r} must be {low}..{high}; using {default}", file=sys.stderr)
    return default


API_ID = int(_required("API_ID", r"\d{1,15}"))
API_HASH = _required("API_HASH", r"[0-9a-fA-F]{32}")
BOT_TOKEN = _required("BOT_TOKEN", r"\d{5,}:[A-Za-z0-9_-]{30,}")
OWNER_ID = int(_required("OWNER_ID", r"\d{1,15}"))

DOWNLOAD_DIR = Path(_get("DOWNLOAD_DIR") or "/var/tmp/leechbot")
MAX_FILE_SIZE = _num("MAX_FILE_SIZE_MB", 1990, 50, 4000) * MiB
MAX_DOWNLOAD = _num("MAX_DOWNLOAD_MB", 8000, 100, 1_000_000) * MiB
MIN_FREE_SPACE = _num("MIN_FREE_MB", 300, 0, 100_000) * MiB
MIN_FREE_RAM_MB = _num("MIN_FREE_RAM_MB", 150, 0, 8000)
MAX_QUEUE = _num("MAX_QUEUE", 20, 1, 100)
YTDL_MAX_HEIGHT = _num("YTDL_MAX_HEIGHT", 1080, 144, 4320)
MAX_PLAYLIST_ITEMS = _num("MAX_PLAYLIST_ITEMS", 50, 1, 500)
FFMPEG_THREADS = _num("FFMPEG_THREADS", 2, 1, 16)
MAX_URLS_PER_MESSAGE = 5
# Bot API upload limit is 50 MB (50,000,000 bytes); 47 MiB (~49.28 MB) leaves headroom for multipart/thumbnail.
BOT_API_MAX_UPLOAD = 47 * MiB
BOT_API_MAX_DOWNLOAD = 20 * MiB

# Auto-deletion timeouts in seconds (-1 disables auto-deletion for that category)
AUTO_DELETE_STATUS_DELAY = _num("AUTO_DELETE_STATUS_DELAY", 45, -1, 86400)
AUTO_DELETE_INFO_DELAY = _num("AUTO_DELETE_INFO_DELAY", 60, -1, 86400)
AUTO_DELETE_ERROR_DELAY = _num("AUTO_DELETE_ERROR_DELAY", 25, -1, 86400)
AUTO_DELETE_NOTICE_DELAY = _num("AUTO_DELETE_NOTICE_DELAY", 12, -1, 86400)

COOKIES_FILE = Path(_get("COOKIES_FILE") or BASE_DIR / "cookies.txt")
YTDL_SORT = _get("YTDL_SORT")
if not re.fullmatch(r"[A-Za-z0-9:,+~*._-]*", YTDL_SORT):
    print(f"warning: ignoring invalid YTDL_SORT={YTDL_SORT!r}", file=sys.stderr)
    YTDL_SORT = ""
YTDL_TRANSCODE = _get("YTDL_TRANSCODE").lower() not in ("0", "no", "off", "false")

SESSION = BASE_DIR / "leechbot-tl"
PROGRESS_INTERVAL = 7
STATE_FILE = BASE_DIR / ".active_job.json"
PREFS_FILE = BASE_DIR / ".prefs.json"
