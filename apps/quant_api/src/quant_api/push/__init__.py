"""INFRA-2.0 UnifiedPush / ntfy push notification subsystem."""

from .escalation import (
    ESCALATION_STATUS_RECONCILED,
    ESCALATION_STATUS_REQUIRED,
    UNATTENDED_FALLBACK_POLICY,
    FileEscalationSink,
    StderrEscalationSink,
    escalation_summary,
    evaluate_missed_receipts,
    reconcile_on_relaunch,
)
from .notifier import Notification, OfflineNoopPushAdapter, PushAdapter, PushNotifier, Severity
from .ntfy import (
    NtfyPushAdapter,
    add_ntfy_cli_args,
    build_push_adapter,
    ntfy_config_kwargs_from_args,
    resolve_cli_push_adapter,
)
from .registry import (
    ActivePushEndpoint,
    PushInstallationRegistry,
    endpoint_digest,
    redact_endpoint,
    validate_push_endpoint,
)
from .routes import build_push_router

__all__ = [
    "ESCALATION_STATUS_RECONCILED",
    "ESCALATION_STATUS_REQUIRED",
    "UNATTENDED_FALLBACK_POLICY",
    "ActivePushEndpoint",
    "FileEscalationSink",
    "Notification",
    "NtfyPushAdapter",
    "OfflineNoopPushAdapter",
    "PushAdapter",
    "PushInstallationRegistry",
    "PushNotifier",
    "Severity",
    "StderrEscalationSink",
    "add_ntfy_cli_args",
    "build_push_adapter",
    "build_push_router",
    "endpoint_digest",
    "escalation_summary",
    "evaluate_missed_receipts",
    "ntfy_config_kwargs_from_args",
    "reconcile_on_relaunch",
    "redact_endpoint",
    "resolve_cli_push_adapter",
    "validate_push_endpoint",
]
