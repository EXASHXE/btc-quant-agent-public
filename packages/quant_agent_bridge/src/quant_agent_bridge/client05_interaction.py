"""CLIENT-05 action bindings and pending results on the authenticated Feishu route."""

import hmac
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from hashlib import sha256
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic

from quant_core.admission import CausalAdapter
from quant_core.model import digest
from quant_core.monitoring_contracts import LockedAccountContextProvider, utc_milliseconds
from quant_core.radar_runtime import radar_state_path
from quant_core.review_storage import review_db
from quant_transport.routes import DAILY_USE_SYMBOLS

from . import advisory_v3, market_summary_view
from .ai_workspace import APP_ID as _APP_ID
from .ai_workspace import (
    DAY_MS,
    AdvisorySystemPrincipal,
    ReviewBinding,
    ReviewLedger,
    decode_review_origin,
)
from .ai_workspace import LEGACY_SCHEMA as _SCHEMA
from .candidate_events import classify_candidate_events
from .client05_cards import (
    SKIP_REASONS,
    render_inspection,
    render_opportunity,
    render_overview,
    render_skip_confirmation,
    render_unavailable_inspection,
)
from .event_advisory import (
    DELIVERY_LABEL_VERIFIED,
    BackendReply,
    advisory_prompt_v2,
    build_authoritative_numbers,
    estimate_tokens,
    is_watch_advisory_eligible_assessment,
    route_advisory_tier,
    validate_event_advisory_v2,
    verify_advisory_v2,
)
from .event_llm_gate import _assessment_identity_bound, _bound_assessment
from .facade import BridgeError, card_evidence, positive_timestamp
from .feishu_environment import CLIENT05_CARD_FORMAT, review_action_id_for_environment
from .guardian_incidents import GUARDIAN_INCIDENTS_DB, GuardianIncidentLedger
from .hermes_adapter import HOME_CHAT, FeishuOrigin, authorize
from .market_review import market_review_request, verify_market_review
from .market_summary_view import (
    SUMMARY_CADENCE_MS,
    SUMMARY_MAX_AGE_MS,
    ClosedPriceHistory,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
    project_closed_price_history,
)
from .mtf_regime_view import build_mtf_regime_view, render_mtf_regime_card
from .opportunity_center import (
    HISTORY_LIMIT,
    JOURNAL_SOURCES,
    PAGE_SIZE,
    center_binding,
    opportunity_detail,
    opportunity_detail_v2,
    project_center,
    project_decision_journal,
    render_center,
    render_decision_journal,
)
from .opportunity_center import (
    LABELS as CENTER_LIFECYCLE_LABELS,
)
from .opportunity_watchlist import ATTENTION_STATES
from .outbox import (
    CARD_UPDATES_NAME,
    SUMMARY_DELIVERY_NAME,
    CardUpdateKey,
    CardUpdateOutbox,
    SummaryDeliveryOutbox,
)
from .public_history import read_projected_bars
from .publication_manifest import (
    MANIFEST_DB_NAME,
    PublicationManifestError,
    PublicationManifestStore,
)
from .review_privacy import stable_id
from .risk_center import (
    build_risk_center_view,
    render_incident_detail,
    render_risk_center,
    risk_center_binding,
)
from .unified_opportunity_view import build_unified_opportunity_view

LOG = logging.getLogger(__name__)

CARD_FORMAT = CLIENT05_CARD_FORMAT
ACTIONS = {
    "overview": {"select", "inspect", "refresh", "market_ai", "center", "risk"},
    "center": {
        "filter", "filter_lifecycle", "filter_attention", "page", "detail",
        "track", "skip", "undo", "journal", "risk", "mtf", "overview",
    },
    "journal": {"filter", "filter_source", "page", "center", "overview"},
    "risk": {"refresh", "incident_detail", "center", "overview"},
    "incident": {"risk", "overview"},
    "mtf": {"refresh", "center", "overview"},
    "inspection": {"refresh", "inspection_ai", "mtf", "overview", "history_tf"},
    "candidate": {"track", "skip_menu", "skip", "undo", "candidate", "fast", "deep", "refresh", "history_tf"},
}
_V6_SURFACES = {"journal", "risk", "incident", "mtf"}
_V6_CENTER_ACTIONS = {"filter_lifecycle", "filter_attention", "track", "skip", "undo", "journal", "risk", "mtf"}
_AI_ACTIONS = {"market_ai", "inspection_ai", "fast", "deep"}
@dataclass(frozen=True, slots=True)
class CapturedMarket:
    view: object
    cards: dict
    contexts: dict
    history_by_symbol: dict[str, ClosedPriceHistory] = field(default_factory=dict)
    history_frames_by_symbol: dict[str, dict[str, ClosedPriceHistory]] = field(default_factory=dict)
    volume_by_symbol: dict = field(default_factory=dict)
    publication_manifest: dict | None = None


class MarketSnapshotCache:
    """One publication per isolated, read-only Sandbox facade; no private state."""
    def __init__(self, load, revision, *, clock=monotonic, ttl_seconds=300):
        self._load = load
        self._revision = revision
        self._clock = clock
        self._ttl = ttl_seconds
        self._lock = Lock()
        self._entry = None

    def __call__(self, *, force=False):
        with self._lock:
            key = self._revision()
            now = self._clock()
            if (not force and key is not None and self._entry is not None
                    and self._entry[0] == key and now - self._entry[1] < self._ttl):
                return self._entry[2]
            # A failed refresh must not fall back to the previous cached view.
            self._entry = None
            result = self._load()
            if key is not None and key == self._revision():
                self._entry = (key, self._clock(), result)
            return result


def capture_latest(interaction):
    """Reopen the most recent local publication without issuing a market request."""
    candidates = [card for card in interaction.facade.latest_cards()
                  if card.get("symbol") in DAILY_USE_SYMBOLS
                  and isinstance(card.get("evaluation_receipt"), dict)
                  and positive_timestamp(card["evaluation_receipt"].get("source_published_venue_ms"))]
    if not candidates:
        raise BridgeError("CLIENT05_NO_CAPTURE")
    source = max(candidates, key=lambda c: (c["evaluation_receipt"]["source_published_venue_ms"],
                                            c["evaluation_receipt"].get("source_scan_id", 0)))
    receipt = source["evaluation_receipt"]
    matching_cards = [
        card for card in candidates
        if all(card["evaluation_receipt"].get(key) == receipt.get(key)
               for key in ("source_publication_sha256", "source_scan_id", "bar_cutoff_venue_ms",
                           "source_published_venue_ms"))
    ]
    duplicate_symbols = len(matching_cards) != len({card.get("symbol") for card in matching_cards})
    rows = {card["symbol"]: card for card in matching_cards}
    contexts = {}
    changes = {}
    histories = {}
    frame_histories = {}
    volume = {}
    for symbol, card in rows.items():
        try:
            contexts[symbol] = interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            continue
    cutoff = receipt.get("bar_cutoff_venue_ms")
    if not positive_timestamp(cutoff):
        raise BridgeError("CLIENT05_NO_CAPTURE")
    evidence = interaction.facade.state / "market_evidence.sqlite"
    if not evidence.is_file():
        evidence = radar_state_path(interaction.facade.state) / "market_evidence.sqlite"
    if evidence.is_file() and not getattr(interaction.facade, "projection_only", False):
        adapter = CausalAdapter(evidence)
        for symbol, card in rows.items():
            try:
                market = adapter.read(symbol, scan=receipt["source_scan_id"])
                if (market.source.get("source_publication_sha256") == receipt["source_publication_sha256"]
                        and market.cutoff_ms == cutoff):
                    bars = market.bars.get("4h", ())
                    published = card["evaluation_receipt"]["source_published_venue_ms"]
                    change = extract_causal_4h_change_from_bars(
                        bars, bar_cutoff_ms=cutoff, as_of_ms=published,
                        source_publication_sha256=receipt["source_publication_sha256"],
                    )
                    if change is not None:
                        changes[symbol] = change
                    if market.evaluated_ms == published:
                        history = project_closed_price_history(bars, cutoff_ms=cutoff, published_ms=published)
                        if history is not None:
                            histories[symbol] = history
                            volume[symbol] = advisory_v3.closed_bar_behavior(bars, history)
                        frames = {}
                        for frame in ("1h", "15m"):
                            extra = project_closed_price_history(
                                market.bars.get(frame, ()), cutoff_ms=cutoff,
                                published_ms=published, max_bars=32, frame=frame)
                            if extra is not None:
                                frames[frame] = extra
                        if frames:
                            frame_histories[symbol] = frames
            except (ValueError, OSError):
                continue
    projection_path = getattr(interaction.facade, "public_history_path", None)
    if projection_path is not None:
        for symbol, card in rows.items():
            published = card["evaluation_receipt"]["source_published_venue_ms"]
            frames = {}
            for frame in ("1h", "15m"):
                extra_bars = read_projected_bars(projection_path, card, frame=frame)
                extra = project_closed_price_history(
                    extra_bars, cutoff_ms=cutoff, published_ms=published, max_bars=32, frame=frame)
                if extra is not None:
                    frames[frame] = extra
            if frames:
                frame_histories[symbol] = frames
            bars = read_projected_bars(projection_path, card)
            if bars:
                published = card["evaluation_receipt"]["source_published_venue_ms"]
                histories[symbol] = project_closed_price_history(
                    bars, cutoff_ms=cutoff, published_ms=published, max_bars=32)
                volume[symbol] = advisory_v3.closed_bar_behavior(bars, histories[symbol])
                change = extract_causal_4h_change_from_bars(
                    bars, bar_cutoff_ms=cutoff, as_of_ms=published,
                    source_publication_sha256=receipt["source_publication_sha256"])
                if change is not None:
                    changes[symbol] = change
    tick = cutoff - cutoff % SUMMARY_CADENCE_MS
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick, now_ms=max(c["evaluated_ms"] for c in rows.values()),
        cards=list(rows.values()), contexts_by_symbol=contexts, causal_4h_change_by_symbol=changes,
        latest_in_window=True,
    )
    view_rows = {row.symbol: row for row in view.rows}
    publication_matches_view = (
        view.evidence_lane == "GENUINE"
        and view.source_publication_sha256 == receipt.get("source_publication_sha256")
        and view.source_scan_id == receipt.get("source_scan_id")
        and view.as_of_ms == receipt.get("source_published_venue_ms")
    )
    completed_symbols = []
    if publication_matches_view and not duplicate_symbols:
        for symbol in DAILY_USE_SYMBOLS:
            card = rows.get(symbol)
            row = view_rows.get(symbol)
            if card is not None and row is not None and row.valid_fact and card_evidence(card) == "GENUINE":
                completed_symbols.append(symbol)
    try:
        # The consumer never publishes READY; only a completed Radar scan may do so.
        observed = PublicationManifestStore._manifest(
            source_publication_sha256=receipt.get("source_publication_sha256"),
            source_scan_id=receipt.get("source_scan_id"),
            bar_cutoff_venue_ms=cutoff,
            source_published_venue_ms=receipt.get("source_published_venue_ms"),
            expected_symbols=DAILY_USE_SYMBOLS,
            completed_symbols=completed_symbols,
            card_ids={symbol: rows[symbol]["card_id"] for symbol in completed_symbols},
        )
        manifest = None
        if observed["status"] == "READY":
            manifest = PublicationManifestStore(
                getattr(interaction.facade, "publication_manifest_path",
                        interaction.facade.state / MANIFEST_DB_NAME)).read_ready(observed["generation_id"])
        if manifest != observed:
            manifest = observed | {
                "status": "INCOMPLETE", "manifest_sha256": None,
                "reason": "PRODUCER_MANIFEST_NOT_READY",
            }
    except PublicationManifestError:
        raise BridgeError("PUBLICATION_INCOMPLETE") from None
    return CapturedMarket(view, rows, contexts, histories, frame_histories, volume, manifest)


def overview_binding(view):
    return digest([
        view.source_publication_sha256, view.source_scan_id, view.tick_ms, view.as_of_ms,
        [(row.symbol, row.card_id, row.disposition) for row in view.rows],
    ])


def bind_actions(surface, snapshot, *, chat_id, sender_open_id, signing_key, symbol=None, revision=1,
                 environment_id="production", expected_chat_id=HOME_CHAT):
    if environment_id not in {"sandbox", "production"} or type(expected_chat_id) is not str or not expected_chat_id:
        raise BridgeError("FEISHU_ENVIRONMENT_INVALID")
    def bind(action, **extra):
        value = {"card_format": CARD_FORMAT, "surface": surface, "snapshot": snapshot,
                 "revision": revision, "action": action, "quant_environment": environment_id, **extra}
        if symbol is not None and action != "center":
            value["symbol"] = symbol
        if surface == "overview" and symbol is not None and action in ("center", "risk"):
            value["market_symbol"] = symbol
        return value | {"action_id": review_action_id_for_environment(
            value, chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key,
            expected_chat_id=expected_chat_id,
        )}
    return bind


class Client05Interaction:
    def __init__(self, interaction, *, clock_ms, policy, ledger, candidate_backend=None, market_backend=None,
                 authorized=lambda: False, capture=None, enable_workspace=False,
                 enable_v6_terminal=False, risk_provider=None, incident_ledger=None,
                 update_transport=None, update_config_path=None, update_config_sha256=None,
                 environment_id="production", home_chat_id=None, v3_backend=None, v3_limits=None,
                 v3_auto_config=None, summary_max_age_ms=SUMMARY_MAX_AGE_MS, on_refresh_request=None,
                 summary_patch_receipts=False):
        if environment_id not in {"sandbox", "production"}:
            raise BridgeError("FEISHU_ENVIRONMENT_INVALID")
        self.environment_id = environment_id
        self.home_chat_id = home_chat_id if home_chat_id is not None else getattr(interaction, "home_chat_id", HOME_CHAT)
        if type(self.home_chat_id) is not str or not self.home_chat_id:
            raise BridgeError("HERMES_HOME_CHAT_INVALID")
        self.interaction = interaction
        self.clock_ms = clock_ms
        self.policy = policy
        self.ledger = ledger
        self.candidate_backend = candidate_backend
        self.market_backend = market_backend
        self.v3_backend = v3_backend
        self.summary_max_age_ms = int(summary_max_age_ms)
        self._on_refresh_request = on_refresh_request
        self.v3_limits = v3_limits or advisory_v3.TIER_LIMITS
        self.v3_auto_config = v3_auto_config or {
            "enabled": False, "poll_interval_seconds": 15,
            "periodic_enabled": True, "material_enabled": True,
        }
        if (type(self.v3_auto_config) is not dict
                or set(self.v3_auto_config) != {"enabled", "poll_interval_seconds", "periodic_enabled", "material_enabled"}
                or type(self.v3_auto_config["enabled"]) is not bool
                or type(self.v3_auto_config["poll_interval_seconds"]) is not int
                or not 5 <= self.v3_auto_config["poll_interval_seconds"] <= 300
                or type(self.v3_auto_config["periodic_enabled"]) is not bool
                or type(self.v3_auto_config["material_enabled"]) is not bool
                or (self.v3_auto_config["enabled"] and v3_backend is None)):
            raise BridgeError("ADVISORY_V3_AUTO_CONFIG")
        if v3_backend is not None and not enable_workspace:
            raise BridgeError("ADVISORY_V3_WORKSPACE_REQUIRED")
        self._auto_last_check = 0.0
        self.authorized = authorized
        self.capture = capture or (lambda: capture_latest(interaction))
        revision = getattr(getattr(interaction, "facade", None), "public_snapshot_revision", None)
        if capture is None and environment_id == "sandbox" and callable(revision):
            self.capture = MarketSnapshotCache(self.capture, revision)
        self.slot = BoundedSemaphore()
        if type(enable_workspace) is not bool or type(enable_v6_terminal) is not bool:
            raise BridgeError("CLIENT07_CONFIG")
        if enable_v6_terminal and not enable_workspace:
            raise BridgeError("CLIENT07_CONFIG")
        if update_transport is not None and (
            not enable_workspace or not callable(update_transport)
            or update_config_path is None or update_config_sha256 is None
        ):
            raise BridgeError("CLIENT07_UPDATE_CONFIG")
        self.enable_v6_terminal = enable_v6_terminal
        self.risk_provider = risk_provider
        self.incident_ledger = incident_ledger
        self.update_transport = update_transport
        self.update_config_path = update_config_path
        self.update_config_sha256 = update_config_sha256
        self.summary_patch_receipts = summary_patch_receipts
        self.workspace = ReviewLedger(ledger, clock_ms, policy) if enable_workspace else None

    def tick(self, *, signing_key):
        """Process at most one recovered or newly queued request."""
        if self.workspace is None or not self.ledger.exists() or self.authorized() is not True:
            return
        row = self.workspace.next_job()
        if row is not None:
            try:
                origin = decode_review_origin(json.loads(row["origin"]))
                if isinstance(origin, AdvisorySystemPrincipal):
                    self._run_system_market_job(row, origin)
                else:
                    authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
                    self._handle(origin, json.loads(row["action"]), signing_key=signing_key, job=row)
                    # Snapshot checks can return before reaching the worker.
                    self.workspace.skip(row, "STALE")
            except (BridgeError, ValueError, OSError, sqlite3.Error):
                self.workspace.skip(row, "STALE")
        self._deliver_one(signing_key)

    def service_workspace(self, *, signing_key):
        """Run bounded auto publication observation and one durable workspace step."""
        if self.workspace is None:
            return
        auto_due = False
        if self.v3_auto_config["enabled"]:
            try:
                self.workspace.ensure()
                now = monotonic()
                auto_due = now - self._auto_last_check >= self.v3_auto_config["poll_interval_seconds"]
                if auto_due:
                    self._auto_last_check = now
            except (OSError, ValueError, sqlite3.Error):
                return
        if not self.ledger.exists() or not self.authorized() or not self.slot.acquire(blocking=False):
            return

        def work():
            try:
                if auto_due:
                    try:
                        self._produce_auto_market_review()
                    except BridgeError as exc:
                        if str(exc) != "PUBLICATION_INCOMPLETE":
                            raise
                self.tick(signing_key=signing_key)
            except (BridgeError, OSError, ValueError, sqlite3.Error) as exc:
                # A later tick can recover; never log provider payloads or source records.
                LOG.warning("ADVISORY_V3_WORKSPACE_TICK_FAILED exception_type=%s", type(exc).__name__)
            finally:
                self.slot.release()

        try:
            if auto_due or self.workspace.has_work():
                Thread(target=work, name="quant-client07-tick", daemon=True).start()
                return
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            pass
        self.slot.release()

    def _produce_auto_market_review(self):
        """Observe one immutable publication; atomically persist watermark and optional job."""
        if (not self.v3_auto_config["enabled"] or self.v3_backend is None
                or self.policy.enabled is not True or self.authorized() is not True):
            return
        try:
            captured = self._capture_market(force=True)
        except BridgeError as exc:
            if str(exc) == "CLIENT05_NO_CAPTURE":
                raise BridgeError("PUBLICATION_INCOMPLETE") from None
            raise
        manifest = captured.publication_manifest
        if type(manifest) is not dict or manifest.get("status") != "READY":
            raise BridgeError("PUBLICATION_INCOMPLETE")
        view = captured.view
        signature = advisory_v3.publication_signature(view, captured.cards)
        watermark = self.workspace.auto_watermark()
        if watermark is None:
            self.workspace.auto_observe(
                expected_publication=None, publication=view.source_publication_sha256,
                scan_id=view.source_scan_id, tick_ms=view.tick_ms, signature=signature,
                cooldown_seconds=self.policy.symbol_cooldown_seconds)
            return
        if watermark["publication_sha"] == view.source_publication_sha256:
            return
        now = self.clock_ms()
        plan = advisory_v3.plan_publication_review(
            view, previous_signature=watermark["signature"], current_signature=signature,
            last_market_tick=watermark["tick_ms"], allow_periodic=self.v3_auto_config["periodic_enabled"],
            allow_material=self.v3_auto_config["material_enabled"],
        )
        # capture_latest validates publication-relative consistency; this separate
        # wall-clock gate prevents an old but internally consistent publication
        # from being packaged or admitted for a new automatic model invocation.
        fresh = (type(view.as_of_ms) is int and 0 <= now - view.as_of_ms <= self.summary_max_age_ms)
        binding = None
        legacy_id = input_digest = None
        eligible = False
        if plan and fresh:
            decision = plan[0]
            tier = decision["tier"]
            bundle = advisory_v3.build_bundle(
                captured, scope="MARKET", snapshot_id=overview_binding(view), tier=tier,
                skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
            expires_ms = view.as_of_ms + self.summary_max_age_ms
            model = self.policy.model_for_tier(tier)
            limits = self.v3_limits[tier]
            action = {
                "surface": "overview", "scope": "MARKET", "action": "auto_market_review",
                "snapshot": overview_binding(view), "revision": 1, "tier": tier,
                "publication": view.source_publication_sha256, "scan": view.source_scan_id,
                "publication_generation": manifest["generation_id"],
                "publication_manifest_sha256": manifest["manifest_sha256"],
                "expected_symbols": manifest["expected_symbols"],
                "tick_ms": view.tick_ms, "changed_symbols": list(decision["changed_symbols"]),
                "trigger": decision["trigger"], "periodic": decision["periodic"],
                "material": decision["material"], "conflict": decision["conflict"],
                "symbols": list(bundle.body["symbols"]), "bundle_request_id": bundle.body["request_id"],
                "evidence_digest": bundle.body["evidence_digest"],
            }
            principal = AdvisorySystemPrincipal(
                "SYSTEM", "quant-advisory-v3-auto", "system:quant-advisory-v3-auto",
                "system:public-market",
                "sys_" + digest([view.source_publication_sha256, bundle.body["request_id"]])[:48],
                now,
            )
            binding = ReviewBinding(principal, action, None, expires_ms, contract_version=advisory_v3.REQUEST)
            legacy_id = digest([binding.request_id, bundle.body["request_id"]])
            fingerprint = digest([
                sha256(bundle.prompt).hexdigest(), model, tier, list(limits),
                getattr(self.v3_backend, "skill_digest", None), getattr(self.v3_backend, "provider", None),
            ])
            overhead = getattr(self.v3_backend, "input_overhead", 0)
            eligible = (expires_ms > now and self.policy.enabled and self.authorized() is True
                        and type(overhead) is int and overhead >= 0
                        and estimate_tokens(bundle.prompt) + overhead <= limits[0])
            input_digest = fingerprint
        self.workspace.auto_observe(
            expected_publication=watermark["publication_sha"], publication=view.source_publication_sha256,
            scan_id=view.source_scan_id, tick_ms=view.tick_ms, signature=signature,
            binding=binding, legacy_id=legacy_id, input_digest=input_digest, may_enqueue=eligible,
            cooldown_seconds=self.policy.symbol_cooldown_seconds,
        )

    def _system_market_current(self, action):
        try:
            captured = self._capture_market(force=True)
            manifest = captured.publication_manifest
            if type(manifest) is dict and manifest.get("status") == "INCOMPLETE":
                # During a newer partial scan the admitted READY generation is
                # still current. Never substitute the partial cards into its prompt.
                latest = PublicationManifestStore(
                    self.interaction.facade.state / MANIFEST_DB_NAME).latest_ready()
                return (latest is not None
                        and latest["generation_id"] == action.get("publication_generation")
                        and latest["manifest_sha256"] == action.get("publication_manifest_sha256")
                        and latest["expected_symbols"] == action.get("expected_symbols")
                        and latest["source_publication_sha256"] == action.get("publication")
                        and latest["source_scan_id"] == action.get("scan"))
            return (type(manifest) is dict and manifest.get("status") == "READY"
                    and manifest.get("generation_id") == action.get("publication_generation")
                    and manifest.get("manifest_sha256") == action.get("publication_manifest_sha256")
                    and manifest.get("expected_symbols") == action.get("expected_symbols")
                    and manifest.get("completed_symbols") == action.get("expected_symbols")
                    and captured.view.source_publication_sha256 == action["publication"]
                    and captured.view.source_scan_id == action["scan"]
                    and overview_binding(captured.view) == action["snapshot"])
        except (OSError, ValueError, KeyError, BridgeError):
            return False

    def _run_system_market_job(self, row, principal):
        action = json.loads(row["action"])
        if (self.v3_backend is None or action.get("scope") != "MARKET"
                or action.get("action") != "auto_market_review"
                or action.get("tier") not in advisory_v3.TIER_LIMITS
                or not self.authorized() or self.clock_ms() >= row["expires_ms"]):
            self.workspace.skip(row, "POLICY_SKIP")
            return
        try:
            captured = self._capture_market(force=True)
        except BridgeError:
            self.workspace.skip(row, "STALE")
            return
        if type(captured.publication_manifest) is not dict or captured.publication_manifest.get("status") != "READY":
            # Do not consume a partial scan or discard a still-current READY job.
            if not self._system_market_current(action):
                self.workspace.skip(row, "STALE")
            return
        if not self._system_market_current(action):
            self.workspace.skip(row, "STALE")
            return
        bundle = advisory_v3.build_bundle(
            captured, scope="MARKET", snapshot_id=action["snapshot"], tier=action["tier"],
            skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
        if (bundle.body["request_id"] != action.get("bundle_request_id")
                or bundle.body["evidence_digest"] != action.get("evidence_digest")):
            self.workspace.skip(row, "STALE")
            return
        binding = ReviewBinding(principal, action, None, row["expires_ms"], contract_version=advisory_v3.REQUEST)
        self._v3_job(bundle, binding, job=row, current=lambda: self._system_market_current(action))

    def _deliver_one(self, signing_key):
        row = self.workspace.next_delivery()
        if row is None:
            return
        value = json.loads(row["action"])
        if value["surface"] in {"overview", "inspection"} and self.v3_backend is not None:
            self._deliver_summary_v3(row, signing_key)
            return
        key = CardUpdateKey(**json.loads(row["update_key"])) if row["update_key"] else None
        if row["delivery"] == "CLAIMED":
            state = self._update_state(key) if key else "NOT_UPDATED"
            self.workspace.delivery_result(row, "FALLBACK" if state in ("NOT_UPDATED", "FAILED") else state)
            return
        if value["surface"] != "candidate" or self.update_transport is None:
            self.workspace.delivery_result(row, "FALLBACK")
            return
        from .feishu_sender import FeishuSender

        origin = FeishuOrigin(**json.loads(row["origin"]))
        state = "STALE"
        try:
            card = self.interaction.facade.card_detail(value["snapshot"])
            context = self.interaction.market_context(card_id=card["card_id"])
            event = self._event(card, context)
            result = validate_event_advisory_v2(advisory_v3.stored_candidate(json.loads(row["result"])))
            expected = review_action_id_for_environment(
                {name: field for name, field in value.items() if name != "action_id"}, chat_id=origin.chat_id,
                sender_open_id=origin.sender_open_id, signing_key=signing_key,
                expected_chat_id=self.home_chat_id,
            )

            def authorized():
                if self.authorized() is not True or not hmac.compare_digest(expected, value["action_id"]):
                    return False
                authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
                current = self.interaction.facade.latest_cards(card["symbol"])
                return any(item["card_id"] == card["card_id"] for item in current)

            if (event is not None and event.event_id == result.event_id
                    and self.clock_ms() < row["expires_ms"] and authorized()
                    and self._candidate_anchor_current(origin, value, card=card)):

                def record(update_key):
                    nonlocal key
                    self.workspace.record_update_key(row, update_key)
                    key = update_key

                # The sender pins the protected destination and claims the exact
                # next card revision before entering the injected transport.
                sender = FeishuSender(
                    self.interaction.facade, config_path=self.update_config_path,
                    client05_audience=origin.sender_open_id, client05_signing_key=signing_key,
                    client05=self.enable_v6_terminal and self.environment_id == "production",
                    client05_v6_terminal=self.enable_v6_terminal and self.environment_id == "production",
                )
                sender.update_unified_card(
                    original_message_id=origin.message_id, revision=value["revision"] + 1, card=card,
                    market_context=context, event=event, advisory=result, delivery_label=DELIVERY_LABEL_VERIFIED,
                    expected_receive_id=origin.chat_id, expected_config_sha256=self.update_config_sha256,
                    authorized=authorized, clock_ms=self.clock_ms, deadline_ms=row["expires_ms"],
                    enable_card_update=True, update_transport=self.update_transport,
                    expected_previous_revision=value["revision"], record_update_key=record,
                )
                state = self._update_state(key)
        except (ValueError, OSError, sqlite3.Error):
            if key is not None:
                state = self._update_state(key)
            elif state == "STALE":
                state = "FALLBACK"
        self.workspace.delivery_result(row, "FALLBACK" if state in ("NOT_UPDATED", "FAILED") else state)

    def _deliver_summary_v3(self, row, signing_key):
        """Same durable review/outbox lifecycle, but a summary has no candidate episode."""
        if row["delivery"] == "CLAIMED":
            self.workspace.summary_finish_patch(row, "AMBIGUOUS" if row["update_key"] else "FALLBACK")
            return
        if self.update_transport is None:
            self.workspace.delivery_result(row, "FALLBACK")
            return
        from .feishu_sender import FeishuConfig

        claimed = False
        state = "FALLBACK"
        provider_receipt = None
        try:
            origin = FeishuOrigin(**json.loads(row["origin"]))
            value = json.loads(row["action"])
            failed_review = self.summary_patch_receipts and row["state"] == "FAILED"
            result = json.loads(row["result"]) if row["result"] is not None else None
            if not failed_review and (type(result) is not dict or result.get("schema") != advisory_v3.RESPONSE):
                return
            expected = review_action_id_for_environment(
                {k: v for k, v in value.items() if k != "action_id"},
                chat_id=origin.chat_id, sender_open_id=origin.sender_open_id, signing_key=signing_key,
                expected_chat_id=self.home_chat_id)
            def authorized():
                if (self.authorized() is not True or self.clock_ms() >= row["expires_ms"]
                        or not hmac.compare_digest(expected, value["action_id"])):
                    return False
                authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
                return True

            if not authorized() or not self._market_current(origin, value):
                return
            captured = self._capture_market(force=True)
            scope = "MARKET" if value["surface"] == "overview" else "INSPECTION"
            if not failed_review:
                bundle = advisory_v3.build_bundle(captured, scope=scope, snapshot_id=value["snapshot"],
                                                  tier=result["tier"], symbol=value.get("symbol"),
                                                  skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
                if (bundle.body["evidence_digest"] != result["evidence_digest"]
                        or bundle.body["request_id"] != result["request_id"]):
                    return
            def binder(kind, snapshot, *, selected=None, revision=None):
                return bind_actions(kind, snapshot, chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                                    signing_key=signing_key, symbol=selected, revision=value["revision"] + 1,
                                    environment_id=self.environment_id, expected_chat_id=self.home_chat_id)

            rendered = self._market(origin, value, value.get("symbol"), binder,
                                    override_review=None if failed_review else advisory_v3.review_lines(result),
                                    override_state="FAILED" if failed_review else None,
                                    captured_override=captured)
            config = FeishuConfig.load(self.update_config_path, expected_sha256=self.update_config_sha256)
            if (config.receive_id != origin.chat_id or config.receive_id_type != "chat_id"
                    or not config.enable_native_card_update):
                return
            key = advisory_v3.SummaryPatchKey(row["request_id"], origin.message_id, origin.chat_id,
                                             value["revision"] + 1, value["snapshot"], digest(rendered))
            if not self.workspace.summary_claim_patch(row, origin, value, key):
                return
            claimed = True
            # The durable claim blocks competing navigation, not the callback thread.
            if not authorized() or not self._market_snapshot_current(origin, value):
                return
            state = "AMBIGUOUS"
            status, outcome = self.update_transport(origin.message_id, rendered, key, config)
            code = outcome.get("code") if type(outcome) is dict else None
            if status == 200 and type(code) is int and code == 0:
                state = "UPDATED"
                if self.summary_patch_receipts:
                    from .feishu_payload import patch_card_request, request_bytes

                    provider_receipt = {
                        "http_status": status, "provider_code": code,
                        "request_sha256": sha256(request_bytes(patch_card_request(rendered))).hexdigest(),
                        "response_sha256": digest(outcome),
                    }
            elif status == 409 or (type(code) is str and code.upper() in {"REVISION_CONFLICT", "REVISION_CONFLICTED"}):
                # A provider-confirmed revision conflict is a definite non-write, not an ambiguous timeout.
                state = "FALLBACK"
            elif (status == 200 and type(code) is int) or status in {400, 401, 403, 404}:
                state = "FALLBACK"
        except (ValueError, OSError, KeyError, sqlite3.Error):
            pass
        except Exception as exc:  # noqa: BLE001
            # Provider exceptions can contain sensitive wire payloads; log type only.
            LOG.warning("ADVISORY_V3_PATCH_FAILURE exception_type=%s", type(exc).__name__)
        finally:
            if claimed:
                self.workspace.summary_finish_patch(row, state, provider_receipt=provider_receipt)
            else:
                self.workspace.delivery_result(row, "FALLBACK")

    def reconcile_summary_update(self, key, *, independently_confirmed):
        if self.v3_backend is None or self.authorized() is not True or independently_confirmed is not True:
            raise BridgeError("SUMMARY_PATCH_RECONCILIATION_NOT_AUTHORIZED")
        origin = self.workspace.reconciliation_origin(key)
        if origin is None:
            raise BridgeError("SUMMARY_PATCH_RECONCILIATION_NOT_AUTHORIZED")
        authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
        self.workspace.summary_reconcile(key, independently_confirmed=True)

    def _update_state(self, key):
        return CardUpdateOutbox(self.interaction.facade.state).update_state(key)

    def reconcile_update(self, key, *, independently_confirmed):
        """Record an independently verified ACK. Never re-send the patch."""
        if self.workspace is None or independently_confirmed is not True or self.authorized() is not True:
            raise BridgeError("CLIENT07_RECONCILIATION_NOT_AUTHORIZED")
        origin = self.workspace.reconciliation_origin(key)
        if origin is None:
            raise BridgeError("CLIENT07_RECONCILIATION_NOT_AUTHORIZED")
        authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
        outcome = CardUpdateOutbox(self.interaction.facade.state).acknowledge_reconciled(key)
        self.workspace.reconcile_delivery(key)
        return outcome

    def handle(self, origin, value, *, signing_key, option=None):
        return self._handle(origin, value, signing_key=signing_key, option=option)

    def _handle(self, origin, value, *, signing_key, option=None, job=None):
        # GatewayIngress has already authenticated the relay and paired the
        # recipient. The action binds the resource and its revision to that pair.
        fields = {"action_id", "card_format", "surface", "snapshot", "revision", "action"}
        extra_allowed = {"symbol", "reason", "page", "episode", "lifecycle", "attention", "source", "incident",
                         "quant_environment", "market_symbol", "history_tf"}
        if (type(value) is not dict or not fields <= value.keys() <= fields | extra_allowed
                or value["card_format"] != CARD_FORMAT or type(value["surface"]) is not str
                or value.get("quant_environment", "production") != self.environment_id
                or value["surface"] not in ACTIONS or type(value["action"]) is not str
                or value["action"] not in ACTIONS[value["surface"]]
                or type(value["revision"]) is not int or value["revision"] < 1):
            raise BridgeError("CLIENT05_ACTION_INVALID")
        stable_id(value["snapshot"], hashed=True)
        action_id = stable_id(value["action_id"], hashed=True)
        surface, action = value["surface"], value["action"]
        if not self.enable_v6_terminal and (
            surface in _V6_SURFACES
            or (surface == "overview" and action == "risk")
            or (surface == "center" and action in _V6_CENTER_ACTIONS)
            or (surface == "inspection" and action in {"mtf", "history_tf"})
            or (surface == "candidate" and action in {"undo", "history_tf"})
        ):
            raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
        if (("history_tf" in value) != (surface in {"inspection", "candidate"} and action == "history_tf")
                or ("history_tf" in value and value["history_tf"] not in ("4h", "1h", "15m"))):
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        symbol = value.get("symbol")
        market_symbol = value.get("market_symbol")
        if market_symbol is not None and (type(market_symbol) is not str
                or market_symbol not in market_summary_view.SUPPORTED_SUMMARY_SYMBOLS):
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        if surface == "center":
            if (type(value.get("page")) is not int or not 0 <= value["page"] <= (HISTORY_LIMIT + 15) // PAGE_SIZE
                    or (action in ("detail", "track", "skip", "undo", "mtf")) != ("episode" in value)):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            if "episode" in value:
                stable_id(value["episode"])
            if "lifecycle" in value and value["lifecycle"] not in CENTER_LIFECYCLE_LABELS:
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            if "attention" in value and value["attention"] not in ATTENTION_STATES:
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
        elif surface == "journal":
            if type(value.get("page")) is not int or not 0 <= value["page"] <= 20:
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            if "source" in value and value["source"] not in JOURNAL_SOURCES:
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
        elif surface == "risk":
            if (action == "incident_detail") != ("incident" in value):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            if "incident" in value:
                stable_id(value["incident"], hashed=True)
        elif {"page", "episode", "lifecycle", "attention", "source", "incident"} & value.keys():
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        supported = DAILY_USE_SYMBOLS if surface == "candidate" else market_summary_view.SUPPORTED_SUMMARY_SYMBOLS
        if (symbol is not None and (type(symbol) is not str or symbol not in supported)
                or (action == "skip") != ("reason" in value)
                or (action == "skip" and (type(value["reason"]) is not str or value["reason"] not in SKIP_REASONS))
                or (action == "select" and (type(option) is not str or option not in supported))):
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        expected = review_action_id_for_environment(
            {k: v for k, v in value.items() if k != "action_id"}, chat_id=origin.chat_id,
            sender_open_id=origin.sender_open_id, signing_key=signing_key,
            expected_chat_id=self.home_chat_id,
        )
        if not hmac.compare_digest(action_id, expected):
            raise BridgeError("CLIENT05_ACTION_AUDIENCE")

        summary_revisioned = (self.v3_backend is not None and self.update_transport is not None
                              and surface != "candidate")
        if (summary_revisioned and job is None
                and (not self._summary_anchor(origin) or not self.workspace.summary_admit(origin, value))):
            return {"toast": {"type": "info", "content": "原卡版本已更新或回执待确认"}}

        def binder(kind, key, *, selected=None, revision=1):
            if summary_revisioned and job is None:
                revision = value["revision"] + 1
            if kind == "overview" and selected is None:
                selected = market_symbol
            bind = bind_actions(kind, key, chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                                signing_key=signing_key, symbol=selected, revision=revision,
                                environment_id=self.environment_id,
                                expected_chat_id=self.home_chat_id)
            if market_symbol is not None and kind in {"center", "journal", "risk", "incident", "mtf"}:
                return lambda name, **extra: bind(name, market_symbol=market_symbol, **extra)
            return bind

        if surface != "candidate" and not summary_revisioned and value["revision"] != 1:
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        if surface == "center" or action == "center":
            if self.workspace is None or not self._summary_anchor(origin):
                raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
            rendered = self._center(origin, value, option, binder)
        elif surface == "journal":
            if not self.enable_v6_terminal or not self._summary_anchor(origin):
                raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
            rendered = self._journal(origin, value, option, binder)
        elif surface in ("risk", "incident") or (surface == "overview" and action == "risk"):
            if not self.enable_v6_terminal or not self._summary_anchor(origin):
                raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
            rendered = self._risk(origin, value, binder)
        elif surface == "mtf" or (surface == "inspection" and action == "mtf"):
            if not self.enable_v6_terminal or not self._summary_anchor(origin):
                raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
            rendered = self._mtf(origin, value, binder)
        elif surface == "candidate":
            if self.workspace is not None and job is None and not self._callback_revision_safe(origin, value):
                return {"toast": {"type": "info", "content": "原卡片已更新或回执待确认 · 请查看最新消息"}}
            rendered = self._candidate(origin, value, binder, job=job)
        else:
            rendered = self._market(origin, value, option if action == "select" else symbol, binder, job=job,
                                    with_state=summary_revisioned and job is None and action in _AI_ACTIONS)
        if summary_revisioned and job is None and action in _AI_ACTIONS:
            rendered, state = rendered
            binding = ReviewBinding(origin, value, None, 0, contract_version=advisory_v3.REQUEST)
            outcome = self.workspace.outcome(binding.request_id)
            # Never replace a card while the PATCH is queued or ambiguous.
            # Click fallback is a distinct callback successor, not provider ACK.
            if (state == "COMPLETE" and outcome and outcome["delivery"] == "FALLBACK"
                    and self.workspace.summary_advance(origin, value)):
                return {"card": {"type": "raw", "data": rendered}}
            label = {"QUEUED": "AI 已排队", "RUNNING": "AI 研判中", "COMPLETE": "AI 已核验 · 原卡更新处理中",
                     "EXPIRED": "行情已过期", "STALE": "快照已变化", "FAILED": "研判失败",
                     "POLICY_SKIP": "当前无可用研判", "UNAVAILABLE": "AI 暂不可用"}.get(state, "请查看最新卡片")
            if state == "COMPLETE" and outcome and outcome["delivery"] == "UPDATED":
                label = "AI 已核验 · 原卡已更新"
            return {"toast": {"type": "info", "content": label}}
        if summary_revisioned and job is None and not self.workspace.summary_advance(origin, value):
            return {"toast": {"type": "info", "content": "原卡正在更新"}}
        return {"card": {"type": "raw", "data": rendered}}

    def _market(self, origin, value, symbol, binder, *, job=None, with_state=False,
                override_review=None, override_state=None, captured_override=None):
        surface, action, snapshot = value["surface"], value["action"], value["snapshot"]
        refresh_triggered = False
        if action == "refresh" and self._on_refresh_request is not None:
            try:
                refresh_triggered = bool(self._on_refresh_request())
            except OSError:
                refresh_triggered = False
        captured = captured_override or self._capture_market(force=action == "refresh")
        def finish(card, state):
            return (card, state) if with_state else card
        view = captured.view
        selected = symbol if symbol in view.configured_symbols else view.configured_symbols[0]
        now = self.clock_ms()
        historical = view.as_of_ms is None or not 0 <= now - view.as_of_ms <= self.summary_max_age_ms
        state = "UNAVAILABLE" if (self.market_backend is None and self.v3_backend is None) or not self.policy.enabled else "UNKNOWN"
        notice = ("已触发实时行情扫描 · 稍候再点刷新" if (historical and refresh_triggered) else ("历史快照 · 尚无更新发布" if historical else None))
        if surface == "inspection" and action == "overview":
            if not self._summary_anchor(origin):
                raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
            return render_overview(
                view, action=binder("overview", overview_binding(view), selected=selected),
                selected=selected, ai_state=state, notice=notice, center=self.workspace is not None,
                risk=self.enable_v6_terminal, sandbox_canary=self.summary_patch_receipts,
            )
        if surface == "overview" and action != "inspect":
            revision = overview_binding(view)
            if revision != snapshot:
                notice = "已切换至最新发布" if not historical else notice
                state = "POLICY_SKIP" if action in _AI_ACTIONS else state
            elif action == "refresh" and not historical:
                notice = "已核对最新发布 · 已触发后台更新" if refresh_triggered else "已核对最新发布"
            review = None
            if action == "market_ai" and override_state == "FAILED" and state != "POLICY_SKIP" and not historical:
                state = "FAILED"
            elif action == "market_ai" and override_review is not None and state != "POLICY_SKIP" and not historical:
                state, review = "COMPLETE", override_review
            elif action == "market_ai" and state != "POLICY_SKIP":
                facts = [
                    {"symbol": row.symbol, "status": row.disposition, "price": row.latest_price,
                     "change_4h": row.change_4h_pct, "structure": row.structure_label,
                     "funding": row.funding_rate, "reason": row.dominant_blocker}
                    for row in view.rows
                ]
                if historical or not any(row.latest_price is not None for row in view.rows):
                    state = "EXPIRED" if historical and self.workspace is not None else "POLICY_SKIP"
                else:
                    state, review = self._market_job(origin, value, view, facts, job=job, captured=captured)
            if notice is None and self.summary_patch_receipts:
                revision_number = value["revision"] + int(override_review is not None or override_state is not None)
                notice = f"Sandbox · AI 验收 · v{revision_number}"
            return finish(render_overview(
                view, action=binder("overview", revision, selected=selected), selected=selected, ai_state=state,
                review=review, notice=notice,
                center=self.workspace is not None and self._summary_anchor(origin),
                risk=self.enable_v6_terminal, sandbox_canary=self.summary_patch_receipts,
            ), state)

        row = next(row for row in view.rows if row.symbol == selected)
        card = captured.cards.get(selected)
        if card is None:
            # A blocked/missing row has no Card A. Build a display-only no-facts
            # input and retain the actual source disposition and reason.
            return finish(render_unavailable_inspection(
                view, row, notice=notice,
                action=binder("inspection", digest([overview_binding(view), selected, row.disposition]), selected=selected),
            ), "UNAVAILABLE")
        context = captured.contexts.get(selected)
        projection, _ = self._projection(card, context)
        revision = card["card_id"]
        if surface == "inspection" and snapshot != revision and not historical:
            notice = "已切换至最新发布"
        elif action == "refresh" and not historical:
            notice = "已核对最新发布"
        review = None
        if action == "inspection_ai":
            if snapshot != revision or historical or not row.valid_fact or projection.market_status == "SOURCE_BLOCKED":
                state = "EXPIRED" if historical and self.workspace is not None else "POLICY_SKIP"
            elif override_state == "FAILED":
                state = "FAILED"
            elif override_review is not None:
                state, review = "COMPLETE", override_review
            else:
                m = projection.market_state
                facts = [{"symbol": selected, "status": projection.market_status, "price": m.mark_price,
                          "structure": m.structure_label, "atr_4h": m.atr_4h, "funding": m.funding_rate,
                          "observed_oi_base": row.observed_oi_base, "observed_spread_usdt": row.observed_spread_usdt,
                          "reasons": list(projection.reasons)}]
                state, review = self._market_job(origin, value, view, facts, job=job, captured=captured)
        return finish(render_inspection(
            projection, card, action=binder("inspection", revision, selected=selected),
            summary_row=row, history=captured.history_by_symbol.get(selected) if row.valid_fact else None,
            notice=notice, ai_state=state, review=review,
            history_frames=captured.history_frames_by_symbol.get(selected, {})
            if row.valid_fact and self.enable_v6_terminal else None,
            history_tf=value.get("history_tf", "4h"), history_expanded=action == "history_tf",
        ), state)

    def _center(self, origin, value, option, binder):
        view = self.capture().view
        symbols = view.configured_symbols
        if view.evidence_lane == "SYNTHETIC":
            raise BridgeError("CLIENT07_CENTER_UNAVAILABLE")
        action = value["action"]
        if action == "overview":
            return render_overview(view, action=binder("overview", overview_binding(view)),
                                   selected=value.get("market_symbol"), center=True, risk=self.enable_v6_terminal,
                                   sandbox_canary=self.summary_patch_receipts)
        if action == "journal":
            return self._journal(origin, {"surface": "journal", "action": "page", "page": 0, "snapshot": value["snapshot"]}, None, binder)
        if action == "risk":
            return self._risk(origin, {"surface": "risk", "action": "refresh", "snapshot": value["snapshot"]}, binder)
        symbol = value.get("symbol") if value["surface"] == "center" else None
        lc_filter = value.get("lifecycle") if value["surface"] == "center" else None
        att_filter = value.get("attention") if value["surface"] == "center" else None
        if action == "filter":
            if option not in ("ALL", *symbols):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            symbol = None if option == "ALL" else option
        elif action == "filter_lifecycle":
            if option not in ("ALL", *CENTER_LIFECYCLE_LABELS):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            lc_filter = None if option == "ALL" else option
        elif action == "filter_attention":
            if option not in ("ALL", *ATTENTION_STATES):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            att_filter = None if option == "ALL" else option
        if symbol is not None and symbol not in symbols:
            raise BridgeError("CLIENT07_CENTER_ARGUMENT")
        facade, watchlist = self.interaction.facade, self.interaction.watchlist
        state = facade.state
        outbox = CardUpdateOutbox(state) if (state / CARD_UPDATES_NAME).exists() else None

        def delivered_status(episode_id):
            current = outbox.episode_latest_status(receive_id=origin.chat_id, episode_id=episode_id)
            return current["lifecycle_status"] if current and current["state"] == "PROVIDER_ACK" and current["is_terminal"] else None

        now = self.clock_ms()
        all_entries = project_center(
            facade, watchlist, symbols, now, symbol=symbol,
            delivered_status=delivered_status if outbox else None,
        )
        entries = project_center(
            facade, watchlist, symbols, now, symbol=symbol,
            delivered_status=delivered_status if outbox else None,
            lifecycle_filter=lc_filter,
            attention_filter=att_filter,
        )
        key = center_binding(entries, symbol, lifecycle_filter=lc_filter, attention_filter=att_filter)
        same = value["snapshot"] == key
        page = value.get("page", 0) if same else 0
        notice = None if same or action in ("center", "filter", "filter_lifecycle", "filter_attention") else "已刷新机会列表 · 请重新选择"
        detail, timeline, advisory, historical_advisory = None, (), None, None

        if action == "mtf" and same:
            target = next((entry for entry in entries if entry.episode_id == value["episode"]), None)
            if target is not None:
                return self._mtf_for_card(target.card, binder)

        if action in ("track", "skip", "undo") and same:
            target = next((entry for entry in entries if entry.episode_id == value["episode"]), None)
            if target is not None:
                if card_evidence(target.card) != "GENUINE":
                    raise BridgeError("CLIENT05_SYNTHETIC_WRITE_FORBIDDEN")
                actor = "human:" + digest(["feishu-human", origin.sender_open_id])
                if action == "undo":
                    watchlist.undo_attention(
                        episode_id=target.episode_id,
                        symbol=target.card["symbol"],
                        actor_principal=actor,
                        idempotency_key=value["action_id"],
                        now_ms=now,
                    )
                    notice = "已撤销关注状态（未关注）"
                else:
                    req = {"action": action, "episode_id": target.episode_id}
                    if action == "skip":
                        req["note"] = SKIP_REASONS[value["reason"]]
                    self.interaction._handle(origin, req, request_id=value["action_id"], bound_card=target.card)
                    notice = "已关注" if action == "track" else "已跳过 · " + req["note"]
                # Re-project after idempotent transition
                all_entries = project_center(
                    facade, watchlist, symbols, now, symbol=symbol,
                    delivered_status=delivered_status if outbox else None,
                )
                entries = project_center(
                    facade, watchlist, symbols, now, symbol=symbol,
                    delivered_status=delivered_status if outbox else None,
                    lifecycle_filter=lc_filter,
                    attention_filter=att_filter,
                )
                key = center_binding(entries, symbol, lifecycle_filter=lc_filter, attention_filter=att_filter)
                detail = next((entry for entry in entries if entry.episode_id == value["episode"]), None) or next(
                    (entry for entry in all_entries if entry.episode_id == value["episode"]), None
                )
                if detail is not None:
                    timeline, advisory, historical_advisory = opportunity_detail_v2(
                        facade, watchlist, detail, now,
                        manual_advisories=lambda card_ids: self.workspace.verified_candidates(card_ids, origin=origin),
                    )
        elif action == "detail" and same:
            detail = next((entry for entry in entries if entry.episode_id == value["episode"]), None)
            if detail is not None:
                if self.enable_v6_terminal:
                    timeline, advisory, historical_advisory = opportunity_detail_v2(
                        facade, watchlist, detail, now,
                        manual_advisories=lambda card_ids: self.workspace.verified_candidates(card_ids, origin=origin),
                    )
                else:
                    timeline, advisory = opportunity_detail(
                        facade, watchlist, detail, now,
                        manual_advisories=lambda card_ids: self.workspace.verified_candidates(card_ids, origin=origin),
                    )
        bind = binder("center", key, selected=symbol)
        base_extra = {"page": page}
        if lc_filter is not None:
            base_extra["lifecycle"] = lc_filter
        if att_filter is not None:
            base_extra["attention"] = att_filter

        def center_action(name, **extra):
            return bind(name, **(base_extra | extra))

        return render_center(
            entries, symbols=symbols, symbol=symbol, page=page, detail=detail,
            timeline=timeline, advisory=advisory, historical_advisory=historical_advisory,
            action=center_action, notice=notice,
            lifecycle_filter=lc_filter, attention_filter=att_filter,
            all_entries_for_counts=all_entries if self.enable_v6_terminal else None,
            allow_attention_actions=self.enable_v6_terminal,
            v6_nav=self.enable_v6_terminal,
        )

    def _journal(self, origin, value, option, binder):
        view = self.capture().view
        symbols = view.configured_symbols
        action = value["action"]
        if action == "overview":
            return render_overview(view, action=binder("overview", overview_binding(view)),
                                   selected=value.get("market_symbol"), center=True, risk=self.enable_v6_terminal,
                                   sandbox_canary=self.summary_patch_receipts)
        if action == "center":
            return self._center(origin, {"surface": "overview", "action": "center", "snapshot": value["snapshot"]}, None, binder)
        symbol = value.get("symbol")
        source_filter = value.get("source")
        if action == "filter":
            if option not in ("ALL", *symbols):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            symbol = None if option == "ALL" else option
        elif action == "filter_source":
            if option not in ("ALL", *JOURNAL_SOURCES):
                raise BridgeError("CLIENT07_CENTER_ARGUMENT")
            source_filter = None if option == "ALL" else option
        verified_advs = ()
        if self.workspace is not None:
            card_ids = {card["card_id"] for card in self.interaction.facade.latest_cards(symbol)}
            verified_advs = self.workspace.verified_candidates(card_ids, origin=origin)
        items = project_decision_journal(
            watchlist=self.interaction.watchlist,
            manual_journal=self.interaction.journal,
            verified_advisories=verified_advs,
            symbol=symbol,
            source_filter=source_filter,
        )
        key = digest(["CLIENT08_JOURNAL", symbol, source_filter, len(items),
                      items[0].timestamp_ms if items else 0])
        page = value.get("page", 0) if value.get("snapshot") == key else 0
        bind = binder("journal", key, selected=symbol)
        base = {"page": page} | ({"source": source_filter} if source_filter else {})
        return render_decision_journal(
            items, symbols=symbols, symbol=symbol, source_filter=source_filter, page=page,
            action=lambda name, **extra: bind(name, **(base | extra)),
        )

    def _active_incident_ledger(self):
        if self.incident_ledger is not None:
            return self.incident_ledger
        for base in (self.interaction.facade.state, self.ledger.parent):
            path = base / GUARDIAN_INCIDENTS_DB
            if path.exists():
                return GuardianIncidentLedger(path)
        return None

    def _risk(self, origin, value, binder):
        view_mkt = self.capture().view
        action = value["action"]
        if action == "overview":
            return render_overview(view_mkt, action=binder("overview", overview_binding(view_mkt)),
                                   selected=value.get("market_symbol"), center=True, risk=self.enable_v6_terminal,
                                   sandbox_canary=self.summary_patch_receipts)
        if action == "center":
            return self._center(origin, {"surface": "overview", "action": "center", "snapshot": value["snapshot"]}, None, binder)
        ledger = self._active_incident_ledger()
        if action == "incident_detail" and ledger is not None:
            inc = ledger.get_incident(value["incident"])
            if inc is not None:
                notes = ledger.incident_notifications(inc.incident_id, limit=6)
                bind_inc = binder("incident", digest(["CLIENT09_INCIDENT", inc.incident_id, inc.occurrence_count]))
                return render_incident_detail(inc, notifications=notes, action=bind_inc)
        now = self.clock_ms()
        account = positions = open_orders = guardian_report = owner_policy = sizing = None
        revoked = False
        if callable(self.risk_provider):
            data = self.risk_provider()
            account = data.get("account")
            positions = data.get("positions") or ()
            open_orders = data.get("open_orders")
            guardian_report = data.get("guardian_report")
            owner_policy = data.get("owner_policy")
            sizing = data.get("sizing")
            revoked = bool(data.get("revoked", False))
        incidents = ledger.list_incidents(limit=20) if ledger is not None else ()
        risk_view = build_risk_center_view(
            now_ms=now,
            account=account,
            positions=positions,
            open_orders=open_orders,
            guardian_report=guardian_report,
            incidents=incidents,
            owner_policy=owner_policy,
            sizing=sizing,
            universe_symbols=view_mkt.configured_symbols,
            revoked=revoked,
        )
        key = risk_center_binding(risk_view)
        return render_risk_center(risk_view, action=binder("risk", key))

    def _mtf_for_card(self, card, binder):
        try:
            context = self.interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            context = None
        mtf_view = build_mtf_regime_view(card, market_context=context, now_ms=self.clock_ms())
        return render_mtf_regime_card(mtf_view, action=binder("mtf", card["card_id"], selected=card["symbol"]))

    def _mtf(self, origin, value, binder):
        captured = self.capture()
        action = value["action"]
        if action == "overview":
            return render_overview(captured.view, action=binder("overview", overview_binding(captured.view)),
                                   selected=value.get("market_symbol"), center=True, risk=self.enable_v6_terminal,
                                   sandbox_canary=self.summary_patch_receipts)
        if action == "center":
            return self._center(origin, {"surface": "overview", "action": "center", "snapshot": value["snapshot"]}, None, binder)
        symbol = value.get("symbol") or captured.view.configured_symbols[0]
        card = captured.cards.get(symbol)
        if card is None:
            cards = self.interaction.facade.latest_cards(symbol)
            if not cards:
                raise BridgeError("NOT_FOUND")
            card = cards[0]
        return self._mtf_for_card(card, binder)

    def _candidate(self, origin, value, binder, *, job=None):
        card = self.interaction.facade.card_detail(value["snapshot"])
        symbol = card["symbol"]
        episode = card.get("episode") or {}
        episode_id = card.get("episode_id")
        if value.get("symbol") != symbol or not episode_id or episode_id != episode.get("episode_id"):
            raise BridgeError("CLIENT05_CANDIDATE_BINDING")
        latest = self.interaction.facade.latest_cards(symbol)
        updates_path = self.interaction.facade.state / CARD_UPDATES_NAME
        latest_status = (CardUpdateOutbox(self.interaction.facade.state).episode_latest_status(
            receive_id=origin.chat_id, episode_id=episode_id,
        ) if updates_path.exists() else None)
        now = self.clock_ms()
        if self.workspace is not None and latest_status and latest_status["state"] == "FAILED":
            latest_status = CardUpdateOutbox(self.interaction.facade.state).current_status(
                latest_status["original_message_id"], acknowledged_only=True,
            )
        current = (
            any(row["card_id"] == card["card_id"] for row in latest)
            and (latest_status is None or (not latest_status["is_terminal"]
                                           and value["revision"] == latest_status["current_revision"]))
            and not card.get("historical_demo") and not episode.get("historical_demo")
        )
        try:
            context = self.interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            context = None
        view, context = self._projection(card, context, now_ms=now, revision=value["revision"])
        action = value["action"]
        buttons = binder("candidate", card["card_id"], selected=symbol, revision=value["revision"])
        if (self.workspace is not None and action in _AI_ACTIONS
                and not self._candidate_anchor_current(origin, value, card=card)):
            return render_opportunity(view, card, notice="原消息已更新或未确认 · 请打开最新卡片")
        if not current or view.is_terminal:
            return render_opportunity(view, card, notice="历史快照 · 机会已更新或失效")
        if card_evidence(card) != "GENUINE":
            raise BridgeError("CLIENT05_SYNTHETIC_WRITE_FORBIDDEN")
        if (not view.allow_state_writing_actions or not card["evaluated_ms"] <= origin.time_ms < view.expires_at_ms
                or (latest_status is None and value["revision"] != 1)):
            raise BridgeError("CLIENT05_CANDIDATE_BINDING")
        if action == "skip_menu":
            return render_skip_confirmation(buttons)
        assessment, advisory, public = self.interaction.watchlist.details(card)
        event = self._event(card, context)
        state = None
        if action in ("track", "skip"):
            request = {"action": action, "episode_id": episode_id}
            if action == "skip":
                request["note"] = SKIP_REASONS[value["reason"]]
            self.interaction._handle(origin, request, request_id=value["action_id"], bound_card=card)
            notice = "已关注" if action == "track" else "已跳过 · " + request["note"]
        elif action == "undo":
            actor = "human:" + digest(["feishu-human", origin.sender_open_id])
            self.interaction.watchlist.undo_attention(
                episode_id=episode_id, symbol=symbol, actor_principal=actor,
                idempotency_key=value["action_id"], now_ms=now,
            )
            notice = "已撤销关注状态（未关注）"
        else:
            notice = None
        eligibility = self._candidate_eligibility(event, card, assessment, now)
        if not self.policy.enabled:
            eligibility = "UNAVAILABLE"
        binding = None
        if self.workspace is not None and event is not None:
            binding = ReviewBinding(origin, value, event.event_id, min(
                view.expires_at_ms,
                utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000,
            ), contract_version=advisory_v3.REQUEST if self.v3_backend is not None else None)
        if action in ("fast", "deep"):
            state, result = self._candidate_job(
                value["action_id"], action, event, card, context, assessment, binding=binding, job=job,
            )
            if state == "POLICY_SKIP" and eligibility == "UNAVAILABLE":
                state = "UNAVAILABLE"
            advisory = validate_event_advisory_v2(advisory_v3.stored_candidate(result)) if state == "COMPLETE" else None
            public = state == "COMPLETE"
        elif (binding is not None and self.authorized() is True
              and self._candidate_anchor_current(origin, value, card=card)):
            result = self.workspace.candidate_result(binding)
            if result is not None:
                state, public = "COMPLETE", True
                advisory = validate_event_advisory_v2(advisory_v3.stored_candidate(result))
        if public and advisory is not None and event is not None and advisory.verification_status == "VERIFIED":
            view = build_unified_opportunity_view(
                card, market_context=context, event=event, advisory=advisory, now_ms=now,
                revision=value["revision"], stale_advisory_policy="FALLBACK",
            )
            if view.advisory.state != "VERIFIED" and state == "COMPLETE":
                state = "STALE"
        else:
            state = "FAILED" if state == "COMPLETE" else state
        watch_eligibility = None
        if event is not None and event.market_status == "WATCH":
            bound = _assessment_identity_bound(assessment, event)
            if bound is not None:
                watch_eligibility = ("AVAILABLE" if is_watch_advisory_eligible_assessment(
                    bound, event=event, card=card,
                ) else "INELIGIBLE")
        history = None
        history_frames = None
        try:
            captured = self.capture()
            current_card = captured.cards.get(symbol)
            if current_card is not None and current_card.get("card_id") == card.get("card_id"):
                history = captured.history_by_symbol.get(symbol)
                if self.enable_v6_terminal:
                    history_frames = captured.history_frames_by_symbol.get(symbol, {})
        except (BridgeError, ValueError, OSError):
            # Historical / non-current candidates must not borrow another snapshot's chart.
            history = None
        return render_opportunity(view, card, action=buttons, ai_state=state, notice=notice,
                                  pending_action=action if state in ("PENDING", "QUEUED", "RUNNING") else None,
                                  manual_eligibility=eligibility, watch_eligibility=watch_eligibility,
                                  workspace=self.workspace is not None, history=history, history_frames=history_frames,
                                  history_tf=value.get("history_tf", "4h"), history_expanded=action == "history_tf")

    @staticmethod
    def _projection(card, context, **options):
        try:
            return build_unified_opportunity_view(card, market_context=context, **options), context
        except BridgeError as error:
            if error.code != "CONTEXT_INVALID":
                raise
            return build_unified_opportunity_view(card, **options), None

    @staticmethod
    def _event(card, context):
        receipt = card.get("evaluation_receipt") or {}
        cutoff = receipt.get("bar_cutoff_venue_ms")
        if context is None or not positive_timestamp(cutoff):
            return None
        return next(iter(classify_candidate_events(card, context, tick_ms=cutoff - cutoff % 300_000)), None)

    def _summary_anchor(self, origin):
        state = self.interaction.facade.state
        return ((state / SUMMARY_DELIVERY_NAME).exists()
                and SummaryDeliveryOutbox(state).has_acknowledged_message(
                    receive_id=origin.chat_id, message_id=origin.message_id,
                ))

    def _callback_revision_safe(self, origin, value):
        state = self.interaction.facade.state
        if not (state / CARD_UPDATES_NAME).exists():
            return value["action"] not in _AI_ACTIONS
        outbox = CardUpdateOutbox(state)
        latest = outbox.current_status(origin.message_id)
        if latest is None:
            return value["action"] not in _AI_ACTIONS
        if latest["state"] == "FAILED":
            latest = outbox.current_status(origin.message_id, acknowledged_only=True)
        return (latest["receive_id"] == origin.chat_id and latest["state"] == "PROVIDER_ACK"
                and latest["current_revision"] == value["revision"] and not latest["is_terminal"])

    def _candidate_anchor_current(self, origin, value, *, card):
        state = self.interaction.facade.state
        if not (state / CARD_UPDATES_NAME).exists():
            return False
        outbox = CardUpdateOutbox(state)
        status = outbox.current_status(origin.message_id)
        if status is not None and status["state"] == "FAILED":
            status = outbox.current_status(origin.message_id, acknowledged_only=True)
        receipt = card.get("evaluation_receipt") or {}
        latest = outbox.episode_latest_status(receive_id=origin.chat_id, episode_id=card["episode_id"])
        return (
            latest is not None and latest["original_message_id"] == origin.message_id
            and status is not None and status["receive_id"] == origin.chat_id
            and status["episode_id"] == card["episode_id"]
            and status["candidate_id"] == (card.get("opportunity_id") or card["card_id"])
            and status["source_publication_sha256"] == receipt.get("source_publication_sha256")
            and status["current_revision"] == value["revision"] and status["state"] == "PROVIDER_ACK"
            and not status["is_terminal"]
            and any(item["card_id"] == card["card_id"]
                    for item in self.interaction.facade.latest_cards(card["symbol"]))
        )

    def _capture_market(self, *, force=False):
        if isinstance(self.capture, MarketSnapshotCache):
            return self.capture(force=force)
        return self.capture()

    def _market_current(self, origin, value):
        if (self.v3_backend is not None and self.update_transport is not None
                and not self.workspace.summary_current(origin, value)):
            return False
        return self._market_snapshot_current(origin, value)

    def _market_snapshot_current(self, origin, value):
        captured = self._capture_market(force=True)
        if self.v3_backend is not None:
            manifest = captured.publication_manifest
            if type(manifest) is not dict or manifest.get("status") != "READY":
                return False
        if value["surface"] == "inspection":
            card = captured.cards.get(value.get("symbol"))
            current = card is not None and card["card_id"] == value["snapshot"]
        else:
            current = overview_binding(captured.view) == value["snapshot"]
        return current and self._summary_anchor(origin)

    def _market_job(self, origin, value, view, facts, *, job=None, captured=None):
        if self.v3_backend is not None:
            return self._market_v3(origin, value, captured, job=job)
        if self.market_backend is None:
            return "UNAVAILABLE", None
        surface = value["surface"]
        request = market_review_request(value["snapshot"], scope=surface, as_of_ms=view.as_of_ms, facts=facts)
        tier = "FAST" if surface == "overview" else "STRONG"
        model = self.policy.model_for_tier(tier)
        request_key = digest([request.request_id, origin.chat_id, origin.sender_open_id])
        binding = None
        if self.workspace is not None:
            if not self._summary_anchor(origin):
                return "UNAVAILABLE", None
            binding = ReviewBinding(origin, value, None, view.as_of_ms + self.summary_max_age_ms)
        state, result = self._review_job(
            request_key, request.prompt, model, self.market_backend,
            lambda reply: verify_market_review(reply, request, model=model, maximum=self.policy.max_output_tokens),
            binding=binding, job=job, tier=tier, current=lambda: self._market_current(origin, value),
        )
        return state, (result["thesis"], result["limitation"], result.get("verified_ms")) if result else None

    def _candidate_eligibility(self, event, card, assessment, now):
        if self.v3_backend is not None:
            if event is None:
                return "NO_EVENT"
            if (event.market_status not in {"WATCH", "EXECUTABLE"}
                    or now >= utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000):
                return "INELIGIBLE"
            return "AVAILABLE"
        if self.candidate_backend is None:
            return "UNAVAILABLE"
        if event is None:
            return "NO_EVENT"
        if (not _bound_assessment(assessment, event, card=card)
                or now >= utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000):
            return "INELIGIBLE"
        routed_tier, _ = route_advisory_tier(event, card=card, assessment=assessment, now_ms=now)
        return "INELIGIBLE" if routed_tier == "ZERO" else "AVAILABLE"

    def _candidate_job(self, action_id, action, event, card, context, assessment, *, binding=None, job=None):
        if event is None:
            return "NO_EVENT", None
        eligibility = self._candidate_eligibility(event, card, assessment, self.clock_ms())
        tier = "FAST" if action == "fast" else "STRONG"
        if self.v3_backend is not None:
            if eligibility != "AVAILABLE" or binding is None:
                return "POLICY_SKIP", None
            return self._candidate_v3(event, card, context, binding, job=job, deep=action == "deep")
        if eligibility != "AVAILABLE" or (event.market_status == "WATCH" and tier != "FAST"):
            return "POLICY_SKIP", None
        model = self.policy.model_for_tier(tier)
        account = LockedAccountContextProvider().read()
        prompt = advisory_prompt_v2(event, account, tier=tier, card=card, market_context=context, public_only=True)
        numbers = build_authoritative_numbers(event, card=card, market_context=context)

        def verify(reply):
            stamp = self.clock_ms()
            if stamp >= min(card["episode"]["expires_at_ms"],
                            utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000):
                raise ValueError("EVENT_STALE")
            return verify_advisory_v2(
                reply, event, account, tier=tier, authoritative_numbers=numbers,
                model_requested=model, now_ms=stamp, max_output_tokens=self.policy.max_output_tokens,
                require_evidence_refs=True,
            ).to_json_object()

        return self._review_job(
            action_id, prompt, model, self.candidate_backend.generate, verify, binding=binding, job=job,
            tier=tier, current=lambda: self._candidate_anchor_current(binding.origin, binding.action, card=card),
        )

    def _market_v3(self, origin, value, captured, *, job):
        if captured is None or not self._summary_anchor(origin):
            return "UNAVAILABLE", None
        scope = "MARKET" if value["surface"] == "overview" else "INSPECTION"
        symbol = value.get("symbol")
        try:
            probe = advisory_v3.build_bundle(captured, scope=scope, snapshot_id=value["snapshot"],
                                             symbol=symbol, tier="ZERO",
                                             skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
            tier = advisory_v3.route(scope=scope, status=probe.body["core_status"], explicit=True,
                                     deep=scope == "INSPECTION" and probe.body["core_status"] != "NO_SETUP")
            if tier == "ZERO":
                return "POLICY_SKIP", None
            bundle = advisory_v3.build_bundle(captured, scope=scope, snapshot_id=value["snapshot"],
                                              symbol=symbol, tier=tier,
                                              skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
        except (ValueError, OSError, KeyError) as exc:
            return ("PUBLICATION_INCOMPLETE", None) if "PUBLICATION_INCOMPLETE" in str(exc) else ("POLICY_SKIP", None)
        binding = ReviewBinding(origin, value, None, captured.view.as_of_ms + self.summary_max_age_ms,
                                contract_version=advisory_v3.REQUEST)
        state, result = self._v3_job(bundle, binding, job=job,
                                     current=lambda: self._market_current(origin, value))
        return state, advisory_v3.review_lines(result) if result else None

    def _candidate_v3(self, event, card, context, binding, *, job, deep):
        try:
            captured = self._capture_market()
            tier = advisory_v3.route(scope="CANDIDATE", status=event.market_status, explicit=True, deep=deep)
            if tier == "ZERO":
                return "POLICY_SKIP", None
            bundle = advisory_v3.build_bundle(captured, scope="CANDIDATE", snapshot_id=card["card_id"],
                                              symbol=card["symbol"], event=event, card=card, context=context,
                                              tier=tier, skill_sha256=getattr(self.v3_backend, "skill_sha256", None))
        except (ValueError, OSError, KeyError) as exc:
            return ("PUBLICATION_INCOMPLETE", None) if "PUBLICATION_INCOMPLETE" in str(exc) else ("POLICY_SKIP", None)
        account = LockedAccountContextProvider().read()

        def compat(result):
            return result | {"candidate_v2": advisory_v3.candidate_compat(result, event, account)}

        return self._v3_job(bundle, binding, job=job, transform=compat,
                            current=lambda: self._candidate_anchor_current(binding.origin, binding.action, card=card))

    def _v3_job(self, bundle, binding, *, job, current, transform=lambda result: result):
        tier = bundle.body["tier"]
        model = self.policy.model_for_tier(tier)
        limits = self.v3_limits[tier]

        def verify(reply):
            stamp = self.clock_ms()
            if stamp >= binding.expires_ms:
                raise ValueError("ADVISORY_V3_STALE")
            return transform(advisory_v3.verify(reply, bundle, model=model, maximum=limits[1], now_ms=stamp))

        return self._review_job(digest([binding.request_id, bundle.body["request_id"]]),
                                bundle.prompt, model, self.v3_backend, verify, binding=binding, job=job,
                                tier=tier, current=current, tier_limits=limits)

    def _review_job(self, legacy_id, prompt, model, backend, verify, *, binding, job, tier, current, tier_limits=None):
        if binding is None:
            return self._job(legacy_id, prompt, model, backend, verify)
        max_input = tier_limits[0] if tier_limits else self.policy.max_input_tokens
        overhead = getattr(backend, "input_overhead", 0)
        eligible = (self.policy.enabled and self.authorized() is True
                    and type(overhead) is int and overhead >= 0
                    and estimate_tokens(prompt) + overhead <= max_input)
        fingerprint = (digest([sha256(prompt).hexdigest(), model, tier, list(tier_limits),
                               getattr(backend, "skill_sha256", getattr(backend, "skill_digest", None)),
                               getattr(backend, "provider", None)])
                       if tier_limits else sha256(prompt).hexdigest())
        if job is None:
            state, result = self.workspace.request(binding, legacy_id, input_digest=fingerprint, may_enqueue=eligible)
        elif (not eligible or job["request_id"] != binding.request_id or job["binding"] != binding.identity
              or job["input_digest"] != fingerprint):
            self.workspace.skip(job, "POLICY_SKIP")
            return "POLICY_SKIP", None
        else:
            def authorized():
                if self.authorized() is not True:
                    return False
                if isinstance(binding.origin, AdvisorySystemPrincipal):
                    return binding.origin.principal_type == "SYSTEM"
                authorize(binding.origin, self.interaction.policy, home_chat_id=self.home_chat_id)
                return True
            # The callback response is irrelevant to the pump. A new click reads the durable result.
            self.workspace.execute(job, model=model, tier=tier, prompt=prompt, backend=backend,
                                   verify=verify, authorized=authorized, current=current, tier_limits=tier_limits,
                                   deliver_failure=(self.summary_patch_receipts
                                                    and binding.action.get("surface") in {"overview", "inspection"}
                                                    and binding.action.get("action") in {"market_ai", "inspection_ai"}))
            return "RUNNING", None
        return ("COMPLETE" if state == "VERIFIED" else state), result

    def _job(self, action_id, prompt, model, backend, verify):
        now = self.clock_ms()
        input_overhead = getattr(backend, "input_overhead", 0)
        if (not self.policy.enabled or self.authorized() is not True
                or type(input_overhead) is not int or input_overhead < 0
                or estimate_tokens(prompt) + input_overhead > self.policy.max_input_tokens):
            return "POLICY_SKIP", None
        with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
            row = db.execute("SELECT * FROM reviews WHERE request_id=?", (action_id,)).fetchone()
            if row:
                if row["state"] == "PENDING" and now >= row["until_ms"]:
                    db.execute("UPDATE reviews SET state='FAILED' WHERE request_id=?", (action_id,))
                    return "FAILED", None
                return row["state"], json.loads(row["result"]) if row["result"] is not None else None
            today = now - now % DAY_MS
            db.execute("DELETE FROM reviews WHERE started_ms<?", (today - DAY_MS,))
            calls = db.execute("SELECT COUNT(*) FROM reviews WHERE started_ms>=?", (today,)).fetchone()[0]
            if calls >= self.policy.daily_call_cap or not self.slot.acquire(blocking=False):
                return "POLICY_SKIP", None
            try:
                db.execute("INSERT INTO reviews VALUES (?, ?, ?, 'PENDING', NULL)",
                           (action_id, now, now + self.policy.timeout_ms + 1000))
            except BaseException:
                self.slot.release()
                raise

        def work():
            state, result = "FAILED", None
            try:
                if self.authorized() is True:
                    deadline = monotonic() + self.policy.timeout_ms / 1000
                    reply = backend(
                        prompt, model_requested=model, max_input_tokens=self.policy.max_input_tokens,
                        max_output_tokens=self.policy.max_output_tokens, timeout_ms=self.policy.timeout_ms,
                    )
                    if (type(reply) is BackendReply and monotonic() < deadline and self.authorized() is True
                            and self.policy.reply_budget_reason(reply) is None):
                        result = verify(reply)
                        state = "COMPLETE"
            except Exception:  # noqa: BLE001
                # Provider exceptions may carry sensitive wire contents.
                result = None
            finally:
                try:
                    with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
                        db.execute("UPDATE reviews SET state=?, result=? WHERE request_id=? AND state='PENDING'",
                                   (state, json.dumps(result, ensure_ascii=False) if result is not None else None, action_id))
                finally:
                    self.slot.release()

        try:
            Thread(target=work, name="quant-client05-review", daemon=True).start()
        except RuntimeError:
            self.slot.release()
            with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
                db.execute("UPDATE reviews SET state='FAILED' WHERE request_id=?", (action_id,))
            return "FAILED", None
        return "PENDING", None
