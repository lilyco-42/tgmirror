"""Kuake (Quark cloud drive) bridge for tgmirror backups.

Design goal: keep tgmirror core untouched. A ``tgmirror backup`` writes a plain
directory (``backup.json`` + ``messages.jsonl`` + ``media/<id>.<ext>``); this
module only walks ``media/`` and hands files to the existing ``kuake`` CLI.

All state is local and human-readable. No credentials are ever logged.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from tgmirror.engine.backupdir import media_dir, messages_path

# Where we remember which files were already uploaded (idempotency cursor).
STATE_FILE = Path(
    os.environ.get(
        "XDG_DATA_HOME", str(Path.home() / ".local" / "share")
    )
) / "tgmirror" / "kuake_uploaded.jsonl"

KUAKE_BIN = os.environ.get("KUAKE_BIN", "kuake")


@dataclass(frozen=True, slots=True)
class MediaFile:
    path: Path
    size: int
    mtime_ns: int

    @property
    def fingerprint(self) -> str:
        """Stable enough to detect 'same file unchanged' across restarts.

        Uses path + size + mtime, not file contents, so re-scanning thousands of
        media files stays cheap. Content hashing is available via ``content_sha256``
        for the strict mode.
        """
        raw = f"{self.path.name}|{self.size}|{self.mtime_ns}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def content_sha256(self, chunk: int = 1 << 20) -> str:
        h = hashlib.sha256()
        with self.path.open("rb") as fh:
            while block := fh.read(chunk):
                h.update(block)
        return h.hexdigest()


def scan_media(backup_dir: Path) -> list[MediaFile]:
    """Return all media files produced by ``tgmirror backup``, newest first."""
    mdir = media_dir(backup_dir)
    if not mdir.is_dir():
        return []
    files: list[MediaFile] = []
    for p in mdir.iterdir():
        if not p.is_file():
            continue
        st = p.stat()
        files.append(MediaFile(path=p, size=st.st_size, mtime_ns=st.st_mtime_ns))
    return sorted(files, key=lambda f: f.mtime_ns, reverse=True)


def load_uploaded(state_file: Path | None = None) -> dict[str, str]:
    """fingerprint -> remote path, from the append-only JSONL cursor."""
    state_file = state_file if state_file is not None else STATE_FILE
    done: dict[str, str] = {}
    if not state_file.exists():
        return done
    for line in state_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            done[rec["fingerprint"]] = rec["remote"]
        except (json.JSONDecodeError, KeyError):
            continue  # tolerate a truncated last line
    return done


def record_uploaded(
    media: MediaFile, remote: str, state_file: Path | None = None
) -> None:
    state_file = state_file if state_file is not None else STATE_FILE
    state_file.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "fingerprint": media.fingerprint,
        "name": media.path.name,
        "size": media.size,
        "remote": remote,
    }
    with state_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def remote_path_for(media: MediaFile, dest: str) -> str:
    """Where a media file lands on the drive. dest is a folder path on Quark."""
    return dest.rstrip("/") + "/" + media.path.name


@dataclass(slots=True)
class UploadResult:
    media: MediaFile
    remote: str
    ok: bool
    detail: str = ""


def upload_one(
    media: MediaFile, dest: str, *, dry_run: bool = False, timeout: int = 600
) -> UploadResult:
    """Upload one file via the ``kuake`` CLI. Never prints credentials."""
    remote = remote_path_for(media, dest)
    if dry_run:
        return UploadResult(media, remote, True, "dry-run")
    cmd = [KUAKE_BIN, "upload", str(media.path), remote]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return UploadResult(media, remote, False, f"找不到 {KUAKE_BIN}")
    except subprocess.TimeoutExpired:
        return UploadResult(media, remote, False, f"上传超时（{timeout}s）")

    if proc.returncode == 0:
        return UploadResult(media, remote, True, "ok")
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    # Keep it short; a cookie must never appear here (kuake doesn't echo it).
    return UploadResult(media, remote, False, detail[-1][:200] if detail else f"exit {proc.returncode}")


def upload_backup(
    backup_dir: Path,
    dest: str,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    strict_hash: bool = False,
    state_file: Path | None = None,
) -> list[UploadResult]:
    """Upload every not-yet-uploaded media file of a backup directory."""
    files = scan_media(backup_dir)
    if not files:
        return []
    if not messages_path(backup_dir).exists():
        return []

    done = load_uploaded(state_file)
    results: list[UploadResult] = []
    for media in files:
        key = media.fingerprint
        if strict_hash:
            key = f"sha256:{media.content_sha256()}"
        if key in done:
            results.append(UploadResult(media, done[key], True, "已上传，跳过"))
            continue
        res = upload_one(media, dest, dry_run=dry_run)
        results.append(res)
        if res.ok and not dry_run:
            record_uploaded(media, res.remote, state_file)
        if limit is not None and sum(1 for r in results if r.ok and "跳过" not in r.detail) >= limit:
            break
    return results
