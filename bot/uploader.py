"""Hybrid uploader: zero-overhead Bot API for <=47 MiB, on-demand Telethon subprocess for >47 MiB (up to 2 GB)."""
import asyncio
import io
import json
import math
import sys
from pathlib import Path

from . import config, media, system, tg_api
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


async def _upload_via_mtproto(spec: dict, prog) -> None:
    """Spawn Telethon only for the duration of a large (>47 MiB) MTProto upload so idle RAM stays ~15 MB."""
    await system.wait_for_memory(80, on_wait=prog.edit)
    cmd = [sys.executable, "-m", "bot.mtproto_worker"]
    err_lines: list[str] = []
    async with system.running(cmd, stdin=asyncio.subprocess.PIPE) as proc:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(spec).encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if line.startswith("PROG "):
                parts = line.split()
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    await prog.upload(int(parts[1]), int(parts[2]))
            elif line.startswith("PART "):
                parts = line.split()
                if len(parts) == 3:
                    prog.upload_label = f"⬆️ <b>Uploading Part {parts[1]}/{parts[2]}</b>"
            elif line:
                err_lines.append(line[:300])
        rc = await proc.wait()
    if system.oom_killed(rc):
        raise JobError(system.OOM_MESSAGE, fatal=True)
    if rc != 0:
        raise JobError(f"Telegram MTProto upload failed: {err_lines[-1] if err_lines else f'exit code {rc}'}")


def classify_media(path: Path, meta: dict | None) -> str:
    ext = path.suffix.lower()
    if meta and ext in media.VIDEO_EXT and meta["width"]:
        return "video"
    if meta and ext in AUDIO_EXT:
        return "audio"
    return "document"


async def prepare_for_send(path: Path, as_document: bool = False, *,
                           convert: bool = False, cover: Path | None = None) -> tuple[Path, str, dict | None, Path | None]:
    meta = None
    if not as_document and (convert or path.suffix.lower() in media.VIDEO_EXT | AUDIO_EXT):
        meta = await media.probe(path)
        if convert and meta["video"]:
            path, meta = await media.prepare_video(path, meta)
    kind = classify_media(path, meta)
    duration = int(meta["duration"]) if meta else 0
    thumb_path: Path | None = None
    if kind == "video":
        thumb_path = await media.thumb(path, path.with_suffix(".thumb.jpg"), seek=3 if duration > 6 else 0)
    elif kind == "audio" and cover:
        thumb_path = await media.thumb(cover, path.with_suffix(".thumb.jpg"), square=True)
    return path, kind, meta, thumb_path


async def send(chat_id: int, path: Path, prog, as_document: bool = False, *,
               convert: bool = False, cover: Path | None = None) -> None:
    meta = None
    if not as_document and (convert or path.suffix.lower() in media.VIDEO_EXT | AUDIO_EXT):
        meta = await media.probe(path)
        if convert and meta["video"]:
            path, meta = await media.prepare_video(path, meta, prog.convert)

    size = path.stat().st_size
    kind = classify_media(path, meta)
    duration = int(meta["duration"]) if meta else 0

    thumb_path: Path | None = None
    if kind == "video":
        thumb_path = await media.thumb(path, path.with_suffix(".thumb.jpg"), seek=3 if duration > 6 else 0)
    elif kind == "audio" and cover:
        thumb_path = await media.thumb(cover, path.with_suffix(".thumb.jpg"), square=True)

    async with keep_clean(path):
        if size <= config.BOT_API_MAX_UPLOAD:
            if kind == "video":
                await tg_api.upload_small(
                    "sendVideo", chat_id, "video", path,
                    {"duration": duration, "width": meta["width"], "height": meta["height"], "supports_streaming": True},
                    thumb_path, prog.upload,
                )
            elif kind == "audio":
                await tg_api.upload_small(
                    "sendAudio", chat_id, "audio", path,
                    {"duration": duration, "title": meta["title"] or None, "performer": meta["artist"] or None},
                    thumb_path, prog.upload,
                )
            else:
                await tg_api.upload_small("sendDocument", chat_id, "document", path, {}, None, prog.upload)
            return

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
        await _upload_via_mtproto(spec, prog)


async def send_album(chat_id: int, items: list[tuple[Path, str, dict | None, Path | None]], prog) -> None:
    """Upload 2..10 small (<=47 MiB) compatible items as a single Telegram media group."""
    if len(items) == 1:
        p, _k, _m, cover = items[0]
        await send(chat_id, p, prog, convert=False, cover=cover)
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
    await _upload_via_mtproto(spec, prog)
