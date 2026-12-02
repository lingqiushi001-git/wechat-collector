from __future__ import annotations

import errno
import hashlib
import os
import re
import sys
import tempfile
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path


class LockBusyError(OSError):
    pass


def lock_name(data_dir: Path) -> str:
    identity = unicodedata.normalize("NFC", os.path.normcase(str(data_dir.resolve())))
    if sys.platform == "darwin":
        identity = identity.casefold()
    return hashlib.sha256(os.fsencode(identity)).hexdigest() + ".lock"


@contextmanager
def file_lock(path: Path):
    if path.is_symlink():
        raise OSError("锁文件不得是符号链接")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "r+b", buffering=0) as handle:
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                handle.write(b"\0")
            handle.seek(0)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise LockBusyError("写锁已被占用") from exc
                raise
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise LockBusyError("写锁已被占用") from exc
                raise
        yield


@contextmanager
def data_lock(data_dir: Path, lock_dir: Path, shared_dir: Path | None = None):
    name = lock_name(data_dir)
    with ExitStack() as stack:
        if shared_dir is not None and shared_dir != lock_dir:
            stack.enter_context(file_lock(shared_dir / name))
        stack.enter_context(file_lock(lock_dir / name))
        stack.enter_context(file_lock(lock_dir / 'state.lock'))
        yield


def _temporary_prefix(path: Path) -> str:
    digest = hashlib.sha256(os.fsencode(path.name)).hexdigest()[:16]
    return ".wechat-collector-" + digest + "-"


def discard_interrupted_writes(directory: Path, target: Path | None = None) -> None:
    prefix = _temporary_prefix(target) if target is not None else r"\.wechat-collector-[0-9a-f]{16}-"
    if target is not None:
        prefix = re.escape(prefix)
    pattern = re.compile(prefix + r"[a-z0-9_]{8}\.tmp")
    if directory.is_dir():
        for path in directory.iterdir():
            if pattern.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)


def atomic_write_text(path: Path, content: str) -> None:
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    atomic_write_bytes(path, normalized.encode("utf-8"))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent,
            prefix=_temporary_prefix(path), suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
