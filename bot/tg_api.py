"""Zero-dependency Telegram Bot API client with keep-alive, 429 retry, and interruptible streaming uploads."""
import asyncio
import contextlib
import functools
import http.client
import json
import mimetypes
import secrets
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import config
from .utils import JobError

HOST = "api.telegram.org"
BASE = f"/bot{config.BOT_TOKEN}"
FILE_BASE = f"/file/bot{config.BOT_TOKEN}"
_delete_tasks: set[asyncio.Task] = set()


@functools.cache
def _tls() -> ssl.SSLContext:
    return ssl.create_default_context()


def _conn(timeout: float = 45) -> http.client.HTTPSConnection:
    return http.client.HTTPSConnection(HOST, 443, timeout=timeout, context=_tls())


class BotAPIError(Exception):
    def __init__(self, code: int, description: str, retry_after: int = 0):
        super().__init__(description)
        self.code = code
        self.description = description
        self.retry_after = retry_after


# Persistent keep-alive connection for fast API calls (not shared with long-poll getUpdates).
_rpc_lock = threading.Lock()
_rpc_conn: http.client.HTTPSConnection | None = None


def _rpc_post(method: str, payload: bytes, timeout: float) -> bytes:
    global _rpc_conn
    with _rpc_lock:
        for attempt in range(2):
            try:
                if _rpc_conn is None:
                    _rpc_conn = _conn(timeout)
                elif _rpc_conn.sock is not None:
                    _rpc_conn.sock.settimeout(timeout)
                _rpc_conn.request(
                    "POST",
                    f"{BASE}/{method}",
                    body=payload,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                return _rpc_conn.getresponse().read()
            except (http.client.HTTPException, OSError):
                if _rpc_conn is not None:
                    with contextlib.suppress(Exception):
                        _rpc_conn.close()
                    _rpc_conn = None
                if attempt == 1:
                    raise
    return b"{}"


def call_sync(method: str, params: dict[str, Any] | None = None, timeout: float = 45) -> Any:
    payload = json.dumps({k: v for k, v in (params or {}).items() if v is not None}).encode("utf-8")
    dedicated = method == "getUpdates"
    for attempt in range(4):
        if dedicated:
            with contextlib.closing(_conn(timeout)) as conn:
                conn.request("POST", f"{BASE}/{method}", body=payload, headers={"Content-Type": "application/json"})
                raw = conn.getresponse().read()
        else:
            raw = _rpc_post(method, payload, timeout)
        data = json.loads(raw or b"{}")
        if data.get("ok"):
            return data.get("result")
        code = data.get("error_code", 0)
        desc = data.get("description", "Telegram API error")
        retry_after = (data.get("parameters") or {}).get("retry_after", 0)
        if code == 429 and retry_after and retry_after <= 120 and attempt < 3:
            time.sleep(retry_after + 0.5)
            continue
        raise BotAPIError(code, desc, retry_after)
    raise BotAPIError(429, "Too Many Requests")


async def call(method: str, params: dict[str, Any] | None = None, timeout: float = 45) -> Any:
    return await asyncio.to_thread(call_sync, method, params, timeout)


def inline_keyboard(rows: list[list[tuple[str, str]]] | None) -> dict | None:
    if not rows:
        return None
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def schedule_delete(chat_id: int, message_id: int, delay: int | None) -> None:
    """Schedule non-blocking auto-deletion of a message after `delay` seconds."""
    if delay is None or delay < 0 or not message_id:
        return

    async def _worker() -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        await delete_message(chat_id, message_id)

    task = asyncio.create_task(_worker())
    _delete_tasks.add(task)
    task.add_done_callback(_delete_tasks.discard)


@dataclass
class BotMessage:
    chat_id: int
    message_id: int

    async def edit(self, text: str, buttons: list[list[tuple[str, str]]] | None = None, parse_mode: str = "HTML") -> None:
        await call("editMessageText", {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "text": text[:4096],
            "parse_mode": parse_mode,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": inline_keyboard(buttons) if buttons is not None else {"inline_keyboard": []},
        })

    async def delete(self) -> None:
        await delete_message(self.chat_id, self.message_id)

    def delete_after(self, delay: int | None) -> None:
        schedule_delete(self.chat_id, self.message_id, delay)


async def send_message(
    chat_id: int,
    text: str,
    buttons: list[list[tuple[str, str]]] | None = None,
    parse_mode: str = "HTML",
    delete_after: int | None = None,
) -> BotMessage:
    res = await call("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4096],
        "parse_mode": parse_mode,
        "link_preview_options": {"is_disabled": True},
        "reply_markup": inline_keyboard(buttons),
    })
    msg = BotMessage(chat_id=res["chat"]["id"], message_id=res["message_id"])
    if delete_after is not None:
        msg.delete_after(delete_after)
    return msg


async def answer_callback(callback_id: str, text: str = "", alert: bool = False) -> None:
    with contextlib.suppress(BotAPIError):
        await call("answerCallbackQuery", {
            "callback_query_id": callback_id,
            "text": text[:200] if text else None,
            "show_alert": True if alert else None,
        })


async def delete_message(chat_id: int, message_id: int) -> None:
    with contextlib.suppress(BotAPIError):
        await call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def download_bot_file(file_id: str, dest: Path, max_bytes: int) -> Path:
    info = await call("getFile", {"file_id": file_id})
    if (info.get("file_size") or 0) > max_bytes:
        raise JobError("File exceeds maximum allowed size.")
    file_path = info["file_path"]

    def _fetch() -> Path:
        with contextlib.closing(_conn(60)) as conn:
            conn.request("GET", f"{FILE_BASE}/{quote(file_path, safe='/')}")
            resp = conn.getresponse()
            if resp.status != 200:
                raise JobError(f"Telegram file download failed (HTTP {resp.status}).")
            total = 0
            with open(dest, "wb") as f:
                while chunk := resp.read(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise JobError("File exceeds maximum allowed size.")
                    f.write(chunk)
            return dest

    return await asyncio.to_thread(_fetch)


class _UploadState:
    def __init__(self) -> None:
        self.done = 0
        self.cancel = threading.Event()
        self.sock: socket.socket | None = None

    def abort(self) -> None:
        self.cancel.set()
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)


def _upload_multipart_once(
    method: str,
    chat_id: int,
    field: str,
    path: Path,
    fields: dict[str, Any],
    thumb: Path | None,
    state: _UploadState,
) -> dict:
    boundary = f"----leechbot{secrets.token_hex(12)}"
    parts: list[tuple[bytes, Path | None, int]] = []

    def add_field(k: str, v: Any) -> None:
        if v is not None:
            hdr = f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            parts.append((hdr, None, len(hdr)))

    add_field("chat_id", chat_id)
    for k, v in fields.items():
        add_field(k, v)

    def add_file(form_name: str, file_path: Path) -> None:
        ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        safe_name = file_path.name.replace('"', "_")
        hdr = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{form_name}"; filename="{safe_name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        parts.append((hdr, file_path, len(hdr) + file_path.stat().st_size + 2))

    add_file(field, path)
    if thumb and thumb.is_file():
        add_file("thumbnail", thumb)
    closing = f"--{boundary}--\r\n".encode("utf-8")
    total_len = sum(p[2] for p in parts) + len(closing)

    state.done = 0
    conn = _conn(300)
    try:
        conn.connect()
        state.sock = conn.sock
        if state.cancel.is_set():
            raise asyncio.CancelledError
        conn.putrequest("POST", f"{BASE}/{method}")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total_len))
        conn.endheaders()

        for hdr, file_path, _ in parts:
            if state.cancel.is_set():
                raise asyncio.CancelledError
            conn.send(hdr)
            if file_path is not None:
                with open(file_path, "rb") as f:
                    while chunk := f.read(131072):
                        if state.cancel.is_set():
                            raise asyncio.CancelledError
                        conn.send(chunk)
                        if file_path == path:
                            state.done += len(chunk)
                conn.send(b"\r\n")
        conn.send(closing)
        data = json.loads(conn.getresponse().read() or b"{}")
        if not data.get("ok"):
            retry_after = (data.get("parameters") or {}).get("retry_after", 0)
            raise BotAPIError(data.get("error_code", 0), data.get("description", "Upload failed"), retry_after)
        return data["result"]
    finally:
        state.sock = None
        with contextlib.suppress(Exception):
            conn.close()


def _upload_multipart_sync(
    method: str,
    chat_id: int,
    field: str,
    path: Path,
    fields: dict[str, Any],
    thumb: Path | None,
    state: _UploadState,
) -> dict:
    for attempt in range(4):
        if state.cancel.is_set():
            raise asyncio.CancelledError
        try:
            return _upload_multipart_once(method, chat_id, field, path, fields, thumb, state)
        except BotAPIError as e:
            if e.code == 429 and e.retry_after and e.retry_after <= 120 and attempt < 3:
                if state.cancel.wait(e.retry_after + 0.5):
                    raise asyncio.CancelledError from None
                continue
            raise
    raise BotAPIError(429, "Too Many Requests")


async def upload_small(
    method: str,
    chat_id: int,
    field: str,
    path: Path,
    fields: dict[str, Any],
    thumb: Path | None,
    on_progress,
) -> None:
    total = path.stat().st_size
    state = _UploadState()
    fut = asyncio.get_running_loop().run_in_executor(
        None, _upload_multipart_sync, method, chat_id, field, path, fields, thumb, state
    )
    try:
        while not fut.done():
            await asyncio.sleep(1.0)
            await on_progress(state.done, total)
        await fut
        await on_progress(total, total)
    except asyncio.CancelledError:
        state.abort()
        await asyncio.wait({fut}, timeout=5)
        raise
