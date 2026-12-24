"""Stable digest for cache and evidence bindings."""

import hashlib
import json


def sha256_json(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
