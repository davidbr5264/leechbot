"""URL extraction, classification, and direct HTTP/HTTPS downloader with SSRF & redirect protection."""
import asyncio
import contextlib
import functools
import http.client
import mimetypes
import os
import re
import socket
import ssl
import threading
import time
from email.message import Message
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import quote, unquote, urljoin, urlsplit

from . import config
from .utils import JobError, drop_cache, free_space, human_size, pretty_filename, resolve_public, safe_filename

UA = "Mozilla/5.0 (X11; Linux x86_64) leechbot/0.1"
CHUNK = 128 * 1024
MAX_RETRIES = 5
FLUSH_EVERY = 16 * config.MiB
DISK_CHECK_EVERY = 64 * config.MiB
REDIRECTS = (301, 302, 303, 307, 308)
_SAFE = "/%:@!$&'()*+,;=-._~"
_SENSITIVE_HEADERS = {"authorization", "cookie", "proxy-authorization"}


class _Cancelled(Exception):
    pass


class _State:
    def __init__(self):
        self.done = self.total = 0
        self.cancel = threading.Event()
        self.sock = None

    def abort(self):
        self.cancel.set()
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)


class Head(NamedTuple):
    status: int
    content_type: str
    size: int
    filename: str | None


def _filename(resp, final_url: str) -> str | None:
    if value := resp.getheader("Content-Disposition"):
        msg = Message()
        msg["content-disposition"] = value
        if name := msg.get_filename():
            try:
                return name.encode("latin-1").decode("utf-8")
            except UnicodeError:
                return name
    return unquote(Path(urlsplit(final_url).path).name) or None


@functools.cache
def _tls() -> ssl.SSLContext:
    return ssl.create_default_context()


def _open(url: str, headers: dict, st: _State):
    req_headers = dict(headers)
    for _ in range(6):
        host, port, ips = resolve_public(url)
        parts = urlsplit(url)
        try:
            header_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise JobError("That link has an invalid hostname.") from None
        sock, last = None, None
        for ip in ips:
            if st.cancel.is_set():
                raise _Cancelled
            try:
                sock = socket.create_connection((ip, port), timeout=30)
                break
            except OSError as e:
                last = e
        if sock is None:
            raise last or OSError("could not connect")
        sock.settimeout(60)
        https = parts.scheme == "https"
        if https:
            sock = _tls().wrap_socket(sock, server_hostname=host)
        conn = (http.client.HTTPSConnection if https else http.client.HTTPConnection)(header_host, port, timeout=60)
        conn.sock = st.sock = sock
        path = quote(parts.path or "/", safe=_SAFE)
        target = (path if path.startswith("/") else "/" + path) + (
            "?" + quote(parts.query, safe=_SAFE + "?") if parts.query else ""
        )
        try:
            conn.request("GET", target, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity", **req_headers})
            resp = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        if resp.status not in REDIRECTS:
            return conn, resp, url
        loc = resp.getheader("Location")
        resp.close()
        conn.close()
        if not loc:
            raise JobError("Redirect without a Location header.")
        next_url = urljoin(url, loc)
        next_parts = urlsplit(next_url)
        if parts.scheme == "https" and next_parts.scheme == "http":
            raise JobError("Blocked insecure redirect from HTTPS to HTTP.")
        if (next_parts.hostname or "").lower() != host.lower() or (next_parts.port or port) != port:
            req_headers = {k: v for k, v in req_headers.items() if k.lower() not in _SENSITIVE_HEADERS}
        url = next_url
    raise JobError("Too many redirects.")


async def _wait(fut, st: _State, tick=None, timeout: float | None = None):
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while True:
            if (await asyncio.wait({fut}, timeout=1.0))[0]:
                return fut.result()
            if deadline and time.monotonic() > deadline:
                raise asyncio.TimeoutError
            if tick:
                await tick()
    except (asyncio.CancelledError, asyncio.TimeoutError):
        st.abort()
        await asyncio.wait({fut}, timeout=5)
        if fut.done() and not fut.cancelled():
            fut.exception()
        raise


def _prepare(resp, final_url: str, name: str | None, dest_dir: Path) -> tuple[Path, int]:
    cl = resp.getheader("Content-Length")
    total = int(cl) if cl and cl.isdigit() else 0
    if total > config.MAX_DOWNLOAD:
        raise JobError(f"File is {human_size(total)}; limit is {human_size(config.MAX_DOWNLOAD)}.")
    if total and free_space(dest_dir) < total + config.MIN_FREE_SPACE:
        raise JobError("Not enough free disk space for this file.", fatal=True)
    filename = name or _filename(resp, final_url) or "file"
    if not Path(filename).suffix:
        ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip()
        filename += mimetypes.guess_extension(ctype) or ""
    filename = safe_filename(filename)
    return dest_dir / (filename if name else pretty_filename(filename)), total


def _write(resp, path: Path, mode: str, total: int, dest_dir: Path, st: _State) -> None:
    try:
        f = open(path, mode)
    except OSError as e:
        raise JobError(f"Can't write the download: {e.strerror or e}") from e
    with f:
        unflushed = since_check = 0
        while chunk := resp.read1(CHUNK):
            try:
                f.write(chunk)
                unflushed += len(chunk)
                if unflushed >= FLUSH_EVERY:
                    f.flush()
                    os.fdatasync(f.fileno())
                    drop_cache(f.fileno())
                    unflushed = 0
            except OSError as e:
                raise JobError(f"Disk write failed: {e.strerror or e}", fatal=True) from e
            st.done += len(chunk)
            since_check += len(chunk)
            if st.done > config.MAX_DOWNLOAD:
                raise JobError("Download exceeded the size limit; aborted.")
            if since_check >= DISK_CHECK_EVERY:
                since_check = 0
                if free_space(dest_dir) < config.MIN_FREE_SPACE // 2:
                    raise JobError("The disk is almost full, so the download was stopped.", fatal=True)
            if st.cancel.is_set():
                raise _Cancelled
    if total and st.done < total:
        raise http.client.IncompleteRead(b"", total - st.done)


def _worker(url: str, dest_dir: Path, name: str | None, st: _State) -> Path:
    path: Path | None = None
    total = retries = 0
    while True:
        if st.cancel.is_set():
            raise _Cancelled
        before, conn = st.done, None
        try:
            conn, resp, final_url = _open(url, {"Range": f"bytes={st.done}-"} if st.done else {}, st)
            if resp.status == 206 and st.done:
                m = re.match(r"bytes (\d+)-", resp.getheader("Content-Range") or "")
                if not m or int(m.group(1)) != st.done:
                    st.done = 0
                    continue
                mode = "ab"
            elif resp.status == 200:
                st.done, mode = 0, "wb"
            else:
                raise JobError(f"Server returned HTTP {resp.status}.")
            if path is None:
                path, total = _prepare(resp, final_url, name, dest_dir)
                st.total = total
            _write(resp, path, mode, total, dest_dir, st)
            return path
        except ssl.SSLCertVerificationError as e:
            raise JobError(f"TLS certificate check failed: {e.verify_message or e}") from e
        except (http.client.HTTPException, OSError) as e:
            if st.cancel.is_set():
                raise _Cancelled from e
            retries = (0 if st.done > before else retries) + 1
            if retries > MAX_RETRIES:
                raise JobError(f"Connection failed repeatedly ({type(e).__name__}).") from e
            st.cancel.wait(min(3 * retries, 15))
        finally:
            if conn is not None:
                conn.close()
            st.sock = None


async def download(url: str, dest_dir: Path, name: str | None, on_progress) -> Path:
    st = _State()
    fut = asyncio.get_running_loop().run_in_executor(None, _worker, url, dest_dir, name, st)
    path = await _wait(fut, st, lambda: on_progress(st.done, st.total))
    await on_progress(st.done, st.total)
    return path


def _probe_blocking(url: str, st: _State) -> Head:
    conn, resp, final_url = _open(url, {"Range": "bytes=0-0"}, st)
    try:
        size = 0
        if m := re.match(r"bytes \d+-\d+/(\d+)", resp.getheader("Content-Range") or ""):
            size = int(m.group(1))
        elif resp.status == 200:
            cl = resp.getheader("Content-Length")
            size = int(cl) if cl and cl.isdigit() else 0
        ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
        return Head(resp.status, ctype, size, _filename(resp, final_url))
    finally:
        conn.close()


async def probe(url: str) -> Head:
    st = _State()
    fut = asyncio.get_running_loop().run_in_executor(None, _probe_blocking, url, st)
    try:
        return await _wait(fut, st, timeout=45)
    except asyncio.TimeoutError:
        raise JobError("That server didn't answer in time.") from None
    except (http.client.HTTPException, OSError) as e:
        raise JobError(f"Couldn't reach that link ({type(e).__name__}).") from e


_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}>'\"”’»…"
_SINGLE_LINE_RE = re.compile(r"^\s*(https?://\S+)\s*(?:\|\s*(.+?))?\s*$", re.DOTALL | re.IGNORECASE)
INLINE_FLAGS = {"doc", "audio", "native", "video", "batch", "nobatch"}

STREAM_EXT = {".m3u8", ".mpd"}
_STREAM_TYPES = ("application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl", "application/dash+xml")
FILE_EXT = set(
    ".mp4 .m4v .mkv .webm .avi .mov .wmv .flv .ts .mpg .mpeg .3gp .ogv "
    ".mp3 .m4a .aac .flac .wav .ogg .opus .wma .aiff .alac "
    ".zip .rar .7z .tar .gz .tgz .bz2 .xz .zst .iso .img .dmg "
    ".pdf .epub .mobi .azw3 .doc .docx .xls .xlsx .ppt .pptx .txt .csv .json "
    ".apk .exe .msi .deb .rpm .appimage .bin .torrent "
    ".jpg .jpeg .png .gif .webp .bmp .tiff .svg .heic".split()
)


def _trim(url: str) -> str:
    while url and url[-1] in _TRAILING and not (url[-1] == ")" and url.count("(") >= url.count(")")):
        url = url[:-1]
    return url


def extract_urls(text: str, extra_urls: list[str] | None = None) -> list[tuple[str, str | None, list[str], str | None]]:
    from .ytdlp import is_slice_spec

    found = [_trim(m.group(0)) for m in _URL_RE.finditer(text)]
    found += [u for u in (extra_urls or []) if isinstance(u, str) and u.lower().startswith(("http://", "https://"))]
    urls = list(dict.fromkeys(u for u in found if len(u) > 8))[: config.MAX_URLS_PER_MESSAGE]
    name: str | None = None
    flags: list[str] = []
    slice_spec: str | None = None
    if len(urls) == 1 and (m := _SINGLE_LINE_RE.match(text)) and _trim(m.group(1)) == urls[0]:
        tail = (m.group(2) or "").splitlines()[0].strip() if m.group(2) else ""
        if tail:
            words = tail.split()
            while words:
                low = words[-1].lower()
                if low in INLINE_FLAGS:
                    flags.append(words.pop().lower())
                elif slice_spec is None and is_slice_spec(words[-1]):
                    slice_spec = words.pop()
                else:
                    break
            name = " ".join(words).strip() or None
    return [(u, name if i == 0 else None, flags if i == 0 else [], slice_spec if i == 0 else None) for i, u in enumerate(urls)]


async def classify(url: str) -> tuple[str, Head | None]:
    ext = PurePosixPath(urlsplit(url).path).suffix.lower()
    if ext in STREAM_EXT:
        return "ytdl", None
    if ext in FILE_EXT:
        return "direct", None
    head = await probe(url)
    if head.status in (404, 410):
        raise JobError(f"That link returned HTTP {head.status}.")
    if head.status >= 400 or head.content_type in ("text/html", "application/xhtml+xml", *_STREAM_TYPES):
        return "ytdl", head
    return "direct", head
