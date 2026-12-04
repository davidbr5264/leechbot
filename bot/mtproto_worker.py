"""On-demand Telethon subprocess for parallel MTProto uploads (up to 2 GB), albums, and incoming TG downloads."""
import asyncio
import contextlib
import hashlib
import json
import math
import mimetypes
import os
import signal
import struct
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    InputFile,
    InputFileBig,
    InputMediaUploadedDocument,
)

from . import config, uploader

PARALLEL_THRESHOLD = 16 * config.MiB
PART_SIZE = 512 * 1024  # 512 KiB (max MTProto part size; supports up to 2000 MiB in 4000 parts)


def _attrs(kind: str, meta: dict, filename: str) -> list:
    attrs: list = [DocumentAttributeFilename(file_name=filename)]
    if kind == "video":
        attrs.append(
            DocumentAttributeVideo(
                duration=int(meta.get("duration") or 0),
                w=int(meta.get("width") or 0),
                h=int(meta.get("height") or 0),
                supports_streaming=True,
            )
        )
    elif kind == "audio":
        attrs.append(
            DocumentAttributeAudio(
                duration=int(meta.get("duration") or 0),
                title=meta.get("title") or None,
                performer=meta.get("artist") or None,
            )
        )
    return attrs


async def _parallel_upload(
    client: TelegramClient,
    src: Path | uploader.FileWindow,
    file_name: str,
    file_size: int,
    progress_cb,
) -> InputFile | InputFileBig:
    """Upload a file using concurrent MTProto part workers over the authorized client."""
    if file_size < PARALLEL_THRESHOLD or config.MTPROTO_UPLOAD_WORKERS <= 1:
        return await client.upload_file(src, file_name=file_name, file_size=file_size, progress_callback=progress_cb)

    part_size = PART_SIZE if file_size <= 4000 * PART_SIZE else 1024 * 1024
    total_parts = math.ceil(file_size / part_size)
    is_big = file_size > 10 * 1024 * 1024
    file_id = struct.unpack("<q", os.urandom(8))[0]

    queue: asyncio.Queue[tuple[int, int, int] | None] = asyncio.Queue()
    for idx in range(total_parts):
        offset = idx * part_size
        queue.put_nowait((idx, offset, min(part_size, file_size - offset)))

    workers_count = min(config.MTPROTO_UPLOAD_WORKERS, total_parts)
    for _ in range(workers_count):
        queue.put_nowait(None)

    md5 = hashlib.md5() if not is_big else None
    uploaded = 0
    read_lock = asyncio.Lock()

    own_fh = open(src, "rb") if isinstance(src, Path) else None
    fh = own_fh if own_fh is not None else src

    def _read_slice(offset: int, length: int) -> bytes:
        fh.seek(offset)
        return fh.read(length)

    async def worker() -> None:
        nonlocal uploaded
        while True:
            item = await queue.get()
            if item is None:
                return
            idx, offset, length = item
            async with read_lock:
                chunk = await asyncio.to_thread(_read_slice, offset, length)
                if md5 is not None:
                    md5.update(chunk)
            req = (
                SaveBigFilePartRequest(file_id=file_id, file_part=idx, file_total_parts=total_parts, bytes=chunk)
                if is_big
                else SaveFilePartRequest(file_id=file_id, file_part=idx, bytes=chunk)
            )
            await client(req)
            uploaded += len(chunk)
            progress_cb(min(uploaded, file_size), file_size)

    try:
        tasks = [asyncio.create_task(worker()) for _ in range(workers_count)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    finally:
        if own_fh is not None:
            own_fh.close()

    if is_big:
        return InputFileBig(id=file_id, parts=total_parts, name=file_name)
    return InputFile(id=file_id, parts=total_parts, name=file_name, md5_checksum=md5.hexdigest() if md5 else "")


async def _handle_command(client: TelegramClient, spec: dict) -> None:
    chat_id = int(spec["chat_id"])
    kind = spec["kind"]

    def cb(cur: int, tot: int) -> None:
        print(f"PROG {cur} {tot}", flush=True)

    if kind == "download":
        msg_id = int(spec["message_id"])
        dest = Path(spec["dest"])
        msg = await client.get_messages(chat_id, ids=msg_id)
        if not msg or not msg.media:
            raise RuntimeError("Telegram message or media could not be retrieved.")
        await client.download_media(msg, file=str(dest), progress_callback=cb)
        if not dest.is_file():
            raise RuntimeError("Telegram media download produced no file.")
        return

    if kind == "album":
        entries = spec["items"]
        total_bytes = sum(max(1, Path(e["path"]).stat().st_size) for e in entries)
        completed_bytes = 0
        media_list = []

        for entry in entries:
            p = Path(entry["path"])
            fsize = p.stat().st_size
            ekind = entry["kind"]

            def item_cb(cur: int, _tot: int, base: int = completed_bytes) -> None:
                cb(min(base + cur, total_bytes), total_bytes)

            uploaded_file = await _parallel_upload(client, p, p.name, fsize, item_cb)
            completed_bytes += max(1, fsize)

            thumb_str = entry.get("thumb")
            uploaded_thumb = await client.upload_file(thumb_str) if thumb_str and Path(thumb_str).is_file() else None
            mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            media_list.append(
                InputMediaUploadedDocument(
                    file=uploaded_file,
                    thumb=uploaded_thumb,
                    mime_type=mime,
                    attributes=_attrs(ekind, entry.get("meta") or {}, p.name),
                    nosound_video=False,
                    force_file=(ekind == "document"),
                )
            )
        await client.send_file(chat_id, media_list)
        return

    path = Path(spec["path"])
    meta = spec.get("meta") or {}
    thumb = spec.get("thumb")

    if kind == "split":
        parts = int(spec["parts"])
        part_size = int(spec["part_size"])
        size = path.stat().st_size
        for i in range(parts):
            print(f"PART {i + 1} {parts}", flush=True)
            length = min(part_size, size - i * part_size)
            part_name = f"{path.name}.{i + 1:03d}"
            with uploader.FileWindow(path, i * part_size, length, part_name) as part:
                uploaded = await _parallel_upload(client, part, part_name, length, cb)
                await client.send_file(chat_id, uploaded, force_document=True)
        return

    uploaded = await _parallel_upload(client, path, path.name, path.stat().st_size, cb)
    if kind in ("video", "audio"):
        await client.send_file(
            chat_id,
            uploaded,
            supports_streaming=(kind == "video"),
            attributes=_attrs(kind, meta, path.name),
            thumb=thumb if thumb and Path(thumb).is_file() else None,
        )
    else:
        await client.send_file(chat_id, uploaded, force_document=True)


async def _main() -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    main_task = asyncio.current_task()

    def _on_term() -> None:
        stop_event.set()
        if main_task is not None:
            main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _on_term)

    client = TelegramClient(str(config.SESSION), config.API_ID, config.API_HASH, flood_sleep_threshold=120)
    client.parse_mode = None
    await client.start(bot_token=config.BOT_TOKEN)
    try:
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin)

        while not stop_event.is_set():
            line = await reader.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            spec = json.loads(raw)
            if spec.get("cmd") == "quit":
                break
            try:
                await _handle_command(client, spec)
                print("DONE", flush=True)
            except Exception as e:
                print(f"ERR {type(e).__name__}: {e}", flush=True)
                sys.exit(1)
    except asyncio.CancelledError:
        pass
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


if __name__ == "__main__":
    asyncio.run(_main())
