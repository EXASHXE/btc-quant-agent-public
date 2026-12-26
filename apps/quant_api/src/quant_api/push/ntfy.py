"""Authenticated ntfy adapter (HTTPS or local loopback HTTP) with severity-topic and UnifiedPush installation routing."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..config import LOOPBACK_HOSTS, Config
from ..terminal_store import TerminalStore
from .notifier import Notification, OfflineNoopPushAdapter, PushAdapter, Severity, opaque
from .registry import ActivePushEndpoint, PushInstallationRegistry, validate_push_endpoint

if TYPE_CHECKING:
    import httpx


def _origin_key(url: str) -> tuple[str, str, int]:
    u = urlsplit(url)
    default_port = 443 if u.scheme == "https" else 80
    return (u.scheme.lower(), (u.hostname or "").lower(), u.port or default_port)


class NtfyPushAdapter:
    def __init__(
        self,
        base_url,
        topics,
        token,
        *,
        transport,
        registry: PushInstallationRegistry | None = None,
        store: TerminalStore | None = None,
        endpoint_provider: Callable[[], Sequence[ActivePushEndpoint]] | None = None,
        require_endpoint_ack_when_registered: bool = True,
        allow_cross_origin_endpoint_auth: bool = False,
    ):
        u = urlsplit(base_url)
        is_loopback_http = u.scheme == "http" and (u.hostname or "").lower() in LOOPBACK_HOSTS
        if (
            (u.scheme != "https" and not is_loopback_http)
            or not u.hostname
            or u.username
            or u.password
            or u.query
            or u.fragment
            or u.path not in ("", "/")
        ):
            raise ValueError("PRIVATE_HTTPS_OR_LOOPBACK_ENDPOINT_REQUIRED")
        if set(topics) != set(Severity) or len(set(topics.values())) != len(Severity):
            raise ValueError("INVALID_CHANNEL_MAP")
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ValueError("NTFY_AUTH_REQUIRED")
        self.base_url = base_url.rstrip("/")
        self.topics = {k: opaque(v) for k, v in topics.items()}
        self._token = token
        self._transport = transport
        self._registry = registry or (PushInstallationRegistry(store) if store is not None else None)
        self._endpoint_provider = endpoint_provider
        self._require_endpoint_ack_when_registered = require_endpoint_ack_when_registered
        self._allow_cross_origin_endpoint_auth = allow_cross_origin_endpoint_auth
        self.last_delivery_report: dict[str, Any] | None = None

    def attach_registry(self, registry: PushInstallationRegistry) -> None:
        self._registry = registry

    def _active_endpoints(self) -> list[ActivePushEndpoint]:
        if self._endpoint_provider is not None:
            return list(self._endpoint_provider())
        if self._registry is not None:
            return self._registry.list_active_endpoints()
        return []

    def _priority_for(self, severity: Severity) -> int:
        return {Severity.CRITICAL: 5, Severity.OPPORTUNITY: 4, Severity.INFO: 2}[severity]

    def _send_topic(self, client: httpx.Client, notification: Notification) -> str | None:
        import httpx

        topic = self.topics[notification.severity]
        data = {
            "topic": topic,
            "message": notification.body(),
            "title": str(notification.severity),
            "priority": self._priority_for(notification.severity),
        }
        if notification.episode_id is not None:
            data["click"] = f"quant://opportunity/{notification.episode_id}"
        try:
            reply = client.post(
                self.base_url,
                content=json.dumps(data),
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
            )
            if not 200 <= reply.status_code < 300 or len(reply.content) > 8192:
                return None
            event = reply.json()
            if event.get("event") != "message" or event.get("topic") != topic:
                return None
            return opaque(event["id"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _send_installation_endpoint(
        self,
        client: httpx.Client,
        notification: Notification,
        endpoint: ActivePushEndpoint,
    ) -> str | None:
        import httpx

        try:
            validated_url = validate_push_endpoint(endpoint.endpoint_url)
        except ValueError:
            return None
        expected_topic = urlsplit(validated_url).path.rstrip("/").rsplit("/", 1)[-1]
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": str(notification.severity),
            "Priority": str(self._priority_for(notification.severity)),
        }
        if notification.episode_id is not None:
            headers["Click"] = f"quant://opportunity/{notification.episode_id}"
        if self._allow_cross_origin_endpoint_auth or _origin_key(validated_url) == _origin_key(
            self.base_url
        ):
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            reply = client.post(
                validated_url,
                content=notification.body().encode("utf-8"),
                headers=headers,
            )
            if not 200 <= reply.status_code < 300 or len(reply.content) > 8192:
                return None
            event = reply.json()
            if event.get("event") != "message" or event.get("topic") != expected_topic:
                return None
            return opaque(event["id"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def send(self, notification: Notification):
        import httpx

        active_endpoints = self._active_endpoints()
        endpoint_results: list[dict[str, Any]] = []
        first_endpoint_ack: str | None = None

        try:
            with httpx.Client(
                transport=self._transport, trust_env=False, follow_redirects=False, timeout=5
            ) as client:
                topic_ack = self._send_topic(client, notification)
                for ep in active_endpoints:
                    ep_ack = self._send_installation_endpoint(client, notification, ep)
                    if ep_ack is not None and first_endpoint_ack is None:
                        first_endpoint_ack = ep_ack
                    endpoint_results.append(
                        {
                            "installation_id": ep.installation_id,
                            "endpoint_sha256": ep.endpoint_sha256,
                            "acked": ep_ack is not None,
                            "ack_id": ep_ack,
                        }
                    )
        except (httpx.HTTPError, ValueError, OSError):
            topic_ack = None

        self.last_delivery_report = {
            "dedupe_key": notification.dedupe_key,
            "revision": notification.revision,
            "severity": str(notification.severity),
            "topic_acked": topic_ack is not None,
            "topic_ack_id": topic_ack,
            "installation_count": len(active_endpoints),
            "installation_acked_count": sum(1 for r in endpoint_results if r["acked"]),
            "installations": endpoint_results,
        }

        if active_endpoints:
            if first_endpoint_ack is not None:
                return first_endpoint_ack
            if self._require_endpoint_ack_when_registered:
                return None
        return topic_ack


def add_ntfy_cli_args(parser: argparse.ArgumentParser) -> None:
    """Register optional private ntfy CLI flags (default remains OfflineNoopPushAdapter)."""
    parser.add_argument("--ntfy-base-url", default=None)
    parser.add_argument("--ntfy-token-env", default="QUANT_NTFY_TOKEN")
    parser.add_argument("--ntfy-topic-critical", default="quant-critical")
    parser.add_argument("--ntfy-topic-opportunity", default="quant-opportunity")
    parser.add_argument("--ntfy-topic-info", default="quant-info")


def ntfy_config_kwargs_from_args(args: argparse.Namespace) -> dict[str, object]:
    """Build Config kwargs from parsed CLI args without reading secrets."""
    if not getattr(args, "ntfy_base_url", None):
        return {}
    return {
        "ntfy_base_url": args.ntfy_base_url,
        "ntfy_topics": (
            ("CRITICAL", args.ntfy_topic_critical),
            ("OPPORTUNITY", args.ntfy_topic_opportunity),
            ("INFO", args.ntfy_topic_info),
        ),
    }


def build_push_adapter(
    config: Config,
    *,
    ntfy_token: str | None = None,
    transport=None,
    allow_default_transport: bool = False,
    store: TerminalStore | None = None,
    registry: PushInstallationRegistry | None = None,
) -> PushAdapter:
    """Build explicit offline-safe push adapter from Config; default remains OfflineNoop."""
    if not config.ntfy_base_url:
        return OfflineNoopPushAdapter()
    if not ntfy_token:
        raise ValueError("NTFY_EXPLICIT_TOKEN_AND_TRANSPORT_REQUIRED")
    if transport is None:
        if not allow_default_transport:
            raise ValueError("NTFY_EXPLICIT_TOKEN_AND_TRANSPORT_REQUIRED")
        import httpx

        transport = httpx.HTTPTransport()
    topics = {Severity(k): v for k, v in config.ntfy_topics}
    return NtfyPushAdapter(
        config.ntfy_base_url,
        topics,
        ntfy_token,
        transport=transport,
        store=store,
        registry=registry,
    )


def resolve_cli_push_adapter(
    config: Config,
    *,
    token_env: str = "QUANT_NTFY_TOKEN",
    environ: Mapping[str, str] | None = None,
    transport=None,
    store: TerminalStore | None = None,
    registry: PushInstallationRegistry | None = None,
) -> PushAdapter:
    """Resolve runtime push adapter from Config + env var token (never via CLI argv secret)."""
    if not config.ntfy_base_url:
        return OfflineNoopPushAdapter()
    env = os.environ if environ is None else environ
    token = env.get(token_env)
    if not token:
        raise ValueError(f"NTFY_TOKEN_ENV_MISSING:{token_env}")
    return build_push_adapter(
        config,
        ntfy_token=token,
        transport=transport,
        allow_default_transport=(transport is None),
        store=store,
        registry=registry,
    )
