"""Keep the unified offline suite and its child interpreters away from live state."""

import ipaddress
import os
import socket
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROTECTED_COMPONENTS = {".quant-v080", ".quant-v080-venv", ".hermes", ".quant-research-data"}
DIRECTORY_OPERATIONS = {"os.mkdir", "os.remove", "os.rmdir"}
SOCKET = {"socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"}


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (ValueError, TypeError):
        return False


def outside_loopback():
    log = os.environ.get("PHASE01_AUDIT_MARKER")
    if log:
        with open(log, "a", encoding="utf-8") as marker:
            marker.write("Non-loopback network attempt\n")
    raise PermissionError("PHASE01_NON_LOOPBACK_NETWORK")


def protect_file(value, dir_fd=None):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    value = os.fsdecode(value)
    if value.startswith("file:"):
        value = unquote(urlsplit(value).path)
    if dir_fd not in (None, -1) and not os.path.isabs(value):
        value = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), value)
    path = Path(os.path.realpath(value))
    if PROTECTED_COMPONENTS.intersection(path.parts):
        raise PermissionError("OFFLINE_QA_PROTECTED_PATH")
    if any(part.casefold().replace("-", "_").startswith("final_holdout") for part in path.parts):
        synthetic_root = os.environ.get("QUANT_QA_SYNTHETIC_ROOT")
        if not synthetic_root or not path.is_relative_to(synthetic_root):
            raise PermissionError("OFFLINE_QA_PROTECTED_PATH")


def guard(event, args):
    if event in {"open", "os.listdir", "os.scandir", "sqlite3.connect"}:
        protect_file(args[0])
    if event in DIRECTORY_OPERATIONS:
        protect_file(args[0], args[-1])
    if event == "os.rename":
        source, target, source_fd, target_fd = args
        protect_file(source, source_fd)
        protect_file(target, target_fd)
    if event in SOCKET and args[0].family in {socket.AF_INET, socket.AF_INET6}:
        peer = args[1]
        if peer is not None and (not isinstance(peer, tuple) or not loopback(peer[0])):
            outside_loopback()
    if event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"} and not loopback(args[0]):
        outside_loopback()
    if event == "socket.getnameinfo" and not loopback(args[0][0]):
        outside_loopback()
    if event == "subprocess.Popen" and os.path.basename(os.fsdecode(args[0])) == "getent":
        outside_loopback()


_installed = False


def install():
    global _installed
    if not _installed:
        sys.addaudithook(guard)
        _installed = True
