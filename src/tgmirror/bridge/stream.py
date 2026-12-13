"""Zero-disk streaming bridge: Telegram media -> memfd -> kuake upload.

Nothing is written to the real filesystem. Media bytes live only in an anonymous
``memfd_create`` file descriptor, inherited by the kuake child process via
``/proc/self/fd/N``. The cursor is a tiny JSONL of message ids (metadata only).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

KUAKE_BIN = os.environ.get("KUAKE_BIN", "kuake")
CURSOR = (
    Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    / "tgmirror"
    / "stream_cursor.jsonl"
)

# Common Chinese cloud-drive / resource links inside plain message text.
URL_RE = re.compile(
    r"https?://[^\s<>\"'）)】\]]+",
    re.IGNORECASE,
)
SHARE_HOSTS = re.compile(
    r"pan\.quark\.cn|pan\.baidu\.com|www\.aliyundrive\.com|aliendao|"
    r"pan\.xunlei\.com|www\.123pan\.com|drive\.google\.com|t\.me/\+?[A-Za-z0-9_]+",
    re.IGNORECASE,
)


def extract_links(text: str) -> list[str]:
    """Return share/resource URLs found in message text."""
    if not text:
        return []
    out: list[str] = []
    for url in URL_RE.findall(text):
        url = url.rstrip(".,;:!?，。；：！？")
        if SHARE_HOSTS.search(url):
            out.append(url)
    return out


def load_cursor() -> set[int]:
    if not CURSOR.exists():
        return set()
    done: set[int] = set()
    for line in CURSOR.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            done.add(int(json.loads(line)["msg_id"]))
        except (json.JSONDecodeError, KeyError, ValueError):
            continue
    return done


_CLAIMED: set[str] | None = None


def _claimed_remotes() -> set[str]:
    """Remote paths already taken by an upload (cached; the cursor can be huge)."""
    global _CLAIMED
    if _CLAIMED is not None:
        return _CLAIMED
    if not CURSOR.exists():
        _CLAIMED = set()
        return _CLAIMED
    out: set[str] = set()
    for line in CURSOR.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            remote = json.loads(line).get("remote")
        except (json.JSONDecodeError, AttributeError):
            continue
        if remote:
            out.add(str(remote))
    _CLAIMED = out
    return out


def mark_cursor(msg_id: int, remote: str) -> None:
    CURSOR.parent.mkdir(parents=True, exist_ok=True)
    with CURSOR.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"msg_id": msg_id, "remote": remote}, ensure_ascii=False) + "\n")
    if _CLAIMED is not None:
        _CLAIMED.add(remote)


def _watermark_path(channel: str) -> Path:
    """Per-channel resume point: the lowest message id this run has walked past."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in channel)
    return CURSOR.parent / f"stream_watermark_{safe}.json"


def load_watermark(channel: str) -> int:
    """Lowest message id already fully walked (0 = start from the newest)."""
    p = _watermark_path(channel)
    if not p.exists():
        return 0
    try:
        return int(json.loads(p.read_text(encoding="utf-8")).get("offset_id", 0))
    except (json.JSONDecodeError, ValueError, TypeError):
        return 0


def save_watermark(channel: str, offset_id: int) -> None:
    p = _watermark_path(channel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"offset_id": int(offset_id)}), encoding="utf-8")


def _failures_path(channel: str) -> Path:
    """Per-channel record of messages that failed, and how often."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in channel)
    return CURSOR.parent / f"stream_failed_{safe}.json"


def load_failures(channel: str) -> dict[int, int]:
    """Message id -> number of rounds it has failed in."""
    p = _failures_path(channel)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {int(k): int(v) for k, v in raw.items()}
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return {}


def record_failure(channel: str, msg_id: int) -> int:
    """Count one more round this message failed; returns the new count."""
    counts = load_failures(channel)
    counts[msg_id] = counts.get(msg_id, 0) + 1
    p = _failures_path(channel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({str(k): v for k, v in sorted(counts.items())}), encoding="utf-8")
    return counts[msg_id]


def clear_failure(channel: str, msg_id: int) -> None:
    """Forget a message's failures once it has finally gone through."""
    counts = load_failures(channel)
    if counts.pop(msg_id, None) is None:
        return
    p = _failures_path(channel)
    p.write_text(json.dumps({str(k): v for k, v in sorted(counts.items())}), encoding="utf-8")


def media_size(msg) -> int:
    """Best-effort size in bytes of a message's media (0 when unknown).

    Used to budget how many downloads may run at once: every in-flight media
    file is held in a memfd, i.e. in RAM.
    """
    media = getattr(msg, "media", None)
    if media is None:
        return 0
    doc = getattr(media, "document", None)
    if doc is not None:
        return int(getattr(doc, "size", 0) or 0)
    photo = getattr(media, "photo", None)
    if photo is not None:
        # Thumbnails/sizes live in photo.sizes; the largest is a good estimate.
        best = 0
        for size in getattr(photo, "sizes", []) or []:
            for attr in ("size", "sizes"):
                val = getattr(size, attr, None)
                if isinstance(val, int):
                    best = max(best, val)
                elif isinstance(val, (list, tuple)):
                    best = max(best, max((v for v in val if isinstance(v, int)), default=0))
        return best
    return 0


def media_filename(msg) -> str | None:
    """Best-effort filename/extension for a Telegram media message.

    Duck-typed on purpose: hard rule 8 forbids importing Telethon outside the
    gateway module (``tests/unit/test_architecture.py`` enforces this).
    """
    media = getattr(msg, "media", None)
    if media is None:
        return None
    doc = getattr(media, "document", None)
    if doc is not None:  # MessageMediaDocument (also covers video/audio)
        for attr in getattr(doc, "attributes", []):
            name = getattr(attr, "file_name", None)
            if name:
                return name
        ext = {"video/mp4": ".mp4", "image/jpeg": ".jpg", "audio/mpeg": ".mp3"}.get(
            getattr(doc, "mime_type", ""), ".bin"
        )
        return f"{msg.id}{ext}"
    if hasattr(media, "photo"):  # MessageMediaPhoto
        return f"{msg.id}.jpg"
    return None


def tg_link(entity_id: int, msg_id: int, username: str | None = None) -> str:
    """Direct link back to the original message."""
    if username:
        return f"https://t.me/{username}/{msg_id}"
    # supergroup/channel: -100<id> -> c<id without -100>
    cid = str(entity_id)
    if cid.startswith("-100"):
        cid = cid[4:]
    return f"https://t.me/c/{cid}/{msg_id}"


@dataclass(slots=True)
class StreamResult:
    msg_id: int
    kind: str
    remote: str | None
    share_url: str | None
    tg_url: str
    detail: str
    ok: bool


def _kuake_env() -> dict[str, str]:
    env = os.environ.copy()
    cfg = Path.home() / ".config" / "kuake" / ".env"
    if cfg.exists():
        for line in cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip("\"'"))
    return env


async def upload_stream(
    fill,
    msg,
    dest: str,
    *,
    uname: str | None = None,
    entity_id: int | None = None,
    dry_run: bool = False,
    days: int = 0,
    idle_timeout: int = 120,
    share_url: str | None = None,
    on_progress: object = None,
) -> StreamResult:
    """Stream one media message straight into kuake via memfd. Zero disk writes.

    ``fill(fd)`` downloads the media into that memfd through the gateway's locked
    client (several requests in flight) and returns the size; only the blocking
    kuake subprocess is offloaded to a thread.
    """
    import asyncio

    filename = media_filename(msg)
    peer = getattr(msg, "peer_id", None)
    eid = entity_id or getattr(peer, "channel_id", None) or getattr(peer, "user_id", 0)
    tg = tg_link(eid, msg.id, uname)
    if not filename:
        return StreamResult(msg.id, "skip", None, None, tg, "无媒体文件", True)
    remote = dest.rstrip("/") + "/" + filename
    # Telegram lets two different messages carry the same file name; without a
    # suffix the second upload overwrites the first (data loss on kuake).
    if remote in _claimed_remotes():
        stem, dot, ext = filename.rpartition(".")
        filename = f"{stem or filename}_{msg.id}{dot}{ext}" if dot else f"{filename}_{msg.id}"
        remote = dest.rstrip("/") + "/" + filename
    if dry_run:
        return StreamResult(msg.id, "media", remote, None, tg, "dry-run", True)

    fd = os.memfd_create("tg-media", 0)
    try:
        # ``fill`` writes the media straight into this fd (parallel requests, no
        # disk) and returns the byte count. Its per-request timeout lives in the
        # gateway; a whole-file deadline here would punish a legitimately big file
        # on a slow link.
        if on_progress is None:
            total = await fill(fd)
        else:
            # ``fill`` calls back with (bytes in the memfd, total) as each chunk
            # lands, so the caller's watchdog can tell a slow big file from a
            # dead transfer.
            total = await fill(fd, on_progress)
        if not total:
            total = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, 0, os.SEEK_SET)
        fd_path = f"/proc/self/fd/{fd}"
        # Offload ONLY the blocking subprocess; keep the fd open in this thread.
        proc = await asyncio.to_thread(_run_kuake_upload, fd_path, remote, fd, total)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return StreamResult(
                msg.id,
                "media",
                remote,
                None,
                tg,
                detail[-1][:200] if detail else f"exit {proc.returncode}",
                False,
            )
        mark_cursor(msg.id, remote)
        # The folder already has a public link: never mint one per file.
        share = (
            share_url
            if share_url is not None
            else await asyncio.to_thread(create_share, remote, days)
        )
        return StreamResult(
            msg.id, "media", remote, share, tg, f"ok ({total / 1048576:.1f} MiB)", True
        )
    finally:
        os.close(fd)


def _run_kuake_upload(fd_path: str, remote: str, fd: int, size: int = 0):
    return subprocess.run(
        # Parallel parts matter for big files: measured 1.5 MiB/s serial,
        # 3.0 MiB/s at 8 (a 200 MiB file: 132 s -> 67 s).
        [KUAKE_BIN, "upload", fd_path, remote, "--max_upload_parallel", "8"],
        capture_output=True,
        text=True,
        env=_kuake_env(),
        pass_fds=(fd,),
        # Called with the file's size so a big one gets room: kuake manages
        # ~3 MiB/s, so 900 s would kill a 3 GiB file. A floor of 900 s and
        # 2 MiB/s of slack after that is generous without being unbounded.
        timeout=max(900, int(size / (2 * 1024 * 1024)) + 900),
        check=False,
    )


def _share_path(channel: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in channel)
    return CURSOR.parent / f"stream_share_{safe}.json"


def share_folder_link(dest: str, days: int = 0, channel: str | None = None) -> str | None:
    """One share link for the whole destination folder, reused across rounds.

    A per-file share costs ~3 s and would create tens of thousands of links;
    one link for the folder is both faster and far easier to hand out.
    """
    if channel:
        p = _share_path(channel)
        if p.exists():
            try:
                url = json.loads(p.read_text(encoding="utf-8")).get("url")
                if url:
                    return str(url)
            except (json.JSONDecodeError, OSError, TypeError):
                pass
    url = create_share(dest, days)
    if url and channel:
        p = _share_path(channel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"dest": dest, "url": url}, ensure_ascii=False), encoding="utf-8")
    return url


def create_share(remote: str, days: int = 0) -> str | None:
    """Ask kuake for a public share link (permanent by default)."""
    proc = subprocess.run(
        [KUAKE_BIN, "share", remote, str(days), "false"],
        capture_output=True,
        text=True,
        env=_kuake_env(),
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout).get("data") or {}
        # Kuark returns share_url / link / short_url in a few shapes.
        for key in ("share_url", "link", "url", "short_url"):
            if data.get(key):
                return str(data[key])
        if data.get("share_id"):
            return str(data["share_id"])
    except json.JSONDecodeError:
        pass
    return None
