"""Authenticated ntfy adapter (HTTPS or local loopback HTTP) with explicit injected or CLI transport."""

import argparse
import json
import os
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx

from ..config import LOOPBACK_HOSTS, Config
from .notifier import Notification, OfflineNoopPushAdapter, PushAdapter, Severity, opaque


class NtfyPushAdapter:
    def __init__(self, base_url, topics, token, *, transport):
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

    def send(self, notification: Notification):
        topic = self.topics[notification.severity]
        data = {
            "topic": topic,
            "message": notification.body(),
            "title": str(notification.severity),
            "priority": {Severity.CRITICAL: 5, Severity.OPPORTUNITY: 4, Severity.INFO: 2}[
                notification.severity
            ],
        }
        if notification.episode_id is not None:
            data["click"] = f"quant://opportunity/{notification.episode_id}"
        try:
            with httpx.Client(
                transport=self._transport, trust_env=False, follow_redirects=False, timeout=5
            ) as client:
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
) -> PushAdapter:
    """Build explicit offline-safe push adapter from Config; default remains OfflineNoop."""
    if not config.ntfy_base_url:
        return OfflineNoopPushAdapter()
    if not ntfy_token:
        raise ValueError("NTFY_EXPLICIT_TOKEN_AND_TRANSPORT_REQUIRED")
    if transport is None:
        if not allow_default_transport:
            raise ValueError("NTFY_EXPLICIT_TOKEN_AND_TRANSPORT_REQUIRED")
        transport = httpx.HTTPTransport()
    topics = {Severity(k): v for k, v in config.ntfy_topics}
    return NtfyPushAdapter(config.ntfy_base_url, topics, ntfy_token, transport=transport)


def resolve_cli_push_adapter(
    config: Config,
    *,
    token_env: str = "QUANT_NTFY_TOKEN",
    environ: Mapping[str, str] | None = None,
    transport=None,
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
    )
