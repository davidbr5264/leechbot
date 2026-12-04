"""Single-worker job queue with selective cancellation, job-scoped MTProto sessions, and live cancel buttons."""
import asyncio
import contextlib
import itertools
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from . import config, net, system, tg_api, uploader, ytdlp
from .utils import JobError, esc, free_space, human_size, human_time, safe_edit, trim_memory, wipe

log = logging.getLogger("leechbot")


def _bar(pct: float, width: int = 12) -> str:
    filled = int(width * pct / 100)
    return "▰" * filled + "▱" * (width - filled)


def _transfer_text(label: str, current: int, total: int, elapsed: float) -> str:
    speed = current / elapsed if elapsed >= 1 else 0
    if not total:
        spd = f"  ·  <code>{human_size(speed)}/s</code>" if speed else ""
        return f"{label}\n<code>{human_size(current)}</code>{spd}"
    pct = min(current * 100 / total, 100)
    lines = [
        label,
        f"{_bar(pct)}  <b>{pct:.1f}%</b>",
        f"<code>{human_size(current)}</code> / <code>{human_size(total)}</code>",
    ]
    if speed:
        lines.append(f"⚡ <code>{human_size(speed)}/s</code>  ·  ETA <code>{human_time((total - current) / speed)}</code>")
    return "\n".join(lines)


class Progress:
    def __init__(self, msg: tg_api.BotMessage, job_id: int):
        self.msg = msg
        self.job_id = job_id
        self.cancelable = True
        self.prefix = ""
        self.upload_label = "⬆️ <b>Uploading</b>"
        self._stage = None
        self._t0 = self._last = 0.0
        self._prev = 0

    def begin_item(self, prefix: str) -> None:
        self.prefix, self.upload_label, self._stage = prefix, "⬆️ <b>Uploading</b>", None

    def _buttons(self) -> list[list[tuple[str, str]]] | None:
        return [[("✖ Cancel", f"jcancel:{self.job_id}")]] if self.cancelable else None

    async def edit(self, text: str) -> None:
        await safe_edit(self.msg, self.prefix + text, buttons=self._buttons())

    async def _tick(self, stage: str, current: float, total: float, render) -> None:
        now = time.monotonic()
        if stage != self._stage or current < self._prev:
            self._stage, self._t0, self._last = stage, now, 0.0
        self._prev = current
        if now - self._last >= config.PROGRESS_INTERVAL or current == total:
            self._last = now
            await self.edit(render(now - self._t0))

    async def download(self, current: int, total: int) -> None:
        await self._tick("down", current, total, lambda e: _transfer_text("⬇️ <b>Downloading</b>", current, total, e))

    async def upload(self, current: int, total: int) -> None:
        await self._tick(self.upload_label, current, total, lambda e: _transfer_text(self.upload_label, current, total, e))

    async def convert(self, done: float, total: float) -> None:
        pct = min(done * 100 / total, 100) if total else 0
        await self._tick(
            "convert", done, total,
            lambda _: f"🎚 <b>Optimizing for Telegram</b>\n{_bar(pct)}  <b>{pct:.1f}%</b>",
        )


@dataclass
class Job:
    id: int
    kind: str  # "leech" | "ytdl" | "tg_file"
    url: str
    chat_id: int
    msg: tg_api.BotMessage
    name: str | None = None
    as_document: bool = False
    audio: bool = False
    native_audio: bool = False
    batch: bool = False
    playlist: ytdlp.PlaylistInfo | None = None
    tg_msg_id: int = 0
    tg_file_size: int = 0


_pending_jobs: list[Job] = []
_wakeup = asyncio.Event()
active: Job | None = None
_task: asyncio.Task | None = None
_worker: asyncio.Task | None = None
_stopping = False
_ids = itertools.count(1)


def queued_jobs() -> list[Job]:
    return list(_pending_jobs)


def queue_size() -> int:
    return len(_pending_jobs)


def is_full() -> bool:
    return len(_pending_jobs) >= config.MAX_QUEUE


def next_job_id() -> int:
    return next(_ids)


def queue_text() -> str:
    ahead = len(_pending_jobs) + (active is not None)
    return f"⏳ <b>Queued</b> · Position <code>#{ahead + 1}</code>" if ahead else "🚀 <b>Starting…</b>"


def cancel_button(job_id: int) -> list[list[tuple[str, str]]]:
    return [[("✖ Cancel", f"jcancel:{job_id}")]]


def submit(kind: str, url: str, chat_id: int, msg: tg_api.BotMessage, *, job_id: int | None = None, **options) -> Job:
    jid = job_id if job_id is not None else next(_ids)
    job = Job(jid, kind, url, chat_id, msg, **options)
    _pending_jobs.append(job)
    _wakeup.set()
    return job


async def remove_queued(job_id: int) -> bool:
    for i, job in enumerate(_pending_jobs):
        if job.id == job_id:
            _pending_jobs.pop(i)
            await safe_edit(job.msg, "✖ <b>Removed from queue</b>")
            job.msg.delete_after(config.AUTO_DELETE_NOTICE_DELAY)
            return True
    return False


async def cancel_by_id(job_id: int) -> str:
    """Cancel either the active job or a queued job matching job_id. Returns 'active', 'queued', or ''."""
    if active is not None and active.id == job_id and _task is not None and not _task.done():
        _task.cancel()
        return "active"
    if await remove_queued(job_id):
        return "queued"
    return ""


async def cancel(clear_queue: bool) -> tuple[bool, int]:
    dropped = 0
    if clear_queue:
        while _pending_jobs:
            qjob = _pending_jobs.pop(0)
            await safe_edit(qjob.msg, "✖ <b>Cancelled</b>")
            qjob.msg.delete_after(config.AUTO_DELETE_NOTICE_DELAY)
            dropped += 1
    running = _task is not None and not _task.done()
    if running:
        _task.cancel()
    return running, dropped


async def _deliver(job: Job, url: str, dest: Path, prog: Progress, scratch: Path,
                   session: uploader.MtprotoSession) -> bool:
    if job.kind == "tg_file":
        if not job.tg_msg_id:
            raise JobError("Missing Telegram message reference.")
        raw_name = job.name or job.url or "telegram_file"
        dest_file = dest / raw_name
        await prog.edit("⬇️ <b>Fetching from Telegram…</b>")
        await uploader.download_tg_media(job.chat_id, job.tg_msg_id, dest_file, prog, session=session)
        await uploader.send(
            job.chat_id, dest_file, prog, job.as_document,
            convert=not job.as_document, session=session,
        )
        return False
    if job.kind != "ytdl":
        await uploader.send(
            job.chat_id, await net.download(url, dest, job.name, prog.download),
            prog, job.as_document, session=session,
        )
        return False
    path, cover, was_playlist = await ytdlp.download(
        url, dest, prog.download, on_status=prog.edit,
        audio=job.audio, native_audio=job.native_audio, scratch=scratch,
    )
    await uploader.send(job.chat_id, path, prog, job.as_document, convert=True, cover=cover, session=session)
    return was_playlist


async def _flush_batch(job: Job, prog: Progress,
                       batch_items: list[tuple[Path, str, dict | None, Path | None, Path]],
                       session: uploader.MtprotoSession) -> None:
    if not batch_items:
        return
    prog.upload_label = f"⬆️ <b>Uploading Album ({len(batch_items)} items)</b>"
    try:
        await uploader.send_album(
            job.chat_id, [(p, k, m, t) for p, k, m, t, _d in batch_items],
            prog, session=session,
        )
    finally:
        for _p, _k, _m, _t, d in batch_items:
            wipe(d)
        batch_items.clear()
        trim_memory()


async def _process_playlist(job: Job, workdir: Path, prog: Progress, session: uploader.MtprotoSession) -> str:
    info = job.playlist
    assert info is not None
    n = len(info.entries)
    sent, failed, stopped = 0, [], ""
    batch_items: list[tuple[Path, str, dict | None, Path | None, Path]] = []

    for i, (title, url) in enumerate(info.entries, 1):
        prog.begin_item(f"📑 <b>[{i}/{n}]</b> {esc(title[:58])}\n")
        item_dir = workdir / f"{i:03d}"
        item_dir.mkdir(parents=True, exist_ok=True)
        keep_dir = False
        try:
            if job.batch and job.kind == "ytdl":
                path, cover, _ = await ytdlp.download(
                    url, item_dir, prog.download, on_status=prog.edit,
                    audio=job.audio, native_audio=job.native_audio, scratch=workdir / ".scratch",
                )
                prepared_path, kind, meta, thumb = await uploader.prepare_for_send(
                    path, job.as_document, convert=True, cover=cover
                )
                size = prepared_path.stat().st_size
                if size <= config.MAX_FILE_SIZE:
                    if batch_items and ((batch_items[0][1] == "audio") != (kind == "audio") or len(batch_items) >= 10):
                        await _flush_batch(job, prog, batch_items, session)
                    batch_items.append((prepared_path, kind, meta, thumb, item_dir))
                    keep_dir = True
                    if len(batch_items) >= 10:
                        await _flush_batch(job, prog, batch_items, session)
                else:
                    await _flush_batch(job, prog, batch_items, session)
                    await uploader.send(
                        job.chat_id, prepared_path, prog, job.as_document,
                        convert=False, cover=cover, session=session,
                    )
            else:
                await _deliver(job, url, item_dir, prog, workdir / ".scratch", session)
            sent += 1
        except Exception as e:
            if not isinstance(e, JobError):
                log.exception("playlist item %s failed", i)
            failed.append((title, str(e) or type(e).__name__))
            if getattr(e, "fatal", False):
                stopped = f"\n<i>Stopped at item {i} of {n} due to a fatal error.</i>"
                break
        finally:
            if not keep_dir:
                wipe(item_dir)
                wipe(workdir / ".scratch")
                trim_memory()

    await _flush_batch(job, prog, batch_items, session)
    prog.begin_item("")
    if sent == n:
        return ""
    head = esc(info.title[:60])
    if sent:
        badge = "⚠️ <b>Playlist Partially Sent</b>" if failed else "ℹ️ <b>Playlist Complete</b>"
        text = f"{badge}\n<b>{head}</b> — <code>{sent}/{n}</code> delivered"
    else:
        text = f"❌ <b>Playlist Failed</b>\n<b>{head}</b> — nothing could be sent"
    if failed:
        items_str = "\n".join(f"• <b>{esc(t[:45])}:</b> {esc(e.splitlines()[0][:95])}" for t, e in failed[:5])
        text += f"\n\n<b>Failed ({len(failed)}):</b>\n{items_str}"
        if len(failed) > 5:
            text += f"\n<i>…and {len(failed) - 5} more</i>"
    return (text + stopped)[:4000]


async def _process(job: Job) -> None:
    workdir = config.DOWNLOAD_DIR / f"job_{job.id}"
    workdir.mkdir(parents=True, exist_ok=True)
    prog = Progress(job.msg, job.id)
    try:
        async with uploader.MtprotoSession() as session:
            if job.playlist:
                report = await _process_playlist(job, workdir, prog, session)
            else:
                was_playlist = await _deliver(job, job.url, workdir, prog, workdir / ".scratch", session)
                report = "ℹ️ <i>Playlist link detected — only the first item was downloaded.</i>" if was_playlist else ""
        prog.cancelable = False
        if report:
            await prog.edit(report)
            job.msg.delete_after(config.AUTO_DELETE_STATUS_DELAY)
        else:
            await job.msg.delete()
    except asyncio.CancelledError:
        prog.cancelable = False
        await prog.edit("♻️ <b>Bot Restarting</b>\n<i>Please send your link again in a moment.</i>" if _stopping else "✖ <b>Cancelled</b>")
        job.msg.delete_after(config.AUTO_DELETE_NOTICE_DELAY)
    except JobError as e:
        prog.cancelable = False
        msg_str = str(e)
        await prog.edit(f"❌ {msg_str}" if msg_str.startswith("<b>") else f"❌ <b>Error</b>\n{esc(msg_str)}")
        job.msg.delete_after(config.AUTO_DELETE_ERROR_DELAY)
    except MemoryError:
        prog.cancelable = False
        await prog.edit(f"❌ {system.OOM_MESSAGE}")
        job.msg.delete_after(config.AUTO_DELETE_ERROR_DELAY)
    except Exception as e:
        prog.cancelable = False
        log.exception("job %s failed", job.id)
        await prog.edit(f"❌ <b>{esc(type(e).__name__)}</b>\n<code>{esc(str(e)[:300])}</code>")
        job.msg.delete_after(config.AUTO_DELETE_ERROR_DELAY)
    finally:
        wipe(workdir)


async def _run_worker() -> None:
    global active, _task
    while True:
        while not _pending_jobs:
            _wakeup.clear()
            await _wakeup.wait()
        job = _pending_jobs.pop(0)
        active = job
        with contextlib.suppress(OSError):
            config.STATE_FILE.write_text(json.dumps({"url": job.url}))
        _task = asyncio.create_task(_process(job))
        try:
            await _task
        except Exception:
            log.exception("worker error")
        finally:
            active = _task = None
            config.STATE_FILE.unlink(missing_ok=True)
            trim_memory()


def start() -> None:
    global _worker
    _worker = asyncio.create_task(_run_worker())


async def stop() -> None:
    global _stopping
    _stopping = True
    if _task is not None:
        _task.cancel()
        await asyncio.wait({_task}, timeout=6)
    if _worker is not None:
        _worker.cancel()


async def notify_interrupted() -> None:
    try:
        url = json.loads(config.STATE_FILE.read_text()).get("url", "?")
    except (OSError, ValueError, AttributeError):
        return
    config.STATE_FILE.unlink(missing_ok=True)
    try:
        await tg_api.send_message(
            config.OWNER_ID,
            "♻️ <b>Service Restarted</b>\n"
            f"Interrupted task: <code>{esc(str(url)[:180])}</code>\n"
            "<i>Send the link again if needed, or check /status for memory health.</i>",
            delete_after=config.AUTO_DELETE_STATUS_DELAY,
        )
    except Exception:
        log.warning("couldn't notify the owner about the interrupted job", exc_info=True)


def sweep_orphans(*, include_active: bool = False) -> int:
    """Remove orphaned temp directories/files (skipping the currently running job unless include_active=True)."""
    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    active_name = f"job_{active.id}" if (active is not None and not include_active) else None
    removed = 0
    for pattern in ("job_*", "cookies_upload_*", "*.cookies"):
        for p in config.DOWNLOAD_DIR.glob(pattern):
            if active_name and p.name == active_name:
                continue
            wipe(p)
            removed += 1
    return removed


def clean_caches() -> dict[str, int]:
    """Sweep orphaned temp files, clear yt-dlp/user cache dirs, and trim Python/glibc heap."""
    removed = sweep_orphans()
    for cache_dir in (Path.home() / ".cache" / "yt-dlp", config.BASE_DIR / ".cache"):
        if cache_dir.exists():
            wipe(cache_dir)
            removed += 1
    trim_memory()
    return {"removed": removed}
