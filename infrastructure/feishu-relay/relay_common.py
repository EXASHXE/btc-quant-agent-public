"""Local file, credential, and binding checks for Feishu gateway profiles."""

from __future__ import annotations

import fcntl
import os
import re
import stat
from hashlib import sha256
from pathlib import Path

from quant_agent_bridge._primitives import BridgeError
from quant_transport.http_entity import json_body

MAX_CONFIG_BYTES = 32_768
MAX_CREDENTIAL_BYTES = 16_384


def _read_private_file(path: Path, *, max_bytes=MAX_CONFIG_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > max_bytes
        ):
            raise BridgeError("FEISHU_RELAY_PRIVATE_FILE_INVALID")
        data = os.read(fd, max_bytes + 1)
        if len(data) > max_bytes:
            raise BridgeError("FEISHU_RELAY_PRIVATE_FILE_INVALID")
        return data
    finally:
        os.close(fd)


def _read_credential(directory: Path, name: str) -> bytes:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,95}", name):
        raise BridgeError("FEISHU_RELAY_CREDENTIAL_NAME_INVALID")
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dinfo = os.fstat(dfd)
        if not stat.S_ISDIR(dinfo.st_mode) or dinfo.st_uid != 0 or stat.S_IMODE(dinfo.st_mode) not in (0o500, 0o700):
            raise BridgeError("FEISHU_RELAY_CREDENTIAL_DIRECTORY_INVALID")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_nlink != 1
                or not 32 <= info.st_size <= MAX_CREDENTIAL_BYTES
            ):
                raise BridgeError("FEISHU_RELAY_CREDENTIAL_INVALID")
            data = os.read(fd, MAX_CREDENTIAL_BYTES + 1)
            if len(data) != info.st_size:
                raise BridgeError("FEISHU_RELAY_CREDENTIAL_INVALID")
            return data
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def _private_directory(path: Path, *, create=False) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise BridgeError("FEISHU_RELAY_STATE_DIRECTORY_INVALID")
    return path


def _lock_single_consumer(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(path.parent.stat().st_mode) != 0o700 or path.parent.stat().st_uid != 0:
        raise BridgeError("FEISHU_RELAY_LOCK_DIRECTORY_INVALID")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        os.close(fd)
        raise BridgeError("FEISHU_RELAY_LOCK_FILE_INVALID")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise BridgeError("FEISHU_RELAY_ALREADY_RUNNING") from exc
    return fd


def load_config(path, schema):
    raw = _read_private_file(path)
    config = json_body(raw)
    if (type(config) is not dict or config.get("schema") != schema
            or type(config.get("enabled")) is not bool
            or type(config.get("environments")) is not dict):
        raise BridgeError("FEISHU_RELAY_CONFIG_INVALID")
    return raw, config


def binding_current(*pins):
    try:
        return all(sha256(_read_private_file(path)).hexdigest() == digest for path, digest in pins)
    except (OSError, ValueError, BridgeError):
        return False


def read_app_identity(credentials, credential):
    app = json_body(_read_credential(credentials, credential))
    if (type(app) is not dict or type(app.get("app_id")) is not str
            or not app["app_id"].startswith("cli_") or type(app.get("app_secret")) is not str
            or not app["app_secret"] or app.get("receive_id_type") != "chat_id"):
        raise BridgeError("FEISHU_RELAY_APP_IDENTITY_INVALID")
    return app
