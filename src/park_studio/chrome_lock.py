"""专用 Chrome 的跨进程互斥锁。

Park Studio（采数、填表）与 Park Studio OPS（评论、群）共用同一个 Chrome。两边同时操作会互相抢焦点，
填表可能写进错误的页面。锁按 Chrome Profile 区分；进程异常退出时由操作系统自动释放。
同一进程内可重入，进程内的并发由各自的调度器负责。

本文件在 park-studio 与 park-studio-ops 中内容相同，修改时请同步。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class ChromeBusyError(RuntimeError):
    pass


_guard = threading.Lock()
_held: dict[str, list[int]] = {}  # 锁文件 -> [文件描述符, 持有次数]


def _path(profile: str | Path) -> Path:
    p = Path(profile).expanduser().resolve()
    return p.with_name(p.name + ".lock")


def try_acquire(profile: str | Path) -> bool:
    path = _path(profile)
    with _guard:
        entry = _held.get(str(path))
        if entry:
            entry[1] += 1
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _try_lock(fd)
        except OSError:
            os.close(fd)
            return False
        _held[str(path)] = [fd, 1]
        return True


def release(profile: str | Path) -> None:
    key = str(_path(profile))
    with _guard:
        entry = _held.get(key)
        if not entry:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            os.close(entry[0])
            del _held[key]


@asynccontextmanager
async def hold(profile: str | Path, *, other: str, wait_s: float = 20.0) -> AsyncIterator[Any]:
    """等到专用 Chrome 空闲再继续；超过 wait_s 仍被占用则抛出 ChromeBusyError。"""
    deadline = time.monotonic() + wait_s
    while not try_acquire(profile):
        if time.monotonic() >= deadline:
            raise ChromeBusyError(f"{other} 正在使用专用 Chrome，请等它完成后再试")
        await asyncio.sleep(0.4)
    try:
        yield
    finally:
        release(profile)
