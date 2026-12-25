"""SQLite DDL fixtures for legacy-schema stores still read by Infra 2.0 API readers.

Archived source package `quant_agent_bridge` lives at tag `archive/infra-1.0-v13-final`.
"""

from __future__ import annotations

INCIDENTS_SCHEMA_V1: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS guardian_incidents (
        incident_id TEXT PRIMARY KEY,
        fingerprint TEXT NOT NULL,
        episode_seq INTEGER NOT NULL CHECK(episode_seq >= 1),
        account_scope_digest TEXT NOT NULL,
        symbol TEXT NOT NULL,
        position_side TEXT NOT NULL CHECK(position_side IN ('BOTH','LONG','SHORT','NONE')),
        direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT','NONE')),
        alert_type TEXT NOT NULL,
        source_position_key TEXT NOT NULL,
        is_off_universe INTEGER NOT NULL CHECK(is_off_universe IN (0, 1)),
        first_seen_ms INTEGER NOT NULL CHECK(first_seen_ms > 0),
        last_seen_ms INTEGER NOT NULL CHECK(last_seen_ms >= first_seen_ms),
        occurrence_count INTEGER NOT NULL CHECK(occurrence_count >= 1),
        current_severity TEXT NOT NULL CHECK(current_severity IN ('WARNING','HIGH','CRITICAL')),
        max_severity TEXT NOT NULL CHECK(max_severity IN ('WARNING','HIGH','CRITICAL')),
        state TEXT NOT NULL CHECK(state IN ('ACTIVE','OBSERVATION_GAP','RECOVERED','REOPENED')),
        last_notified_ms INTEGER,
        next_reminder_ms INTEGER,
        reminder_count INTEGER NOT NULL DEFAULT 0 CHECK(reminder_count >= 0),
        recovered_ms INTEGER,
        reopened_ms INTEGER,
        evidence_freshness TEXT NOT NULL,
        last_protection_status TEXT NOT NULL,
        last_distance_to_stop_pct TEXT,
        last_distance_to_liquidation_pct TEXT,
        last_alert_id TEXT NOT NULL,
        reopened_from_incident_id TEXT,
        UNIQUE(fingerprint, episode_seq)
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS guardian_incidents_fp_seq ON guardian_incidents(fingerprint, episode_seq DESC)",
    "CREATE INDEX IF NOT EXISTS guardian_incidents_state ON guardian_incidents(state, last_seen_ms DESC)",
    """CREATE TABLE IF NOT EXISTS guardian_incident_notifications (
        seq INTEGER PRIMARY KEY,
        notification_key TEXT NOT NULL,
        incident_id TEXT NOT NULL REFERENCES guardian_incidents(incident_id),
        trigger_reason TEXT NOT NULL CHECK(trigger_reason IN (
            'INITIAL_CRITICAL','ESCALATION','MATERIAL_WORSENING','REMINDER','RECOVERY','REOPENED'
        )),
        delivery_label TEXT NOT NULL CHECK(delivery_label = 'DETERMINISTIC_ALERT_NO_LLM'),
        bypass_llm INTEGER NOT NULL CHECK(bypass_llm = 1),
        state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','FAILED','UNKNOWN_DELIVERY')),
        time_ms INTEGER NOT NULL CHECK(time_ms > 0),
        message_id TEXT,
        UNIQUE(notification_key, state),
        CHECK ((state = 'PROVIDER_ACK') = (message_id IS NOT NULL))
    )""",
    "CREATE INDEX IF NOT EXISTS guardian_notifications_incident ON guardian_incident_notifications(incident_id, seq DESC)",
)

WATCH_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS watchlist (
        episode_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, source_card_id TEXT NOT NULL,
        assessment_id TEXT, state TEXT NOT NULL CHECK(state IN ('WATCH','SKIP','INTENDED_ACTION')),
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL, note TEXT NOT NULL,
        created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS watchlist_history (
        sequence INTEGER PRIMARY KEY, episode_id TEXT NOT NULL REFERENCES watchlist(episode_id),
        entry TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS watchlist_history_episode ON watchlist_history(episode_id, sequence)",
    """CREATE TABLE IF NOT EXISTS watchlist_requests (
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(actor_principal, idempotency_key)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS opportunity_details (
        source_card_id TEXT PRIMARY KEY, assessment TEXT, advisory TEXT,
        advisory_public INTEGER NOT NULL CHECK(advisory_public IN (0,1))
    ) WITHOUT ROWID""",
)

QMTJ_APP_ID: int = 0x514D544A
META_TABLE_DDL: str = (
    "CREATE TABLE journal_meta (\n"
    "    schema_id TEXT NOT NULL CHECK(schema_id = 'S8_MANUAL_TRADE_JOURNAL_V1'),\n"
    "    created_wall_ms INTEGER NOT NULL CHECK(created_wall_ms > 0)\n"
    ")"
)
EVENTS_TABLE_DDL: str = (
    "CREATE TABLE trade_events (\n"
    "    seq INTEGER PRIMARY KEY,\n"
    "    event_id TEXT NOT NULL UNIQUE,\n"
    "    trade_id TEXT NOT NULL,\n"
    "    event_kind TEXT NOT NULL CHECK(event_kind IN (\n"
    "        'TRADE_OPEN','TRADE_ADD','TRADE_PARTIAL_CLOSE',\n"
    "        'TRADE_CLOSE','TRADE_NOTE','TRADE_AMEND','TRADE_VOID'\n"
    "    )),\n"
    "    symbol TEXT NOT NULL,\n"
    "    linked_card_id TEXT,\n"
    "    linked_episode_id TEXT,\n"
    "    linked_card_evidence TEXT NOT NULL CHECK(linked_card_evidence IN ('GENUINE','SYNTHETIC','UNLINKED')),\n"
    "    linkage_type TEXT NOT NULL CHECK(linkage_type IN (\n"
    "        'PRIMARY_SIGNAL_ALIGNED','CONTEXT_ONLY','COUNTER_SIGNAL',\n"
    "        'NO_CARD_DISCRETIONARY','POST_HOC_TAGGED'\n"
    "    )),\n"
    "    reported_venue_ms INTEGER NOT NULL CHECK(reported_venue_ms > 0),\n"
    "    recorded_wall_ms INTEGER NOT NULL CHECK(recorded_wall_ms > 0),\n"
    "    payload TEXT NOT NULL,\n"
    "    payload_sha TEXT NOT NULL,\n"
    "    prior_sha TEXT,\n"
    "    chain_sha TEXT NOT NULL,\n"
    "    CHECK(\n"
    "        (linked_card_id IS NULL AND linked_card_evidence = 'UNLINKED' AND linkage_type = 'NO_CARD_DISCRETIONARY')\n"
    "        OR (linked_card_id IS NOT NULL AND linked_card_evidence IN ('GENUINE','SYNTHETIC') AND linkage_type != 'NO_CARD_DISCRETIONARY')\n"
    "    )\n"
    ")"
)
