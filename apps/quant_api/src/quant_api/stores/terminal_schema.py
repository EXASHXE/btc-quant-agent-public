"""SQLite schema constants and DDL for terminal/terminal_app.sqlite."""

from __future__ import annotations

APP_ID = 0x51544150
STATES = ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION")
SCOPES = frozenset(("public_read", "private_read", "ai_advisory", "sim_command"))
MAX_EXPIRES_MS = (1 << 62) - 1  # Persistent non-expiring personal token sentinel
_UNSET = object()
BURNIN_TELEMETRY_TABLE = "pilot1_burnin_telemetry"
BURNIN_LIVE_SLOTS_TABLE = "pilot1_live_slots"
BURNIN_NOTIFICATION_OUTBOX_TABLE = "pilot1_notification_outbox"
OUTBOX_STATUSES = frozenset(("PENDING", "DELIVERED", "ATTEMPTED", "EXPIRED", "DEDUPLICATED"))

DDL = (
    "CREATE TABLE IF NOT EXISTS devices (device_id TEXT PRIMARY KEY, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))",
    """CREATE TABLE IF NOT EXISTS tokens (token_hash TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(device_id),
       scopes TEXT NOT NULL, expires_ms INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))""",
    """CREATE TABLE IF NOT EXISTS notifications (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, expiry_ms INTEGER NOT NULL,
       severity TEXT NOT NULL CHECK(severity IN ('CRITICAL','OPPORTUNITY','INFO')), PRIMARY KEY(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS receipts (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','DEVICE_RECEIPT','HUMAN_ACTION')),
       observed_ms INTEGER NOT NULL, evidence_id TEXT, PRIMARY KEY(dedupe_key,revision,state),
       FOREIGN KEY(dedupe_key,revision) REFERENCES notifications(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS notification_retries (
       dedupe_key TEXT NOT NULL,
       revision INTEGER NOT NULL,
       attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts >= 1),
       last_attempt_ms INTEGER NOT NULL,
       PRIMARY KEY(dedupe_key,revision),
       FOREIGN KEY(dedupe_key,revision) REFERENCES notifications(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS ai_episode_context (
       episode_id TEXT NOT NULL,
       revision INTEGER NOT NULL CHECK(revision >= 1),
       symbol TEXT,
       context_json TEXT NOT NULL,
       updated_ms INTEGER NOT NULL,
       expires_ms INTEGER NOT NULL,
       PRIMARY KEY(episode_id,revision))""",
    """CREATE TABLE IF NOT EXISTS ai_personal_memory (
       memory_id TEXT PRIMARY KEY,
       category TEXT NOT NULL,
       symbol TEXT,
       tags_json TEXT NOT NULL,
       lesson TEXT NOT NULL,
       error_pattern TEXT NOT NULL,
       linked_episode_id TEXT,
       linked_journal_id TEXT,
       origin TEXT NOT NULL CHECK(origin IN ('OWNER_APPROVED','REVIEW_CORRECTED')),
       approved_by_owner INTEGER NOT NULL CHECK(approved_by_owner = 1),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL,
       expires_ms INTEGER,
       revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)),
       search_text TEXT NOT NULL,
       search_tags TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ai_runs (
       run_id TEXT PRIMARY KEY,
       created_ms INTEGER NOT NULL,
       prompt_sha256 TEXT NOT NULL,
       provider TEXT NOT NULL,
       model TEXT NOT NULL,
       status TEXT NOT NULL,
       tool_rounds INTEGER NOT NULL CHECK(tool_rounds >= 0),
       tool_calls INTEGER NOT NULL CHECK(tool_calls >= 0),
       token_usage_source TEXT NOT NULL CHECK(token_usage_source IN ('provider','estimated','unknown')),
       prompt_tokens INTEGER,
       completion_tokens INTEGER,
       total_tokens INTEGER,
       estimated_cost_usdt TEXT,
       fallback_used INTEGER NOT NULL CHECK(fallback_used IN (0,1)),
       linked_episode_id TEXT,
       symbol TEXT,
       advisory_summary_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS execution_commands (
       idempotency_key TEXT PRIMARY KEY,
       command_id TEXT NOT NULL UNIQUE,
       command_type TEXT NOT NULL,
       schema_version TEXT NOT NULL,
       payload_sha256 TEXT NOT NULL,
       payload_json TEXT NOT NULL,
       submitted_by TEXT NOT NULL,
       submitted_ms INTEGER NOT NULL,
       status TEXT NOT NULL DEFAULT 'PENDING'
         CHECK(status IN ('PENDING','PROCESSED','REJECTED')),
       result_json TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_TELEMETRY_TABLE} (
       runner_id TEXT PRIMARY KEY,
       updated_ms INTEGER NOT NULL,
       last_slot_ms INTEGER,
       latest_venue_slot_ms INTEGER,
       cursor_lag_slots INTEGER,
       venue_clock_offset_ms INTEGER,
       venue_bracket_width_ms INTEGER,
       consecutive_errors INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_errors >= 0),
       degraded_reason TEXT,
       last_slot_mode TEXT CHECK(last_slot_mode IS NULL OR last_slot_mode IN ('LIVE','BACKFILL')),
       live_slot_count INTEGER NOT NULL DEFAULT 0 CHECK(live_slot_count >= 0),
       backfill_slot_count INTEGER NOT NULL DEFAULT 0 CHECK(backfill_slot_count >= 0),
       last_live_slot_ms INTEGER,
       last_backfill_slot_ms INTEGER,
       last_live_completed_ms INTEGER,
       last_live_latency_ms INTEGER,
       catchup_mode TEXT,
       max_catchup_slots INTEGER)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_LIVE_SLOTS_TABLE} (
       slot_ms INTEGER PRIMARY KEY,
       expiry_ms INTEGER NOT NULL,
       status TEXT NOT NULL DEFAULT 'INFLIGHT' CHECK(status IN ('INFLIGHT','RECONCILED')),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_NOTIFICATION_OUTBOX_TABLE} (
       dedupe_key TEXT NOT NULL,
       revision INTEGER NOT NULL CHECK(revision >= 1),
       slot_ms INTEGER NOT NULL,
       expiry_ms INTEGER NOT NULL,
       episode_id TEXT NOT NULL,
       symbol TEXT NOT NULL,
       direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT')),
       status TEXT NOT NULL DEFAULT 'PENDING'
         CHECK(status IN ('PENDING','DELIVERED','ATTEMPTED','EXPIRED','DEDUPLICATED')),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL,
       last_result TEXT,
       PRIMARY KEY(dedupe_key,revision))""",
)
