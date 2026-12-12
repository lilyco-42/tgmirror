"""Tests for the lilyco kuake bridge — no real Telegram or kuake needed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tgmirror.bridge import kuake


@pytest.fixture
def backup_dir(tmp_path: Path) -> Path:
    d = tmp_path / "backup"
    (d / "media").mkdir(parents=True)
    (d / "messages.jsonl").write_text('{"id":1}\n', encoding="utf-8")
    (d / "backup.json").write_text("{}", encoding="utf-8")
    for name, data in (("1.mp4", b"video"), ("2.jpg", b"image"), ("3.pdf", b"doc")):
        (d / "media" / name).write_bytes(data)
    return d


def test_scan_media_finds_all(backup_dir: Path) -> None:
    files = kuake.scan_media(backup_dir)
    assert len(files) == 3
    assert {f.path.name for f in files} == {"1.mp4", "2.jpg", "3.pdf"}


def test_scan_media_missing_dir(tmp_path: Path) -> None:
    assert kuake.scan_media(tmp_path / "nope") == []


def test_upload_backup_records_and_skips(
    backup_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state.jsonl"
    monkeypatch.setattr(kuake, "STATE_FILE", state)
    calls: list[str] = []

    def fake_upload(media, dest, *, dry_run=False, timeout=600):
        calls.append(media.path.name)
        remote = kuake.remote_path_for(media, dest)
        return kuake.UploadResult(media, remote, True, "ok")

    monkeypatch.setattr(kuake, "upload_one", fake_upload)

    first = kuake.upload_backup(backup_dir, "/dest")
    assert len(first) == 3 and all(r.ok for r in first)
    assert sorted(calls) == ["1.mp4", "2.jpg", "3.pdf"]

    # cursor written
    assert state.exists()
    assert len(state.read_text(encoding="utf-8").splitlines()) == 3

    # second run: all skipped, no new upload calls
    calls.clear()
    second = kuake.upload_backup(backup_dir, "/dest")
    assert len(second) == 3
    assert all("跳过" in r.detail for r in second)
    assert calls == []


def test_limit(backup_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kuake, "STATE_FILE", tmp_path / "state.jsonl")
    calls: list[str] = []

    def fake_upload(media, dest, *, dry_run=False, timeout=600):
        calls.append(media.path.name)
        return kuake.UploadResult(media, kuake.remote_path_for(media, dest), True, "ok")

    monkeypatch.setattr(kuake, "upload_one", fake_upload)
    kuake.upload_backup(backup_dir, "/dest", limit=1)
    assert len(calls) == 1


def test_fingerprint_stable(backup_dir: Path) -> None:
    a = kuake.scan_media(backup_dir)
    b = kuake.scan_media(backup_dir)
    assert [f.fingerprint for f in a] == [f.fingerprint for f in b]
