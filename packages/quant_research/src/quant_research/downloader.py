"""Opt-in acquisition of checksum-bound Binance USD-M static archives."""

import os
import re
import ssl
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import islice
from pathlib import Path, PurePosixPath
from threading import Event, Lock, local
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from ._common import FRAMES, SYMBOLS, ResearchError, local_path
from .validation import WARMUP_START, package2_plan

HOST = "https://data.binance.vision"
PREFIX = "data/futures/um"
DEFAULT_ROOT = Path("~/.quant-research-data")
TOKEN = "AUTHORIZE_DATA_VISION_DOWNLOAD"
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_CHECKSUM_BYTES = 512
RATE_INTERVAL_SECONDS = 0.125
WORKERS = 6
NETWORK_TIMEOUT = 30
CHECKSUM = re.compile(rb"([0-9a-fA-F]{64}) [ *]([a-zA-Z0-9_.-]+)\r?\n?\Z")


@dataclass(frozen=True, slots=True)
class ArchiveObject:
    family: str
    symbol: str
    period: str

    @property
    def required(self):
        return self.family != "metrics"

    @property
    def path(self):
        if self.symbol not in SYMBOLS or self.family not in {*FRAMES, "fundingRate", "metrics"}:
            raise ResearchError("Unsupported Data Vision archive")
        date_format = "%Y-%m" if self.required else "%Y-%m-%d"
        stamp = datetime.strptime(self.period, date_format)
        if self.period != stamp.strftime(date_format):
            raise ResearchError("Use the exact Data Vision calendar period format")
        frequency = "monthly" if self.required else "daily"
        leaf = f"{self.symbol}-{self.family}-{self.period}.zip"
        parent = PurePosixPath(PREFIX, frequency)
        if self.family in FRAMES:
            return parent / "klines" / self.symbol / self.family / leaf
        return parent / self.family / self.symbol / leaf


def objects():
    start = datetime.fromtimestamp(WARMUP_START // 1000, UTC).date()
    end = datetime.fromtimestamp(package2_plan().final_holdout.end_ms // 1000, UTC).date()
    days = (end - start).days
    for offset in reversed(range(days)):
        day = start + timedelta(days=offset)
        if day.day == 1:
            for symbol in SYMBOLS:
                for family in (*FRAMES, "fundingRate"):
                    yield ArchiveObject(family, symbol, day.strftime("%Y-%m"))
    for offset in reversed(range(days)):
        day = start + timedelta(days=offset)
        for symbol in SYMBOLS:
            yield ArchiveObject("metrics", symbol, day.isoformat())


def external_root(path):
    root = local_path(path)
    if any((folder / ".git").exists() for folder in (root, *root.parents)):
        raise ResearchError("Data Vision research artifacts must be outside Git checkouts")
    return root


def archive_location(root, item):
    expected = root.joinpath("archives", *item.path.parts)
    sidecar = expected.with_name(expected.name + ".CHECKSUM")
    if expected.resolve() != expected or sidecar.resolve() != sidecar:
        raise ResearchError("Data Vision archives must not use symbolic links")
    return expected, sidecar


def checksum_digest(content, name):
    match = CHECKSUM.fullmatch(content)
    if not match or match[2].decode("ascii") != name:
        raise ResearchError(f"Invalid SHA-256 checksum sidecar for {name}")
    return match[1].decode("ascii").lower()


def file_digest(path):
    result = sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(128 * 1024):
            result.update(chunk)
    return result.hexdigest()


def verify_archive(path, sidecar):
    with sidecar.open("rb") as stream:
        checksum = checksum_digest(stream.read(MAX_CHECKSUM_BYTES + 1), path.name)
    if path.stat().st_size > MAX_ZIP_BYTES or file_digest(path) != checksum:
        raise ResearchError(f"SHA-256 verification failed for {path.name}")
    return checksum


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ArchiveUnavailable(ResearchError):
    def __init__(self, path, status):
        self.path = str(path)
        self.status = status
        super().__init__(f"Data Vision HTTP {status} for {path}")


class DownloadStopped(Exception):
    """Another download worker encountered a blocking response."""


class ArchiveClient:
    def __init__(self):
        self.context = ssl.create_default_context()
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.worker = local()
        self.next_request = 0.0
        self.rate_lock = Lock()
        self.stopped = Event()

    def _rate_slot(self):
        with self.rate_lock:
            while not self.stopped.is_set():
                delay = self.next_request - monotonic()
                if delay <= 0:
                    self.next_request = monotonic() + RATE_INTERVAL_SECONDS
                    return
                self.stopped.wait(delay)
            raise DownloadStopped

    def fetch(self, item, target, *, checksum=False, probe=False):
        path = item.path
        if checksum:
            path = path.with_name(path.name + ".CHECKSUM")
        url = f"{HOST}/{path.as_posix()}"
        self._rate_slot()
        if not hasattr(self.worker, "opener"):
            self.worker.opener = build_opener(NoRedirect(), HTTPSHandler(context=self.context))
        headers = {"Accept-Encoding": "identity"}
        if probe:
            headers["Range"] = "bytes=0-0"
        request = Request(url, method="GET", headers=headers)
        maximum = MAX_CHECKSUM_BYTES if checksum else MAX_ZIP_BYTES
        total = 0
        try:
            with self.worker.opener.open(request, timeout=NETWORK_TIMEOUT) as response:
                expected = (200, 206) if probe else (200,)
                if response.geturl() != url or response.status not in expected:
                    raise ResearchError("Unexpected Data Vision response or route")
                if probe:
                    return
                while data := response.read(128 * 1024):
                    total += len(data)
                    if total > maximum:
                        raise ResearchError(f"Data Vision object exceeds byte bound for {path}")
                    target.write(data)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise ArchiveUnavailable(path, status) from exc
        except (URLError, TimeoutError) as exc:
            raise ResearchError(f"Data Vision connection failed for {path}: {exc}") from exc


def _acquire(client, root, item):
    path, sidecar = archive_location(root, item)
    if path.exists() and sidecar.exists():
        return verify_archive(path, sidecar)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".download-", dir=path.parent) as scratch:
        temp_zip = Path(scratch, path.name)
        temp_checksum = Path(scratch, sidecar.name)
        if sidecar.exists():
            temp_checksum.write_bytes(sidecar.read_bytes())
        else:
            with temp_checksum.open("wb") as stream:
                try:
                    client.fetch(item, stream, checksum=True)
                except ArchiveUnavailable as exc:
                    if item.required or exc.status != 404 or path.exists():
                        raise
                    # Only an absent metrics ZIP establishes an unpublished day.
                    client.fetch(item, None, probe=True)
                    raise
            checksum_digest(temp_checksum.read_bytes(), path.name)
        if path.exists():
            verify_archive(path, temp_checksum)
        else:
            with temp_zip.open("wb") as stream:
                client.fetch(item, stream)
            verify_archive(temp_zip, temp_checksum)
            os.link(temp_zip, path)
        if not sidecar.exists():
            os.link(temp_checksum, sidecar)
    return verify_archive(path, sidecar)


def _download_schedule(client, root, schedule):
    acquired = {}
    missing = []
    blocking_error = None

    def fetch_one(item):
        try:
            return _acquire(client, root, item)
        except ArchiveUnavailable as exc:
            if exc.status == 404 and not item.required and not exc.path.endswith(".CHECKSUM"):
                return None
            client.stopped.set()
            raise
        except (OSError, ResearchError):
            client.stopped.set()
            raise

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        schedule = iter(schedule)
        active = {pool.submit(fetch_one, item): item for item in islice(schedule, WORKERS)}
        try:
            while active:
                ready, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in ready:
                    item = active.pop(future)
                    key = item.path.as_posix()
                    try:
                        checksum = future.result()
                        if checksum is None:
                            missing.append(key)
                        else:
                            acquired[key] = checksum
                    except DownloadStopped:
                        pass
                    except ArchiveUnavailable as exc:
                        if blocking_error is None:
                            blocking_error = {
                                "object": exc.path,
                                "http_status": exc.status,
                                "message": str(exc),
                            }
                    except (OSError, ResearchError) as exc:
                        if blocking_error is None:
                            blocking_error = {"object": key, "message": str(exc)}
                if not client.stopped.is_set():
                    for item in islice(schedule, WORKERS - len(active)):
                        active[pool.submit(fetch_one, item)] = item
        finally:
            client.stopped.set()
    return {
        "archive_files_verified": len(acquired),
        "verified": acquired,
        "unpublished_metrics": sorted(missing),
        "blocking_error": blocking_error,
    }


def download(*, opt_in=False, authorization=None, root=DEFAULT_ROOT, schedule=None):
    if not opt_in or authorization != TOKEN:
        raise ResearchError(f"Downloads require explicit --opt-in and --authorization {TOKEN}")
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise ResearchError("Data Vision network is disabled during pytest")
    root = external_root(root)
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".data-vision-download.lock"
    with lock.open("x"):
        pass
    try:
        return _download_schedule(
            ArchiveClient(), root, objects() if schedule is None else schedule
        )
    finally:
        lock.unlink()
