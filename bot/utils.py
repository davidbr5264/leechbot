"""Shared utilities: formatting, HTML escaping, file hygiene, page-cache dropping, SSRF checks."""
import asyncio
import contextlib
import ctypes
import gc
import html
import ipaddress
import os
import re
import shutil
import socket
from pathlib import Path
from urllib.parse import urlparse


class JobError(Exception):
    def __init__(self, message: str, *, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


async def safe_edit(msg, text: str, **kw) -> None:
    with contextlib.suppress(Exception):
        await msg.edit(text, **kw)


def human_size(n: float) -> str:
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} GB"


def human_time(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m" if h else f"{m}m {s}s" if m else f"{s}s"


def safe_filename(name: str, default: str = "file") -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    if len(name.encode()) > 180:
        ext = Path(name).suffix
        ext = ext if len(ext.encode()) <= 10 else ""
        stem = name[: len(name) - len(ext)].encode()[: 180 - len(ext.encode())].decode(errors="ignore")
        name = stem.rstrip(" .") + ext
    return name or default


_STAND_INS = str.maketrans({"⧸": "-", "⧹": "-", "｜": "-", "＂": "'", "＊": "", "＜": "", "＞": ""})


def pretty_filename(name: str) -> str:
    p = Path(name)
    stem = p.stem.translate(_STAND_INS)
    stem = re.sub(r"(?<=[\x20-\x7e])：\s*", " - ", stem)
    stem = re.sub(r"(?<=[A-Za-z0-9])？", "", stem)
    if " " not in stem:
        stem = stem.replace("_", " ")
    stem = re.sub(r"\s{2,}", " ", stem).strip(" .-")
    return stem + p.suffix if stem else name


def free_space(path: Path) -> int:
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def atomic_write(path: Path, data: str, mode: int = 0o644) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w") as f:
        os.fchmod(f.fileno(), mode)
        f.write(data)
    os.replace(tmp, path)


def wipe(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def trim_memory() -> None:
    gc.collect()
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def drop_cache(fd: int) -> None:
    with contextlib.suppress(AttributeError, OSError):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


def _flush_and_drop(target: Path) -> None:
    try:
        paths = [e.path for e in os.scandir(target) if e.is_file(follow_symlinks=False)]
    except NotADirectoryError:
        paths = [str(target)]
    except OSError:
        return
    for p in paths:
        with contextlib.suppress(OSError):
            fd = os.open(p, os.O_RDONLY)
            try:
                os.fdatasync(fd)
                drop_cache(fd)
            finally:
                os.close(fd)


@contextlib.asynccontextmanager
async def keep_clean(target: Path, interval: float = 0.5):
    async def loop() -> None:
        while True:
            await asyncio.sleep(interval)
            await asyncio.to_thread(_flush_and_drop, target)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.to_thread(_flush_and_drop, target)


def resolve_public(url: str) -> tuple[str, int, list[str]]:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise JobError("Only http(s) URLs are supported.")
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        raise JobError("That URL has an invalid port.") from None
    try:
        infos = socket.getaddrinfo(p.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise JobError("Could not resolve that host.") from None
    ips: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise JobError("Blocked: URL points to a private or local address.")
        if str(ip) not in ips:
            ips.append(str(ip))
    return p.hostname, port, ips


async def assert_safe_url(url: str) -> None:
    await asyncio.to_thread(resolve_public, url)
