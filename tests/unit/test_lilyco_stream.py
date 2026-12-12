"""Tests for the zero-disk streaming bridge — no real network needed."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tgmirror.bridge import stream


def test_extract_links() -> None:
    text = (
        "下载 https://pan.quark.cn/s/abc123?pwd=x 提取码 也看 https://t.me/foo/42 "
        "和 https://example.com/not-share 以及 https://pan.xunlei.com/s/X?pwd=1#"
    )
    links = stream.extract_links(text)
    assert "https://pan.quark.cn/s/abc123?pwd=x" in links
    assert "https://t.me/foo/42" in links
    assert any("pan.xunlei.com" in u for u in links)
    assert not any("example.com" in u for u in links)


def test_extract_links_empty() -> None:
    assert stream.extract_links("") == []
    assert stream.extract_links("没有链接") == []


def test_tg_link_channel() -> None:
    assert stream.tg_link(-1001234567890, 42, None) == "https://t.me/c/1234567890/42"
    assert stream.tg_link(-1001234567890, 42, "mychannel") == "https://t.me/mychannel/42"


def test_cursor_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cur = tmp_path / "c.jsonl"
    monkeypatch.setattr(stream, "CURSOR", cur)
    assert stream.load_cursor() == set()
    stream.mark_cursor(101, "/d/a.jpg")
    stream.mark_cursor(102, "/d/b.mp4")
    assert stream.load_cursor() == {101, 102}
    # tolerate corrupt line
    cur.write_text(cur.read_text(encoding="utf-8") + "not-json\n", encoding="utf-8")
    assert stream.load_cursor() == {101, 102}


def test_memfd_stream_no_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chunk written to memfd is readable back; fd path is /proc/self/fd (no disk)."""
    payload = b"x" * 4096
    fd = os.memfd_create("test", 0)
    try:
        os.write(fd, payload)
        assert os.lseek(fd, 0, os.SEEK_CUR) == len(payload)
        os.lseek(fd, 0, os.SEEK_SET)
        assert os.read(fd, len(payload)) == payload
        assert os.fstat(fd).st_nlink == 0  # anonymous: no filesystem link
    finally:
        os.close(fd)


def test_media_filename_photo() -> None:
    class FakePhoto:
        photo = object()  # MessageMediaPhoto has a .photo attribute

    class FakeMsg:
        id = 777
        media = FakePhoto()

    assert stream.media_filename(FakeMsg()) == "777.jpg"


def test_media_filename_document() -> None:
    class FakeAttr:
        file_name = "clip.mp4"

    class FakeDoc:
        mime_type = "video/mp4"
        attributes = [FakeAttr()]

    class FakeDocMedia:
        document = FakeDoc()

    class FakeMsg:
        id = 888
        media = FakeDocMedia()

    assert stream.media_filename(FakeMsg()) == "clip.mp4"



def test_watermark_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream, "CURSOR", tmp_path / "cursor.jsonl")
    assert stream.load_watermark("zyzzz6") == 0
    stream.save_watermark("zyzzz6", 48584)
    assert stream.load_watermark("zyzzz6") == 48584
    # per-channel independence
    assert stream.load_watermark("lps999") == 0
    stream.save_watermark("lps999", 14206)
    assert stream.load_watermark("zyzzz6") == 48584
    assert stream.load_watermark("lps999") == 14206


def test_watermark_corrupt_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream, "CURSOR", tmp_path / "cursor.jsonl")
    stream.save_watermark("x", 100)
    p = stream._watermark_path("x")
    p.write_text("not-json", encoding="utf-8")
    assert stream.load_watermark("x") == 0
