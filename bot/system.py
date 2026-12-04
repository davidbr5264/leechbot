"""Child process isolation and Linux memory/cgroup monitoring."""
import asyncio
import contextlib
import os
from pathlib import Path

from . import config
from .utils import JobError, human_size

OOM_MESSAGE = (
    "<b>Out of Memory</b>\n"
    "The server ran out of memory and terminated the worker.\n"
    "<i>Tip: Try a lower video resolution, audio-only mode, or check /status.</i>"
)
_UNLIMITED = 1 << 60


def _child_setup() -> None:
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("500")
    with contextlib.suppress(OSError):
        os.nice(10)
    with contextlib.suppress(AttributeError, OSError):
        os.ioprio_set(1, 0, (2 << 13) | 7)  # IOPRIO_CLASS_BE, level 7


@contextlib.asynccontextmanager
async def running(cmd: list[str], *, stdin=None, stdout=asyncio.subprocess.PIPE,
                  stderr=asyncio.subprocess.STDOUT, scratch: Path | None = None,
                  limit: int = 1 << 20, graceful: bool = True):
    env = None
    if scratch is not None:
        scratch.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "TMPDIR": str(scratch), "XDG_CACHE_HOME": str(scratch)}
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=stdin, stdout=stdout, stderr=stderr, limit=limit, env=env, preexec_fn=_child_setup
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            if graceful:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.5)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
            else:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()


async def capture(cmd: list[str], timeout: float | None = None) -> tuple[int | None, bytes]:
    async with running(cmd, stderr=asyncio.subprocess.DEVNULL) as proc:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return proc.returncode, out


def oom_killed(returncode: int | None) -> bool:
    return returncode in (-9, 137)


async def wait_for_memory(need_mb: int | None = None, timeout: float = 120, on_wait=None) -> None:
    need = (need_mb or config.MIN_FREE_RAM_MB) * config.MiB
    waited = 0.0
    while (free := headroom()) < need:
        if waited >= timeout:
            raise JobError(
                f"Insufficient free RAM ({free // config.MiB} MB available, {need // config.MiB} MB required). "
                "Please wait a moment and try again (see /status)."
            )
        if waited == 0 and on_wait:
            await on_wait(
                f"⏳ <b>Waiting for Memory</b>\n"
                f"Only <code>{free // config.MiB} MB</code> free (need <code>{need // config.MiB} MB</code>) — pausing briefly…"
            )
        await asyncio.sleep(3)
        waited += 3


def _read(path) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def _kv(path) -> dict[str, int]:
    out = {}
    for line in _read(path).splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) * 1024
    return out


def cgroup() -> tuple[int, int | None, int] | None:
    rel = next((ln[3:] for ln in _read("/proc/self/cgroup").splitlines() if ln.startswith("0::")), None)
    base = Path("/sys/fs/cgroup") / (rel or "").lstrip("/")
    used = _read(base / "memory.current").strip()
    if rel is None or not used.isdigit():
        return None
    limit = _read(base / "memory.max").strip()
    stat = dict(ln.split() for ln in _read(base / "memory.stat").splitlines() if len(ln.split()) == 2)
    return int(used), int(limit) if limit.isdigit() and int(limit) < _UNLIMITED else None, int(stat.get("file", 0))


def headroom() -> int:
    mi = _kv("/proc/meminfo")
    avail = mi.get("MemAvailable", mi.get("MemFree", 0))
    if (cg := cgroup()) and cg[1]:
        avail = min(avail, max(cg[1] - (cg[0] - cg[2]), 0))
    return avail


def ram_backed(path) -> bool:
    target = os.path.realpath(path)
    best, fstype = "", ""
    for line in _read("/proc/self/mountinfo").splitlines():
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) >= 5 and right:
            mount = fields[4].replace("\040", " ")
            if (target == mount or target.startswith(mount.rstrip("/") + "/")) and len(mount) > len(best):
                best, fstype = mount, right.split()[0]
    return fstype in ("tmpfs", "ramfs")


def render() -> str:
    mi, me = _kv("/proc/meminfo"), _kv("/proc/self/status")
    total, avail = mi.get("MemTotal", 0), mi.get("MemAvailable", mi.get("MemFree", 0))
    swap = (
        f"<code>{human_size(mi['SwapTotal'] - mi.get('SwapFree', 0))}</code> / <code>{human_size(mi['SwapTotal'])}</code>"
        if mi.get("SwapTotal")
        else "<i>none</i>"
    )
    lines = [
        "🧠 <b>Memory Telemetry</b>",
        f"• <b>System:</b> <code>{human_size(total - avail)}</code> / <code>{human_size(total)}</code> (<code>{human_size(avail)}</code> free)",
        f"• <b>Swap:</b> {swap}",
        f"• <b>Bot RSS:</b> <code>{human_size(me.get('VmRSS', 0))}</code> (peak <code>{human_size(me.get('VmHWM', 0))}</code>)",
    ]
    tight = bool(total) and avail < 0.10 * total
    if cg := cgroup():
        used, limit, cache = cg
        cap_str = f" / <code>{human_size(limit)}</code>" if limit else ""
        lines.append(f"• <b>Service Cgroup:</b> <code>{human_size(used)}</code>{cap_str} (cache <code>{human_size(cache)}</code>)")
        tight = tight or bool(limit) and used - cache > 0.85 * limit
    if tight:
        lines.append("⚠️ <i>Memory headroom is low — heavy tasks may run slower.</i>")
    return "\n".join(lines)
