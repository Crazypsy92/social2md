"""跨平台排他文件锁：Unix 使用 fcntl，Windows 使用 msvcrt。"""

from __future__ import annotations

from typing import IO

try:
    import fcntl
except ImportError:  # Windows 没有 fcntl
    fcntl = None


def lock_exclusive(handle: IO) -> None:
    """对已打开的锁文件加非阻塞排他锁；已被占用时抛出 BlockingIOError。"""
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return

    import msvcrt

    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise BlockingIOError(str(exc)) from exc
