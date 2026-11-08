"""Crash-safe, concurrency-safe file writes for baseline/run/index.

A cron job killed mid-write must not leave a half-written index
(which modeldrift would then — correctly — refuse as corrupt, and
the weekly history would be stuck). Writes go to a private temp
file in the same directory, are fsynced, then atomically renamed
over the target. Read-modify-write sections (the index upsert) hold
an exclusive lock so two overlapping runs cannot lose each other's
entry.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover — Windows
    fcntl = None  # type: ignore[assignment]

LOCK_TIMEOUT_S = 30.0
STALE_LOCK_S = 120.0


def load_json(path: str | Path):
    """Read a JSON file the way a Windows user may have saved it.

    A UTF-8 byte-order mark (Notepad adds one) is accepted. Raises
    ValueError for anything that is not JSON -- including invalid
    UTF-8 bytes and nesting so deep it overflows the parser -- and
    OSError for read problems; callers turn both into plain errors.
    """
    import json
    raw = Path(path).read_bytes()
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except RecursionError:
        raise ValueError("nested too deeply to read") from None


def _attempts() -> int:
    return 10 if os.name == "nt" else 1


def _replace(src: Path, dst: Path) -> None:
    """os.replace, retried briefly on Windows, where replacing a file
    that another process (editor, antivirus, indexer) holds open
    raises PermissionError for a moment. Not run on Windows (static
    review only). On POSIX a PermissionError is real: raised at once."""
    attempts = _attempts()
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def atomic_write_text(path: str | Path, text: str, mode: int = 0o600) -> None:
    p = Path(path)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_BINARY", 0), mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):  # best effort (e.g. Windows)
        os.chmod(p, mode)


@contextlib.contextmanager
def file_lock(path: str | Path):
    """Exclusive advisory lock on `<path>.lock`.

    POSIX: flock (released by the kernel if the process dies).
    Elsewhere: an O_EXCL lock file with stale-lock takeover.
    Raises TimeoutError rather than waiting forever.
    """
    lock_path = Path(str(path) + ".lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    if fcntl is not None:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"could not lock {lock_path}")
                    time.sleep(0.02)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return
    while True:  # pragma: no cover — non-POSIX path
        try:
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - lock_path.stat().st_mtime > STALE_LOCK_S:
                    os.unlink(lock_path)
                    continue
            if time.monotonic() > deadline:
                raise TimeoutError(f"could not lock {lock_path}")
            time.sleep(0.05)
    try:  # pragma: no cover
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock_path)
