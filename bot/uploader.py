"""Job-scoped Telethon MTProto worker for parallel uploads (up to 2 GB), albums, and 2 GB TG downloads."""
import asyncio
import contextlib
import io
import json
import math
import sys
from pathlib import Path

from . import config, media, system
from .utils import JobError, keep_clean

AUDIO_EXT = {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac"}


class FileWindow(io.RawIOBase):
    """Zero-copy read-only window over bytes [offset, offset+length) of a large file."""

    def __init__(self, path: Path, offset: int, length: int, name: str):
        super().__init__()
        self.name = name
        self._f = open(path, "rb")
        self._offset, self._length, self._pos = offset, length, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, pos: int, whence: int = io.SEEK_SET) -> int:
        self._pos = max(0, min((0, self._pos, self._length)[whence] + pos, self._length))
        return self._pos

    def read(self, n: int = -1) -> bytes:
        n = self._length - self._pos if n < 0 else min(n, self._length - self._pos)
        if n <= 0:
            return b""
        self._f.seek(self._offset + self._pos)
        data = self._f.read(n)
        self._pos += len(data)
        return data

    def close(self) -> None:
        self._f.close()
        super().close()


class MtprotoSession:
    """Keeps a single Telethon subprocess alive across a job (e.g. a playlist), then exits cleanly."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> "MtprotoSession":
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.close()

    async def _ensure_started(self, prog) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await system.wait_for_memory(80, on_wait=prog.edit if prog else None)
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "bot.mtproto_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=1 << 20,
            preexec_fn=system._child_setup,
        )
        return self._proc

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.write(b'{"cmd":"quit"}\n')
                await proc.stdin.drain()
                proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def run(self, spec: dict, prog, *, is_download: bool = False) -> None:
        async with self._lock:
            proc = await self._ensure_started(prog)
            assert proc.stdin is not None and proc.stdout is not None
            err_lines: list[str] = []
            try:
                proc.stdin.write((json.dumps(spec) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        rc = await proc.wait()
                        self._proc = None
                        if system.oom_killed(rc):
                            raise JobError(system.OOM_MESSAGE, fatal=True)
                        detail = err_lines[-1] if err_lines else f"exit code {rc}"
                        raise JobError(f"Telegram MTProto transfer failed: {detail}")
                    line = raw.decode(errors="replace").strip()
                    if line == "DONE":
                        return
                    if line.startswith("ERR "):
                        await self.close()
                        raise JobError(f"Telegram MTProto transfer failed: {line[4:300]}")
                    if line.startswith("PROG "):
                        parts = line.split()
                        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                            if is_download:
                                await prog.download(int(parts[1]), int(parts[2]))
                            else:
                                await prog.upload(int(parts[1]), int(parts[2]))
                    elif line.startswith("PART "):
                        parts = line.split()
                        if len(parts) == 3:
                            prog.upload_label = f"⬆️ <b>Uploading Part {parts[1]}/{parts[2]}</b>"
                    elif line:
                        err_lines.append(line[:300])
            except BaseException:
                await self.close()
                raise


async def _exec_spec(spec: dict, prog, session: MtprotoSession | None = None, *, is_download: bool = False) -> None:
    if session is not None:
        await session.run(spec, prog, is_download=is_download)
    else:
        async with MtprotoSession() as temp:
            await temp.run(spec, prog, is_download=is_download)


def classify_media(path: Path, meta: dict | None) -> str:
    ext = path.suffix.lower()
    if meta and ext in media.VIDEO_EXT and meta["width"]:
        return "video"
    if meta and ext in AUDIO_EXT:
        return "audio"
    return "document"


async def prepare_for_send(path: Path, as_document: bool = False, *, convert: bool = False,
                           cover: Path | None = None, on_progress=None) -> tuple[Path, str, dict | None, Path | None]:
    meta = None
    if not as_document and (convert or path.suffix.lower() in media.VIDEO_EXT | AUDIO_EXT):
        meta = await media.probe(path)
        if convert and meta["video"]:
            path, meta = await media.prepare_video(path, meta, on_progress)
    kind = classify_media(path, meta)
    duration = int(meta["duration"]) if meta else 0
    thumb_path: Path | None = None
    if kind == "video":
        thumb_path = await media.thumb(path, path.with_suffix(".thumb.jpg"), seek=3 if duration > 6 else 0)
    elif kind == "audio" and cover:
        thumb_path = await media.thumb(cover, path.with_suffix(".thumb.jpg"), square=True)
    return path, kind, meta, thumb_path


async def download_tg_media(chat_id: int, message_id: int, dest: Path, prog,
                            session: MtprotoSession | None = None) -> Path:
    """Download incoming Telegram media up to 2 GB via MTProto while dropping page cache continuously."""
    spec = {"kind": "download", "chat_id": chat_id, "message_id": message_id, "dest": str(dest)}
    async with keep_clean(dest.parent):
        await _exec_spec(spec, prog, session, is_download=True)
    return dest


async def send(chat_id: int, path: Path, prog, as_document: bool = False, *,
               convert: bool = False, cover: Path | None = None,
               session: MtprotoSession | None = None) -> None:
    path, kind, meta, thumb_path = await prepare_for_send(
        path, as_document, convert=convert, cover=cover, on_progress=prog.convert
    )
    size = path.stat().st_size

    async with keep_clean(path):
        if size > config.MAX_FILE_SIZE:
            spec = {
                "chat_id": chat_id,
                "path": str(path),
                "kind": "split",
                "parts": math.ceil(size / config.MAX_FILE_SIZE),
                "part_size": config.MAX_FILE_SIZE,
            }
        else:
            spec = {
                "chat_id": chat_id,
                "path": str(path),
                "kind": kind,
                "meta": meta or {},
                "thumb": str(thumb_path) if thumb_path else None,
            }
        await _exec_spec(spec, prog, session)


async def send_album(chat_id: int, items: list[tuple[Path, str, dict | None, Path | None]], prog,
                     session: MtprotoSession | None = None) -> None:
    """Upload 2..10 compatible items as a single Telegram media group with per-item thumbnails."""
    if len(items) == 1:
        p, _k, _m, cover = items[0]
        await send(chat_id, p, prog, convert=False, cover=cover, session=session)
        return
    spec = {
        "chat_id": chat_id,
        "kind": "album",
        "items": [
            {
                "path": str(p),
                "kind": kind,
                "meta": meta or {},
                "thumb": str(thumb) if thumb else None,
            }
            for p, kind, meta, thumb in items
        ],
    }
    await _exec_spec(spec, prog, session)
