"""yt-dlp subprocess wrapper for playlist probing and single-item downloads."""
import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import config, media, system
from .utils import JobError, assert_safe_url, free_space, keep_clean, pretty_filename


def _js_args() -> list[str]:
    if qjs := shutil.which("qjs"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run([qjs, "--help"], capture_output=True, text=True, timeout=5)
            if "quickjs-ng" in (out.stdout + out.stderr).lower():
                return ["--no-js-runtimes", "--js-runtimes", f"quickjs:{qjs}"]
    return []


YTDLP = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings", *_js_args()]
_probe_lock = asyncio.Lock()

AUDIO_SORT = "lang,quality,br,asr,acodec"
VIDEO_SORT = "lang,res,fps,hdr:sdr,vcodec:h264,acodec:aac"
VIDEO_NAME = "%(title).100B.%(ext)s"
AUDIO_NAME = "%(artist&{} - |).60B%(title).100B.%(ext)s"


@dataclass
class PlaylistInfo:
    title: str
    entries: list[tuple[str, str]]
    total: int
    truncated: bool
    mixed: bool


_LIST_PATH = re.compile(
    r"/(playlists?|sets|albums?|series|shows?|seasons?|collections?|courses?|channels?|c|user|feed)(/|$)"
    r"|/@[^/]+(/(videos|shorts|streams|live|playlists|releases|podcasts))?/?$",
    re.IGNORECASE,
)


def may_be_playlist(url: str) -> bool:
    parts = urlsplit(url)
    return "list" in parse_qs(parts.query) or bool(_LIST_PATH.search(parts.path))


def _is_mixed(url: str) -> bool:
    parts = urlsplit(url)
    qs = parse_qs(parts.query)
    return "list" in qs and ("v" in qs or (parts.hostname or "").endswith("youtu.be")) and not parts.path.startswith("/playlist")


def _entry_url(e: dict) -> str | None:
    u = e.get("url") or e.get("webpage_url") or ""
    if isinstance(u, str) and u.lower().startswith(("http://", "https://")):
        return u
    if (e.get("ie_key") or "").lower() == "youtube" and e.get("id"):
        return f"https://www.youtube.com/watch?v={e['id']}"
    return None


@contextlib.contextmanager
def _cookie_copy():
    name = None
    if config.COOKIES_FILE.is_file():
        with contextlib.suppress(OSError):
            config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=config.DOWNLOAD_DIR, suffix=".cookies")
            os.close(fd)
            shutil.copyfile(config.COOKIES_FILE, name)
    try:
        yield ["--cookies", name] if name else []
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


async def probe_playlist(url: str) -> PlaylistInfo | None:
    try:
        await assert_safe_url(url)
    except JobError:
        return None
    cap = config.MAX_PLAYLIST_ITEMS
    async with _probe_lock:
        await system.wait_for_memory()
        with _cookie_copy() as cookies:
            cmd = [
                sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings",
                "--no-js-runtimes", "--no-cache-dir", "--flat-playlist", "-J",
                "--playlist-end", str(cap + 1), *cookies, url,
            ]
            try:
                _, out = await system.capture(cmd, timeout=90)
            except asyncio.TimeoutError:
                return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("_type") != "playlist":
        return None
    entries = []
    for e in data.get("entries") or []:
        key = (e.get("ie_key") or "").lower() if isinstance(e, dict) else "playlist"
        if "tab" not in key and "playlist" not in key and (u := _entry_url(e)):
            entries.append((str(e.get("title") or e.get("id") or "video"), u))
    if len(entries) < 2:
        return None
    declared = data.get("playlist_count")
    total = declared if isinstance(declared, int) and declared >= len(entries) else 0
    return PlaylistInfo(str(data.get("title") or "Playlist"), entries[:cap], total, len(entries) > cap or total > cap, _is_mixed(url))


def _login_wall(err: str) -> bool:
    return "not a bot" in err or "Sign in to confirm" in err


def explain(err: str, has_cookies: bool) -> str:
    if "Requested format is not available" in err:
        return (
            "No matching stream was found for this link. Common causes:\n"
            "• yt-dlp needs an update (run `leechbot ytdlp`)\n"
            "• Site requires login cookies (send via /cookies)\n"
            "• Low free disk space or stream exceeds "
            f"{config.YTDL_MAX_HEIGHT}p / {config.MAX_DOWNLOAD // config.MiB} MB limits."
        )
    if not _login_wall(err):
        return err[:250]
    return err[:250] + "\n\n🍪 YouTube requires sign-in verification. " + (
        "Your stored cookies appear expired — export a fresh cookies.txt and upload with /cookies."
        if has_cookies
        else "Export your YouTube cookies.txt and send it here with caption /cookies (see /help)."
    )


def format_args(cap: int, audio: bool = False) -> list[str]:
    fits = f"[filesize<?{cap}][filesize_approx<?{cap}]"
    if audio:
        args = ["-f", f"ba{fits}/b{fits}", "-S", AUDIO_SORT, "--embed-metadata", "--write-thumbnail",
                "--replace-in-metadata", "uploader", r"\s+-\s+Topic$", ""]
    else:
        tall = f"[height<=?{config.YTDL_MAX_HEIGHT}]"
        args = [
            "-f", f"bv*{fits}{tall}+ba{fits}/b{fits}{tall}", "-S", VIDEO_SORT,
            "--merge-output-format", "mp4",
            "--postprocessor-args", "Merger+ffmpeg:-movflags +faststart",
        ]
    return args + (["-S", config.YTDL_SORT] if config.YTDL_SORT else [])


def _num(s: str) -> int:
    try:
        return int(float(s))
    except ValueError:
        return 0


async def download(url: str, dest_dir: Path, on_progress, on_status=None, audio: bool = False,
                   native_audio: bool = False, scratch: Path | None = None) -> tuple[Path, Path | None, bool]:
    await assert_safe_url(url)
    cap = min(config.MAX_DOWNLOAD, (free_space(dest_dir) - config.MIN_FREE_SPACE) // 2)
    if cap < 50 * config.MiB:
        raise JobError("Not enough free disk space.", fatal=True)
    filepath = last_err = ""
    passed = playlist = disk_full = False
    next_check = time.monotonic() + 5
    await system.wait_for_memory(on_wait=on_status)
    with _cookie_copy() as cookies:
        has_cookies = bool(cookies)
        cmd = [
            *YTDLP, "--no-playlist", "--playlist-items", "1", "--match-filter", "!is_live",
            "--progress", "--newline",
            "--progress-template", "download:PROG %(progress.downloaded_bytes)s %(progress.total_bytes)s %(progress.total_bytes_estimate)s",
            "--print", "playlist:PLAYLIST %(id)s",
            "--print", "after_filter:PASSED %(id)s",
            "--print", "after_move:FILE %(filepath)s",
            "--max-filesize", str(cap),
            "-o", str(dest_dir).replace("%", "%%") + "/" + (AUDIO_NAME if audio else VIDEO_NAME),
            *format_args(cap, audio),
            *cookies,
            url,
        ]
        async with keep_clean(dest_dir), system.running(cmd, scratch=scratch or dest_dir / ".scratch") as proc:
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if line.startswith("PROG "):
                    parts = line.split()[1:]
                    if len(parts) >= 3:
                        await on_progress(_num(parts[0]), _num(parts[1]) or _num(parts[2]))
                elif line.startswith("FILE "):
                    filepath = line[5:]
                elif line.startswith("PLAYLIST "):
                    playlist = True
                elif line.startswith("PASSED "):
                    passed = True
                elif line.startswith("ERROR"):
                    last_err = line
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 5
                    if free_space(dest_dir) < config.MIN_FREE_SPACE // 2:
                        disk_full = True
                        proc.kill()
                        break
            rc = await proc.wait()

    if disk_full:
        raise JobError("The disk is almost full, so the download was stopped. Free some space or lower MAX_DOWNLOAD_MB.", fatal=True)
    if system.oom_killed(rc):
        raise JobError(system.OOM_MESSAGE, fatal=True)
    if rc == 0 and not passed and not filepath:
        raise JobError("Nothing was downloaded — live streams are unsupported or the link contains no media.")
    if rc != 0 or not filepath or not Path(filepath).exists():
        err = last_err or "Nothing was downloaded (file may exceed size limits)."
        raise JobError(explain(err, has_cookies), fatal=_login_wall(err))
    path = Path(filepath)
    if audio:
        info = await media.probe(path)
        if native_audio:
            if on_status and path.suffix.lower() not in (".mp3", ".m4a", ".opus", ".ogg"):
                await on_status("🎧 <b>Remuxing Native Audio…</b>")
            path = await media.remux_native_audio(path, info)
        else:
            if on_status and path.suffix.lower() != ".mp3":
                await on_status("🎵 <b>Encoding to MP3…</b>")
            path = await media.to_mp3(path, info)
    cover = next((p for ext in (".jpg", ".jpeg", ".png", ".webp") if (p := path.with_suffix(ext)).is_file()), None)
    tidy = path.with_name(pretty_filename(path.name))
    if tidy != path and not tidy.exists():
        with contextlib.suppress(OSError):
            path = path.rename(tidy)
    return path, cover, playlist
