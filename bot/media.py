"""ffprobe/ffmpeg helpers for metadata, thumbnails, and Telegram-compatible MP4/MP3/M4A conversion."""
import asyncio
import collections
import contextlib
import json
import logging
import os
import re
from pathlib import Path

from . import config, system
from .utils import JobError, keep_clean

log = logging.getLogger("leechbot")
VIDEO_EXT = {".mp4", ".m4v", ".mov"}
MP3_RATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_PROGRESS_LINE = re.compile(r"^(frame|fps|stream_\d+_\d+_q|bitrate|total_size|out_time\w*|dup_frames|drop_frames|speed|progress)=")


async def probe(path: Path) -> dict:
    info = {"duration": 0.0, "video": None, "audio": None, "width": 0, "height": 0, "title": "", "artist": "", "bitrate": 0}
    try:
        await system.wait_for_memory(80)
        rc, out = await system.capture([
            "ffprobe", "-v", "error", "-probesize", "32k", "-analyzeduration", "0", "-of", "json", "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,width,height,bit_rate:stream_disposition=attached_pic"
            ":format=duration,bit_rate:format_tags=title,artist", str(path),
        ])
        data = json.loads(out or b"{}") if rc == 0 else {}
    except (JobError, ValueError):
        return info
    fmt = data.get("format") or {}
    with contextlib.suppress(ValueError):
        info["duration"] = float(fmt.get("duration") or 0)
    tags = {k.lower(): str(v)[:200] for k, v in (fmt.get("tags") or {}).items()}
    info["title"], info["artist"] = tags.get("title", ""), tags.get("artist", "")
    for st in data.get("streams") or []:
        kind = st.get("codec_type")
        if kind in ("video", "audio") and info[kind] is None and not (st.get("disposition") or {}).get("attached_pic"):
            info[kind] = st
    if info["video"]:
        info["width"], info["height"] = int(info["video"].get("width") or 0), int(info["video"].get("height") or 0)
    with contextlib.suppress(TypeError, ValueError):
        info["bitrate"] = int((info["audio"] or {}).get("bit_rate") or (0 if info["video"] else fmt.get("bit_rate")) or 0)
    return info


async def _ffmpeg(cmd: list[str], total: float = 0.0, on_progress=None, need_mb: int = 120) -> bool:
    try:
        await system.wait_for_memory(need_mb)
    except JobError as e:
        log.warning("skipping conversion: %s", e)
        return False
    tail: collections.deque[str] = collections.deque(maxlen=6)
    async with system.running(cmd) as proc:
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                with contextlib.suppress(ValueError):
                    if on_progress and total > 0:
                        await on_progress(min(max(int(line.split("=", 1)[1]) / 1e6, 0.0), total), total)
            elif line and not _PROGRESS_LINE.match(line):
                tail.append(line[:300])
        rc = await proc.wait()
    if rc != 0:
        log.warning("ffmpeg failed (exit %s): %s", rc, " | ".join(tail))
    return rc == 0


async def thumb(src: Path, dst: Path, seek: int = 0, square: bool = False, side: int = 320) -> Path | None:
    vf = (f"crop='min(iw,ih)':'min(iw,ih)',scale='min({side},iw)':-1" if square
          else f"scale={side}:{side}:force_original_aspect_ratio=decrease")
    ok = await _ffmpeg(["ffmpeg", "-nostdin", "-y", "-v", "error", "-threads", "1", *(["-ss", str(seek)] if seek else []),
                        "-i", str(src), "-frames:v", "1", "-vf", vf, "-q:v", "2", str(dst)], need_mb=80)
    return dst if ok and dst.exists() else None


async def to_mp3(path: Path, info: dict) -> Path:
    is_mp3 = (info["audio"] or {}).get("codec_name") == "mp3"
    if is_mp3 and path.suffix.lower() == ".mp3":
        return path
    kbps = next((r for r in MP3_RATES if r * 1.05 >= info["bitrate"] / 1000), 320) if info["bitrate"] else 320
    out, tmp = path.with_suffix(".mp3"), path.with_name(path.stem + ".conv.mp3")
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-nostats", "-threads", "1", "-i", str(path), "-map", "0:a:0",
           "-map_metadata", "0", "-map_metadata", "0:s:a:0",
           *(["-c:a", "copy"] if is_mp3 else ["-c:a", "libmp3lame", "-b:a", f"{kbps}k"]), "-f", "mp3", str(tmp)]
    try:
        async with keep_clean(path.parent):
            ok = await _ffmpeg(cmd, need_mb=80)
        if not ok or not tmp.exists():
            raise JobError("Couldn't convert the audio to MP3 (a failed ffmpeg run, or too little memory: see /status).")
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    if out != path:
        path.unlink(missing_ok=True)
    return out


async def remux_native_audio(path: Path, info: dict) -> Path:
    """Remux native AAC/Opus/MP3 into a Telegram-playable container (.m4a/.opus/.mp3) without re-encoding."""
    codec = ((info["audio"] or {}).get("codec_name") or "").lower()
    ext = path.suffix.lower()
    if (codec == "mp3" and ext == ".mp3") or (codec == "aac" and ext == ".m4a") or (codec == "opus" and ext in (".opus", ".ogg")):
        return path
    if codec == "aac":
        target_ext, fmt = ".m4a", "ipod"
    elif codec == "opus":
        target_ext, fmt = ".opus", "opus"
    else:
        return await to_mp3(path, info)
    out, tmp = path.with_suffix(target_ext), path.with_name(path.stem + f".conv{target_ext}")
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-nostats", "-threads", "1", "-i", str(path),
           "-map", "0:a:0", "-map_metadata", "0", "-c:a", "copy", "-f", fmt, str(tmp)]
    try:
        async with keep_clean(path.parent):
            ok = await _ffmpeg(cmd, need_mb=80)
        if ok and tmp.exists():
            os.replace(tmp, out)
            if out != path:
                path.unlink(missing_ok=True)
            return out
    finally:
        tmp.unlink(missing_ok=True)
    return await to_mp3(path, info)


def _moov_first(path: Path) -> bool:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= size:
                f.seek(pos)
                head = f.read(16)
                length, kind = int.from_bytes(head[:4], "big"), head[4:8]
                if length == 1:
                    length = int.from_bytes(head[8:16], "big")
                elif length == 0:
                    length = size - pos
                if kind == b"moov":
                    return True
                if kind == b"mdat" or length < 8:
                    return False
                pos += length
    except OSError:
        pass
    return False


async def prepare_video(path: Path, info: dict, on_progress=None) -> tuple[Path, dict]:
    video, audio = info["video"], info["audio"]
    v_ok = video.get("codec_name") == "h264" and video.get("pix_fmt") == "yuv420p"
    a_ok = audio is None or audio.get("codec_name") in ("aac", "mp3")
    if v_ok and a_ok and path.suffix.lower() in VIDEO_EXT and await asyncio.to_thread(_moov_first, path):
        return path, info
    if not v_ok and not config.YTDL_TRANSCODE:
        return path, info

    tmp = path.with_name(path.stem + ".tg.mp4")
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
           "-threads", str(config.FFMPEG_THREADS), "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
           "-sn", "-dn", "-map_metadata", "0"]
    if v_ok:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-rc-lookahead", "10", "-refs", "1",
                "-pix_fmt", "yuv420p", "-profile:v", "high"]
        if info["width"] % 2 or info["height"] % 2:
            cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    cmd += ["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    cmd += ["-max_muxing_queue_size", "1024", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    try:
        async with keep_clean(path.parent):
            ok = await _ffmpeg(cmd, info["duration"], on_progress, need_mb=100 if v_ok else 200)
        if ok and tmp.exists():
            final = path.with_suffix(".mp4")
            os.replace(tmp, final)
            if final != path:
                path.unlink(missing_ok=True)
            new = await probe(final)
            return final, new if new["video"] else info
    finally:
        tmp.unlink(missing_ok=True)
    return path, info
