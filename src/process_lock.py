"""Process-wide exclusive lock used by every JPS ETL entry point."""

from __future__ import annotations

import fcntl
import os
import shlex
from datetime import datetime
from pathlib import Path
from typing import TextIO


class AlreadyRunningError(RuntimeError):
    """Raised when another JPS ETL process already owns the lock."""


def acquire_process_lock(lock_path: os.PathLike[str] | str) -> TextIO:
    """Acquire the non-blocking ETL lock and return its open file handle."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+", encoding="utf-8")

    try:
        # flock はファイルが存在するかではなく、開いているファイル記述子に対して
        # ロックを保持します。そのためプロセスが異常終了・kill・再起動した場合も
        # OSが自動的にロックを解放し、古いPIDファイルだけが残る問題を避けられます。
        # LOCK_NB により、先行バッチの終了を無期限に待たず即座に重複起動を検知します。
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        lock_file.seek(0)
        owner = lock_file.read().strip() or "owner information unavailable"
        lock_file.close()
        raise AlreadyRunningError(
            f"Another JPS ETL process is already running ({owner})."
        ) from error

    # この内容はロック判定には使用せず、運用時に所有プロセスと開始時刻を
    # 確認するための診断情報としてのみ保存します。ロック自体は上記flockです。
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(
        f"pid={os.getpid()} "
        f"started={datetime.now().astimezone().isoformat()} "
        f"command={shlex.join(os.sys.argv)}\n"
    )
    lock_file.flush()
    os.fsync(lock_file.fileno())
    return lock_file


def release_process_lock(lock_file: TextIO) -> None:
    """Release a lock returned by :func:`acquire_process_lock`."""
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    finally:
        lock_file.close()
