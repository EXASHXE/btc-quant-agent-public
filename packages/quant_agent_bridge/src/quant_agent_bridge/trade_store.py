"""Durable local SQLite persistence for Owner-confirmed trade execution (TRADE-01B).

Persists intents, revisions, normalized plans, confirmations, order legs,
state transitions, and execution results in `bridge_trade_execution.sqlite` (mode 0600).
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, Iterator

from quant_core.model import encode
from quant_core.trade_planner import OrderPlanV1

from .trade_contracts import (
    ExecutionResultV1,
    TradeConfirmationV1,
    TradeExecutionError,
    TradeIntentV1,
    TradeMode,
    TradeOrderState,
    is_valid_state_transition,
)

BRIDGE_TRADE_DB_NAME = "bridge_trade_execution.sqlite"
TRADE_STORE_APP_ID = 0x51545244  # 'QTRD'
TRADE_STORE_USER_VERSION = 1

_SCHEMA_DDL = (
    """CREATE TABLE trade_intents (
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        source TEXT NOT NULL,
        episode_id TEXT,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        side TEXT NOT NULL,
        order_type TEXT NOT NULL,
        quantity TEXT NOT NULL,
        price TEXT,
        sl_price TEXT,
        account_scope TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        state TEXT NOT NULL,
        mode TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (intent_id, revision)
    )""",
    """CREATE TABLE trade_plans (
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        plan_sha256 TEXT NOT NULL,
        account_scope TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        risk_direction TEXT NOT NULL,
        estimated_fee TEXT NOT NULL,
        estimated_risk_r TEXT,
        account_mode TEXT NOT NULL,
        position_mode TEXT NOT NULL,
        valid INTEGER NOT NULL CHECK(valid IN (0, 1)),
        rejection_reasons_json TEXT NOT NULL,
        legs_json TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (intent_id, revision),
        FOREIGN KEY (intent_id, revision) REFERENCES trade_intents(intent_id, revision)
    )""",
    """CREATE TABLE trade_confirmations (
        confirmation_id TEXT PRIMARY KEY,
        callback_token_id TEXT NOT NULL UNIQUE,
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        plan_sha256 TEXT NOT NULL,
        owner_principal TEXT NOT NULL,
        confirmed_at_ms INTEGER NOT NULL,
        account_scope TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        legs_sha256 TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (intent_id, revision),
        FOREIGN KEY (intent_id, revision) REFERENCES trade_intents(intent_id, revision)
    )""",
    """CREATE TABLE trade_order_legs (
        client_order_id TEXT PRIMARY KEY,
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        leg_index INTEGER NOT NULL,
        role TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        position_side TEXT NOT NULL,
        order_type TEXT NOT NULL,
        requested_qty TEXT NOT NULL,
        price TEXT,
        stop_price TEXT,
        reduce_only INTEGER NOT NULL CHECK(reduce_only IN (0, 1)),
        time_in_force TEXT,
        is_algo INTEGER NOT NULL CHECK(is_algo IN (0, 1)),
        target_order_id TEXT,
        target_client_order_id TEXT,
        state TEXT NOT NULL,
        exchange_order_id TEXT,
        executed_qty TEXT NOT NULL DEFAULT '0',
        avg_price TEXT,
        error_code TEXT,
        ambiguous INTEGER NOT NULL DEFAULT 0 CHECK(ambiguous IN (0, 1)),
        mode TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        UNIQUE (intent_id, revision, leg_index),
        FOREIGN KEY (intent_id, revision) REFERENCES trade_intents(intent_id, revision)
    )""",
    "CREATE INDEX idx_trade_order_legs_state ON trade_order_legs(state, updated_at_ms)",
    "CREATE INDEX idx_trade_order_legs_intent ON trade_order_legs(intent_id, revision, leg_index)",
    """CREATE TABLE trade_state_transitions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        client_order_id TEXT,
        from_state TEXT,
        to_state TEXT NOT NULL,
        reason TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        recorded_at_ms INTEGER NOT NULL,
        FOREIGN KEY (intent_id, revision) REFERENCES trade_intents(intent_id, revision)
    )""",
    "CREATE INDEX idx_trade_transitions_intent ON trade_state_transitions(intent_id, revision, seq)",
    """CREATE TABLE trade_execution_results (
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        result_json TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (intent_id, revision),
        FOREIGN KEY (intent_id, revision) REFERENCES trade_intents(intent_id, revision)
    )""",
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Forbidden JSON constant: {token}")


def _strict_loads(raw: str) -> Any:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _ensure_secure_0600_sqlite(path: Path) -> None:
    """Create or verify a single-link regular 0600 SQLite file owned by current EUID."""
    parent = path.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if parent.is_symlink() or not parent.is_dir():
        raise TradeExecutionError("TRADE_STORE_PERMISSIONS", "parent directory invalid")

    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise TradeExecutionError("TRADE_STORE_PERMISSIONS", str(exc)) from exc
    except OSError as exc:
        raise TradeExecutionError("TRADE_STORE_PERMISSIONS", str(exc)) from exc
    else:
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            os.close(fd)
            raise TradeExecutionError("TRADE_STORE_PERMISSIONS", str(exc)) from exc

    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise TradeExecutionError("TRADE_STORE_PERMISSIONS", f"mode={oct(stat.S_IMODE(info.st_mode))}")
    finally:
        os.close(fd)


class TradeExecutionStore:
    """Durable SQLite persistence for trade intents, plans, confirmations, legs, and transitions."""

    def __init__(self, state_or_path: Path | str) -> None:
        target = Path(state_or_path).absolute()
        self.path = target if target.suffix == ".sqlite" else target / BRIDGE_TRADE_DB_NAME
        self._init_db()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        _ensure_secure_0600_sqlite(self.path)
        mode = "rw" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            yield db
            if write:
                db.commit()
        except BaseException:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def _init_db(self) -> None:
        _ensure_secure_0600_sqlite(self.path)
        with self._connect(write=True) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            user_ver = db.execute("PRAGMA user_version").fetchone()[0]
            if app_id == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise TradeExecutionError("TRADE_STORE_CORRUPT", "unexpected existing tables")
                for ddl in _SCHEMA_DDL:
                    db.execute(ddl)
                db.execute(f"PRAGMA application_id={TRADE_STORE_APP_ID}")
                db.execute(f"PRAGMA user_version={TRADE_STORE_USER_VERSION}")
            elif app_id != TRADE_STORE_APP_ID or user_ver != TRADE_STORE_USER_VERSION:
                raise TradeExecutionError("TRADE_STORE_IDENTITY_MISMATCH")

    def save_intent(
        self,
        intent: TradeIntentV1,
        *,
        state: TradeOrderState = TradeOrderState.DRAFT,
        mode: TradeMode = TradeMode.DISABLED,
        now_ms: int,
        reason: str = "INTENT_CREATED",
    ) -> None:
        payload_json = encode(intent.to_dict())
        with self._connect(write=True) as db:
            existing = db.execute(
                "SELECT payload_json, state FROM trade_intents WHERE intent_id=? AND revision=?",
                (intent.intent_id, intent.revision),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] != payload_json:
                    raise TradeExecutionError(
                        "TRADE_INTENT_REVISION_CONFLICT",
                        f"intent_id={intent.intent_id} revision={intent.revision}",
                    )
                return
            db.execute(
                """INSERT INTO trade_intents (
                    intent_id, revision, source, episode_id, symbol, action, side, order_type,
                    quantity, price, sl_price, account_scope, created_at_ms, state, mode,
                    payload_json, updated_at_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    intent.intent_id,
                    intent.revision,
                    intent.source,
                    intent.episode_id,
                    intent.symbol,
                    intent.action.value,
                    intent.side,
                    intent.order_type,
                    intent.quantity,
                    intent.price,
                    intent.sl_price,
                    intent.account_scope,
                    intent.created_at_ms,
                    state.value,
                    mode.value,
                    payload_json,
                    now_ms,
                ),
            )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (intent.intent_id, intent.revision, None, None, state.value, reason, encode({}), now_ms),
            )

    def get_intent_record(self, intent_id: str, revision: int) -> tuple[TradeIntentV1, TradeOrderState, TradeMode] | None:
        with self._connect(write=False) as db:
            row = db.execute(
                "SELECT payload_json, state, mode FROM trade_intents WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            if row is None:
                return None
            return (
                TradeIntentV1.from_dict(_strict_loads(row["payload_json"])),
                TradeOrderState(row["state"]),
                TradeMode(row["mode"]),
            )

    def save_plan(
        self,
        plan: OrderPlanV1,
        *,
        new_intent_state: TradeOrderState,
        mode: TradeMode,
        now_ms: int,
        reason: str = "PLAN_PREVIEWED",
    ) -> None:
        plan_json = encode(plan.to_dict())
        legs_json = encode([leg.to_canonical_dict() for leg in plan.legs])
        rejections_json = encode(list(plan.rejection_reasons))
        with self._connect(write=True) as db:
            intent_row = db.execute(
                "SELECT state FROM trade_intents WHERE intent_id=? AND revision=?",
                (plan.intent_id, plan.revision),
            ).fetchone()
            if intent_row is None:
                raise TradeExecutionError("TRADE_INTENT_NOT_FOUND", f"{plan.intent_id}:{plan.revision}")
            prev_state = intent_row["state"]

            existing_plan = db.execute(
                "SELECT plan_sha256 FROM trade_plans WHERE intent_id=? AND revision=?",
                (plan.intent_id, plan.revision),
            ).fetchone()
            if existing_plan is not None:
                if existing_plan["plan_sha256"] != plan.plan_sha256:
                    raise TradeExecutionError("TRADE_PLAN_REVISION_CONFLICT", f"{plan.intent_id}:{plan.revision}")
                return

            db.execute(
                """INSERT INTO trade_plans (
                    intent_id, revision, plan_sha256, account_scope, symbol, action,
                    risk_direction, estimated_fee, estimated_risk_r, account_mode, position_mode,
                    valid, rejection_reasons_json, legs_json, plan_json, created_at_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    plan.intent_id,
                    plan.revision,
                    plan.plan_sha256,
                    plan.account_scope,
                    plan.symbol,
                    plan.action,
                    plan.risk_direction,
                    format(plan.estimated_fee, "f"),
                    format(plan.estimated_risk_r, "f") if plan.estimated_risk_r is not None else None,
                    plan.account_mode,
                    plan.position_mode,
                    1 if plan.valid else 0,
                    rejections_json,
                    legs_json,
                    plan_json,
                    now_ms,
                ),
            )
            db.execute(
                "UPDATE trade_intents SET state=?, mode=?, updated_at_ms=? WHERE intent_id=? AND revision=?",
                (new_intent_state.value, mode.value, now_ms, plan.intent_id, plan.revision),
            )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    plan.intent_id,
                    plan.revision,
                    None,
                    prev_state,
                    new_intent_state.value,
                    reason,
                    encode({"plan_sha256": plan.plan_sha256, "valid": plan.valid}),
                    now_ms,
                ),
            )

    def get_plan(self, intent_id: str, revision: int) -> OrderPlanV1 | None:
        with self._connect(write=False) as db:
            row = db.execute(
                "SELECT plan_sha256, legs_json, plan_json FROM trade_plans WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            if row is None:
                return None
            plan = OrderPlanV1.from_dict(_strict_loads(row["plan_json"]))
            canonical_legs_json = encode([leg.to_canonical_dict() for leg in plan.legs])
            if row["plan_sha256"] != plan.plan_sha256 or row["legs_json"] != canonical_legs_json:
                raise TradeExecutionError("TRADE_PLAN_TAMPERED", f"{intent_id}:{revision}")
            return plan

    def update_intent_state(
        self,
        intent_id: str,
        revision: int,
        new_state: TradeOrderState,
        *,
        reason: str,
        detail: dict[str, Any] | None = None,
        now_ms: int,
        mode: TradeMode | None = None,
    ) -> None:
        with self._connect(write=True) as db:
            row = db.execute(
                "SELECT state, mode FROM trade_intents WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            if row is None:
                raise TradeExecutionError("TRADE_INTENT_NOT_FOUND", f"{intent_id}:{revision}")
            prev_state = TradeOrderState(row["state"])
            if not is_valid_state_transition(prev_state, new_state):
                raise TradeExecutionError(
                    "TRADE_INVALID_STATE_TRANSITION",
                    f"intent {intent_id}:{revision} {prev_state.value}->{new_state.value}",
                )
            target_mode = mode.value if mode is not None else row["mode"]
            db.execute(
                "UPDATE trade_intents SET state=?, mode=?, updated_at_ms=? WHERE intent_id=? AND revision=?",
                (new_state.value, target_mode, now_ms, intent_id, revision),
            )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    intent_id,
                    revision,
                    None,
                    prev_state.value,
                    new_state.value,
                    reason,
                    encode(detail or {}),
                    now_ms,
                ),
            )

    def record_confirmation(
        self,
        confirmation: TradeConfirmationV1,
        *,
        account_scope: str,
        symbol: str,
        action: str,
        legs_sha256: str,
        mode: TradeMode,
        now_ms: int,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically record confirmation or detect idempotent duplicate / conflict (Invariant 1 & 2)."""
        with self._connect(write=True) as db:
            by_token = db.execute(
                "SELECT * FROM trade_confirmations WHERE callback_token_id=?",
                (confirmation.callback_token_id,),
            ).fetchone()
            if by_token is not None:
                if (
                    by_token["intent_id"] == confirmation.intent_id
                    and by_token["revision"] == confirmation.revision
                    and by_token["plan_sha256"] == confirmation.plan_sha256
                    and by_token["owner_principal"] == confirmation.owner_principal
                    and by_token["account_scope"] == account_scope
                    and by_token["symbol"] == symbol
                    and by_token["action"] == action
                    and by_token["legs_sha256"] == legs_sha256
                ):
                    return ("DUPLICATE", dict(by_token))
                raise TradeExecutionError(
                    "CONFIRMATION_TOKEN_CONFLICT",
                    f"callback_token_id={confirmation.callback_token_id} already bound to another intent/plan",
                )

            by_intent = db.execute(
                "SELECT * FROM trade_confirmations WHERE intent_id=? AND revision=?",
                (confirmation.intent_id, confirmation.revision),
            ).fetchone()
            if by_intent is not None:
                if (
                    by_intent["plan_sha256"] == confirmation.plan_sha256
                    and by_intent["owner_principal"] == confirmation.owner_principal
                    and by_intent["account_scope"] == account_scope
                    and by_intent["symbol"] == symbol
                    and by_intent["action"] == action
                    and by_intent["legs_sha256"] == legs_sha256
                ):
                    return ("DUPLICATE", dict(by_intent))
                raise TradeExecutionError(
                    "CONFIRMATION_BINDING_MISMATCH",
                    f"intent {confirmation.intent_id}:{confirmation.revision} already confirmed with different binding",
                )

            by_id = db.execute(
                "SELECT * FROM trade_confirmations WHERE confirmation_id=?",
                (confirmation.confirmation_id,),
            ).fetchone()
            if by_id is not None:
                raise TradeExecutionError("CONFIRMATION_ID_CONFLICT", confirmation.confirmation_id)

            intent_row = db.execute(
                "SELECT state FROM trade_intents WHERE intent_id=? AND revision=?",
                (confirmation.intent_id, confirmation.revision),
            ).fetchone()
            if intent_row is None:
                raise TradeExecutionError("TRADE_INTENT_NOT_FOUND", f"{confirmation.intent_id}:{confirmation.revision}")
            prev_state = intent_row["state"]
            if prev_state != TradeOrderState.PREVIEWED.value:
                raise TradeExecutionError(
                    "TRADE_INTENT_NOT_PREVIEWED",
                    f"expected PREVIEWED, got {prev_state}",
                )

            db.execute(
                """INSERT INTO trade_confirmations (
                    confirmation_id, callback_token_id, intent_id, revision, plan_sha256,
                    owner_principal, confirmed_at_ms, account_scope, symbol, action,
                    legs_sha256, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    confirmation.confirmation_id,
                    confirmation.callback_token_id,
                    confirmation.intent_id,
                    confirmation.revision,
                    confirmation.plan_sha256,
                    confirmation.owner_principal,
                    confirmation.confirmed_at_ms,
                    account_scope,
                    symbol,
                    action,
                    legs_sha256,
                    encode(confirmation.to_dict()),
                ),
            )
            db.execute(
                "UPDATE trade_intents SET state=?, mode=?, updated_at_ms=? WHERE intent_id=? AND revision=?",
                (TradeOrderState.CONFIRMED.value, mode.value, now_ms, confirmation.intent_id, confirmation.revision),
            )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    confirmation.intent_id,
                    confirmation.revision,
                    None,
                    prev_state,
                    TradeOrderState.CONFIRMED.value,
                    "OWNER_CONFIRMED",
                    encode(
                        {
                            "confirmation_id": confirmation.confirmation_id,
                            "callback_token_id": confirmation.callback_token_id,
                            "plan_sha256": confirmation.plan_sha256,
                        }
                    ),
                    now_ms,
                ),
            )
            return ("CREATED", None)

    def get_confirmation(self, intent_id: str, revision: int) -> dict[str, Any] | None:
        with self._connect(write=False) as db:
            row = db.execute(
                "SELECT * FROM trade_confirmations WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            return dict(row) if row is not None else None

    def persist_leg_submitting(
        self,
        *,
        intent_id: str,
        revision: int,
        leg_index: int,
        role: str,
        client_order_id: str,
        symbol: str,
        side: str,
        position_side: str,
        order_type: str,
        requested_qty: str,
        price: str | None,
        stop_price: str | None,
        reduce_only: bool,
        time_in_force: str | None,
        is_algo: bool,
        target_order_id: str | None,
        target_client_order_id: str | None = None,
        mode: TradeMode,
        now_ms: int,
    ) -> tuple[bool, dict[str, Any]]:
        """Persist (intent_id, revision, client_order_id, state='SUBMITTING') BEFORE calling transport.

        Returns (created_new, leg_row_dict). If the leg already exists, returns (False, existing_row)
        so callers never blindly resubmit an already persisted leg.
        """
        with self._connect(write=True) as db:
            existing = db.execute(
                "SELECT * FROM trade_order_legs WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            if existing is not None:
                return (False, dict(existing))

            db.execute(
                """INSERT INTO trade_order_legs (
                    client_order_id, intent_id, revision, leg_index, role, symbol, side,
                    position_side, order_type, requested_qty, price, stop_price, reduce_only,
                    time_in_force, is_algo, target_order_id, target_client_order_id, state,
                    exchange_order_id, executed_qty, avg_price, error_code, ambiguous, mode,
                    updated_at_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    client_order_id,
                    intent_id,
                    revision,
                    leg_index,
                    role,
                    symbol,
                    side,
                    position_side,
                    order_type,
                    requested_qty,
                    price,
                    stop_price,
                    1 if reduce_only else 0,
                    time_in_force,
                    1 if is_algo else 0,
                    target_order_id,
                    target_client_order_id,
                    TradeOrderState.SUBMITTING.value,
                    None,
                    "0",
                    None,
                    None,
                    0,
                    mode.value,
                    now_ms,
                ),
            )
            intent_row = db.execute(
                "SELECT state FROM trade_intents WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            prev_intent_state = intent_row["state"] if intent_row is not None else None
            if prev_intent_state == TradeOrderState.CONFIRMED.value:
                db.execute(
                    "UPDATE trade_intents SET state=?, updated_at_ms=? WHERE intent_id=? AND revision=?",
                    (TradeOrderState.SUBMITTING.value, now_ms, intent_id, revision),
                )
                db.execute(
                    """INSERT INTO trade_state_transitions (
                        intent_id, revision, client_order_id, from_state, to_state,
                        reason, detail_json, recorded_at_ms
                    ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        intent_id,
                        revision,
                        None,
                        prev_intent_state,
                        TradeOrderState.SUBMITTING.value,
                        "INTENT_SUBMITTING",
                        encode({"first_client_order_id": client_order_id}),
                        now_ms,
                    ),
                )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    intent_id,
                    revision,
                    client_order_id,
                    None,
                    TradeOrderState.SUBMITTING.value,
                    "LEG_SUBMITTING_PERSISTED",
                    encode({"leg_index": leg_index, "role": role, "requested_qty": requested_qty}),
                    now_ms,
                ),
            )
            created = db.execute(
                "SELECT * FROM trade_order_legs WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            assert created is not None
            return (True, dict(created))

    def update_leg_state(
        self,
        *,
        client_order_id: str,
        state: TradeOrderState,
        exchange_order_id: str | None = None,
        executed_qty: str | None = None,
        avg_price: str | None = None,
        error_code: str | None = None,
        ambiguous: bool = False,
        reason: str,
        detail: dict[str, Any] | None = None,
        now_ms: int,
    ) -> dict[str, Any]:
        with self._connect(write=True) as db:
            row = db.execute(
                "SELECT * FROM trade_order_legs WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            if row is None:
                raise TradeExecutionError("TRADE_LEG_NOT_FOUND", client_order_id)

            prev_state = TradeOrderState(row["state"])
            if not is_valid_state_transition(prev_state, state):
                raise TradeExecutionError(
                    "TRADE_INVALID_STATE_TRANSITION",
                    f"leg {client_order_id} {prev_state.value}->{state.value}",
                )

            new_exch_id = exchange_order_id if exchange_order_id is not None else row["exchange_order_id"]
            new_exec_qty = executed_qty if executed_qty is not None else row["executed_qty"]
            new_avg_price = avg_price if avg_price is not None else row["avg_price"]
            new_error_code = error_code if error_code is not None else row["error_code"]

            db.execute(
                """UPDATE trade_order_legs
                   SET state=?, exchange_order_id=?, executed_qty=?, avg_price=?,
                       error_code=?, ambiguous=?, updated_at_ms=?
                   WHERE client_order_id=?""",
                (
                    state.value,
                    new_exch_id,
                    new_exec_qty,
                    new_avg_price,
                    new_error_code,
                    1 if ambiguous else 0,
                    now_ms,
                    client_order_id,
                ),
            )
            db.execute(
                """INSERT INTO trade_state_transitions (
                    intent_id, revision, client_order_id, from_state, to_state,
                    reason, detail_json, recorded_at_ms
                ) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    row["intent_id"],
                    row["revision"],
                    client_order_id,
                    row["state"],
                    state.value,
                    reason,
                    encode(detail or {"exchange_order_id": new_exch_id, "executed_qty": new_exec_qty}),
                    now_ms,
                ),
            )
            updated = db.execute(
                "SELECT * FROM trade_order_legs WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            assert updated is not None
            return dict(updated)

    def get_leg(self, client_order_id: str) -> dict[str, Any] | None:
        with self._connect(write=False) as db:
            row = db.execute(
                "SELECT * FROM trade_order_legs WHERE client_order_id=?",
                (client_order_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_legs_for_intent(self, intent_id: str, revision: int) -> list[dict[str, Any]]:
        with self._connect(write=False) as db:
            rows = db.execute(
                "SELECT * FROM trade_order_legs WHERE intent_id=? AND revision=? ORDER BY leg_index ASC",
                (intent_id, revision),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_unresolved_legs(
        self,
        *,
        states: tuple[TradeOrderState, ...] = (TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN),
    ) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in states)
        with self._connect(write=False) as db:
            rows = db.execute(
                f"SELECT * FROM trade_order_legs WHERE state IN ({placeholders}) ORDER BY updated_at_ms ASC, leg_index ASC",
                tuple(s.value for s in states),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_execution_result(self, result: ExecutionResultV1, *, now_ms: int) -> None:
        result_json = encode(result.to_dict())
        with self._connect(write=True) as db:
            db.execute(
                """INSERT INTO trade_execution_results (intent_id, revision, result_json, updated_at_ms)
                   VALUES (?,?,?,?)
                   ON CONFLICT(intent_id, revision) DO UPDATE SET
                       result_json=excluded.result_json,
                       updated_at_ms=excluded.updated_at_ms""",
                (result.intent_id, result.revision, result_json, now_ms),
            )

    def get_execution_result(self, intent_id: str, revision: int) -> ExecutionResultV1 | None:
        with self._connect(write=False) as db:
            row = db.execute(
                "SELECT result_json FROM trade_execution_results WHERE intent_id=? AND revision=?",
                (intent_id, revision),
            ).fetchone()
            if row is None:
                return None
            return ExecutionResultV1.from_dict(_strict_loads(row["result_json"]))

    def list_transitions(self, intent_id: str, revision: int) -> list[dict[str, Any]]:
        with self._connect(write=False) as db:
            rows = db.execute(
                "SELECT * FROM trade_state_transitions WHERE intent_id=? AND revision=? ORDER BY seq ASC",
                (intent_id, revision),
            ).fetchall()
            return [dict(r) for r in rows]
