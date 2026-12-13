"""``lilyco`` command group: glue tgmirror's backup/restore to the kuake CLI.

This is a thin layer. tgmirror core stays untouched; see ``bridge/kuake.py``.
"""

from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path
from typing import Annotated

import typer

from tgmirror.bridge.kuake import (
    STATE_FILE,
    scan_media,
    upload_backup,
)
from tgmirror.bridge.stream import (
    clear_failure,
    extract_links,
    load_cursor,
    load_failures,
    load_watermark,
    media_filename,
    media_size,
    record_failure,
    save_watermark,
    share_folder_link,
    tg_link,
    upload_stream,
)
from tgmirror.cli.errors import run as run_command
from tgmirror.cli.runtime import Runtime

lilyco_app = typer.Typer(
    name="lilyco",
    help="Lilyco 扩展：搜集下载 + 转存酷夸网盘（基于 tgmirror backup）。",
    no_args_is_help=True,
)


def _backup_dir(path: Path) -> Path:
    path = path.expanduser()
    if not path.is_dir():
        raise typer.BadParameter(f"不是目录: {path}")
    return path


@lilyco_app.command("to-kuake")
def to_kuake(
    ctx: typer.Context,
    backup_dir: Annotated[
        Path,
        typer.Argument(
            help="tgmirror backup 产出的目录（含 media/）", callback=lambda p: _backup_dir(p)
        ),
    ],
    dest: Annotated[
        str, typer.Option("--dest", "-d", help="酷夸网盘目标目录（默认 /tg-resources）")
    ] = "/tg-resources",
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只列出将要上传的文件，不实际上传")
    ] = False,
    limit: Annotated[
        int | None, typer.Option("--limit", help="本次最多上传 N 个文件（0=不限）")
    ] = None,
    strict: Annotated[
        bool,
        typer.Option("--strict-hash", help="用内容 sha256 判重（慢但严格；默认用 size+mtime）"),
    ] = False,
) -> None:
    """把 backup 目录里的媒体文件转存到酷夸网盘（增量、可重复运行）。"""
    rt: Runtime = ctx.obj
    files = scan_media(backup_dir)
    typer.echo(f"媒体文件: {len(files)} 个 · 目标: {dest}")
    if not files:
        typer.echo("没有可上传的文件（确认 backup 目录里有 media/ 子目录）。")
        return
    if limit == 0:
        limit = None
    results = run_command(
        rt,
        _upload_async(backup_dir, dest, dry_run, limit, strict),
    )
    ok = sum(1 for r in results if r.ok)
    typer.echo(f"完成: {ok}/{len(results)} 成功")
    failed = [r for r in results if not r.ok]
    for r in failed[:5]:
        typer.echo(f"  失败: {r.media.path.name} — {r.detail}", err=True)
    if failed:
        raise typer.Exit(code=1)


async def _upload_async(backup_dir, dest, dry_run, limit, strict):
    # Upload is blocking I/O; keep it off the event loop via a thread.
    import asyncio

    return await asyncio.to_thread(
        upload_backup, backup_dir, dest, dry_run=dry_run, limit=limit, strict_hash=strict
    )


@lilyco_app.command("collect")
def collect(
    src: Annotated[str, typer.Argument(help="源频道，如 @channel 或数字 ID")],
    backup_dir: Annotated[Path, typer.Argument(help="保存目录（tgmirror backup 格式）")],
    media: Annotated[
        str,
        typer.Option("--media", help="媒体类型，逗号分隔: video,photo,audio,document（默认全部）"),
    ] = "",
    since: Annotated[str, typer.Option("--since", help="只取该日期之后，如 2024-01-01")] = "",
    to_kuake: Annotated[bool, typer.Option("--to-kuake", help="下载后立刻转存酷夸")] = False,
    dest: Annotated[str, typer.Option("--dest", help="酷夸目标目录")] = "/tg-resources",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="转存只 dry-run")] = False,
) -> None:
    """一键搜集：封装 tgmirror backup，可选随后转存酷夸。"""
    import asyncio
    import sys

    backup_dir = backup_dir.expanduser()
    # 直接用当前 python 的 -m tgmirror 调 backup，避免依赖 PATH；继承环境（含凭据 *_FILE）
    cmd = [sys.executable, "-m", "tgmirror", "backup", src, str(backup_dir), "--yes"]
    if media:
        for kind in [k.strip() for k in media.split(",") if k.strip()]:
            cmd += ["--media", kind]
    if since:
        cmd += ["--since", since]

    typer.echo(f"搜集: {src} → {backup_dir}")
    typer.echo(f"执行: {' '.join(cmd)}")

    def _run() -> int:
        proc = subprocess.run(cmd, check=False)
        return proc.returncode

    code = asyncio.run(asyncio.to_thread(_run))
    if code != 0:
        raise typer.Exit(code=code)
    typer.echo("搜集完成。")

    if to_kuake:
        typer.echo(f"转存酷夸 → {dest}")
        results = asyncio.run(asyncio.to_thread(upload_backup, backup_dir, dest, dry_run=dry_run))
        ok = sum(1 for r in results if r.ok)
        typer.echo(f"转存: {ok}/{len(results)} 成功")
        for r in [x for x in results if not x.ok][:5]:
            typer.echo(f"  失败: {r.media.path.name} — {r.detail}", err=True)
        if any(not x.ok for x in results):
            raise typer.Exit(code=1)


@lilyco_app.command("stream")
def stream(
    ctx: typer.Context,
    channel: Annotated[str, typer.Argument(help="频道用户名或 ID，如 zyzzz6 / lps999")],
    dest: Annotated[
        str, typer.Option("--dest", "-d", help="酷夸目标目录（默认 /tg-stream）")
    ] = "/tg-stream",
    limit: Annotated[
        int, typer.Option("--limit", help="最多处理 N 条消息（默认 20；0=全部）")
    ] = 20,
    links_only: Annotated[
        bool, typer.Option("--links-only", help="只提取文字里的网盘链接，不下载媒体")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只列出将要处理的内容")] = False,
    days: Annotated[int, typer.Option("--days", help="分享链接有效期天数（0=永久）")] = 0,
    delay: Annotated[
        float, typer.Option("--delay", help="每条媒体上传后的间隔秒数（默认 1.0，降低限速风险）")
    ] = 1.0,
    max_wait: Annotated[
        int,
        typer.Option("--max-wait", help="单次 FloodWait 最长等待秒数，超时则跳过该条（默认 300）"),
    ] = 300,
    idle_timeout: Annotated[
        int,
        typer.Option("--idle-timeout", help="单条媒体下载的空闲超时秒数，卡住则重试（默认 120）"),
    ] = 120,
    run_timeout: Annotated[
        int,
        typer.Option(
            "--run-timeout",
            help="本轮接收新消息的截止秒数（到点不再开新消息，在途文件继续跑完；默认 1800）",
        ),
    ] = 1800,
    give_up_after: Annotated[
        int,
        typer.Option(
            "--give-up-after",
            help="同一条消息连续失败多少轮后跳过它，避免一条坏消息卡死整条流水线（默认 5）",
        ),
    ] = 5,
    stall_timeout: Annotated[
        int,
        typer.Option(
            "--stall-timeout",
            help="整轮无任何进展多少秒后主动结束本轮（续跑不丢进度；默认 900）",
        ),
    ] = 900,
    mem_budget: Annotated[
        int,
        typer.Option(
            "--mem-budget",
            help="并发下载占用的内存上限 MiB（memfd 全在内存里；默认 2048）",
        ),
    ] = 2048,
) -> None:
    """零落盘：读频道消息→媒体流内存直传酷夸→返回分享链接+TG原链接。"""
    import asyncio

    from tgmirror.core.errors import FloodWait, SessionBusy

    rt: Runtime = ctx.obj
    iter_limit = None if limit == 0 else limit
    mem_budget_bytes = max(64, mem_budget) * 1024 * 1024

    async def _run():
        # Reuse tgmirror's own connection: OS session lock (no double-login),
        # credentials and error mapping all come for free.
        async with rt.connect(rt.config()) as conn:
            auth = conn.auth
            try:
                entity = await auth.resolve_entity(channel)
            except ValueError as exc:
                typer.echo(f"找不到频道 {channel}: {exc}", err=True)
                raise typer.Exit(code=2) from None
            uname = getattr(entity, "username", None)
            done = load_cursor()
            seen_ids: set[int] = set()
            ok_count = 0
            fail_count = 0
            # A message whose media could not be moved must NOT be crossed by the
            # watermark: the watermark is the resume point, so letting it pass a
            # failed file loses that file for good (observed: a 1327 MiB file that
            # kept meeting FLOOD_PREMIUM_WAIT was skipped and the watermark moved
            # below it, so the next round never looked at it again).
            failed_ids: set[int] = set()
            # A message that fails in this many rounds is left behind instead of
            # being retried forever. Without this, one poison message pins the
            # watermark above it and every later round re-reads the same file:
            # the runner sees "no progress" twice and gives up, and the rest of
            # the channel is never reached.
            max_failed_rounds = max(1, int(give_up_after))
            prior_failures = load_failures(channel)
            offset_id = load_watermark(channel)
            if offset_id:
                typer.echo(f"从水位线续跑（offset_id={offset_id}，跳过更新的历史）", err=True)
            # One public link for the whole folder (reused on later rounds).
            folder_share = None
            if not dry_run and not links_only:
                folder_share = await asyncio.to_thread(share_folder_link, dest, days, channel)
                if folder_share:
                    typer.echo(f"[分享] 目录链接: {folder_share}", err=True)
            lowest_seen = offset_id
            walked = 0  # messages visited this round (for periodic watermark saves)
            # Progress watchdog. Every wait inside the round is bounded, but a
            # combination of them (a sender that answers nothing, a queue that
            # never empties) could still leave the process idling forever with
            # nothing in the log — observed once, for hours. "Progress" is a
            # finished message or a moved watermark; if neither happens for
            # --stall-timeout, the round ends and the runner resumes from the
            # watermark that is already on disk.
            progress = [asyncio.get_running_loop().time()]
            deadline = asyncio.get_running_loop().time() + run_timeout

            def _past_deadline() -> bool:
                """True once the round should take no new work (in-flight continues)."""
                return stalled[0] or asyncio.get_running_loop().time() >= deadline

            def safe_watermark(lowest: int) -> int:
                """The resume point, never below a message whose media failed.

                Messages are walked newest -> oldest, so a failure at id N means
                every id >= N must stay reachable: resume just above the highest
                failed one.
                """
                if not failed_ids:
                    return lowest
                return max(lowest, max(failed_ids) + 1)

            def stamp() -> None:
                progress[0] = asyncio.get_running_loop().time()

            def on_bytes(done: int, total: int) -> None:
                """A downloaded chunk is progress even when no message finishes.

                At the account's throttled rate a 3 GiB file takes hours, and the
                watchdog used to see only finished messages: it ended the round,
                the memfd died with it, and the next round started that file
                again from zero.
                """
                if done > 0 and done < total:
                    stamp()

            stalled = [False]

            async def _watchdog() -> None:
                """Stop taking new work when nothing at all has moved for a while.

                Returning was not enough: the round kept walking history because
                only the hard --run-timeout ever ended it. Setting ``stalled``
                feeds the same soft deadline as that timeout, so a genuinely dead
                transfer ends the round while a slow big file keeps its bytes.
                """
                while True:
                    await asyncio.sleep(max(30, stall_timeout // 4))
                    idle = asyncio.get_running_loop().time() - progress[0]
                    if idle > stall_timeout:
                        typer.echo(
                            f"[看门狗] {int(idle)}s 无任何进展，本轮不再接收新消息",
                            err=True,
                        )
                        stalled[0] = True
                        return

            tasks: set[asyncio.Task] = set()
            in_flight_bytes = 0
            big_file_bytes = mem_budget_bytes // 3 or 1

            async def process(msg, size: int) -> None:
                nonlocal ok_count, fail_count, in_flight_bytes
                try:
                    res = None
                    for attempt in range(6):
                        try:
                            res = await upload_stream(
                                lambda fd, tick=None, _m=msg: auth.fill_memfd(_m, fd, tick),
                                msg,
                                dest,
                                uname=uname,
                                entity_id=entity.id,
                                dry_run=dry_run,
                                days=days,
                                idle_timeout=idle_timeout,
                                share_url=folder_share,
                                on_progress=on_bytes,
                            )
                            break
                        except FloodWait as fw:
                            wait = int(fw.seconds)
                            if wait > max_wait:
                                typer.echo(
                                    f"[限速] msg#{msg.id} 需等 {wait}s > --max-wait {max_wait}s，"
                                    f"跳过（下次重跑会续传）",
                                    err=True,
                                )
                                res = None
                                break
                            typer.echo(
                                f"[限速] 等待 {wait}s 后重试 msg#{msg.id}（第 {attempt + 1} 次）",
                                err=True,
                            )
                            await asyncio.sleep(wait + 1)
                            continue
                        except Exception as exc:  # transient network / Telethon internals
                            typer.echo(
                                f"[重试] msg#{msg.id} {type(exc).__name__}: "
                                f"{exc}（第 {attempt + 1} 次）",
                                err=True,
                            )
                            await asyncio.sleep(3)
                            continue

                    retry = 0
                    while res is not None and not res.ok and retry < 3:
                        retry += 1
                        typer.echo(f"[重试] msg#{msg.id} {res.detail}（第 {retry} 次）", err=True)
                        await asyncio.sleep(3)
                        try:
                            res = await upload_stream(
                                lambda fd, tick=None, _m=msg: auth.fill_memfd(_m, fd, tick),
                                msg,
                                dest,
                                uname=uname,
                                entity_id=entity.id,
                                dry_run=dry_run,
                                days=days,
                                idle_timeout=idle_timeout,
                                share_url=folder_share,
                                on_progress=on_bytes,
                            )
                        except Exception as exc:
                            typer.echo(
                                f"[重试失败] msg#{msg.id} {type(exc).__name__}: {exc}", err=True
                            )
                            break

                    if res is None:
                        fail_count += 1
                        failed_ids.add(msg.id)
                        record_failure(channel, msg.id)
                        return
                    prefix = "[媒体]" if res.ok else "[失败]"
                    line = f"{prefix} msg#{res.msg_id} {res.detail}"
                    if res.share_url:
                        line += f"\n    酷夸: {res.share_url}"
                    line += f"\n    TG:   {res.tg_url}"
                    typer.echo(line)
                    if res.ok:
                        ok_count += 1
                        clear_failure(channel, msg.id)
                        stamp()
                        if delay > 0 and not dry_run:
                            await asyncio.sleep(delay)
                    else:
                        fail_count += 1
                finally:
                    in_flight_bytes = max(0, in_flight_bytes - size)

            async def _wait_one() -> None:
                if tasks:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

            async def _drain() -> None:
                while tasks:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

            stream_iter = auth.iter_messages_stream(entity, limit=iter_limit, offset_id=offset_id)

            # A round must never end silently. Waiting for the next history message
            # is bounded: observation was every retry exhausted, then the whole
            # process idling in epoll_wait with no memfd and no kuake child for
            # hours. A stall ends the round so the runner resumes from the watermark.
            async def _bounded(source, idle: float):
                iterator = source.__aiter__()
                while True:
                    try:
                        # Bound the wait for the next message: a dead connection
                        # otherwise idles here forever with nothing logged.
                        async with asyncio.timeout(idle):
                            item = await iterator.__anext__()
                    except StopAsyncIteration:
                        return
                    yield item

            dog = asyncio.create_task(_watchdog())
            try:
                async for msg in _bounded(stream_iter, idle_timeout):
                    # --run-timeout is a soft deadline: no new message starts
                    # after it, but a file already downloading is not cancelled.
                    # A hard cancel threw away hours of a big file (the memfd
                    # dies with the process) at the account's throttled rate,
                    # and the next round began the same file at zero.
                    if _past_deadline():
                        typer.echo(
                            "[截止] 到本轮截止时间，不再接收新消息，等在途文件完成",
                            err=True,
                        )
                        break
                    # Every message is walked newest→oldest: track the lowest id seen
                    # so a resume starts here instead of re-walking the whole history.
                    lowest_seen = msg.id
                    walked += 1
                    stamp()
                    # Save the resume point every 50 messages (survives --run-timeout).
                    if walked % 50 == 0:
                        save_watermark(channel, lowest_seen)
                    # 1) 文字链接（永远不落盘）
                    links = extract_links(msg.text or "")
                    for url in links:
                        typer.echo(f"[链接] {url}  ← {tg_link(entity.id, msg.id, uname)}")

                    if links_only or not msg.media:
                        continue
                    if msg.id in done or msg.id in seen_ids:
                        typer.echo(f"[跳过] msg#{msg.id} 已转存")
                        continue
                    if prior_failures.get(msg.id, 0) >= max_failed_rounds:
                        typer.echo(
                            f"[放弃] msg#{msg.id} 已失败 {prior_failures[msg.id]} 轮，"
                            f"跳过（见 stream_failed_*.json）",
                            err=True,
                        )
                        seen_ids.add(msg.id)
                        continue
                    # A web-page preview also carries `msg.media`, but there is no file to move.
                    if media_filename(msg) is None:
                        seen_ids.add(msg.id)
                        continue
                    seen_ids.add(msg.id)

                    # --- bounded concurrency: downloads/kuake uploads run in parallel,
                    # but every in-flight file lives in a memfd (i.e. RAM), so a byte
                    # budget and a "big file alone" rule keep memory predictable.
                    size = media_size(msg)
                    if size > big_file_bytes:
                        # A big file must not stall the queue behind it: let the small
                        # files already downloading finish, then start it alone.
                        while tasks:
                            await _wait_one()
                    while in_flight_bytes + size > mem_budget_bytes and tasks:
                        await _wait_one()
                    in_flight_bytes += size
                    task = asyncio.create_task(process(msg, size))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)

                    # Barrier every 50 messages: watermark may only advance once
                    # everything above it has really finished (safe on crash).
                    if walked % 50 == 0:
                        await _drain()
                        save_watermark(channel, lowest_seen)

            except TimeoutError:
                typer.echo(
                    f"[超时] {idle_timeout}s 收不到下一条历史消息，结束本轮以便续跑",
                    err=True,
                )
            finally:
                dog.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dog
            await _drain()
            skipped = len(seen_ids) - ok_count - fail_count
            # Persist the resume point so the next round continues from here.
            resume = safe_watermark(lowest_seen)
            if resume and resume != offset_id:
                save_watermark(channel, resume)
            typer.echo(
                f"\n[完成] 成功 {ok_count}，失败 {fail_count}，跳过 {skipped}，水位线={lowest_seen}"
            )

    try:
        asyncio.run(_run())
    except TimeoutError:
        # --run-timeout is not a hard cancel any more (see the deadline in the
        # walk); this is the idle timeout on reading history.
        typer.echo("[超时] 读取历史消息超时，退出以便续跑（游标已保存）", err=True)
        raise typer.Exit(code=3) from None
    except SessionBusy:
        typer.echo("session 已被其它工具占用（如 tg-uk），请先关闭后再运行。", err=True)
        raise typer.Exit(code=1) from None
    except Exception as exc:
        typer.echo(f"stream 失败: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@lilyco_app.command("status")
def status(
    backup_dir: Annotated[
        Path, typer.Argument(help="backup 目录", callback=lambda p: _backup_dir(p))
    ],
) -> None:
    """查看某 backup 目录的媒体/上传状态。"""
    files = scan_media(backup_dir)
    total = sum(f.size for f in files)
    typer.echo(f"目录: {backup_dir}")
    typer.echo(f"媒体: {len(files)} 个 · {total / 1024 / 1024:.1f} MiB")
    typer.echo(f"上传游标: {STATE_FILE}")
    if STATE_FILE.exists():
        typer.echo(f"游标记录: {sum(1 for _ in STATE_FILE.open(encoding='utf-8') if _.strip())} 条")
    else:
        typer.echo("游标记录: 0 条（尚未上传过）")
