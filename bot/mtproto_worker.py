"""On-demand Telethon subprocess for uploads >47 MiB (up to 2 GB) and multi-item albums. Exits immediately after upload."""
import asyncio
import json
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo

from . import config, uploader


def _attrs(kind: str, meta: dict) -> list:
    if kind == "video":
        return [
            DocumentAttributeVideo(
                duration=int(meta.get("duration") or 0),
                w=int(meta.get("width") or 0),
                h=int(meta.get("height") or 0),
                supports_streaming=True,
            )
        ]
    if kind == "audio":
        return [
            DocumentAttributeAudio(
                duration=int(meta.get("duration") or 0),
                title=meta.get("title") or None,
                performer=meta.get("artist") or None,
            )
        ]
    return []


async def _run(spec: dict) -> None:
    chat_id = int(spec["chat_id"])
    kind = spec["kind"]

    client = TelegramClient(str(config.SESSION), config.API_ID, config.API_HASH, flood_sleep_threshold=120)
    client.parse_mode = None
    await client.start(bot_token=config.BOT_TOKEN)
    try:
        def cb(cur: int, tot: int) -> None:
            print(f"PROG {cur} {tot}", flush=True)

        if kind == "album":
            entries = spec["items"]
            files = [e["path"] for e in entries]
            attrs = [_attrs(e["kind"], e.get("meta") or {}) for e in entries]
            thumbs = [e.get("thumb") for e in entries]
            all_docs = all(e["kind"] == "document" for e in entries)
            await client.send_file(
                chat_id,
                files,
                force_document=all_docs,
                supports_streaming=any(e["kind"] == "video" for e in entries),
                attributes=attrs,
                thumb=thumbs if any(thumbs) else None,
                progress_callback=cb,
            )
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
                with uploader.FileWindow(path, i * part_size, length, f"{path.name}.{i + 1:03d}") as part:
                    await client.send_file(chat_id, part, force_document=True, file_size=length, progress_callback=cb)
        elif kind in ("video", "audio"):
            await client.send_file(
                chat_id,
                str(path),
                supports_streaming=(kind == "video"),
                attributes=_attrs(kind, meta),
                thumb=thumb,
                progress_callback=cb,
            )
        else:
            await client.send_file(chat_id, str(path), force_document=True, progress_callback=cb)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(_run(json.loads(sys.stdin.read())))
