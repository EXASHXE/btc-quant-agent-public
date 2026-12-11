"""Native Hermes boundary for the paired Feishu QUANT Home Channel."""

import importlib.machinery
import json
import logging
import os
import re
import sqlite3
import stat
import sys
import sysconfig
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic, time_ns

# The probe is armed before any QUANT imports. Its loader compiles verified source
# bytes directly and bypasses timestamp-based or pre-existing bytecode.
_PROBE_DIR = Path("/run/quant-s5-runtime-probe")
_RELEASE_MANIFEST = Path(os.environ.get(
    "QUANT_HERMES_MANIFEST", "/opt/quant/current/radar/RELEASE_MANIFEST.json",
))
_QUANT_LIB = Path(__file__).resolve().parent / "quant_lib"
_PACKAGE_NAMES = frozenset(("quant_agent_bridge", "quant_core", "quant_transport"))
_LINKED_CORE = _QUANT_LIB / "quant_core"
_SITE = Path(os.environ.get("QUANT_HERMES_SITE") or (
    _LINKED_CORE.resolve().parent if _LINKED_CORE.is_symlink() else sysconfig.get_path("purelib")
))
_PLUGIN_ASSET = "packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
_PLUGIN_CODE = sys._getframe().f_code


def _read_probe_challenge(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return None
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open("challenge.json", flags, dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                    or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024):
                return None
            raw = stream.read(1025)
            if len(raw) != info.st_size or os.fstat(stream.fileno()).st_ctime_ns != info.st_ctime_ns:
                return None
        request = json.loads(raw)
    finally:
        os.close(fd)
    if (type(request) is not dict or set(request) != {"nonce", "issued_ms", "expires_ms", "manifest_sha256"}
            or any(not isinstance(request[key], str) or not re.fullmatch(r"[a-f0-9]{64}", request[key])
                   for key in ("nonce", "manifest_sha256"))
            or type(request["issued_ms"]) is not int or type(request["expires_ms"]) is not int
            or not 0 < request["expires_ms"] - request["issued_ms"] <= 600_000
            or not request["issued_ms"] <= time_ns() // 1_000_000 < request["expires_ms"]):
        return None
    return request


class _ProbeSourceLoader(importlib.machinery.SourceFileLoader):
    def __init__(self, fullname, origin, source):
        super().__init__(fullname, origin)
        self.verified_code = self.source_to_code(source, origin)

    def get_code(self, fullname):
        return self.verified_code


class _VerifiedSourceFinder:
    def __init__(self, site, pins):
        self.site = site
        self.pins = pins
        self.modules = {}
        self.invalid = False

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] not in _PACKAGE_NAMES:
            return None
        try:
            if target is not None:
                raise ValueError("module reload")
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
                raise ValueError("unsupported loader")
            origin = Path(spec.origin).resolve(strict=True)
            relative = origin.relative_to(self.site).as_posix()
            data = origin.read_bytes()
            digest = sha256(data).hexdigest()
            if self.pins.get(relative) != digest:
                raise ValueError("release payload mismatch")
            loader = _ProbeSourceLoader(fullname, str(origin), data)
            self.modules[fullname] = {"origin": str(origin), "sha256": digest}
            spec.loader = loader
            spec.origin = str(origin)
            spec.cached = None
            if spec.submodule_search_locations is not None:
                spec.submodule_search_locations[:] = [str(origin.parent)]
            return spec
        except (OSError, ValueError, TypeError, SyntaxError, AttributeError):
            self.invalid = True
            return None


def _probe_unverified(reason):
    # Expose a fixed diagnostic only. Never log the exception, nonce, paths or bytes.
    try:
        logging.getLogger(__name__).warning("QUANT_S5_RUNTIME_PROBE_UNVERIFIED %s", reason)
    except (OSError, RuntimeError, ValueError):
        return


def _arm_probe(*, directory=_PROBE_DIR, manifest=_RELEASE_MANIFEST, site=_SITE,
               cgroup=Path("/proc/self/cgroup")):
    if os.environ.get("QUANT_S5_RUNTIME_PROBE") != "1":
        return None
    try:
        request = _read_probe_challenge(directory)
        if request is None:
            _probe_unverified("CHALLENGE_INVALID_OR_EXPIRED")
            return None
        if any(name.split(".")[0] in _PACKAGE_NAMES for name in sys.modules):
            _probe_unverified("TARGET_PACKAGES_ALREADY_IMPORTED")
            return None
        if cgroup.read_text().splitlines() != ["0::/system.slice/hermes-gateway.service"]:
            _probe_unverified("GATEWAY_CGROUP_MISMATCH")
            return None
        with manifest.open("rb") as stream:
            raw_manifest = stream.read(1_048_577)
        if len(raw_manifest) > 1_048_576 or sha256(raw_manifest).hexdigest() != request["manifest_sha256"]:
            _probe_unverified("RELEASE_MANIFEST_MISMATCH")
            return None
        release = json.loads(raw_manifest)
        plugin = Path(__file__).resolve(strict=True).read_bytes()
        if sha256(plugin).hexdigest() != release["managed_assets"][_PLUGIN_ASSET]:
            _probe_unverified("PLUGIN_SOURCE_MISMATCH")
            return None
        compiled = compile(plugin, _PLUGIN_CODE.co_filename, "exec", dont_inherit=True, optimize=sys.flags.optimize)
        if compiled != _PLUGIN_CODE:
            _probe_unverified("EXECUTED_PLUGIN_CODE_MISMATCH")
            return None
        finder = _VerifiedSourceFinder(site.resolve(strict=True), release["python_payloads"])
        sys.meta_path.insert(0, finder)
        return request, finder
    except FileNotFoundError:
        _probe_unverified("PROBE_INPUT_MISSING")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, SyntaxError):
        _probe_unverified("PROBE_INPUT_UNVERIFIED")
    return None


_probe = _arm_probe()
_probe_lock = Lock()
_probe_sent = False


def _emit_armed_runtime_probe():
    global _probe_sent
    if _probe is None:
        return
    request, finder = _probe
    try:
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)
        if finder.invalid or not _PACKAGE_NAMES <= finder.modules.keys():
            _probe_unverified("PINNED_IMPORTS_UNVERIFIED")
            return
        if time_ns() // 1_000_000 >= request["expires_ms"]:
            _probe_unverified("CHALLENGE_EXPIRED_BEFORE_ATTESTATION")
            return
        modules = {name for name in sys.modules if name.split(".")[0] in _PACKAGE_NAMES}
        if modules != finder.modules.keys() or any(
            Path(sys.modules[name].__spec__.origin).resolve() != Path(record["origin"])
            for name, record in finder.modules.items()
        ):
            _probe_unverified("LOADED_ORIGINS_MISMATCH")
            return
        ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
        receipt = {"schema": "quant-s5-runtime-probe-v2", "pid": os.getpid(),
                   "start_ticks": ticks, "nonce": request["nonce"], "manifest_sha256": request["manifest_sha256"],
                   "modules": finder.modules}
        import ctypes

        native_send = ctypes.CDLL("libsystemd.so.0").sd_journal_send
        native_send.restype = ctypes.c_int
        with _probe_lock:
            if _probe_sent:
                return
            if native_send(
                b"MESSAGE=QUANT_S5_RUNTIME_PROBE_V2 %s",
                json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii"),
                b"PRIORITY=6", ctypes.c_void_p(),
            ) != 0:
                _probe_unverified("NATIVE_JOURNAL_SEND_FAILED")
                return
            _probe_sent = True
    except (AttributeError, IndexError, OSError, RuntimeError, TypeError, ValueError):
        _probe_unverified("NATIVE_STARTUP_PROOF_UNVERIFIED")


from gateway.session_context import _SESSION_TURN_EVENT, bound_session_env

# The operator venv has a different Python minor version. Import only the three
# pure-Python QUANT packages through symlinks prepared by the local installer.
sys.path.append(str(_QUANT_LIB))
from quant_agent_bridge._primitives import positive_timestamp, sha256_text, source_as_of
from quant_agent_bridge.account_model import (
    CONTRACT_ID,
    LAYER2_LIVE_AUTHORIZED,
    SYNTHETIC_ACCOUNT_BANNER,
    SYNTHETIC_MARKET_BANNER,
    require_positive_epoch_ms,
)
from quant_agent_bridge.account_overlay import compute_account_overlay, compute_portfolio_summary
from quant_agent_bridge.account_store import AccountSnapshotStore, load_account_risk_policy
from quant_agent_bridge.cli import product_facade, query_product
from quant_agent_bridge.context_reader import read_card_context
from quant_agent_bridge.facade import (
    MAX_HISTORY,
    AgentFacade,
    BridgeError,
    card_evidence,
)
from quant_agent_bridge.hermes_adapter import (
    HOME_CHAT,
    FeishuOrigin,
    authorize,
    record_feedback,
)
from quant_agent_bridge.manual_journal import TRADE_ID_RE, ManualTradeJournal
from quant_agent_bridge.read_projection import market_lane
from quant_core.model import DecisionError
from quant_transport.routes import DAILY_USE_SYMBOLS, SourceBlocked

_STANDARD_OPERATOR = Path("/var/lib/quant/operator")
_STANDARD_RADAR = Path("/var/lib/quant/radar")


def _configured_paths():
    if not os.environ.get("QUANT_RUNTIME_CONFIG"):
        return None
    from quant_runtime import RuntimePaths

    return RuntimePaths.configured()


def _operator_path():
    explicit = os.environ.get("QUANT_HERMES_OPERATOR")
    if explicit:
        return Path(explicit)
    paths = _configured_paths()
    return paths.operator if paths is not None else _STANDARD_OPERATOR


def radar_state_path(operator_state):
    operator_state = Path(operator_state)
    if operator_state == _operator_path():
        explicit = os.environ.get("QUANT_HERMES_RADAR")
        if explicit:
            return Path(explicit)
        paths = _configured_paths()
        if paths is not None:
            return paths.radar
        if operator_state == _STANDARD_OPERATOR:
            return _STANDARD_RADAR
    return operator_state.with_name(operator_state.name + "-radar-v2")


STATE = _operator_path()
POLICY = Path("/root/.hermes/pairing/feishu-approved.json")
ACCOUNT_POLICY = None
CLOCK_MS = None
TOOLSET = "quant-s5"
TOOLS = {
    "quant_query",
    "quant_feedback",
    "quant_market_context",
    "quant_account_overlay",
    "quant_manual_journal",
    "skill_view",
    "skills_list",
}
KINDS = ("latest", "card", "episode", "events", "health", "replay", "market_context")
ACTIONS = ("WATCH", "SKIP", "INTENDED_ACTION", "NOTE")
RADAR_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
JOURNAL_KINDS = ("recent", "trade_detail", "by_card", "summary")
LINKAGE_TYPES = (
    "PRIMARY_SIGNAL_ALIGNED",
    "CONTEXT_ONLY",
    "COUNTER_SIGNAL",
    "NO_CARD_DISCRETIONARY",
    "POST_HOC_TAGGED",
)
EVIDENCE_FILTERS = ("GENUINE", "SYNTHETIC", "UNLINKED", "ALL")
COMMAND = re.compile(r"记录 (WATCH|SKIP|INTENDED_ACTION|NOTE) ([0-9a-f]{64})(?: (.+))?")
PROOF_LIFETIME_S = 900
PROOF_LIMIT = 1024
MAX_TOOL_BYTES = 2_000_000


@dataclass(frozen=True, slots=True)
class IngressProof:
    origin: FeishuOrigin
    actor: str
    text_digest: bytes
    expires_at: float


_proofs: OrderedDict[str, IngressProof] = OrderedDict()
_proof_lock = Lock()


def text_digest(text):
    return sha256(text.encode("utf-8")).digest()


def at_home(platform, chat_id):
    return platform == "feishu" and chat_id == HOME_CHAT


def capture_ingress(event, **_):
    source = event.source
    if not at_home(getattr(getattr(source, "platform", None), "value", None),
                   getattr(source, "chat_id", None)) or event.internal:
        return None
    if event.text.lstrip().startswith(("/", "!")) and event.text.strip() not in {"/new", "/stop"}:
        return {"action": "skip", "reason": "QUANT_HOME_COMMAND_BLOCKED"}

    # Hermes durable native admission restores MessageEvent without raw_message.
    # Capture provider proof before that boundary and require a matching turn later.
    raw = getattr(event.raw_message, "event", None)
    sender = getattr(raw, "sender", None)
    sender_id = getattr(sender, "sender_id", None)
    message = getattr(raw, "message", None)
    open_id = getattr(sender_id, "open_id", None)
    actor = getattr(sender_id, "user_id", None) or open_id
    raw_stamp = getattr(message, "create_time", None)
    if (source.is_bot or getattr(sender, "sender_type", None) != "user"
            or not open_id or not actor or actor != event.sender_id()
            or not event.message_id or event.message_id != getattr(message, "message_id", None)
            or source.chat_id != getattr(message, "chat_id", None)
            or not isinstance(raw_stamp, str) or not re.fullmatch(r"[0-9]{13}", raw_stamp)):
        return None
    proof = IngressProof(
        FeishuOrigin(open_id, source.chat_id, event.message_id, int(raw_stamp)),
        actor, text_digest(event.text), monotonic() + PROOF_LIFETIME_S,
    )
    with _proof_lock:
        while _proofs and (len(_proofs) >= PROOF_LIMIT
                           or next(iter(_proofs.values())).expires_at <= monotonic()):
            _proofs.popitem(last=False)
        # Keep the first provider delivery's identity in case a message is re-admitted.
        _proofs.setdefault(event.message_id, proof)
    return None


def verified_turn():
    chat_id = bound_session_env("HERMES_SESSION_CHAT_ID")
    if not at_home(bound_session_env("HERMES_SESSION_PLATFORM"), chat_id):
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    event = _SESSION_TURN_EVENT.get()
    actor = bound_session_env("HERMES_SESSION_ACTOR_ID")
    if event is None or not actor or event.internal or event.source.is_bot:
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    with _proof_lock:
        proof = _proofs.get(event.message_id)
    if (proof is None or proof.expires_at <= monotonic() or proof.actor != actor
            or proof.origin.chat_id != chat_id or proof.text_digest != text_digest(event.text)):
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    return proof.origin, event.text


def guard_home_tools(tool_name, **_):
    if tool_name not in TOOLS and at_home(
        bound_session_env("HERMES_SESSION_PLATFORM"), bound_session_env("HERMES_SESSION_CHAT_ID"),
    ):
        return {"action": "block", "message": "QUANT 群仅开放技能、只读查询与已鉴权人工备注。"}
    return None


def response(fn, args):
    try:
        result = json.dumps(fn(args), ensure_ascii=False, allow_nan=False)
        if len(result.encode("utf-8")) > MAX_TOOL_BYTES:
            raise BridgeError("RESULT_TOO_LARGE")
        return result
    except (BridgeError, DecisionError, SourceBlocked) as exc:
        return json.dumps({"error": exc.code})
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return '{"error":"INTERNAL_REDACTED"}'


def query(args):
    origin, _ = verified_turn()
    authorize(origin, POLICY)
    if (
        not isinstance(args, dict)
        or args.get("kind") not in KINDS
        or set(args) - {"kind", "symbol", "card_id", "episode_id", "limit", "before_ms", "audit_history"}
        or type(args.get("audit_history", False)) is not bool
    ):
        raise BridgeError("INVALID_ARGUMENT")
    if args["kind"] == "market_context":
        limit = args.get("limit", MAX_HISTORY)
        if (
            (args.get("symbol") is None) == (args.get("card_id") is None)
            or args.get("episode_id") is not None or args.get("before_ms") is not None
            or type(limit) is not int or limit != MAX_HISTORY or args.get("audit_history")
        ):
            raise BridgeError("INVALID_ARGUMENT")
        return _radar_context_query(symbol=args.get("symbol"), card_id=args.get("card_id"))
    # No proactive principal is recognized. This path still requires the
    # original captured, paired human Feishu ingress above.
    result = query_product(product_facade(STATE), **args)
    if args.get("kind") == "events":
        # Manual notes and identities stay in the local journal.
        return [{**event, "detail": {"exchange_fill_status": "UNKNOWN"}} if event["kind"] == "MANUAL"
                else event for event in result]
    return result


def feedback(args):
    origin, text = verified_turn()
    if set(args) != {"card_id", "action", "note"}:
        raise BridgeError("HERMES_FEEDBACK_INVALID")
    match = COMMAND.fullmatch(text.strip())
    if match is None or match.groups()[:2] != (args["action"], args["card_id"]) or (match[3] or "") != args["note"]:
        raise BridgeError("HERMES_EXPLICIT_FEEDBACK_REQUIRED")
    authorize(origin, POLICY)
    result = record_feedback(product_facade(STATE), origin, {
        **args, "sender_open_id": origin.sender_open_id, "chat_id": origin.chat_id, "time_ms": origin.time_ms,
    }, POLICY)
    return {key: result[key] for key in ("card_id", "action", "exchange_fill_status")}


def _resolve_account_policy():
    if ACCOUNT_POLICY is not None:
        return Path(ACCOUNT_POLICY).absolute()
    candidate = Path(STATE) / "account_risk_policy.json"
    if candidate.exists() or candidate.is_symlink():
        return candidate
    return None


def _radar_context_query(*, symbol=None, card_id=None, facade=None):
    facade = product_facade(STATE) if facade is None else facade
    root = radar_state_path(STATE)
    if not root.exists():
        return facade.market_context(symbol=symbol, card_id=card_id)
    if card_id is not None:
        if not isinstance(card_id, str) or not re.fullmatch(r"[a-f0-9]{64}", card_id):
            raise BridgeError("INVALID_ARGUMENT")
        card = facade.card_detail(card_id)
    else:
        if type(symbol) is not str or symbol not in RADAR_SYMBOLS:
            raise BridgeError("INVALID_ARGUMENT")
        cards = facade.latest_cards(symbol)
        if not cards:
            raise BridgeError("NOT_FOUND")
        card = cards[0]
    return read_card_context(root, card, card_lane=card_evidence(card))


def _now_ms():
    now = CLOCK_MS() if CLOCK_MS is not None else max(1, time_ns() // 1_000_000)
    require_positive_epoch_ms(now, nullable=False, error_code="INTERNAL_REDACTED")
    return now


def _envelope(
    *,
    tool: str,
    status: str,
    market_lane: str,
    account_lane: str = "UNAVAILABLE",
    journal_lane: str = "UNAVAILABLE",
    banners: list[str],
    query_wall_ms: int,
    card_evaluated_ms: int | None = None,
    market_source_as_of_ms: int | None = None,
    account_venue_update_ms: int | None = None,
    account_captured_local_ms: int | None = None,
    account_age_ms: int | str = "UNKNOWN",
    account_freshness_status: str = "UNAVAILABLE",
    deterministic_facts: dict[str, object],
) -> dict[str, object]:
    return {
        "contract_id": CONTRACT_ID,
        "tool": tool,
        "status": status,
        "provenance": {
            "market_lane": market_lane,
            "account_lane": account_lane,
            "journal_lane": journal_lane,
            "provenance_banners": banners,
        },
        "timestamps": {
            "query_wall_ms": query_wall_ms,
            "card_evaluated_ms": card_evaluated_ms,
            "market_source_as_of_ms": market_source_as_of_ms,
            "account_venue_update_ms": account_venue_update_ms,
            "account_captured_local_ms": account_captured_local_ms,
        },
        "freshness": {
            "market_currentness": "UNKNOWN",
            "account_age_ms": account_age_ms,
            "account_freshness_status": account_freshness_status,
        },
        "deterministic_facts": deterministic_facts,
        "safety_invariants": {
            "layer3_trade_enabled": False,
            "can_upgrade_market_status": False,
            "manual_attribution_is_causal": False,
            "manual_verification_required": True,
        },
    }


def market_context(args):
    origin, _ = verified_turn()
    authorize(origin, POLICY)
    return _market_context(args, product_facade(STATE))


def _market_context(args, facade):
    if type(args) is not dict or set(args) - {"symbol", "card_id"}:
        raise BridgeError("INVALID_ARGUMENT")
    symbol = args.get("symbol")
    card_id = args.get("card_id")
    if symbol is not None and card_id is not None:
        raise BridgeError("INVALID_ARGUMENT")
    if symbol is not None and (type(symbol) is not str or symbol not in DAILY_USE_SYMBOLS):
        raise BridgeError("INVALID_ARGUMENT")
    if card_id is not None and (type(card_id) is not str or not sha256_text(card_id)):
        raise BridgeError("INVALID_ARGUMENT")

    if symbol is not None or card_id is not None:
        items = [_radar_context_query(symbol=symbol, card_id=card_id, facade=facade)]
    else:
        items = []
        for sym in RADAR_SYMBOLS:
            try:
                items.append(_radar_context_query(symbol=sym, facade=facade))
            except BridgeError as exc:
                if exc.code == "NOT_FOUND":
                    continue
                raise
        if not items:
            raise BridgeError("NOT_FOUND")

    all_clean = all(item.get("reason") == "" for item in items)
    status = "OK" if all_clean else "DEGRADED"
    market_source_ms = max(
        (item["as_of_ms"] for item in items if positive_timestamp(item.get("as_of_ms"))),
        default=None,
    )

    card_eval_ms: int | None = None
    card_lanes: set[str] = set()
    for item in items:
        cid = item.get("card_id")
        if type(cid) is str and sha256_text(cid) and facade.reader.path.exists():
            stored = facade.reader.card(cid)
            if stored is not None:
                card_lanes.add(card_evidence(stored))
                ev_ms = stored.get("evaluated_ms")
                if type(ev_ms) is int and (card_eval_ms is None or ev_ms > card_eval_ms):
                    card_eval_ms = ev_ms
        ctx = item.get("context")
        if type(ctx) is dict and ctx.get("basis") == "SYNTHETIC":
            card_lanes.add("SYNTHETIC")

    mkt_lane = market_lane(card_lanes)

    banners = [SYNTHETIC_MARKET_BANNER] if "SYNTHETIC" in card_lanes else []

    return _envelope(
        tool="quant_market_context",
        status=status,
        market_lane=mkt_lane,
        banners=banners,
        query_wall_ms=_now_ms(),
        card_evaluated_ms=card_eval_ms,
        market_source_as_of_ms=market_source_ms,
        deterministic_facts={
            "canonical_reader": "quant_agent_bridge.context_reader",
            "items": items,
        },
    )


def account_overlay(args):
    origin, _ = verified_turn()
    authorize(origin, POLICY)
    facade = product_facade(STATE)
    if type(args) is not dict or set(args) - {"mode", "symbol", "card_id", "snapshot_id", "include_open_orders"}:
        raise BridgeError("INVALID_ARGUMENT")
    mode = args.get("mode")
    if mode not in {"portfolio_summary", "card_overlay"}:
        raise BridgeError("INVALID_ARGUMENT")

    symbol = args.get("symbol")
    card_id = args.get("card_id")
    snapshot_id = args.get("snapshot_id")
    include_open_orders = args.get("include_open_orders", True)

    if type(include_open_orders) is not bool:
        raise BridgeError("INVALID_ARGUMENT")
    if symbol is not None and (type(symbol) is not str or symbol not in DAILY_USE_SYMBOLS):
        raise BridgeError("INVALID_ARGUMENT")
    if card_id is not None and (type(card_id) is not str or not sha256_text(card_id)):
        raise BridgeError("INVALID_ARGUMENT")
    if snapshot_id is not None and (
        type(snapshot_id) is not str or not sha256_text(snapshot_id)
    ):
        raise BridgeError("INVALID_ARGUMENT")
    if mode == "card_overlay" and card_id is None and symbol is None:
        raise BridgeError("INVALID_ARGUMENT")

    policy = load_account_risk_policy(_resolve_account_policy())
    store = AccountSnapshotStore(STATE)
    snapshot = (
        store.get(snapshot_id)
        if snapshot_id is not None
        else store.latest()
    )
    if (
        snapshot["provenance"]["source_lane"] == "LAYER2_READONLY_SNAPSHOT"
        and not LAYER2_LIVE_AUTHORIZED
    ):
        raise BridgeError("ACCOUNT_LAYER2_NOT_AUTHORIZED")

    now_ms = _now_ms()
    banners: list[str] = []
    if snapshot["provenance"]["source_lane"] == "SYNTHETIC_FIXTURE":
        banners.append(SYNTHETIC_ACCOUNT_BANNER)

    if mode == "portfolio_summary":
        summary = compute_portfolio_summary(
            snapshot, now_ms, policy, include_open_orders=include_open_orders
        )
        anchor = summary["account_snapshot_anchor"]
        status = (
            "DEGRADED"
            if anchor["snapshot_freshness_status"]
            in {
                "STALE_EXCEEDS_CONFIGURED_THRESHOLD",
                "UNKNOWN_MISSING_VENUE_TIMESTAMP",
                "UNKNOWN_CLOCK_SKEW",
            }
            else "OK"
        )
        return _envelope(
            tool="quant_account_overlay",
            status=status,
            market_lane="UNAVAILABLE",
            account_lane=snapshot["provenance"]["source_lane"],
            banners=banners,
            query_wall_ms=now_ms,
            account_venue_update_ms=snapshot["venue_update_ms"],
            account_captured_local_ms=snapshot["captured_local_ms"],
            account_age_ms=anchor["snapshot_age_ms"],
            account_freshness_status=anchor["snapshot_freshness_status"],
            deterministic_facts={
                "mode": "portfolio_summary",
                "overlay": None,
                "portfolio_summary": summary,
            },
        )

    if card_id is not None:
        card = facade.card_detail(card_id)
        if symbol is not None and card["symbol"] != symbol:
            raise BridgeError("NOT_FOUND")
    else:
        latest = facade.latest_cards(symbol)
        if not latest:
            raise BridgeError("NOT_FOUND")
        card = latest[0]

    mkt_lane = card_evidence(card)
    if mkt_lane == "SYNTHETIC":
        banners.append(SYNTHETIC_MARKET_BANNER)
    overlay = compute_account_overlay(card, snapshot, policy, now_ms)
    anchor = overlay["account_snapshot_anchor"]
    status = "DEGRADED" if overlay["suitability_status"] in {"ACCOUNT_STALE", "ACCOUNT_UNAVAILABLE"} else "OK"

    return _envelope(
        tool="quant_account_overlay",
        status=status,
        market_lane=mkt_lane,
        account_lane=snapshot["provenance"]["source_lane"],
        banners=banners,
        query_wall_ms=now_ms,
        card_evaluated_ms=card["evaluated_ms"],
        market_source_as_of_ms=source_as_of(card),
        account_venue_update_ms=snapshot["venue_update_ms"],
        account_captured_local_ms=snapshot["captured_local_ms"],
        account_age_ms=anchor["snapshot_age_ms"],
        account_freshness_status=anchor["snapshot_freshness_status"],
        deterministic_facts={
            "mode": "card_overlay",
            "overlay": overlay,
            "portfolio_summary": compute_portfolio_summary(
                snapshot, now_ms, policy, include_open_orders=include_open_orders,
            ) if anchor["snapshot_id"] is not None else None,
        },
    )


def manual_journal(args):
    origin, _ = verified_turn()
    authorize(origin, POLICY)
    if type(args) is not dict or "kind" not in args or set(args) - {
        "kind", "symbol", "trade_id", "card_id", "linkage_type",
        "evidence_filter", "limit", "before_ms", "include_note",
    }:
        raise BridgeError("INVALID_ARGUMENT")
    symbol, trade_id, card_id = (args.get(key) for key in ("symbol", "trade_id", "card_id"))
    if symbol is not None and (type(symbol) is not str or symbol not in DAILY_USE_SYMBOLS):
        raise BridgeError("INVALID_ARGUMENT")
    if trade_id is not None and (type(trade_id) is not str or not TRADE_ID_RE.fullmatch(trade_id)):
        raise BridgeError("INVALID_ARGUMENT")
    if card_id is not None and (type(card_id) is not str or not sha256_text(card_id)):
        raise BridgeError("INVALID_ARGUMENT")
    facade = AgentFacade(STATE)
    result = ManualTradeJournal(STATE, decision_db_path=facade.reader.path).query(**args)
    lanes = {trade["linked_card_evidence"] for trade in result["trades"]}
    return _envelope(
        tool="quant_manual_journal",
        status="OK",
        market_lane=market_lane(lanes),
        journal_lane=result["provenance"],
        banners=[SYNTHETIC_MARKET_BANNER] if "SYNTHETIC" in lanes else [],
        query_wall_ms=_now_ms(),
        deterministic_facts=result,
    )


def register(ctx):
    ctx.register_hook("pre_gateway_dispatch", capture_ingress)
    ctx.register_hook("pre_tool_call", guard_home_tools)
    ctx.register_tool(
        name="quant_query", toolset=TOOLSET,
        schema={
            "name": "quant_query", "description": "Read local QUANT cards, events, health, replay, or market context.",
            "parameters": {"type": "object", "additionalProperties": False, "required": ["kind"], "properties": {
                "kind": {"type": "string", "enum": list(KINDS)},
                "symbol": {"type": "string", "enum": ["BTCUSDT", "ETHUSDT", "SOLUSDT"]},
                "card_id": {"type": "string"}, "episode_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "before_ms": {"type": "integer"}, "audit_history": {"type": "boolean"},
            }},
        },
        handler=lambda args: response(query, args),
    )
    ctx.register_tool(
        name="quant_feedback", toolset=TOOLSET,
        schema={
            "name": "quant_feedback", "description": "Record one explicit paired Feishu sender's manual feedback.",
            "parameters": {"type": "object", "additionalProperties": False,
                           "required": ["card_id", "action", "note"], "properties": {
                "card_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "action": {"type": "string", "enum": list(ACTIONS)},
                "note": {"type": "string", "maxLength": 2000},
            }},
        },
        handler=lambda args: response(feedback, args),
    )
    ctx.register_tool(
        name="quant_market_context",
        toolset=TOOLSET,
        schema={
            "name": "quant_market_context",
            "description": (
                "Read stored Radar V2 descriptive market context by symbol, card_id, "
                "or bounded 3-symbol overview (delegates to S6 canonical reader)."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "symbol": {"type": "string", "enum": list(RADAR_SYMBOLS)},
                    "card_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                },
                "not": {"required": ["symbol", "card_id"]},
            },
        },
        handler=lambda args: response(market_context, args),
    )
    ctx.register_tool(
        name="quant_account_overlay",
        toolset=TOOLSET,
        schema={
            "name": "quant_account_overlay",
            "description": (
                "Read stored local account snapshot for read-only portfolio summary "
                "and 6-state stop-protection / card suitability overlay."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["mode"],
                "properties": {
                    "mode": {"type": "string", "enum": ["portfolio_summary", "card_overlay"]},
                    "symbol": {"type": "string", "enum": list(RADAR_SYMBOLS)},
                    "card_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "snapshot_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "include_open_orders": {"type": "boolean", "default": True},
                },
            },
        },
        handler=lambda args: response(account_overlay, args),
    )
    ctx.register_tool(
        name="quant_manual_journal",
        toolset=TOOLSET,
        schema={
            "name": "quant_manual_journal",
            "description": (
                "Read local Owner-reported manual trade journal records, audit events, "
                "or non-causal attribution summaries."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind"],
                "properties": {
                    "kind": {"type": "string", "enum": list(JOURNAL_KINDS)},
                    "symbol": {"type": "string", "enum": list(RADAR_SYMBOLS)},
                    "trade_id": {"type": "string", "pattern": "^[a-z0-9_-]{8,64}$"},
                    "card_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "linkage_type": {"type": "string", "enum": list(LINKAGE_TYPES)},
                    "evidence_filter": {
                        "type": "string",
                        "enum": list(EVIDENCE_FILTERS),
                        "default": "ALL",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                    "before_ms": {"type": "integer", "minimum": 1},
                    "include_note": {"type": "boolean", "default": False},
                },
            },
        },
        handler=lambda args: response(manual_journal, args),
    )
    _emit_armed_runtime_probe()
