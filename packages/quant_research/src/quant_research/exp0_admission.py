"""Offline admission for scope-pinned, canonical research projections."""

import json
import os
import re
import stat
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from types import MappingProxyType

from ._common import FRAMES, FUNDING_GRACE, SYMBOLS, ResearchError, decimal, digest_text
from .data_store import MarketTape
from .records import Funding, Kline, OpenInterest

ADMISSION_DOMAIN = "QUANT/EXP0/ADMISSION/V1"
RESULT_DOMAIN = "QUANT/EXP0/RESULT/V1"
SYNTHETIC_SCOPE = "EXP0_SYNTHETIC_ONLY"
DEV_STAGE2A_SCOPE = "EXP0_DEV_STAGE2A_V1"
DEV_STAGE2A_VENUE = "BINANCE_USDM"
DEV_ARCHIVE_SOURCE = "BINANCE_USDM_ARCHIVE"
DEV_FILTER_SOURCE = "BINANCE_USDM_INSTRUMENT_REFERENCE"
DEV_FILTER_FIDELITY = "EFFECTIVE_REFERENCE"
SCOPE_VENUES = MappingProxyType(
    {SYNTHETIC_SCOPE: "SYNTHETIC", DEV_STAGE2A_SCOPE: DEV_STAGE2A_VENUE}
)
MIN_DEV_PURGE_EMBARGO_MS = 120 * FRAMES["1h"]
FIDELITY = "BAR_MODELED_REPLAY"
ENTRY_AXIS = "ENTRY"
EXIT_AXIS = "EXIT"
TIME_CAP_AXIS = "TIME_CAP"
MAX_SAFE_INT = (1 << 53) - 1
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
CHUNK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\.json\Z")
CANONICAL_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?\Z")
DECIMAL_FIELDS = {
    Kline: frozenset(
        (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
        )
    ),
    Funding: frozenset(("rate", "mark_price")),
    OpenInterest: frozenset(("sum_open_interest", "sum_open_interest_value")),
}
RECORDS = {"BAR": Kline, "FUNDING": Funding, "OI": OpenInterest}
INPUT_CLASSES = frozenset((*RECORDS, "FILTERS"))
ABSENT_CLASSES = ("DEPTH", "QUOTE", "TRADE")
KEY_FIELDS = ("venue", "symbol", "class", "frame")


def canonical_value(value):
    """Normalize typed values into the integer/decimal-string subset of JCS."""
    if isinstance(value, Decimal) and value.is_finite():
        if not value:
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: canonical_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ResearchError("Canonical JSON keys must be strings")
        # JCS compares unsigned UTF-16 code units.
        return {
            key: canonical_value(value[key])
            for key in sorted(value, key=lambda s: s.encode("utf-16-be"))
        }
    if isinstance(value, (tuple, list)):
        return [canonical_value(item) for item in value]
    if value is None or type(value) in (str, bool):
        return value
    if type(value) is int and abs(value) <= MAX_SAFE_INT:
        return value
    raise ResearchError("Canonical JSON requires safe integers and exact decimal strings")


def canonical_json(value) -> bytes:
    try:
        return json.dumps(
            canonical_value(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (UnicodeError, RecursionError) as exc:
        raise ResearchError("Invalid canonical JSON encoding") from exc


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ResearchError("Duplicate JSON key")
        obj[key] = value
    return obj


def _reject_number(_):
    raise ResearchError("JSON floating-point values are prohibited")


def parse_canonical(raw: bytes):
    if type(raw) is not bytes:
        raise ResearchError("Expected canonical JSON bytes")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except ResearchError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ResearchError("Invalid canonical JSON") from exc
    if canonical_json(value) != raw:
        raise ResearchError("JSON bytes are not canonical")
    return value


def _message(domain, body):
    return domain.encode("ascii") + b"\0" + canonical_json(body)


def domain_digest(domain, value):
    return sha256(_message(domain, value)).hexdigest()


def _ed25519():
    # EXP-0 opts into the local provider. The existing packages retain their
    # stdlib-only default install, and the gate closes if this provider is absent.
    try:
        return import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
    except ImportError as exc:
        raise ResearchError("EXP-0 requires the local Ed25519 provider") from exc


def public_key_bytes(private_key: bytes) -> bytes:
    return (
        _ed25519().Ed25519PrivateKey.from_private_bytes(private_key).public_key().public_bytes_raw()
    )


def sign_envelope(domain, body, private_key: bytes) -> bytes:
    key = _ed25519().Ed25519PrivateKey.from_private_bytes(private_key)
    return canonical_json({"body": body, "signature": key.sign(_message(domain, body)).hex()})


def verify_envelope(domain, envelope: bytes, public_key: bytes) -> dict:
    obj = _object(parse_canonical(envelope), ("body", "signature"))
    if type(obj["signature"]) is not str or not re.fullmatch("[0-9a-f]{128}", obj["signature"]):
        raise ResearchError("Invalid Ed25519 signature encoding")
    try:
        key = _ed25519().Ed25519PublicKey.from_public_bytes(public_key)
        key.verify(bytes.fromhex(obj["signature"]), _message(domain, obj["body"]))
    except ValueError as exc:
        if isinstance(exc, ResearchError):
            raise
        raise ResearchError("Invalid Ed25519 verification key") from exc
    except import_module("cryptography.exceptions").InvalidSignature as exc:
        raise ResearchError("Ed25519 signature verification failed") from exc
    return obj["body"]


def _object(obj, keys):
    if type(obj) is not dict or obj.keys() != set(keys):
        raise ResearchError("Missing or unknown EXP-0 schema fields")
    return obj


def _token(value):
    if type(value) is not str or not TOKEN.fullmatch(value):
        raise ResearchError("Invalid EXP-0 identifier")
    return value


def _integer(value):
    if type(value) is not int or not 0 <= value <= MAX_SAFE_INT:
        raise ResearchError("Expected a nonnegative safe JSON integer")
    return value


def _decimal(value):
    if type(value) is not str or not CANONICAL_DECIMAL.fullmatch(value) or value == "-0":
        raise ResearchError("Expected a canonical decimal string")
    return decimal(value)


def _list(value):
    if type(value) is not list:
        raise ResearchError("Expected an EXP-0 JSON array")
    return value


def _unique_sorted(values):
    if values != sorted(set(values)):
        raise ResearchError("Expected sorted unique EXP-0 coordinates")


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class AdmissionTrust:
    """Operator-provisioned pins and dedicated projection base, outside the signed input."""

    controller_id: str
    controller_key: bytes
    owner_ref: str
    runner_id: str
    runner_key: bytes
    source_commit: str
    build_digest: str
    data_root: Path
    holdout_seal: str
    holdout_start_ms: int
    revoked_admissions: frozenset[str] = frozenset()
    scope: str = SYNTHETIC_SCOPE

    def __post_init__(self):
        for value in (self.controller_id, self.runner_id, self.owner_ref):
            _token(value)
        if (
            type(self.controller_key) is not bytes
            or len(self.controller_key) != 32
            or type(self.runner_key) is not bytes
            or len(self.runner_key) != 32
            or self.controller_key == self.runner_key
            or self.controller_id == self.runner_id
            or not re.fullmatch("[0-9a-f]{40}", self.source_commit)
            or type(self.scope) is not str
            or self.scope not in SCOPE_VENUES
        ):
            raise ResearchError("Invalid or non-independent EXP-0 trust pins")
        digest_text(self.build_digest)
        digest_text(self.holdout_seal)
        _integer(self.holdout_start_ms)
        object.__setattr__(self, "data_root", Path(self.data_root))
        object.__setattr__(self, "revoked_admissions", frozenset(self.revoked_admissions))


@dataclass(frozen=True, slots=True)
class _Admission:
    body: Mapping
    plan: Mapping
    manifest: Mapping
    digest: str


@dataclass(frozen=True, slots=True)
class VerifiedTape:
    """In-memory verified projection. The trusted runner constructs this from bytes itself."""

    admission: _Admission
    tape_root: str
    markets: tuple[MarketTape, ...]
    filters: Mapping


def _validate_plan_bounds(plan, scope):
    _object(
        plan,
        (
            "schema",
            "cohort",
            "fold",
            "partition",
            "venue",
            "symbols",
            "start_ms",
            "end_ms",
            "warmup_start_ms",
            "holdout_seal",
            "holdout_start_ms",
            "purge_ms",
            "embargo_ms",
            "guard_ms",
            "excluded_decision_ms",
            "previous_partition_end_ms",
        ),
    )
    if plan["schema"] != "EXP0_PARTITION_PLAN_V1" or plan["venue"] != SCOPE_VENUES[scope]:
        raise ResearchError("Unsupported EXP-0 plan or venue")
    for key in ("cohort", "fold", "partition"):
        _token(plan[key])
    if plan["partition"] != "DEV" and not re.fullmatch(r"WF[1-9][0-9]*", plan["partition"]):
        raise ResearchError("Unknown or protected EXP-0 partition")
    if not _list(plan["symbols"]) or any(
        type(symbol) is not str or symbol not in SYMBOLS for symbol in plan["symbols"]
    ):
        raise ResearchError("Unsupported EXP-0 symbol")
    _unique_sorted(plan["symbols"])
    for key in (
        "start_ms",
        "end_ms",
        "warmup_start_ms",
        "holdout_start_ms",
        "purge_ms",
        "embargo_ms",
        "guard_ms",
    ):
        _integer(plan[key])
    start, end = plan["start_ms"], plan["end_ms"]
    previous_end = plan["previous_partition_end_ms"]
    if plan["partition"] == "DEV":
        if previous_end is not None:
            raise ResearchError("DEV must be the first partition")
    elif _integer(previous_end) + plan["purge_ms"] + plan["embargo_ms"] > start:
        raise ResearchError("WF partition violates signed purge and embargo")
    width = FRAMES["5m"]
    guard = plan["guard_ms"]
    if (
        scope == DEV_STAGE2A_SCOPE
        and min(plan["purge_ms"], plan["embargo_ms"]) < MIN_DEV_PURGE_EMBARGO_MS
    ):
        raise ResearchError("Stage 2A DEV purge and embargo must each cover at least 120h")
    if (
        not plan["warmup_start_ms"] < start < end
        or start % width
        or end % width
        or end - start <= width
        or not 0 < guard <= min(plan["purge_ms"], plan["embargo_ms"])
        or end + plan["purge_ms"] > plan["holdout_start_ms"]
    ):
        raise ResearchError("Invalid EXP-0 boundaries, guards, or Holdout seal")
    digest_text(plan["holdout_seal"])


def _excluded_decisions(plan):
    width = FRAMES["5m"]
    end = plan["end_ms"]
    first = (end - plan["guard_ms"] + width - 1) // width * width
    return range(max(plan["start_ms"], first), end, width)


def _validate_plan(plan, trust):
    _validate_plan_bounds(plan, trust.scope)
    if (plan["holdout_seal"], plan["holdout_start_ms"]) != (
        trust.holdout_seal,
        trust.holdout_start_ms,
    ):
        raise ResearchError("Invalid EXP-0 boundaries, guards, or Holdout seal")
    excluded = [_integer(cut) for cut in _list(plan["excluded_decision_ms"])]
    _unique_sorted(excluded)
    expected = _excluded_decisions(plan)
    if len(excluded) != len(expected) or any(a != b for a, b in zip(excluded, expected)):
        raise ResearchError("Incorrect predeclared right-boundary exclusion mask")


def _validate_receipt_grace(policy):
    _object(policy, ("grace_ms", "max_freshness_ms"))
    if not _integer(policy["grace_ms"]) < _integer(policy["max_freshness_ms"]) <= FRAMES["15m"]:
        raise ResearchError("DEV receipt grace must be below its freshness limit of at most 15m")


def verify_admission(
    trust: AdmissionTrust, envelope: bytes, manifest_bytes: bytes, plan_bytes: bytes, *, now_ms: int
) -> _Admission:
    """Authenticate policy and control metadata before inspecting the projection root."""
    body = verify_envelope(ADMISSION_DOMAIN, envelope, trust.controller_key)
    dev_scope = type(body) is dict and body.get("scope") == DEV_STAGE2A_SCOPE
    _object(
        body,
        (
            "schema",
            "scope",
            "controller_id",
            "owner_ref",
            "runner_id",
            "admission_id",
            "valid_from_ms",
            "valid_until_ms",
            "manifest_sha256",
            "partition_plan_sha256",
            "source_commit",
            "build_digest",
            "fidelity",
            "cutoff",
            "input_classes",
            "arms",
            "comparisons",
            "scenario_sha256",
            *(("receipt_grace",) if dev_scope else ()),
        ),
    )
    if (
        (
            body["schema"],
            body["scope"],
            body["controller_id"],
            body["owner_ref"],
            body["runner_id"],
            body["source_commit"],
            body["build_digest"],
            body["fidelity"],
            body["cutoff"],
        )
        != (
            "EXP0_ADMISSION_V1",
            trust.scope,
            trust.controller_id,
            trust.owner_ref,
            trust.runner_id,
            trust.source_commit,
            trust.build_digest,
            FIDELITY,
            "AVAILABLE_AT_OR_BEFORE_DECISION",
        )
        or _token(body["admission_id"]) in trust.revoked_admissions
        or not _integer(body["valid_from_ms"])
        <= _integer(now_ms)
        < _integer(body["valid_until_ms"])
    ):
        raise ResearchError("EXP-0 authorization is out of scope, expired or revoked")
    if trust.scope == DEV_STAGE2A_SCOPE:
        _validate_receipt_grace(body["receipt_grace"])
    if (
        type(manifest_bytes) is not bytes
        or type(plan_bytes) is not bytes
        or sha256(manifest_bytes).hexdigest() != body["manifest_sha256"]
        or sha256(plan_bytes).hexdigest() != body["partition_plan_sha256"]
    ):
        raise ResearchError("Pinned manifest or partition plan digest mismatch")
    digest_text(body["scenario_sha256"])
    plan = parse_canonical(plan_bytes)
    _validate_plan(plan, trust)
    allowed_classes = _list(body["input_classes"])
    if any(type(item) is not str or item not in INPUT_CLASSES for item in allowed_classes):
        raise ResearchError("Unsupported EXP-0 input class")
    _unique_sorted(allowed_classes)
    arms = body["arms"]
    if type(arms) is not dict or not arms:
        raise ResearchError("EXP-0 requires signed arm definitions")
    for name, arm in arms.items():
        _token(name)
        _object(arm, ("spec_sha256", "wrapper_sha256", "exit_sha256", "frozen_entry_sha256"))
        for key in ("spec_sha256", "wrapper_sha256", "exit_sha256"):
            digest_text(arm[key])
        if arm["frozen_entry_sha256"] is not None:
            digest_text(arm["frozen_entry_sha256"])
    pairs = set()
    for comp in _list(body["comparisons"]):
        _object(comp, ("anchor", "candidate", "axis"))
        pair = (_token(comp["anchor"]), _token(comp["candidate"]))
        if (
            pair in pairs
            or pair[0] == pair[1]
            or not set(pair) <= arms.keys()
            or comp["axis"] not in (ENTRY_AXIS, EXIT_AXIS, TIME_CAP_AXIS)
        ):
            raise ResearchError("Invalid predeclared EXP-0 comparison")
        pairs.add(pair)
    manifest = parse_canonical(manifest_bytes)
    _validate_manifest(manifest, plan, allowed_classes, trust.scope)
    return _Admission(_freeze(body), _freeze(plan), _freeze(manifest), sha256(envelope).hexdigest())


def _holdout_alias(name):
    normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
    return "holdout" in normalized or "quantresearchdata" in normalized


def _chunk_id(name):
    if type(name) is not str or not CHUNK_ID.fullmatch(name) or _holdout_alias(name):
        raise ResearchError("Invalid, unsafe, or Holdout chunk identifier")
    return name


def _validate_manifest(manifest, plan, allowed, scope):
    _object(manifest, ("schema", "series", "tape_sha256", "absent_classes"))
    if manifest["schema"] != "EXP0_DATASET_MANIFEST_V1" or manifest["absent_classes"] != list(
        ABSENT_CLASSES
    ):
        raise ResearchError("Unsupported projection manifest")
    digest_text(manifest["tape_sha256"])
    keys, chunks = [], set()
    for series in _list(manifest["series"]):
        _object(
            series,
            (
                *KEY_FIELDS,
                "instrument",
                "source",
                "parser",
                "normalization",
                "fidelity",
                "warmup_start_ms",
                "label_start_ms",
                "label_end_ms",
                "cadence_ms",
                "rows",
                "gaps_ms",
                "revisions",
                "chunks",
                "series_sha256",
            ),
        )
        key = tuple(_token(series[field]) for field in KEY_FIELDS)
        venue, symbol, kind, frame = key
        if venue != plan["venue"] or symbol not in plan["symbols"] or kind not in allowed:
            raise ResearchError("Series is outside approved venue, symbols or input classes")
        source = "SYNTHETIC_FIXTURE"
        filter_fidelity = "SYNTHETIC_REFERENCE"
        if scope == DEV_STAGE2A_SCOPE:
            source = DEV_FILTER_SOURCE if kind == "FILTERS" else DEV_ARCHIVE_SOURCE
            filter_fidelity = DEV_FILTER_FIDELITY
        if (series["source"], series["parser"], series["normalization"]) != (
            source,
            "JCS_JSON_V1",
            "EXP0_NATIVE_ROWS_V1",
        ):
            raise ResearchError("Unsupported projection source, parser, or normalization for scope")
        if (
            series["fidelity"]
            not in {
                "BAR": ("FINAL_BAR",),
                "FUNDING": ("ARCHIVED_MARK", "LAST_CLOSED_5M_PROXY"),
                "OI": ("UNCERTIFIED",),
                "FILTERS": (filter_fidelity,),
            }[kind]
        ):
            raise ResearchError("Unsupported series fidelity or proxy")
        _token(series["instrument"])
        cadence = _integer(series["cadence_ms"])
        if (
            (kind == "BAR" and (frame not in FRAMES or cadence != FRAMES[frame]))
            or (kind != "BAR" and frame != "event")
            or (kind == "FILTERS" and cadence != 0)
            or (kind in ("OI", "FUNDING") and cadence == 0)
            or (series["warmup_start_ms"], series["label_start_ms"], series["label_end_ms"])
            != (plan["warmup_start_ms"], plan["start_ms"], plan["end_ms"])
            or any(
                type(series[field]) is not int
                for field in ("warmup_start_ms", "label_start_ms", "label_end_ms")
            )
            or series["revisions"] != []
        ):
            raise ResearchError("Invalid series cadence, boundaries, or revision policy")
        _integer(series["rows"])
        digest_text(series["series_sha256"])
        gaps = [_integer(gap) for gap in _list(series["gaps_ms"])]
        _unique_sorted(gaps)
        chunk_rows = 0
        for chunk in _list(series["chunks"]):
            _object(chunk, ("id", "source_sha256", "rows"))
            identifier = _chunk_id(chunk["id"])
            if identifier in chunks or not _integer(chunk["rows"]):
                raise ResearchError("Duplicate chunk or invalid chunk length")
            digest_text(chunk["source_sha256"])
            chunks.add(identifier)
            chunk_rows += chunk["rows"]
        if chunk_rows != series["rows"]:
            raise ResearchError("Chunk sizes disagree with declared series length")
        keys.append(key)
    _unique_sorted(keys)
    if set(allowed) != {key[2] for key in keys}:
        raise ResearchError("Input classes differ from authorized class list")
    for symbol in plan["symbols"]:
        if any(
            (plan["venue"], symbol, kind, frame) not in keys
            for kind, frame in (
                ("BAR", "5m"),
                ("BAR", "4h"),
                ("FILTERS", "event"),
                ("FUNDING", "event"),
            )
        ):
            raise ResearchError("Required execution, funding, or instrument series is missing")


@contextmanager
def _open_root(path, *, parent=False):
    if (
        not path.is_absolute()
        or path.anchor != "/"
        or len(path.parts) < 2
        or any(part == ".." or _holdout_alias(part) for part in path.parts[1:])
        or not hasattr(os, "O_NOFOLLOW")
    ):
        raise ResearchError("Unsafe or unsupported offline projection root")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:-1] if parent else path.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def _read_chunk(root_fd, chunk):
    name = chunk["id"]
    entry = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(entry.st_mode)
        or entry.st_nlink != 1
        or entry.st_dev != os.fstat(root_fd).st_dev
    ):
        raise ResearchError("Chunk is linked, nonregular or outside the projection filesystem")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (entry.st_dev, entry.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise ResearchError("Chunk changed identity before verification")
        raw = stream.read()
    if sha256(raw).hexdigest() != chunk["source_sha256"]:
        raise ResearchError("Source chunk digest mismatch")
    rows = _list(parse_canonical(raw))
    if len(rows) != chunk["rows"]:
        raise ResearchError("Source chunk row count mismatch")
    return rows


def series_digest(series, rows):
    return domain_digest(
        "QUANT/EXP0/SERIES/V1",
        {
            "schema": {key: value for key, value in series.items() if key != "series_sha256"},
            "rows": rows,
        },
    )


def tape_digest(series):
    return domain_digest(
        "QUANT/EXP0/TAPE/V1",
        [[tuple(item[field] for field in KEY_FIELDS), item["series_sha256"]] for item in series],
    )


def _series_event_grid(kind, start, end, cadence):
    first = (start + cadence - 1) // cadence * cadence
    if kind == "BAR":
        first += cadence  # Only complete bars beginning at or after warmup.
    return range(first, end, cadence)


def _dev_funding_slot_ms(event_ms, cadence):
    """Return the nominal UTC slot for bounded positive jitter, or None."""
    offset = event_ms % cadence
    return event_ms - offset if offset <= FUNDING_GRACE else None


def _decode_series(series, rows, *, scope=SYNTHETIC_SCOPE):
    kind, symbol = series["class"], series["symbol"]
    start, end = series["warmup_start_ms"], series["label_end_ms"]
    if kind == "FILTERS":
        if len(rows) != 1 or series["gaps_ms"]:
            raise ResearchError("A signed instrument requires one effective filter record")
        row = _object(
            rows[0], ("symbol", "instrument", "effective_ms", "available_ms", "tick", "lot")
        )
        if (
            (row["symbol"], row["instrument"]) != (symbol, series["instrument"])
            or not _integer(row["effective_ms"]) <= _integer(row["available_ms"]) <= start
            or min(_decimal(row["tick"]), _decimal(row["lot"])) <= 0
        ):
            raise ResearchError("Invalid instrument filters or cutoff")
        return _freeze(row)

    record = RECORDS[kind]
    decoded = []
    for values in rows:
        _object(values, (field.name for field in fields(record)))
        if values["symbol"] != symbol or (kind == "BAR" and values["frame"] != series["frame"]):
            raise ResearchError("Series symbol or frame mismatch")
        arguments = dict(values)
        for field in DECIMAL_FIELDS[record]:
            if arguments[field] is not None:
                arguments[field] = _decimal(arguments[field])
        row = record(**arguments)
        if not start <= row.event_ms <= row.available_ms < end or (
            kind == "BAR" and row.open_ms < start
        ):
            raise ResearchError("Row outside authorized time or availability bounds")
        if kind == "FUNDING" and row.mark_price is None and series["fidelity"] == "ARCHIVED_MARK":
            raise ResearchError("Missing settlement mark under archived-mark fidelity")
        decoded.append(row)

    events = [row.event_ms for row in decoded]
    _unique_sorted(events)
    if [row.available_ms for row in decoded] != sorted({row.available_ms for row in decoded}):
        raise ResearchError("Series availability is out of order")
    cadence = series["cadence_ms"]
    if kind == "FUNDING" and any(
        row.interval_hours is None or row.interval_hours * FRAMES["1h"] != cadence
        for row in decoded
    ):
        raise ResearchError("Event series cadence or gap mask mismatch")
    # The projection schema declares a constant UTC-anchored cadence.
    observed_slots = set(events)
    if kind == "FUNDING" and scope == DEV_STAGE2A_SCOPE:
        observed_slots = {_dev_funding_slot_ms(event, cadence) for event in events}
        if None in observed_slots:
            raise ResearchError("DEV funding settlement jitter exceeds the grace bound")
        if len(observed_slots) != len(decoded):
            raise ResearchError("Duplicate nominal DEV funding settlement slot")
    gaps = set(series["gaps_ms"])
    expected = _series_event_grid(kind, start, end, cadence)
    reported = observed_slots | gaps
    if (
        len(reported) != len(expected)
        or any(cut not in expected for cut in reported)
        or observed_slots & gaps
    ):
        raise ResearchError(
            "Declared bar gap mask does not match normalized coverage"
            if kind == "BAR"
            else "Event series cadence or gap mask mismatch"
        )
    return tuple(decoded)


def _load_tape(trust, admission):
    manifest = admission.manifest
    expected = {chunk["id"] for series in manifest["series"] for chunk in series["chunks"]}
    markets = {
        symbol: {"bars": {}, "funding": (), "oi": ()} for symbol in admission.plan["symbols"]
    }
    filters, instruments = {}, {}
    try:
        with _open_root(trust.data_root) as root_fd:
            if set(os.listdir(root_fd)) != expected:
                raise ResearchError("Projection root contains missing or unexpected chunks")
            for series in manifest["series"]:
                rows = [row for chunk in series["chunks"] for row in _read_chunk(root_fd, chunk)]
                if series_digest(series, rows) != series["series_sha256"]:
                    raise ResearchError("Normalized series digest mismatch")
                decoded = _decode_series(series, rows, scope=admission.body["scope"])
                symbol, kind = series["symbol"], series["class"]
                if instruments.setdefault(symbol, series["instrument"]) != series["instrument"]:
                    raise ResearchError("Inconsistent instrument version across series")
                if kind == "BAR":
                    markets[symbol]["bars"][series["frame"]] = decoded
                elif kind == "FILTERS":
                    filters[symbol] = decoded
                else:
                    markets[symbol][kind.lower()] = decoded
            if set(os.listdir(root_fd)) != expected:
                raise ResearchError("Projection root changed during verification")
    except OSError as exc:
        raise ResearchError("Could not safely open the offline EXP-0 projection") from exc
    root = tape_digest(manifest["series"])
    if root != manifest["tape_sha256"]:
        raise ResearchError("Signed tape root mismatch")
    return VerifiedTape(
        admission,
        root,
        tuple(
            MarketTape(symbol, MappingProxyType(data["bars"]), data["funding"], data["oi"])
            for symbol, data in markets.items()
        ),
        MappingProxyType(filters),
    )


def admit_tape(
    trust, envelope, manifest_bytes, plan_bytes, *, now_ms, expected_scenario_sha256=None
) -> VerifiedTape:
    admission = verify_admission(trust, envelope, manifest_bytes, plan_bytes, now_ms=now_ms)
    if (
        expected_scenario_sha256 is not None
        and admission.body["scenario_sha256"] != expected_scenario_sha256
    ):
        raise ResearchError("Execution scenario differs from signed admission")
    return _load_tape(trust, admission)
