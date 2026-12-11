"""Durable manual review state in the existing private CLIENT05 ledger."""

import json
import re
from dataclasses import asdict, dataclass, replace
from time import monotonic

from quant_core.model import digest
from quant_core.review_storage import review_db
from quant_transport.routes import DAILY_USE_SYMBOLS
from quant_transport.sqlite_util import (
    WORKSPACE_DOMAIN_APP_ID,
    WORKSPACE_DOMAIN_DB,
    WORKSPACE_DOMAIN_USER_VERSION,
    sqlite_table_exists,
)

from .advisory_types import (
    PROVIDER_USAGE_MINIMUMS,
    BackendReply,
    backend_reply_metrics,
    estimate_tokens,
    valid_provider_usage,
)
from .advisory_v3 import validate_advisory_result
from .hermes_adapter import FeishuOrigin

APP_ID = 0x51433541
_ACCEPTED_APP_IDS = (APP_ID, WORKSPACE_DOMAIN_APP_ID)
LEGACY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS reviews (
        request_id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, until_ms INTEGER NOT NULL,
        state TEXT NOT NULL, result TEXT
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS reviews_time ON reviews(started_ms)",
)
WORKSPACE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS workspace_reviews_v1 (
        request_id TEXT PRIMARY KEY, legacy_id TEXT NOT NULL, created_ms INTEGER NOT NULL,
        expires_ms INTEGER NOT NULL, run_until_ms INTEGER, origin TEXT NOT NULL, action TEXT NOT NULL,
        binding TEXT NOT NULL, input_digest TEXT NOT NULL, state TEXT NOT NULL, invocation TEXT NOT NULL, reason TEXT,
        verified_ms INTEGER, result TEXT, metrics TEXT, delivery TEXT NOT NULL, update_key TEXT, delivery_until_ms INTEGER
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS workspace_reviews_queue ON workspace_reviews_v1(state, created_ms)",
    """CREATE TABLE IF NOT EXISTS advisory_v3_cooldowns_v1 (
        cooldown_key TEXT PRIMARY KEY, admitted_ms INTEGER NOT NULL, request_id TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS advisory_v3_auto_watermark_v1 (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), publication_sha TEXT NOT NULL,
        scan_id INTEGER NOT NULL, tick_ms INTEGER NOT NULL, signature TEXT NOT NULL, updated_ms INTEGER NOT NULL
    ) WITHOUT ROWID""",
)
DAY_MS = 86_400_000

AI_STATE_VOCABULARY = {
    "INELIGIBLE": "当前条件不符",
    "QUEUED": "排队中",
    "RUNNING": "研判中",
    "VERIFIED": "已完成 · 已核验",
    "FAILED": "研判失败 · 可刷新行情",
    "POLICY_SKIP": "策略跳过",
    "STALE": "结果已过期",
    "EXPIRED": "请求已到期 · 请刷新",
    "INVOCATION_UNKNOWN": "调用结果未知",
    "DELIVERY_PENDING": "回写待发送",
    "DELIVERED": "原卡已更新",
    "DELIVERY_UNKNOWN": "回写回执未知",
    "CLICK_FALLBACK": "点击查看已核验结果",
}


def workspace_ai_state_summary(outcome: dict | None) -> dict:
    """Map persisted workspace review outcome to the compact user-visible vocabulary.

    Exposes model, tier, usage counters, and latency ONLY from verified receipts.
    """
    if outcome is None:
        return {
            "code": "INELIGIBLE",
            "label": AI_STATE_VOCABULARY["INELIGIBLE"],
            "invocation": "NOT_STARTED",
            "delivery": "NOT_ATTEMPTED",
            "verified_receipt": None,
        }
    state = outcome.get("state")
    invocation = outcome.get("invocation") or "NOT_STARTED"
    delivery = outcome.get("delivery") or "NOT_ATTEMPTED"
    if state == "VERIFIED":
        if delivery == "UPDATED":
            code = "DELIVERED"
        elif delivery == "AMBIGUOUS":
            code = "DELIVERY_UNKNOWN"
        elif delivery == "FALLBACK":
            code = "CLICK_FALLBACK"
        elif delivery in ("READY", "CLAIMED"):
            code = "DELIVERY_PENDING"
        else:
            code = "VERIFIED"
        raw_metrics = outcome.get("metrics") or {}
        verified_receipt = {
            "route": raw_metrics.get("route"),
            "model_requested": raw_metrics.get("model_requested"),
            "model_executed": raw_metrics.get("model_executed"),
            "output_tokens_scope": raw_metrics.get("output_tokens_scope"),
            "input_tokens": raw_metrics.get("input_tokens"),
            "output_tokens": raw_metrics.get("output_tokens"),
            "visible_output_tokens": raw_metrics.get("visible_output_tokens"),
            "reasoning_tokens": raw_metrics.get("reasoning_tokens"),
            "total_tokens": raw_metrics.get("total_tokens"),
            "latency_ms": raw_metrics.get("latency_ms"),
            "verified_ms": outcome.get("verified_ms"),
        }
        return {
            "code": code,
            "label": AI_STATE_VOCABULARY[code],
            "invocation": invocation,
            "delivery": delivery,
            "verified_receipt": verified_receipt,
        }
    if state == "FAILED" and invocation == "UNKNOWN":
        code = "INVOCATION_UNKNOWN"
    elif state in AI_STATE_VOCABULARY:
        code = state
    else:
        code = "FAILED"
    return {
        "code": code,
        "label": AI_STATE_VOCABULARY[code],
        "invocation": invocation,
        "delivery": delivery,
        "verified_receipt": None,
    }


@dataclass(frozen=True, slots=True)
class AdvisorySystemPrincipal:
    """Non-human, local service principal for approved public-market automatic reviews."""
    principal_type: str
    principal_id: str
    sender_open_id: str
    chat_id: str
    message_id: str
    time_ms: int

    def __post_init__(self):
        if (self.principal_type != "SYSTEM" or self.principal_id != "quant-advisory-v3-auto"
                or self.sender_open_id != "system:quant-advisory-v3-auto"
                or self.chat_id != "system:public-market"
                or not isinstance(self.message_id, str)
                or re.fullmatch(r"sys_[a-f0-9]{48}", self.message_id) is None
                or type(self.time_ms) is not int or self.time_ms <= 0):
            raise ValueError("ADVISORY_SYSTEM_PRINCIPAL")


def decode_review_origin(value):
    if type(value) is not dict:
        raise ValueError("REVIEW_ORIGIN")
    if value.get("principal_type") == "SYSTEM":
        if set(value) != {"principal_type", "principal_id", "sender_open_id", "chat_id", "message_id", "time_ms"}:
            raise ValueError("REVIEW_SYSTEM_ORIGIN")
        return AdvisorySystemPrincipal(**value)
    if set(value) != {"sender_open_id", "chat_id", "message_id", "time_ms"}:
        raise ValueError("REVIEW_FEISHU_ORIGIN")
    return FeishuOrigin(**value)


@dataclass(frozen=True, slots=True)
class ReviewBinding:
    origin: FeishuOrigin | AdvisorySystemPrincipal
    action: dict
    event_id: str | None
    expires_ms: int
    contract_version: str | None = None

    @property
    def request_id(self):
        if self.contract_version is not None:
            return digest([self.contract_version, self.action.get("scope"), self.action["surface"],
                           self.action["snapshot"], self.action["action"], self.action.get("tier"),
                           self.origin.chat_id, self.origin.sender_open_id, self.origin.message_id])
        return digest(["CLIENT07_V1", self.action["surface"], self.action["snapshot"], self.action["action"],
                       self.origin.chat_id, self.origin.sender_open_id])

    @property
    def identity(self):
        return json.dumps([self.origin.message_id, self.action["revision"], self.event_id])


class ReviewLedger:
    def __init__(self, path, clock_ms, policy):
        self.path, self.clock_ms, self.policy = path, clock_ms, policy

    def _is_domain(self) -> bool:
        return self.path.name == WORKSPACE_DOMAIN_DB

    def _write(self):
        return review_db(
            self.path,
            WORKSPACE_DOMAIN_APP_ID if self._is_domain() else APP_ID,
            schema=LEGACY_SCHEMA + WORKSPACE_SCHEMA,
            accepted_app_ids=_ACCEPTED_APP_IDS,
            user_version=WORKSPACE_DOMAIN_USER_VERSION if self._is_domain() else None,
        )

    def _read_db(self):
        return review_db(self.path, APP_ID, accepted_app_ids=_ACCEPTED_APP_IDS)

    @staticmethod
    def _read(db, request_id):
        return db.execute("SELECT * FROM workspace_reviews_v1 WHERE request_id=?", (request_id,)).fetchone()

    @staticmethod
    def _migrate(db):
        # Install additive V3 tables/indexes without changing legacy or Core ledgers.
        for statement in WORKSPACE_SCHEMA:
            db.execute(statement)

    def ensure(self):
        with self._write() as db:
            self._migrate(db)

    def auto_watermark(self):
        if not self.path.exists():
            return None
        with self._read_db() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='advisory_v3_auto_watermark_v1'").fetchone():
                return None
            row = db.execute("SELECT * FROM advisory_v3_auto_watermark_v1 WHERE singleton=1").fetchone()
            if row is None:
                return None
            return {
                "publication_sha": row["publication_sha"], "scan_id": row["scan_id"],
                "tick_ms": row["tick_ms"], "signature": json.loads(row["signature"]),
                "updated_ms": row["updated_ms"],
            }

    @staticmethod
    def _cooldown_keys(binding):
        action = binding.action
        surface = action.get("surface")
        scope = action.get("scope") or {
            "overview": "MARKET", "inspection": "INSPECTION", "candidate": "CANDIDATE",
        }.get(surface)
        symbols = action.get("symbols")
        if scope == "MARKET":
            symbols = tuple(symbols) if type(symbols) in (list, tuple) else DAILY_USE_SYMBOLS
        elif type(symbols) not in (list, tuple):
            symbols = (action.get("symbol"),)
        return tuple(sorted({"SYMBOL:" + symbol for symbol in symbols
                             if isinstance(symbol, str) and symbol in DAILY_USE_SYMBOLS}))

    def _request_in_db(self, db, binding, legacy_id, *, input_digest, may_enqueue, cooldown_seconds):
        now = self.clock_ms()
        row = self._read(db, binding.request_id)
        if row:
            if not self._matches_binding(row, binding) or row["input_digest"] != input_digest:
                return "STALE", None
            if now >= row["expires_ms"] or now < row["created_ms"]:
                return "EXPIRED", None
            result = json.loads(row["result"]) if row["state"] == "VERIFIED" else None
            if result is not None and binding.action["surface"] != "candidate":
                result["verified_ms"] = row["verified_ms"]
            return row["state"], result
        if db.execute("SELECT 1 FROM reviews WHERE request_id=?", (legacy_id,)).fetchone():
            return "LEGACY", None
        if not may_enqueue or now >= binding.expires_ms:
            return ("EXPIRED" if now >= binding.expires_ms else "POLICY_SKIP"), None

        # Reuse only a fully verified, still-fresh result with an identical evidence,
        # model, tier, budget and skill fingerprint. It consumes no provider quota.
        reusable = db.execute("""SELECT verified_ms,result,metrics,expires_ms FROM workspace_reviews_v1
            WHERE input_digest=? AND state='VERIFIED' AND expires_ms>? AND verified_ms IS NOT NULL AND result IS NOT NULL
            ORDER BY verified_ms DESC LIMIT 1""", (input_digest, now)).fetchone()
        is_system = isinstance(binding.origin, AdvisorySystemPrincipal)
        if reusable is not None:
            delivery = "NOT_REQUIRED" if is_system else "READY"
            db.execute("""INSERT INTO workspace_reviews_v1
                (request_id,legacy_id,created_ms,expires_ms,origin,action,binding,input_digest,state,
                 invocation,verified_ms,result,metrics,delivery)
                VALUES (?,?,?,?,?,?,?,?,'VERIFIED','REUSED',?,?,?,?)""",
                (binding.request_id, legacy_id, now, min(binding.expires_ms, reusable["expires_ms"]),
                 json.dumps(asdict(binding.origin), sort_keys=True),
                 json.dumps(binding.action, sort_keys=True), binding.identity, input_digest,
                 reusable["verified_ms"], reusable["result"], reusable["metrics"], delivery))
            result = json.loads(reusable["result"])
            if binding.action["surface"] != "candidate":
                result["verified_ms"] = reusable["verified_ms"]
            return "VERIFIED", result

        active = db.execute("""SELECT request_id,expires_ms FROM workspace_reviews_v1
            WHERE input_digest=? AND state IN ('QUEUED','RUNNING') AND invocation!='WAITING_REUSE'
              AND expires_ms>? ORDER BY created_ms,request_id LIMIT 1""",
            (input_digest, now)).fetchone()
        if active is not None:
            delivery = "NOT_REQUIRED" if is_system else "NOT_ATTEMPTED"
            db.execute("""INSERT INTO workspace_reviews_v1
                (request_id,legacy_id,created_ms,expires_ms,origin,action,binding,input_digest,state,
                 invocation,delivery)
                VALUES (?,?,?,?,?,?,?,?,'QUEUED','WAITING_REUSE',?)""",
                (binding.request_id, legacy_id, now, min(binding.expires_ms, active["expires_ms"]),
                 json.dumps(asdict(binding.origin), sort_keys=True),
                 json.dumps(binding.action, sort_keys=True), binding.identity, input_digest, delivery))
            return "QUEUED", None

        today = now - now % DAY_MS
        calls = db.execute("SELECT COUNT(*) FROM reviews WHERE started_ms>=?", (today,)).fetchone()[0]
        if calls >= self.policy.daily_call_cap:
            return "POLICY_SKIP", None

        keys = self._cooldown_keys(binding)
        if is_system and keys:
            placeholders = ",".join("?" for _ in keys)
            recent = db.execute(
                f"SELECT 1 FROM advisory_v3_cooldowns_v1 WHERE cooldown_key IN ({placeholders}) AND admitted_ms>? LIMIT 1",
                (*keys, now - cooldown_seconds * 1000),
            ).fetchone()
            if recent:
                return "POLICY_SKIP", None
        # Explicit paired-user clicks may override cooldown, but they update the
        # same rows and therefore suppress subsequent automatic calls.
        for key in keys:
            db.execute("""INSERT INTO advisory_v3_cooldowns_v1 VALUES (?,?,?)
                ON CONFLICT(cooldown_key) DO UPDATE SET admitted_ms=excluded.admitted_ms,
                request_id=excluded.request_id""", (key, now, binding.request_id))

        db.execute("INSERT INTO reviews VALUES (?, ?, ?, 'PENDING', NULL)",
                   (legacy_id, now, binding.expires_ms))
        db.execute("""INSERT INTO workspace_reviews_v1
            (request_id,legacy_id,created_ms,expires_ms,origin,action,binding,input_digest,state,invocation,delivery)
            VALUES (?,?,?,?,?,?,?,?, 'QUEUED','NOT_STARTED',?)""",
            (binding.request_id, legacy_id, now, binding.expires_ms,
             json.dumps(asdict(binding.origin), sort_keys=True), json.dumps(binding.action, sort_keys=True),
             binding.identity, input_digest, "NOT_REQUIRED" if is_system else "NOT_ATTEMPTED"))
        return "QUEUED", None

    def auto_observe(self, *, expected_publication, publication, scan_id, tick_ms, signature,
                     binding=None, legacy_id=None, input_digest=None, may_enqueue=False, cooldown_seconds=900):
        """Atomically advance the publication watermark and admit at most one system review."""
        if (not isinstance(publication, str) or re.fullmatch(r"[a-f0-9]{64}", publication) is None
                or (expected_publication is not None and
                    (not isinstance(expected_publication, str)
                     or re.fullmatch(r"[a-f0-9]{64}", expected_publication) is None))
                or type(scan_id) is not int or scan_id < 0 or type(tick_ms) is not int or tick_ms <= 0
                or type(signature) is not dict
                or any(symbol not in DAILY_USE_SYMBOLS or type(facts) not in (tuple, list) or len(facts) != 5
                       or any(item is not None and not isinstance(item, str) for item in facts)
                       for symbol, facts in signature.items())
                or type(cooldown_seconds) is not int or not 0 <= cooldown_seconds <= 86_400):
            raise ValueError("ADVISORY_AUTO_WATERMARK")
        now = self.clock_ms()
        with self._write() as db:
            self._migrate(db)
            self._maintain(db, now)
            prior = db.execute("SELECT * FROM advisory_v3_auto_watermark_v1 WHERE singleton=1").fetchone()
            if prior is None:
                db.execute("INSERT INTO advisory_v3_auto_watermark_v1 VALUES (1,?,?,?,?,?)",
                           (publication, scan_id, tick_ms, json.dumps(signature, sort_keys=True), now))
                return "SEEDED", None
            if prior["publication_sha"] == publication:
                return "DUPLICATE", None
            if prior["publication_sha"] != expected_publication:
                return "WATERMARK_RACE", None
            if tick_ms < prior["tick_ms"]:
                return "CLOCK_REGRESSION", None
            if binding is None:
                state, result = "NOOP", None
            else:
                if (not isinstance(binding.origin, AdvisorySystemPrincipal)
                        or legacy_id is None or input_digest is None):
                    raise ValueError("ADVISORY_AUTO_PRINCIPAL")
                state, result = self._request_in_db(
                    db, binding, legacy_id, input_digest=input_digest, may_enqueue=may_enqueue,
                    cooldown_seconds=cooldown_seconds)
            db.execute("""UPDATE advisory_v3_auto_watermark_v1
                SET publication_sha=?,scan_id=?,tick_ms=?,signature=?,updated_ms=? WHERE singleton=1""",
                (publication, scan_id, tick_ms, json.dumps(signature, sort_keys=True), now))
            return state, result

    @staticmethod
    def _maintain(db, now):
        db.execute("""UPDATE workspace_reviews_v1 SET state='EXPIRED', reason='REQUEST_EXPIRED'
                      WHERE state='QUEUED' AND expires_ms<=?""", (now,))
        db.execute("""UPDATE workspace_reviews_v1 SET state='FAILED', invocation='UNKNOWN', reason='RESPONSE_LOST'
                      WHERE state='RUNNING' AND run_until_ms<=?""", (now,))
        db.execute("DELETE FROM workspace_reviews_v1 WHERE created_ms<?", (now - 2 * DAY_MS,))
        db.execute("DELETE FROM reviews WHERE started_ms<?", (now - 2 * DAY_MS,))

    @staticmethod
    def _matches_binding(row, binding):
        if row["binding"] == binding.identity:
            return True
        # A provider-acknowledged successor still shows the same verified
        # receipt. Only that exact original message and next revision may reuse it.
        message, revision, event = json.loads(row["binding"])
        if (row["delivery"] != "UPDATED" or not row["update_key"] or message != binding.origin.message_id
                or event != binding.event_id or binding.action["revision"] != revision + 1):
            return False
        update = json.loads(row["update_key"])
        return (update["original_message_id"], update["receive_id"], update["revision"]) == (
            binding.origin.message_id, binding.origin.chat_id, binding.action["revision"],
        )

    def candidate_result(self, binding):
        if not self.path.exists():
            return None
        now = self.clock_ms()
        with self._read_db() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='workspace_reviews_v1'").fetchone():
                return None
            candidates = []
            for action in ("fast", "deep"):
                mode = replace(binding, action=binding.action | {"action": action})
                row = self._read(db, mode.request_id)
                if (row is not None and row["state"] == "VERIFIED" and row["created_ms"] <= now < row["expires_ms"]
                        and self._matches_binding(row, mode)):
                    candidates.append(row)
        latest = max(candidates, key=lambda row: row["verified_ms"], default=None)
        return json.loads(latest["result"]) if latest else None

    def request(self, binding, legacy_id, *, input_digest, may_enqueue):
        now = self.clock_ms()
        with self._write() as db:
            self._migrate(db)
            self._maintain(db, now)
            return self._request_in_db(
                db, binding, legacy_id, input_digest=input_digest, may_enqueue=may_enqueue,
                cooldown_seconds=self.policy.symbol_cooldown_seconds)

    @staticmethod
    def _resolve_reuse_waiters(db, now):
        followers = db.execute("""SELECT * FROM workspace_reviews_v1
            WHERE state='QUEUED' AND invocation='WAITING_REUSE' ORDER BY created_ms,request_id""").fetchall()
        for follower in followers:
            sources = db.execute("""SELECT * FROM workspace_reviews_v1
                WHERE input_digest=? AND request_id!=? AND invocation!='WAITING_REUSE'
                ORDER BY created_ms,request_id""", (follower["input_digest"], follower["request_id"])).fetchall()
            verified = next((row for row in reversed(sources)
                             if row["state"] == "VERIFIED" and row["expires_ms"] > now and row["result"] is not None), None)
            if verified is not None and follower["expires_ms"] > now:
                system = json.loads(follower["origin"]).get("principal_type") == "SYSTEM"
                db.execute("""UPDATE workspace_reviews_v1 SET state='VERIFIED',invocation='REUSED',
                    verified_ms=?,result=?,metrics=?,delivery=? WHERE request_id=? AND invocation='WAITING_REUSE'""",
                    (verified["verified_ms"], verified["result"], verified["metrics"],
                     "NOT_REQUIRED" if system else "READY", follower["request_id"]))
                continue
            active = any(row["state"] in {"QUEUED", "RUNNING"} and row["expires_ms"] > now for row in sources)
            if active:
                continue
            system = json.loads(follower["origin"]).get("principal_type") == "SYSTEM"
            db.execute("""UPDATE workspace_reviews_v1 SET state='FAILED',invocation='NOT_STARTED',
                reason='REUSE_SOURCE_UNAVAILABLE',delivery=? WHERE request_id=? AND invocation='WAITING_REUSE'""",
                ("NOT_REQUIRED" if system else "NOT_ATTEMPTED", follower["request_id"]))

    def next_job(self):
        now = self.clock_ms()
        with self._write() as db:
            self._migrate(db)
            self._maintain(db, now)
            self._resolve_reuse_waiters(db, now)
            return db.execute("""SELECT * FROM workspace_reviews_v1 WHERE state='QUEUED'
                                 AND invocation!='WAITING_REUSE'
                                 AND NOT EXISTS (SELECT 1 FROM workspace_reviews_v1 WHERE state='RUNNING')
                                 ORDER BY created_ms, request_id LIMIT 1""").fetchone()

    def execute(self, row, *, model, tier, prompt, backend, verify, authorized, current, tier_limits=None,
                deliver_failure=False):
        now = self.clock_ms()
        if not authorized() or not current():
            self.skip(row, "STALE")
            return
        max_input, max_output, deadline = tier_limits or (
            self.policy.max_input_tokens, self.policy.max_output_tokens, self.policy.timeout_ms)
        timeout = min(deadline, row["expires_ms"] - now)
        if timeout <= 0:
            self.skip(row, "EXPIRED")
            return
        input_overhead = getattr(backend, "input_overhead", 0)
        if type(input_overhead) is not int or input_overhead < 0:
            request_input_tokens = None
            preflight_reason = "INPUT_OVERHEAD_INVALID"
        else:
            request_input_tokens = estimate_tokens(prompt) + input_overhead
            preflight_reason = ("REQUEST_INPUT_TOKEN_BUDGET"
                                if request_input_tokens > max_input else None)
        until_ms = now + timeout
        with self._write() as db:
            # Only one pump can change QUEUED to RUNNING, across processes.
            if not db.execute("""UPDATE workspace_reviews_v1 SET state='RUNNING', invocation='CLAIMED', run_until_ms=?
                                 WHERE request_id=? AND state='QUEUED'""",
                              (until_ms, row["request_id"])).rowcount:
                return
        started = monotonic()
        state, invocation, reason, result, usage = "FAILED", "UNKNOWN", "BACKEND_ERROR", None, {}
        error_metrics = {}
        try:
            if not authorized() or not current():
                state, invocation, reason = "STALE", "NOT_STARTED", "BINDING_CHANGED"
            elif self.clock_ms() >= until_ms:
                state, invocation, reason = "EXPIRED", "NOT_STARTED", "REQUEST_EXPIRED"
            elif preflight_reason is not None:
                invocation, reason = "NOT_STARTED", preflight_reason
            else:
                reply = backend(prompt, model_requested=model, max_input_tokens=max_input,
                                max_output_tokens=max_output, timeout_ms=timeout)
                invocation = "RETURNED"
                if type(reply) is BackendReply and valid_provider_usage(reply):
                    usage = backend_reply_metrics(reply)
                if monotonic() - started >= timeout / 1000 or self.clock_ms() >= until_ms:
                    state, reason = "EXPIRED", "BACKEND_TIMEOUT"
                elif not authorized() or not current():
                    state, reason = "STALE", "BINDING_CHANGED"
                elif type(reply) is not BackendReply:
                    reason = "INVALID_BACKEND_REPLY"
                elif not valid_provider_usage(reply):
                    reason = "INVALID_PROVIDER_USAGE"
                elif (budget := self.policy.reply_budget_reason(
                        reply, request_input_max=max_input if tier_limits else None,
                        visible_output_max=max_output if tier_limits else None,
                        session_default=32_768 if tier_limits else None)) is not None:
                    reason = budget
                else:
                    reason = "VERIFIER_REJECTED"
                    result = verify(reply)
                    state, reason = "VERIFIED", None
        except TimeoutError:
            reason = "BACKEND_TIMEOUT"
        except Exception as exc:  # noqa: BLE001  Provider exceptions can contain sensitive contents.
            result = None
            code = getattr(exc, "code", None)
            if tier_limits and type(code) is str and re.fullmatch(r"[A-Z0-9_]{1,96}", code):
                reason = code
            elif isinstance(exc, ValueError) and str(exc).startswith("ADVISORY_V3_"):
                verifier_code = str(exc).removeprefix("ADVISORY_V3_")
                if re.fullmatch(r"[A-Z0-9_]{1,96}", verifier_code):
                    reason = verifier_code
            extra = getattr(exc, "metrics", None)
            if type(extra) is dict:
                error_metrics = extra
                if extra.get("run_status") == "completed":
                    invocation = "RETURNED"
        stamp = self.clock_ms()
        if state == "VERIFIED" and not now <= stamp < until_ms:
            state, reason, result = "EXPIRED", "REQUEST_EXPIRED", None
        elif state == "VERIFIED" and (not authorized() or not current()):
            state, reason, result = "STALE", "BINDING_CHANGED", None
        metrics = {
            "route": tier,
            "model_requested": model,
            "provider_requested": getattr(backend, "provider", None),
            "skill_sha256": getattr(backend, "skill_sha256", None),
            "request_input_tokens": request_input_tokens,
            "request_input_tokens_scope": "REQUEST",
            "input_tokens_scope": None,
            "output_tokens_scope": None,
            "latency_ms": round((monotonic() - started) * 1000),
            **dict.fromkeys(PROVIDER_USAGE_MINIMUMS),
            **usage,
            **error_metrics,
        }
        system_job = json.loads(row["origin"]).get("principal_type") == "SYSTEM"
        delivery = "NOT_REQUIRED" if system_job and state == "VERIFIED" else (
            "READY" if state == "VERIFIED" or (deliver_failure and not system_job and state == "FAILED")
            else "NOT_ATTEMPTED")
        with self._write() as db:
            db.execute("""UPDATE workspace_reviews_v1 SET state=?, invocation=?, reason=?, verified_ms=?,
                          result=?, metrics=?, delivery=? WHERE request_id=? AND state='RUNNING'""",
                       (state, invocation, reason, stamp if state == "VERIFIED" else None,
                        json.dumps(result, ensure_ascii=False) if result is not None else None, json.dumps(metrics),
                        delivery, row["request_id"]))
        return state, result

    def skip(self, row, state):
        with self._write() as db:
            db.execute("UPDATE workspace_reviews_v1 SET state=?, reason=? WHERE request_id=? AND state='QUEUED'",
                       (state, state, row["request_id"]))

    def has_work(self):
        with self._read_db() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='workspace_reviews_v1'").fetchone():
                return False
            now = self.clock_ms()
            return bool(db.execute(
                """SELECT 1 FROM workspace_reviews_v1 AS w WHERE
                   (state='QUEUED' AND invocation!='WAITING_REUSE')
                   OR (state='QUEUED' AND invocation='WAITING_REUSE' AND EXISTS (
                       SELECT 1 FROM workspace_reviews_v1 AS s WHERE s.input_digest=w.input_digest
                       AND s.request_id!=w.request_id AND s.invocation!='WAITING_REUSE'
                       AND s.state NOT IN ('QUEUED','RUNNING')))
                   OR (state='RUNNING' AND run_until_ms<=?) OR delivery='READY'
                   OR (delivery='CLAIMED' AND delivery_until_ms<=?)
                   OR created_ms<? LIMIT 1""", (now, now, now - 2 * DAY_MS),
            ).fetchone())

    def next_delivery(self):
        now = self.clock_ms()
        with self._write() as db:
            row = db.execute("""SELECT * FROM workspace_reviews_v1
                                WHERE delivery='READY' OR (delivery='CLAIMED' AND delivery_until_ms<=?)
                                ORDER BY created_ms, request_id LIMIT 1""", (now,)).fetchone()
            if row is not None:
                db.execute("UPDATE workspace_reviews_v1 SET delivery='CLAIMED', delivery_until_ms=? WHERE request_id=?",
                           (now + 30_000, row["request_id"]))
            return row

    def delivery_result(self, row, state):
        with self._write() as db:
            db.execute("UPDATE workspace_reviews_v1 SET delivery=? WHERE request_id=? AND delivery='CLAIMED'",
                       (state, row["request_id"]))

    def record_update_key(self, row, key):
        with self._write() as db:
            saved = db.execute("""UPDATE workspace_reviews_v1 SET update_key=? WHERE request_id=?
                                  AND delivery='CLAIMED' AND update_key IS NULL""",
                               (json.dumps(asdict(key)), row["request_id"])).rowcount
            if not saved:
                raise ValueError("CLIENT07_DELIVERY_CLAIM_LOST")

    @staticmethod
    def _summary_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS summary_advisory_anchor_v3 (
            message_id TEXT PRIMARY KEY, receive_id TEXT NOT NULL, actor TEXT NOT NULL,
            revision INTEGER NOT NULL, state TEXT NOT NULL, patch_request TEXT,
            changed_ms INTEGER NOT NULL
        ) WITHOUT ROWID""")

    @staticmethod
    def _summary_row(db, origin):
        return db.execute("SELECT * FROM summary_advisory_anchor_v3 WHERE message_id=?",
                          (origin.message_id,)).fetchone()

    @staticmethod
    def _summary_matches(row, origin, value):
        return (row is not None and row["receive_id"] == origin.chat_id
                and row["actor"] == origin.sender_open_id and row["revision"] == value["revision"])

    def summary_admit(self, origin, value):
        """A signed click observes a callback-generated revision; not a provider PATCH ACK."""
        with self._write() as db:
            self._migrate(db)
            self._summary_schema(db)
            row = self._summary_row(db, origin)
            if row is None and value["revision"] == 1:
                db.execute("INSERT INTO summary_advisory_anchor_v3 VALUES (?,?,?,1,'CURRENT',NULL,?)",
                           (origin.message_id, origin.chat_id, origin.sender_open_id, self.clock_ms()))
                return True
            if not self._summary_matches(row, origin, value):
                return False
            if row["state"] == "CALLBACK_PENDING":
                db.execute("UPDATE summary_advisory_anchor_v3 SET state='CURRENT',changed_ms=? WHERE message_id=?",
                           (self.clock_ms(), origin.message_id))
                return True
            return row["state"] == "CURRENT"

    def summary_current(self, origin, value, *, callback=False):
        initial = callback and value["revision"] == 1
        if not self.path.exists():
            return initial
        with self._read_db() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='summary_advisory_anchor_v3'").fetchone():
                return initial
            row = self._summary_row(db, origin)
            if row is None:
                return initial
            states = {"CURRENT", "CALLBACK_PENDING"} if callback else {"CURRENT"}
            return self._summary_matches(row, origin, value) and row["state"] in states

    def summary_advance(self, origin, value):
        """Reserve a successor before returning a navigation callback card."""
        with self._write() as db:
            row = self._summary_row(db, origin)
            if not self._summary_matches(row, origin, value) or row["state"] != "CURRENT":
                return False
            db.execute("""UPDATE summary_advisory_anchor_v3 SET revision=revision+1,
                       state='CALLBACK_PENDING', changed_ms=? WHERE message_id=?""",
                       (self.clock_ms(), origin.message_id))
            return True

    def summary_claim_patch(self, row, origin, value, key):
        with self._write() as db:
            anchor = self._summary_row(db, origin)
            job = self._read(db, row["request_id"])
            if (not self._summary_matches(anchor, origin, value) or anchor["state"] != "CURRENT"
                    or job is None or job["delivery"] != "CLAIMED" or job["update_key"] is not None
                    or self.clock_ms() >= job["expires_ms"]):
                return False
            db.execute("UPDATE workspace_reviews_v1 SET update_key=? WHERE request_id=?",
                       (json.dumps(asdict(key)), row["request_id"]))
            db.execute("""UPDATE summary_advisory_anchor_v3 SET state='PATCH_CLAIMED',
                       patch_request=?,changed_ms=? WHERE message_id=?""",
                       (row["request_id"], self.clock_ms(), origin.message_id))
            return True

    def summary_finish_patch(self, row, state, *, provider_receipt=None):
        """Never retry an ambiguous attempt. Persist anchor and delivery together."""
        if state not in {"UPDATED", "FALLBACK", "AMBIGUOUS"}:
            raise ValueError("SUMMARY_PATCH_STATE")
        with self._write() as db:
            job = self._read(db, row["request_id"])
            if job is None or job["delivery"] != "CLAIMED":
                return
            if job["update_key"]:
                key = json.loads(job["update_key"])
                updated = db.execute("""UPDATE summary_advisory_anchor_v3
                    SET revision=revision+?,state=?,changed_ms=?
                    WHERE message_id=? AND patch_request=? AND state='PATCH_CLAIMED'""",
                    (int(state == "UPDATED"), "PATCH_UNKNOWN" if state == "AMBIGUOUS" else "CURRENT",
                     self.clock_ms(), key["original_message_id"], row["request_id"])).rowcount
                if updated != 1:
                    raise ValueError("SUMMARY_PATCH_CLAIM_LOST")
            if provider_receipt is not None:
                if state != "UPDATED" or not job["update_key"]:
                    raise ValueError("SUMMARY_PATCH_RECEIPT_UNBOUND")
                db.execute("""CREATE TABLE IF NOT EXISTS summary_provider_receipts_v3 (
                    request_id TEXT PRIMARY KEY, receipt TEXT NOT NULL
                ) WITHOUT ROWID""")
                db.execute("INSERT INTO summary_provider_receipts_v3 VALUES (?,?)",
                           (row["request_id"], json.dumps(provider_receipt, sort_keys=True)))
            db.execute("UPDATE workspace_reviews_v1 SET delivery=? WHERE request_id=?",
                       (state, row["request_id"]))

    def summary_reconcile(self, key, *, independently_confirmed):
        if independently_confirmed is not True:
            raise ValueError("SUMMARY_PATCH_RECONCILIATION_REQUIRED")
        with self._write() as db:
            job = self._read(db, key.request_id)
            if (job is None or job["delivery"] != "AMBIGUOUS" or not job["update_key"]
                    or json.loads(job["update_key"]) != asdict(key)):
                raise ValueError("SUMMARY_PATCH_RECONCILIATION_BINDING")
            if db.execute("""UPDATE summary_advisory_anchor_v3 SET revision=?,state='CURRENT',changed_ms=?
                    WHERE message_id=? AND patch_request=? AND state='PATCH_UNKNOWN' AND revision=?""",
                    (key.revision, self.clock_ms(), key.original_message_id, key.request_id,
                     key.revision - 1)).rowcount != 1:
                raise ValueError("SUMMARY_PATCH_RECONCILIATION_BINDING")
            db.execute("UPDATE workspace_reviews_v1 SET delivery='UPDATED' WHERE request_id=?", (key.request_id,))

    def outcome(self, request_id):
        """Local non-sensitive projection of independently recorded phases."""
        with self._read_db() as db:
            if not sqlite_table_exists(db, "workspace_reviews_v1"):
                return None
            row = self._read(db, request_id)
            if row is None:
                return None
            action = json.loads(row["action"])
            _, _, event_id = json.loads(row["binding"])
            return {
                "request_id": row["request_id"], "event_id": event_id, "snapshot_id": action["snapshot"],
                "revision": action["revision"], "surface": action["surface"], "state": row["state"],
                "invocation": row["invocation"], "reason": row["reason"], "verified_ms": row["verified_ms"],
                "metrics": json.loads(row["metrics"]) if row["metrics"] else None, "delivery": row["delivery"],
            }

    def verified_candidates(self, card_ids, *, origin):
        if not self.path.exists():
            return ()
        with self._read_db() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='workspace_reviews_v1'").fetchone():
                return ()
            rows = db.execute("""SELECT origin, action, result FROM workspace_reviews_v1
                                 WHERE state='VERIFIED' AND created_ms>=?""", (self.clock_ms() - 2 * DAY_MS,))
            results = []
            for row in rows:
                action = json.loads(row["action"])
                if action["surface"] != "candidate" or action["snapshot"] not in card_ids:
                    continue
                bound = FeishuOrigin(**json.loads(row["origin"]))
                if (bound.chat_id, bound.sender_open_id) == (origin.chat_id, origin.sender_open_id):
                    from .advisory_v3 import stored_candidate
                    results.append(validate_advisory_result(stored_candidate(json.loads(row["result"]))))
            return tuple(results)

    def reconciliation_origin(self, key):
        with self._read_db() as db:
            if not sqlite_table_exists(db, "workspace_reviews_v1"):
                return None
            row = db.execute("SELECT origin FROM workspace_reviews_v1 WHERE update_key=?",
                             (json.dumps(asdict(key)),)).fetchone()
        return decode_review_origin(json.loads(row["origin"])) if row else None

    def reconcile_delivery(self, key):
        with self._write() as db:
            db.execute("""UPDATE workspace_reviews_v1 SET delivery='UPDATED' WHERE update_key=?
                          AND delivery IN ('AMBIGUOUS', 'CLAIMED')""", (json.dumps(asdict(key)),))
