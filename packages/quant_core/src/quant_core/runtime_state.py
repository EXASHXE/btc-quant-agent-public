"""Leaf operator/radar path resolution, locks, dir-walk guards, and UTC timestamp parsing."""

from __future__ import annotations

import fcntl
import os
import pwd
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quant_transport.routes import SourceBlocked, require
from quant_transport.scope import absolute_path, open_directory, secure_dir_stat


def _configured_paths():
    if os.environ.get("QUANT_RUNTIME_CONFIG"):
        from quant_runtime import RuntimePaths

        return RuntimePaths.configured()
    return None


def state_path(state=None) -> Path:
    if state is not None:
        return absolute_path(state)
    paths = _configured_paths()
    if paths is not None:
        return paths.operator
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".quant-v080"


def private_state(path: Path) -> Path:
    with open_directory(path.parent) as parent:
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with open_directory(path) as fd:
        secure_dir_stat(os.fstat(fd))
    return path


def radar_state_path(operator_state: Path) -> Path:
    """Resolve the production journal separately from explicit offline state."""
    paths = _configured_paths()
    if paths is not None and operator_state == paths.operator:
        return paths.radar
    return operator_state.with_name(operator_state.name + "-radar-v2")


def radar_feishu_config(state: Path) -> Path:
    paths = _configured_paths()
    if paths is not None and paths.profile != "legacy" and state == paths.operator:
        return paths.config / "credentials" / "radar-feishu.json"
    return state / "feishu.json"


@contextmanager
def scan_lock(path: Path):
    with open_directory(path) as parent:
        secure_dir_stat(os.fstat(parent))
        fd = os.open(
            ".operator.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                "OPERATOR_LOCK_PERMISSIONS",
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SourceBlocked("ACTIVE_SCAN_LOCKED") from exc
            yield
        finally:
            os.close(fd)


def check_no_git_marker(dir_fd: int, *, error_cls: type[Exception] = ValueError) -> None:
    try:
        os.stat(".git", dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise error_cls("FORBIDDEN_GIT_CHECKOUT")


@contextmanager
def open_dir_chain(
    target: Path,
    *,
    error_cls: type[Exception] = ValueError,
    map_error: Callable[[OSError, int, str], Exception] | None = None,
) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for child in target.parts[1:]:
            check_no_git_marker(fd, error_cls=error_cls)
            try:
                next_fd = os.open(child, flags, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if map_error is not None:
                    raise map_error(exc, fd, child) from exc
                raise
            os.close(fd)
            fd = next_fd
        check_no_git_marker(fd, error_cls=error_cls)
        yield fd
    finally:
        os.close(fd)


def parse_utc_iso8601(
    value: object,
    field_name: str,
    *,
    error_cls: type[Exception] = ValueError,
) -> datetime:
    if type(value) is not str or not value or any(ch.isspace() for ch in value):
        raise error_cls("INVALID_UTC_TIMESTAMP", field_name)
    if not value.endswith(("Z", "+00:00")):
        raise error_cls("INVALID_UTC_TIMESTAMP", f"{field_name} must end with Z or +00:00")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise error_cls("INVALID_UTC_TIMESTAMP", f"{field_name}: {exc}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise error_cls("INVALID_UTC_TIMESTAMP", f"{field_name} offset != 0")
    return parsed.astimezone(UTC)
