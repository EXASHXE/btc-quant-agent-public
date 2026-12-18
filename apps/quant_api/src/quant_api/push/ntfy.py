"""Authenticated ntfy adapter (HTTPS or local loopback HTTP) with explicit injected transport."""

import json
from urllib.parse import urlsplit

import httpx

from ..config import LOOPBACK_HOSTS
from .notifier import Notification, Severity, opaque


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
