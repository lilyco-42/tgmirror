"""``lilyco`` command group: glue tgmirror's backup/restore to the kuake CLI.

This is a thin layer. tgmirror core stays untouched; see ``bridge/kuake.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Annotated

import typer

from tgmirror.bridge.kuake import (
    STATE_FILE,
    scan_media,
    upload_backup,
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
        Path, typer.Argument(help="tgmirror backup 产出的目录（含 media/）", callback=lambda p: _backup_dir(p))
    ],
    dest: Annotated[
        str, typer.Option("--dest", "-d", help="酷夸网盘目标目录（默认 /tg-resources）")
    ] = "/tg-resources",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只列出将要上传的文件，不实际上传")] = False,
    limit: Annotated[
        int | None, typer.Option("--limit", help="本次最多上传 N 个文件（0=不限）")
    ] = None,
    strict: Annotated[
        bool, typer.Option("--strict-hash", help="用内容 sha256 判重（慢但严格；默认用 size+mtime）")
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
    ctx: typer.Context,
    src: Annotated[str, typer.Argument(help="源频道，如 @channel 或数字 ID")],
    backup_dir: Annotated[
        Path, typer.Argument(help="保存目录（tgmirror backup 格式）")
    ],
    media: Annotated[
        str,
        typer.Option("--media", help="媒体类型，逗号分隔: video,photo,audio,document（默认全部）"),
    ] = "",
    since: Annotated[str, typer.Option("--since", help="只取该日期之后，如 2024-01-01")] = "",
    to_kuake: Annotated[
        bool, typer.Option("--to-kuake", help="下载后立刻转存酷夸")
    ] = False,
    dest: Annotated[str, typer.Option("--dest", help="酷夸目标目录")] = "/tg-resources",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="转存只 dry-run")] = False,
) -> None:
    """一键搜集：封装 tgmirror backup，可选随后转存酷夸。"""
    import asyncio
    import shutil
    import sys

    rt: Runtime = ctx.obj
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
        results = asyncio.run(
            asyncio.to_thread(upload_backup, backup_dir, dest, dry_run=dry_run)
        )
        ok = sum(1 for r in results if r.ok)
        typer.echo(f"转存: {ok}/{len(results)} 成功")
        for r in [x for x in results if not x.ok][:5]:
            typer.echo(f"  失败: {r.media.path.name} — {r.detail}", err=True)
        if any(not x.ok for x in results):
            raise typer.Exit(code=1)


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
