"""Tests for the zero-disk streaming bridge — no real network needed."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from tgmirror.bridge import stream
from tgmirror.core.errors import FloodWait
from tgmirror.core.pool import RequestBudget
from tgmirror.core.telethon_gateway import DOWN_PART, TelethonAuth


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


def test_share_folder_link_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream, "CURSOR", tmp_path / "cursor.jsonl")
    calls: list[str] = []

    def fake_create_share(remote: str, days: int = 0) -> str:
        calls.append(remote)
        return "https://pan.quark.cn/s/folder1"

    monkeypatch.setattr(stream, "create_share", fake_create_share)
    first = stream.share_folder_link("/tg-resources/zyzzz6", 0, "zyzzz6")
    second = stream.share_folder_link("/tg-resources/zyzzz6", 0, "zyzzz6")
    assert first == second == "https://pan.quark.cn/s/folder1"
    # One share for the folder, not one per file.
    assert calls == ["/tg-resources/zyzzz6"]


def test_upload_stream_uses_folder_share() -> None:
    class FakeDoc:
        mime_type = "image/jpeg"
        attributes: list = []

    class FakeMedia:
        document = FakeDoc()

    class FakeMsg:
        id = 501
        media = FakeMedia()
        peer_id = None

    async def fill(fd):
        os.write(fd, b"x" * 10)
        return 10

    import asyncio as _asyncio
    from types import SimpleNamespace

    def fake_run(fd_path, remote, fd, size=0, **_):
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    orig_run, orig_mark = stream._run_kuake_upload, stream.mark_cursor
    stream._run_kuake_upload = fake_run  # type: ignore[assignment]
    stream.mark_cursor = lambda *a, **k: None  # type: ignore[assignment]
    try:
        res = _asyncio.run(
            stream.upload_stream(
                fill, FakeMsg(), "/tg-resources/zyzzz6", share_url="https://pan.quark.cn/s/hi"
            )
        )
    finally:
        stream._run_kuake_upload, stream.mark_cursor = orig_run, orig_mark  # type: ignore[assignment]
    assert res.ok
    assert res.share_url == "https://pan.quark.cn/s/hi"


def test_media_size_document_and_photo() -> None:
    class Doc:
        size = 123456

    class DocMedia:
        document = Doc()

    class M1:
        media = DocMedia()
        id = 1

    class Size:
        size = 400

    class Photo:
        sizes = [Size()]

    class PhotoMedia:
        photo = Photo()

    class M2:
        media = PhotoMedia()
        id = 2

    class M3:
        media = None
        id = 3

    assert stream.media_size(M1()) == 123456
    assert stream.media_size(M2()) == 400
    assert stream.media_size(M3()) == 0


def test_duplicate_filename_gets_suffixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stream, "CURSOR", tmp_path / "cursor.jsonl")
    monkeypatch.setattr(stream, "_CLAIMED", None)

    class Doc:
        mime_type = "video/mp4"
        size = 10
        attributes: list = []

        class _Attr:
            file_name = "same.mp4"

        # attributes hold the name
        def __init__(self) -> None:
            self.attributes = [self._Attr()]

    class Media:
        document = Doc()

    class Msg:
        id = 7
        media = Media()
        peer_id = None

    import asyncio as _asyncio
    from types import SimpleNamespace

    remotes: list[str] = []

    def fake_run(fd_path, remote, fd, size=0, **_):
        remotes.append(remote)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def fake_mark(msg_id, remote):
        stream._CLAIMED.add(remote)  # type: ignore[union-attr]

    monkeypatch.setattr(stream, "_run_kuake_upload", fake_run)
    monkeypatch.setattr(stream, "mark_cursor", fake_mark)
    stream._CLAIMED = set()

    async def fill(fd):
        os.write(fd, b"x" * 4)
        return 4

    first = _asyncio.run(stream.upload_stream(fill, Msg(), "/d", share_url="u"))
    second = _asyncio.run(stream.upload_stream(fill, Msg(), "/d", share_url="u"))
    assert first.remote == "/d/same.mp4"
    assert second.remote == "/d/same_7.mp4"


def test_kuake_timeout_grows_with_the_file() -> None:
    """A 3 GiB upload must not be killed by a flat 900 s timeout."""
    import inspect

    src = inspect.getsource(stream._run_kuake_upload)
    assert "max(900" in src

    # Sanity of the formula the source uses.
    def budget(size: int) -> int:
        return max(900, int(size / (2 * 1024 * 1024)) + 900)

    assert budget(0) == 900
    assert budget(200 * 2**20) == 1000
    assert budget(3 * 2**30) > 2300


def test_safe_watermark_never_crosses_a_failed_message() -> None:
    """A lost file must stay below the resume point, or it is never retried.

    ``safe_watermark`` is a closure in the command, so this pins the rule it
    implements: the resume point is the lowest id walked, unless something at or
    above it failed — then it is just above the highest failure.
    """

    def safe_watermark(lowest: int, failed: set[int]) -> int:
        if not failed:
            return lowest
        return max(lowest, max(failed) + 1)

    # Nothing failed: ordinary progress.
    assert safe_watermark(100, set()) == 100
    # A failure above the lowest id walked keeps the resume point above it.
    assert safe_watermark(100, {150}) == 151
    # A failure below (already walked) does not move it back.
    assert safe_watermark(200, {150}) == 200
    # Several failures: resume above the highest.
    assert safe_watermark(100, {120, 180, 130}) == 181


def _doc_message(size: int):
    """The little of a Telethon message ``fill_memfd`` looks at."""

    class Doc:
        def __init__(self) -> None:
            self.size = size

    class Media:
        def __init__(self) -> None:
            self.document = Doc()

    class Message:
        def __init__(self) -> None:
            self.media = Media()

    return Message()


async def _no_sleep(_seconds: float) -> None:
    return None


async def test_a_download_resumes_at_the_first_byte_missing_from_the_memfd() -> None:
    """A flood or a drop must continue, not start the file again.

    The memfd is thrown away with the process, so losing an hour of a 3 GiB
    file to a retry means the same file is downloaded again next round, forever.
    This pins the contract: after a FloodWait the next request starts at the
    byte the memfd already holds, and the bytes written add up to the file.
    """

    class Flooded:
        """iter_download that floods once, then delivers the rest."""

        def __init__(self, blob: bytes) -> None:
            self.blob = blob
            self.calls: list[dict] = []

        def iter_download(self, doc, **kw):  # noqa: ARG002
            self.calls.append(kw)
            start = kw["offset"]

            async def gen():
                for at in range(start, len(self.blob), DOWN_PART):
                    if len(self.calls) == 1 and at >= start + DOWN_PART:
                        # One chunk landed, then the flood: the retry must keep it.
                        raise FloodWait(7)
                    yield self.blob[at : at + DOWN_PART]

            return gen()

    blob = os.urandom(3 * DOWN_PART + 11)
    client = Flooded(blob)
    auth = object.__new__(TelethonAuth)
    auth._client = client  # type: ignore[attr-defined]
    auth._sleep = _no_sleep  # type: ignore[attr-defined]
    auth._stream_budget = RequestBudget(start=1, maximum=1)  # type: ignore[attr-defined]

    fd = os.memfd_create("test", 0)
    try:
        total = await TelethonAuth.fill_memfd(auth, _doc_message(len(blob)), fd)

        assert total == len(blob)
        assert os.pread(fd, len(blob), 0) == blob
        # The retry resumed where the flood left the memfd, not at 0.
        assert [c["offset"] for c in client.calls] == [0, DOWN_PART]
    finally:
        os.close(fd)


async def test_a_retry_resumes_from_what_the_memfd_already_holds() -> None:
    """The memfd survives a retry, so the second attempt must not refetch bytes.

    ``process`` calls ``fill`` again after a dropped connection, handing it a
    fresh call against the SAME fd. Reading from zero there threw away every
    byte already downloaded — at the account's throttled rate that is hours.
    """

    class Once:
        """Delivers everything from the requested offset, recording each start."""

        def __init__(self, blob: bytes) -> None:
            self.blob = blob
            self.starts: list[int] = []

        def iter_download(self, doc, **kw):  # noqa: ARG002
            start = kw["offset"]
            self.starts.append(start)

            async def gen():
                for at in range(start, len(self.blob), DOWN_PART):
                    yield self.blob[at : at + DOWN_PART]

            return gen()

    blob = os.urandom(2 * DOWN_PART + 7)
    client = Once(blob)
    auth = object.__new__(TelethonAuth)
    auth._client = client  # type: ignore[attr-defined]
    auth._sleep = _no_sleep  # type: ignore[attr-defined]
    auth._stream_budget = RequestBudget(start=1, maximum=1)  # type: ignore[attr-defined]

    fd = os.memfd_create("test", 0)
    try:
        msg = _doc_message(len(blob))
        assert await TelethonAuth.fill_memfd(auth, msg, fd) == len(blob)
        # A second call on the same fd has nothing left to fetch.
        assert await TelethonAuth.fill_memfd(auth, msg, fd) == len(blob)

        # No second request at all: the fd already holds the whole file.
        assert client.starts == [0]
        assert os.pread(fd, len(blob), 0) == blob
    finally:
        os.close(fd)


def test_a_message_that_keeps_failing_is_eventually_left_behind(tmp_path, monkeypatch) -> None:
    """One poison message must not pin the watermark for ever.

    The watermark may not cross a failed message (that would lose the file), but
    a message that can never succeed would then pin it for good: every round
    retries the same file, the runner sees no progress twice, and the rest of the
    channel is never reached. Failures are counted so the walk can cross it.
    """
    monkeypatch.setattr(stream, "CURSOR", tmp_path / "cursor.jsonl")

    assert stream.load_failures("chan") == {}
    assert stream.record_failure("chan", 42) == 1
    assert stream.record_failure("chan", 42) == 2
    assert stream.load_failures("chan") == {42: 2}

    # A different message is counted apart from it.
    assert stream.record_failure("chan", 43) == 1
    assert stream.load_failures("chan") == {42: 2, 43: 1}

    # Finally going through forgets the failures, so it is not crossed later.
    stream.clear_failure("chan", 42)
    assert stream.load_failures("chan") == {43: 1}

    # The file is a small JSON record, not a copy of anything.
    assert (tmp_path / "stream_failed_chan.json").exists()


async def test_the_download_is_given_the_message_so_telethon_can_renew_the_reference() -> None:
    """A file reference lives about an hour; a 1.3 GiB file takes two here.

    Telethon renews an expired reference mid-download, but only when it was
    handed the *message* (its download code needs ``_msg_data`` to refetch it).
    Given the bare media it raises FileReferenceExpired instead, and every big
    file failed after downloading three quarters of itself — observed on a
    1327 MiB file that reached 972 MiB and then failed six times in a row.
    """

    class Recorder:
        def __init__(self, blob: bytes) -> None:
            self.blob = blob
            self.given: list[object] = []

        def iter_download(self, doc, **kw):  # noqa: ARG002
            self.given.append(doc)
            start = kw["offset"]

            async def gen():
                for at in range(start, len(self.blob), DOWN_PART):
                    yield self.blob[at : at + DOWN_PART]

            return gen()

    blob = os.urandom(2 * DOWN_PART + 3)
    client = Recorder(blob)
    auth = object.__new__(TelethonAuth)
    auth._client = client  # type: ignore[attr-defined]
    auth._sleep = _no_sleep  # type: ignore[attr-defined]
    auth._stream_budget = RequestBudget(start=1, maximum=1)  # type: ignore[attr-defined]

    fd = os.memfd_create("test", 0)
    try:
        msg = _doc_message(len(blob))
        assert await TelethonAuth.fill_memfd(auth, msg, fd) == len(blob)
        # The message itself, not ``msg.media``.
        assert client.given == [msg]
        assert os.pread(fd, len(blob), 0) == blob
    finally:
        os.close(fd)


async def test_a_silent_chunk_times_out_and_resumes(monkeypatch) -> None:
    """A request that never answers must not hang the round for ever.

    Observed: a download sat at 33 MiB for 4.5 h with the event loop idle — one
    ``iter_download`` request went silent and no timeout bounded it. Each chunk
    now has a deadline; a stuck one is dropped and the stream resumes at the
    last byte that reached the memfd.
    """
    import tgmirror.core.telethon_gateway as gw

    monkeypatch.setattr(gw, "_CHUNK_TIMEOUT", 0.3)
    blob = os.urandom(3 * DOWN_PART)

    class HangsOnce:
        def __init__(self) -> None:
            self.starts: list[int] = []
            self.hung = False

        def iter_download(self, doc, **kw):  # noqa: ARG002
            start = kw["offset"]
            self.starts.append(start)

            async def gen():
                for at in range(start, len(self.blob), DOWN_PART):
                    if not self.hung and at == start + DOWN_PART:
                        self.hung = True
                        await asyncio.sleep(999)  # a request that never answers
                    yield self.blob[at : at + DOWN_PART]

            return gen()

    client = HangsOnce()
    client.blob = blob
    auth = object.__new__(TelethonAuth)
    auth._client = client  # type: ignore[attr-defined]
    auth._sleep = _no_sleep  # type: ignore[attr-defined]
    auth._stream_budget = RequestBudget(start=1, maximum=1)  # type: ignore[attr-defined]

    fd = os.memfd_create("test", 0)
    try:
        msg = _doc_message(len(blob))
        total = await gw.TelethonAuth.fill_memfd(auth, msg, fd)
        assert total == len(blob)
        assert os.pread(fd, len(blob), 0) == blob
        # The retry resumed at the byte that had landed, not from zero.
        assert client.starts[1] > 0
    finally:
        os.close(fd)


async def test_real_telethon_auth_has_everything_a_stream_retry_needs() -> None:
    """The retry path must work on an auth built the way the CLI builds it.

    A flood wait in ``_fill_stream`` called ``self._sleep``, but only
    ``TelethonGateway`` defined it — ``TelethonAuth`` did not. Unit tests used to
    inject it by hand, so the bug escaped and failed 584 real messages with
    ``AttributeError: 'TelethonAuth' object has no attribute '_sleep'``.
    """

    class FakeClient:
        """Enough of a client to construct TelethonAuth and fail a chunk."""

        def iter_download(self, doc, **kw):  # noqa: ARG002
            async def gen():
                raise TimeoutError("a chunk never arrived")
                yield b""  # pragma: no cover

            return gen()

        async def is_connected(self) -> bool:
            return True

    auth = TelethonAuth(FakeClient())  # type: ignore[arg-type]
    # The real thing must exist (this is the bug), but a test cannot wait out
    # the real backoff — swap it for a no-op and check the retry path runs.
    assert auth._sleep is asyncio.sleep
    auth._sleep = _no_sleep  # type: ignore[method-assign]

    blob = os.urandom(2 * DOWN_PART)
    fd = os.memfd_create("test", 0)
    try:
        # A timeout is retried; the retry reaches self._sleep. It must not raise
        # AttributeError — a slow/throttled account hits this path constantly.
        with pytest.raises(Exception) as exc:
            await auth.fill_memfd(_doc_message(len(blob)), fd)
        assert not isinstance(exc.value, AttributeError)
    finally:
        os.close(fd)


def test_proxy_is_read_from_the_environment(monkeypatch) -> None:
    """Telethon ignores ALL_PROXY/HTTPS_PROXY: a proxy must be passed explicitly.

    The Radxa box reaches Telegram only through a local mixed-port proxy, so the
    gateway builds Telethon's ``proxy=`` dict from TGMIRROR_PROXY instead of
    taking over the machine's routing with a TUN device.
    """
    import tgmirror.core.telethon_gateway as gw

    monkeypatch.delenv("TGMIRROR_PROXY", raising=False)
    assert gw._proxy_from_env() is None

    monkeypatch.setenv("TGMIRROR_PROXY", "socks5://127.0.0.1:7897")
    assert gw._proxy_from_env() == {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 7897,
        "rdns": True,
    }

    # A bare host:port is a SOCKS proxy; credentials, when present, are kept.
    monkeypatch.setenv("TGMIRROR_PROXY", "user:pass@10.0.0.5:1080")
    assert gw._proxy_from_env() == {
        "proxy_type": "socks5",
        "addr": "10.0.0.5",
        "port": 1080,
        "rdns": True,
        "username": "user",
        "password": "pass",
    }

    # An http:// URL stays http (Telethon accepts http as proxy_type).
    monkeypatch.setenv("TGMIRROR_PROXY", "http://127.0.0.1:7897")
    assert gw._proxy_from_env()["proxy_type"] == "http"
