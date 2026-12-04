"""Lightweight stdlib Bot API long-polling daemon (~15 MB idle RAM; Telethon spawns on-demand for uploads)."""
import asyncio
import contextlib
import json
import logging
import re
import secrets
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import config, jobs, net, system, tg_api, ytdlp
from .utils import JobError, atomic_write, esc, free_space, human_size, human_time, safe_edit, safe_filename

log = logging.getLogger("leechbot")

HELP = (
    "⚡ <b>LeechBot</b>\n"
    "<i>Send any link or forward a file to mirror it straight to Telegram.</i>\n\n"
    "<b>Supported Inputs</b>\n"
    "• <b>Direct URLs</b> — fetched and uploaded at full speed\n"
    f"• <b>Video Sites</b> — H.264/AAC MP4 (up to <code>{config.YTDL_MAX_HEIGHT}p</code>), MP3, or native M4A/Opus\n"
    "• <b>Playlists</b> — full playlists or custom ranges (e.g. <code>1-25</code>, <code>51-100</code>)\n"
    f"• <b>Telegram Media</b> — forward/send files (up to <code>{human_size(config.MAX_FILE_SIZE)}</code>) to convert or rename\n\n"
    "<b>Inline Modifiers</b>\n"
    "<code>link | custom_name.ext [1-25] [doc] [video|audio|native] [batch]</code>\n\n"
    "<b>Commands</b>\n"
    "• /mode — default action for video links (<i>ask / video / audio / native</i>)\n"
    "• /batch — toggle album grouping (up to 10 items) for playlists\n"
    "• /leech <code>&lt;url&gt;</code> — force direct HTTP download\n"
    "• /ytdl <code>&lt;url&gt;</code> — force yt-dlp extraction\n"
    "• /cookies — manage YouTube <code>cookies.txt</code>\n"
    "• /queue — inspect or remove queued jobs\n"
    "• /status — live queue, memory &amp; disk telemetry\n"
    "• /clean — purge orphaned temp files, yt-dlp cache &amp; trim RAM\n"
    "• /cancel <code>[all]</code> — stop active job (or clear entire queue)"
)

_background: set[asyncio.Task] = set()
_classify_sem = asyncio.Semaphore(3)


def bg(coro) -> None:
    t = asyncio.create_task(coro)
    _background.add(t)

    def done(task: asyncio.Task) -> None:
        _background.discard(task)
        if not task.cancelled() and task.exception():
            log.error("background task failed", exc_info=task.exception())

    t.add_done_callback(done)


MODES = ("ask", "video", "audio", "native")
MODE_TEXT = {
    "ask": "❓ <b>Ask</b> — prompt with Video / Audio buttons on every link",
    "video": f"🎬 <b>Video</b> — auto-download best MP4 up to <code>{config.YTDL_MAX_HEIGHT}p</code>",
    "audio": "🎵 <b>Audio (MP3)</b> — auto-extract &amp; encode MP3 (up to 320 kbps)",
    "native": "🎧 <b>Audio (Native)</b> — auto-remux original M4A / Opus stream",
}
MODE_LABEL = {"ask": "❓ Ask", "video": "🎬 Video", "audio": "🎵 MP3", "native": "🎧 Native"}


def _load_prefs() -> dict:
    try:
        data = json.loads(config.PREFS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_prefs(updates: dict) -> None:
    prefs = _load_prefs()
    prefs.update(updates)
    atomic_write(config.PREFS_FILE, json.dumps(prefs))


def get_mode() -> str:
    mode = _load_prefs().get("mode")
    return mode if mode in MODES else MODES[0]


def get_batch() -> bool:
    return bool(_load_prefs().get("batch", False))


def _mode_message() -> tuple[str, list[list[tuple[str, str]]]]:
    mode = get_mode()
    batch = get_batch()
    batch_badge = "<b>ON</b> (up to 10/album)" if batch else "<b>OFF</b> (one by one)"
    text = (
        "⚙️ <b>Media Preferences</b>\n\n"
        f"• <b>Default Action:</b> {MODE_TEXT[mode]}\n"
        f"• <b>Album Batching:</b> {batch_badge}\n\n"
        "<i>Direct file URLs always download untouched.</i>"
    )
    rows = [[(f"{MODE_LABEL[m]}", f"mode:{m}") for m in MODES if m != mode]]
    rows.append([(f"{'Disable' if batch else 'Enable'} Album Batching", f"batch:{int(not batch)}")])
    return text, rows


COOKIES_MAX_BYTES = 1_000_000
_LOGIN_COOKIES = {"SID", "__Secure-1PSID", "__Secure-3PSID", "SAPISID", "LOGIN_INFO"}


def parse_cookies(raw: bytes) -> tuple[str, int, int, bool]:
    if len(raw) > COOKIES_MAX_BYTES:
        raise JobError("Cookies file exceeds the 1 MB limit.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise JobError("Invalid file encoding — expected a UTF-8 cookies.txt file.") from None
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines or not re.match(r"^#( Netscape)? HTTP Cookie File", lines[0]):
        raise JobError("Not a Netscape-format cookies file (missing '# Netscape HTTP Cookie File' header).")
    total = google = 0
    logged_in = False
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            raise JobError(f"Line {n} is malformed (expected 7 tab-separated columns, got {len(parts)}).")
        total += 1
        if parts[0].removeprefix("#HttpOnly_").lstrip(".").lower().endswith(("youtube.com", "google.com")):
            google += 1
            logged_in = logged_in or parts[5] in _LOGIN_COOKIES
    if not total:
        raise JobError("File contains a valid header but zero cookie entries.")
    return "\n".join(lines).rstrip("\n") + "\n", total, google, logged_in


COOKIE_HELP = (
    "<b>How to Update Cookies</b>\n"
    "1. Sign in to YouTube inside a private/incognito window.\n"
    "2. Navigate to <code>https://www.youtube.com/robots.txt</code> in that tab.\n"
    "3. Export <code>youtube.com</code> cookies (Netscape format), close the window, and send the file here with caption <code>/cookies</code>.\n\n"
    "• Use <code>/cookies clear</code> to remove stored cookies."
)


async def cmd_cookies(msg: dict, text: str) -> None:
    chat_id = msg["chat"]["id"]
    if text.partition(" ")[2].strip().lower() == "clear":
        config.COOKIES_FILE.unlink(missing_ok=True)
        await tg_api.send_message(
            chat_id,
            "🗑 <b>Cookies Removed</b>\n<i>Stored session cookies have been deleted.</i>",
            delete_after=config.AUTO_DELETE_NOTICE_DELAY,
        )
        return
    reply = msg.get("reply_to_message") or {}
    doc = msg.get("document") or reply.get("document")
    if not doc:
        f = config.COOKIES_FILE
        status = (
            f"🍪 <b>Cookies Active</b> · updated <code>{human_time(time.time() - f.stat().st_mtime)}</code> ago"
            if f.is_file()
            else "🍪 <b>No Cookies Installed</b>"
        )
        await tg_api.send_message(chat_id, f"{status}\n\n{COOKIE_HELP}", delete_after=config.AUTO_DELETE_INFO_DELAY)
        return
    if jobs.active and jobs.active.kind == "ytdl":
        await tg_api.send_message(
            chat_id,
            "⏳ <b>Busy</b>\n<i>A yt-dlp job is currently running. Send the cookies again once it finishes.</i>",
            delete_after=config.AUTO_DELETE_ERROR_DELAY,
        )
        return
    if (doc.get("file_size") or 0) > COOKIES_MAX_BYTES:
        await tg_api.send_message(
            chat_id,
            "❌ <b>File Too Large</b>\nCookies file must be under <code>1 MB</code>.",
            delete_after=config.AUTO_DELETE_ERROR_DELAY,
        )
        return

    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.DOWNLOAD_DIR / f"cookies_upload_{secrets.token_hex(4)}"
    try:
        await tg_api.download_bot_file(doc["file_id"], tmp, COOKIES_MAX_BYTES)
        parsed, total, google, logged_in = parse_cookies(tmp.read_bytes())
    except JobError as e:
        await tg_api.send_message(
            chat_id,
            f"❌ <b>Invalid Cookies</b>\n{esc(e)}",
            delete_after=config.AUTO_DELETE_ERROR_DELAY,
        )
        return
    finally:
        tmp.unlink(missing_ok=True)

    atomic_write(config.COOKIES_FILE, parsed, 0o600)
    session_note = (
        "✔ <i>Authenticated YouTube session detected.</i>"
        if logged_in
        else "⚠️ <i>No login tokens found — YouTube may still prompt to sign in.</i>"
    )
    summary = (
        "✅ <b>Cookies Installed</b>\n"
        f"• Loaded <code>{total}</code> cookies (<code>{google}</code> YouTube/Google)\n"
        f"{session_note}"
    )
    await tg_api.send_message(chat_id, summary, delete_after=config.AUTO_DELETE_NOTICE_DELAY)
    if reply.get("document") and "message_id" in reply:
        await tg_api.delete_message(chat_id, reply["message_id"])


@dataclass
class Pending:
    url: str
    msg: tg_api.BotMessage
    name: str | None
    as_document: bool
    batch: bool
    created: float
    info: ytdlp.PlaylistInfo | None = None
    audio: bool | None = None
    native_audio: bool = False


PENDING_TTL = 10 * 60
pending: dict[str, Pending] = {}


async def _expire_pending(token: str) -> None:
    await asyncio.sleep(PENDING_TTL)
    item = pending.pop(token, None)
    if item is not None:
        await item.msg.delete()


def _rows(p: Pending) -> list[list[tuple[str, str]]]:
    kinds = [k for k in "va" if p.audio is None or (k == "a") == p.audio]
    emoji = {"v": "🎬", "a": "🎵"}
    if p.info is None:
        return [[("s" + k, f"{emoji[k]} {'Video' if k == 'v' else 'Audio'}") for k in kinds]]
    count = str(len(p.info.entries))
    scopes = [("p", f"Playlist ({count})")] + ([("s", "Single Video")] if p.info.mixed else [])
    return [[(scope + k, f"{emoji[k]} {text}") for k in kinds] for scope, text in scopes]


def _question_text(p: Pending) -> str:
    if p.info is None:
        return (
            "🎬 <b>Select Format</b>\n"
            f"<code>{esc(p.url[:110])}</code>"
        )
    info, n = p.info, len(p.info.entries)
    if info.slice_label:
        size = f"<code>{n}</code> selected (range <code>{esc(info.slice_label)}</code> of <code>{info.total}</code>)"
    else:
        size = f"<code>{n}</code> videos"
    delivery = "grouped into albums of up to 10" if p.batch else "individually"
    lines = [
        f"📑 <b>{esc(info.title[:80])}</b>",
        f"• <b>Items:</b> {size}",
        f"• <b>Delivery:</b> {delivery}",
    ]
    if info.mixed:
        lines.append("• <i>Link also references a single video.</i>")
    return "\n".join(lines)


async def _queue_ytdl(status: tg_api.BotMessage, url: str, chat_id: int, name, as_document: bool,
                      audio: bool, native_audio: bool = False, batch: bool = False, playlist=None) -> None:
    if audio:
        kind = "🎧 <b>Audio</b> · <i>Native M4A/Opus</i>" if native_audio else "🎵 <b>Audio</b> · <i>MP3 up to 320 kbps</i>"
    else:
        kind = f"🎬 <b>Video</b> · <i>MP4 up to {config.YTDL_MAX_HEIGHT}p</i>"
    head = (
        f"📑 <b>{esc(playlist.title[:58])}</b> (<code>{len(playlist.entries)}</code> items)\n{kind}\n"
        if playlist
        else f"{kind}\n"
    )
    jid = jobs.next_job_id()
    await safe_edit(status, head + jobs.queue_text(), buttons=jobs.cancel_button(jid))
    jobs.submit(
        "ytdl", url, chat_id, status, job_id=jid, name=name, as_document=as_document,
        audio=audio, native_audio=native_audio, batch=batch, playlist=playlist,
    )


def _queue_full_text() -> str:
    return f"🚦 <b>Queue Full</b>\nMaximum <code>{config.MAX_QUEUE}</code> jobs waiting. Please try again shortly."


async def handle_url(chat_id: int, url: str, name: str | None = None, force: str | None = None,
                     as_document: bool = False, audio: bool | None = None,
                     native_audio: bool = False, batch: bool | None = None,
                     slice_spec: str | None = None) -> None:
    if jobs.is_full():
        await tg_api.send_message(chat_id, _queue_full_text(), delete_after=config.AUTO_DELETE_ERROR_DELAY)
        return
    status = await tg_api.send_message(chat_id, "🔎 <b>Inspecting link…</b>")
    try:
        async with _classify_sem:
            kind, head = (force, None) if force else await net.classify(url)
            if kind == "direct":
                label = ""
                if head and (head.filename or head.size):
                    fname = esc(name or head.filename or "file")
                    fsize = f"  ·  <code>{human_size(head.size)}</code>" if head.size else ""
                    label = f"📎 <b>{fname}</b>{fsize}\n"
                jid = jobs.next_job_id()
                await safe_edit(status, label + jobs.queue_text(), buttons=jobs.cancel_button(jid))
                jobs.submit("leech", url, chat_id, status, job_id=jid, name=name, as_document=as_document)
                return

            info = await ytdlp.probe_playlist(url) if ytdlp.may_be_playlist(url) else None
            if info is not None and slice_spec:
                info = ytdlp.apply_playlist_slice(info, slice_spec)

        mode = get_mode()
        use_batch = get_batch() if batch is None else batch
        if audio is None and mode != "ask":
            audio = mode in ("audio", "native")
            if mode == "native":
                native_audio = True
        if info is None and audio is not None:
            await _queue_ytdl(status, url, chat_id, name, as_document, audio, native_audio, use_batch)
            return
        now = time.time()
        while pending and (len(pending) >= 20 or now - pending[next(iter(pending))].created > PENDING_TTL):
            oldest = pending.pop(next(iter(pending)))
            await oldest.msg.delete()
        token = secrets.token_hex(4)
        item = pending[token] = Pending(url, status, name, as_document, use_batch, now, info, audio, native_audio)
        keys = [[(label, f"pick:{token}:{code}") for code, label in row]
                for row in _rows(item) + [[("x", "✖ Cancel")]]]
        await safe_edit(status, _question_text(item), buttons=keys)
        bg(_expire_pending(token))
    except JobError as e:
        await safe_edit(status, f"❌ <b>Error</b>\n{esc(e)}")
        status.delete_after(config.AUTO_DELETE_ERROR_DELAY)
    except Exception as e:
        log.exception("handle_url failed")
        await safe_edit(status, f"❌ <b>{esc(type(e).__name__)}</b>\n<code>{esc(str(e)[:200])}</code>")
        status.delete_after(config.AUTO_DELETE_ERROR_DELAY)


def _cb_target(cq: dict) -> tuple[str, int, int]:
    msg_data = cq.get("message") or {}
    return cq["id"], (msg_data.get("chat") or {}).get("id", config.OWNER_ID), msg_data.get("message_id", 0)


async def cb_pick(cq: dict) -> None:
    cq_id, chat_id, msg_id = _cb_target(cq)
    _, token, choice = cq["data"].split(":", 2)
    item = pending.get(token)
    if item is None or time.time() - item.created > PENDING_TTL:
        pending.pop(token, None)
        await tg_api.answer_callback(cq_id, "Selection expired — send the link again.", alert=True)
        if msg_id:
            expired_msg = tg_api.BotMessage(chat_id, msg_id)
            await safe_edit(expired_msg, "⌛ <b>Selection Expired</b>\n<i>Please send the link again.</i>")
            expired_msg.delete_after(config.AUTO_DELETE_NOTICE_DELAY)
        return
    if choice == "x":
        del pending[token]
        await tg_api.answer_callback(cq_id, "Cancelled")
        await item.msg.delete()
        return
    if choice not in {code for row in _rows(item) for code, _ in row}:
        await tg_api.answer_callback(cq_id)
        return
    if jobs.is_full():
        await tg_api.answer_callback(cq_id, f"Queue is full ({config.MAX_QUEUE} waiting).", alert=True)
        return
    del pending[token]
    scope, kind = choice
    await tg_api.answer_callback(cq_id, "Audio queued" if kind == "a" else "Video queued")
    await _queue_ytdl(
        item.msg, item.url, chat_id, item.name, item.as_document,
        kind == "a", item.native_audio, item.batch, item.info if scope == "p" else None,
    )


def _parse_inline_flags(tokens: list[str]) -> tuple[bool, bool | None, bool, bool | None]:
    flags = {t.lower() for t in tokens}
    as_doc = "doc" in flags
    native = "native" in flags
    audio = True if ("audio" in flags or native) else False if "video" in flags else None
    batch = True if "batch" in flags else False if "nobatch" in flags else None
    return as_doc, audio, native, batch


async def cmd_text(msg: dict, text: str) -> None:
    chat_id = msg["chat"]["id"]
    raw_entities = msg.get("entities") or msg.get("caption_entities") or []
    entity_urls = [e["url"] for e in raw_entities if e.get("type") == "text_link" and e.get("url")]
    items = net.extract_urls(text, entity_urls)
    if not items:
        await tg_api.send_message(
            chat_id,
            "👋 <b>Send a Link to Get Started</b>\n"
            f"Paste a direct download URL, a video/playlist link, or forward a file (up to {human_size(config.MAX_FILE_SIZE)}).\n"
            "<i>Type /help to see all options and commands.</i>",
            delete_after=config.AUTO_DELETE_NOTICE_DELAY,
        )
        return

    async def run() -> None:
        for url, name, flag_tokens, slice_spec in items:
            as_doc, audio, native, batch = _parse_inline_flags(flag_tokens)
            await handle_url(
                chat_id, url, name, as_document=as_doc, audio=audio,
                native_audio=native, batch=batch, slice_spec=slice_spec,
            )

    bg(run())


async def handle_tg_media(msg: dict, caption: str = "") -> None:
    chat_id = msg["chat"]["id"]
    media_obj = msg.get("video") or msg.get("document") or msg.get("audio")
    if not media_obj:
        return
    if jobs.is_full():
        await tg_api.send_message(chat_id, _queue_full_text(), delete_after=config.AUTO_DELETE_ERROR_DELAY)
        return
    size = int(media_obj.get("file_size") or 0)
    if size > config.MAX_DOWNLOAD:
        await tg_api.send_message(
            chat_id,
            "❌ <b>File Exceeds Size Limit</b>\n"
            f"Maximum download size is <code>{human_size(config.MAX_DOWNLOAD)}</code> (this file is <code>{human_size(size)}</code>).",
            delete_after=config.AUTO_DELETE_ERROR_DELAY,
        )
        return
    orig_name = media_obj.get("file_name") or ("video.mp4" if msg.get("video") else "audio.mp3" if msg.get("audio") else "file")
    tokens = caption.strip().split()
    as_doc = any(t.lower() == "doc" for t in tokens)
    name_parts = [t for t in tokens if t.lower() != "doc"]
    custom_name = safe_filename(" ".join(name_parts)) if name_parts else safe_filename(orig_name)
    if not Path(custom_name).suffix and Path(orig_name).suffix:
        custom_name += Path(orig_name).suffix

    jid = jobs.next_job_id()
    status = await tg_api.send_message(
        chat_id,
        f"📎 <b>{esc(custom_name)}</b>\n{jobs.queue_text()}",
        buttons=jobs.cancel_button(jid),
    )
    jobs.submit(
        "tg_file", custom_name, chat_id, status,
        job_id=jid, name=custom_name, as_document=as_doc,
        tg_msg_id=int(msg.get("message_id") or 0), tg_file_size=size,
    )


async def _forced(msg: dict, text: str, force: str) -> None:
    chat_id = msg["chat"]["id"]
    left, _, right = text.partition(" ")[2].partition("|")
    tokens = left.split()
    if not tokens:
        await tg_api.send_message(chat_id, HELP, delete_after=config.AUTO_DELETE_INFO_DELAY)
        return
    right_tokens = right.split()
    as_doc, audio, native, batch = _parse_inline_flags(tokens[1:] + right_tokens)
    slice_spec = next((t for t in (tokens[1:] + right_tokens) if ytdlp.is_slice_spec(t)), None)
    name_words = [t for t in right_tokens if t.lower() not in net.INLINE_FLAGS and t != slice_spec]
    name = " ".join(name_words).strip() or None
    bg(handle_url(
        chat_id, tokens[0], name if force == "direct" else None,
        force=force, as_document=as_doc, audio=audio, native_audio=native, batch=batch, slice_spec=slice_spec,
    ))


async def cmd_mode(msg: dict, text: str) -> None:
    chat_id = msg["chat"]["id"]
    words = text.lower().split()[1:]
    if words and words[0] not in MODES:
        await tg_api.send_message(
            chat_id,
            "⚙️ <b>Invalid Mode</b>\nUse <code>/mode</code> or pass one of: <code>ask</code>, <code>video</code>, <code>audio</code>, <code>native</code>.",
            delete_after=config.AUTO_DELETE_ERROR_DELAY,
        )
        return
    if words:
        _save_prefs({"mode": words[0]})
    body, keyboard = _mode_message()
    await tg_api.send_message(chat_id, body, buttons=keyboard, delete_after=config.AUTO_DELETE_INFO_DELAY)


async def cmd_batch(msg: dict, _text: str) -> None:
    chat_id = msg["chat"]["id"]
    new_val = not get_batch()
    _save_prefs({"batch": new_val})
    state = "<b>ON</b> — up to 10 items grouped per album" if new_val else "<b>OFF</b> — items delivered individually"
    await tg_api.send_message(
        chat_id,
        f"📚 <b>Playlist Album Batching</b>\nStatus: {state}",
        delete_after=config.AUTO_DELETE_NOTICE_DELAY,
    )


async def cb_mode(cq: dict) -> None:
    cq_id, chat_id, msg_id = _cb_target(cq)
    data = cq["data"]
    if data.startswith("mode:"):
        wanted = data.partition(":")[2]
        if wanted in MODES:
            _save_prefs({"mode": wanted})
        toast = f"Mode: {get_mode()}"
    else:
        wanted = data.partition(":")[2] == "1"
        _save_prefs({"batch": wanted})
        toast = f"Batching: {'ON' if wanted else 'OFF'}"
    body, keyboard = _mode_message()
    if msg_id:
        await safe_edit(tg_api.BotMessage(chat_id, msg_id), body, buttons=keyboard)
    await tg_api.answer_callback(cq_id, toast)


def _queue_view() -> tuple[str, list[list[tuple[str, str]]] | None]:
    act = jobs.active
    queued = jobs.queued_jobs()
    if not act and not queued:
        return "📭 <b>Queue Empty</b>\n<i>No active or pending transfers.</i>", None
    lines = ["📋 <b>Transfer Queue</b>\n"]
    if act:
        lines.append(f"▶️ <b>Active #{act.id}</b> (<code>{esc(act.kind)}</code>)\n<code>{esc(act.url[:55])}</code>")
    buttons: list[list[tuple[str, str]]] = []
    if queued:
        if act:
            lines.append("")
        lines.append(f"<b>Waiting ({len(queued)}):</b>")
        for idx, j in enumerate(queued, 1):
            lines.append(f"<code>{idx}.</code> <b>#{j.id}</b> (<code>{esc(j.kind)}</code>) — <code>{esc(j.url[:46])}</code>")
            buttons.append([(f"✖ Remove #{j.id}", f"qdel:{j.id}")])
        buttons.append([("🗑 Clear All Waiting", "qdel:all")])
    return "\n".join(lines), buttons or None


async def cmd_queue(msg: dict, _text: str) -> None:
    body, buttons = _queue_view()
    delay = config.AUTO_DELETE_INFO_DELAY if (jobs.active or jobs.queued_jobs()) else config.AUTO_DELETE_NOTICE_DELAY
    await tg_api.send_message(msg["chat"]["id"], body, buttons=buttons, delete_after=delay)


async def cb_queue(cq: dict) -> None:
    cq_id, chat_id, msg_id = _cb_target(cq)
    target = cq["data"].partition(":")[2]
    if target == "all":
        _, dropped = await jobs.cancel(clear_queue=True)
        await tg_api.answer_callback(cq_id, f"Cleared {dropped} waiting job(s)")
    elif target.isdigit():
        ok = await jobs.remove_queued(int(target))
        await tg_api.answer_callback(cq_id, "Removed from queue" if ok else "Already started or finished")
    body, buttons = _queue_view()
    if msg_id:
        qmsg = tg_api.BotMessage(chat_id, msg_id)
        await safe_edit(qmsg, body, buttons=buttons)
        if not jobs.active and not jobs.queued_jobs():
            qmsg.delete_after(config.AUTO_DELETE_NOTICE_DELAY)


async def cmd_cancel(msg: dict, text: str) -> None:
    chat_id = msg["chat"]["id"]
    running, dropped = await jobs.cancel("all" in text.lower().split()[1:])
    what = [*(["active job"] if running else []), *([f"<code>{dropped}</code> queued job(s)"] if dropped else [])]
    if what:
        await tg_api.send_message(
            chat_id,
            f"🛑 <b>Cancelled</b>\nStopped {' and '.join(what)}.",
            delete_after=config.AUTO_DELETE_NOTICE_DELAY,
        )
    else:
        await tg_api.send_message(
            chat_id,
            "💤 <b>Nothing to Cancel</b>\n<i>No active or queued jobs right now.</i>",
            delete_after=config.AUTO_DELETE_NOTICE_DELAY,
        )


async def cmd_status(msg: dict, _text: str) -> None:
    chat_id = msg["chat"]["id"]
    job = jobs.active
    active_str = f"<code>{esc(job.kind)}</code> — <code>{esc(job.url[:52])}</code>" if job else "<i>idle</i>"
    batch_str = "on" if get_batch() else "off"
    tmpfs_warn = (
        "⚠️ <i>DOWNLOAD_DIR is RAM-backed (tmpfs) — downloads consume memory.</i>\n"
        if system.ram_backed(config.DOWNLOAD_DIR)
        else ""
    )
    await tg_api.send_message(
        chat_id,
        "📊 <b>System &amp; Worker Status</b>\n"
        f"• <b>Active:</b> {active_str}\n"
        f"• <b>Queued:</b> <code>{jobs.queue_size()}</code> / <code>{config.MAX_QUEUE}</code>\n"
        f"• <b>Mode:</b> <code>{get_mode()}</code> (batch: <code>{batch_str}</code>)\n"
        f"• <b>Disk Free:</b> <code>{human_size(free_space(config.DOWNLOAD_DIR))}</code>\n"
        f"{tmpfs_warn}\n"
        f"{system.render()}",
        delete_after=config.AUTO_DELETE_STATUS_DELAY,
    )


async def cmd_clean(msg: dict, _text: str) -> None:
    chat_id = msg["chat"]["id"]
    before_ram = system.headroom()
    before_disk = free_space(config.DOWNLOAD_DIR)
    res = jobs.clean_caches()
    after_ram = system.headroom()
    after_disk = free_space(config.DOWNLOAD_DIR)
    ram_delta = max(0, after_ram - before_ram)
    disk_delta = max(0, after_disk - before_disk)
    note = "<i>Active transfer untouched.</i>" if jobs.active else "<i>All temp &amp; cache state cleared.</i>"
    await tg_api.send_message(
        chat_id,
        "🧹 <b>Cache &amp; Memory Cleaned</b>\n"
        f"• <b>Entries Purged:</b> <code>{res['removed']}</code>\n"
        f"• <b>Free RAM:</b> <code>{human_size(after_ram)}</code> (+<code>{human_size(ram_delta)}</code>)\n"
        f"• <b>Free Disk:</b> <code>{human_size(after_disk)}</code> (+<code>{human_size(disk_delta)}</code>)\n"
        f"{note}",
        delete_after=config.AUTO_DELETE_NOTICE_DELAY,
    )


async def _send_help(msg: dict, _text: str) -> None:
    await tg_api.send_message(msg["chat"]["id"], HELP, delete_after=config.AUTO_DELETE_INFO_DELAY)


COMMANDS = {
    "start": _send_help,
    "help": _send_help,
    "cookies": cmd_cookies,
    "leech": lambda m, t: _forced(m, t, "direct"),
    "ytdl": lambda m, t: _forced(m, t, "ytdl"),
    "mode": cmd_mode,
    "batch": cmd_batch,
    "queue": cmd_queue,
    "cancel": cmd_cancel,
    "status": cmd_status,
    "clean": cmd_clean,
}
_COMMAND = re.compile(r"/(\w+)(?:@\w+)?(?:\s|$)")


async def on_message(msg: dict) -> None:
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    if chat.get("type") != "private" or sender.get("id") != config.OWNER_ID:
        return
    chat_id = chat["id"]
    msg_id = msg.get("message_id")
    text = msg.get("text") or msg.get("caption") or ""
    has_media = bool(msg.get("document") or msg.get("video") or msg.get("audio"))
    keep_source_msg = False
    try:
        m = _COMMAND.match(text)
        handler = COMMANDS.get(m.group(1).lower()) if m else None
        if handler:
            await handler(msg, text)
        elif has_media:
            keep_source_msg = True
            await handle_tg_media(msg, text)
        elif text and not msg.get("photo"):
            await cmd_text(msg, text)
    finally:
        if msg_id and not keep_source_msg:
            await tg_api.delete_message(chat_id, msg_id)


async def cb_job_cancel(cq: dict) -> None:
    cq_id, _chat_id, _msg_id = _cb_target(cq)
    target = cq["data"].partition(":")[2]
    if not target.isdigit():
        await tg_api.answer_callback(cq_id)
        return
    outcome = await jobs.cancel_by_id(int(target))
    if outcome == "active":
        await tg_api.answer_callback(cq_id, "Cancelling job…")
    elif outcome == "queued":
        await tg_api.answer_callback(cq_id, "Removed from queue")
    else:
        await tg_api.answer_callback(cq_id, "Job already finished")


async def on_callback(cq: dict) -> None:
    if (cq.get("from") or {}).get("id") != config.OWNER_ID:
        return
    data = cq.get("data") or ""
    if data.startswith("pick:"):
        await cb_pick(cq)
    elif data.startswith(("mode:", "batch:")):
        await cb_mode(cq)
    elif data.startswith("qdel:"):
        await cb_queue(cq)
    elif data.startswith("jcancel:"):
        await cb_job_cancel(cq)


async def _poll_loop(stop: asyncio.Event) -> None:
    offset = 0
    while not stop.is_set():
        try:
            updates = await tg_api.call(
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                timeout=35,
            )
            for upd in updates or []:
                offset = upd["update_id"] + 1
                if "message" in upd:
                    bg(on_message(upd["message"]))
                elif "callback_query" in upd:
                    bg(on_callback(upd["callback_query"]))
        except tg_api.BotAPIError as e:
            if e.code == 409:
                with contextlib.suppress(Exception):
                    await tg_api.call("deleteWebhook")
            log.warning("Telegram API error (%s): %s", e.code, e.description)
            await asyncio.sleep(3)
        except Exception as e:
            log.warning("Polling error (%s): %s", type(e).__name__, e)
            await asyncio.sleep(3)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(3))
    jobs.sweep_orphans()
    if system.ram_backed(config.DOWNLOAD_DIR):
        log.warning("DOWNLOAD_DIR %s is on tmpfs (RAM): every download will use memory.", config.DOWNLOAD_DIR)
    await tg_api.call("getMe")
    await jobs.notify_interrupted()
    jobs.start()
    log.info("Bot started")
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    poll_task = asyncio.create_task(_poll_loop(stop))
    await stop.wait()
    poll_task.cancel()
    await jobs.stop()


if __name__ == "__main__":
    asyncio.run(main())
