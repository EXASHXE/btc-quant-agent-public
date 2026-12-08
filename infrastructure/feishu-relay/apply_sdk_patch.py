#!/usr/bin/env python3
"""Apply the isolated Lark SDK CARD-frame dispatch fix to the sandbox venv only."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from pathlib import Path

EXPECTED_VERSION = "1.7.5"
OLD = """            if message_type == MessageType.EVENT:
                result = self._event_handler._do_without_validation(pl)
            elif message_type == MessageType.CARD:
                return
            else:
                return
"""
NEW = """            if message_type in (MessageType.EVENT, MessageType.CARD):
                result = self._event_handler._do_without_validation(pl)
            else:
                return
"""


def main() -> int:
    try:
        sdk = importlib.import_module("lark_oapi")
        client_module = importlib.import_module("lark_oapi.ws.client")
        version = sdk.VERSION
        path = Path(client_module.__file__).resolve()
        if version != EXPECTED_VERSION or "site-packages" not in str(path):
            raise RuntimeError("SDK_VERSION_OR_SCOPE_MISMATCH")
        source = path.read_text(encoding="utf-8")
        before = hashlib.sha256(source.encode()).hexdigest()
        if NEW in source:
            state = "ALREADY_PATCHED"
        elif source.count(OLD) == 1:
            path.write_text(source.replace(OLD, NEW), encoding="utf-8")
            state = "PATCHED"
        else:
            raise RuntimeError("SDK_SOURCE_SHAPE_MISMATCH")
        after_source = path.read_text(encoding="utf-8")
        if after_source.count(NEW) != 1 or "elif message_type == MessageType.CARD" in after_source:
            raise RuntimeError("SDK_PATCH_VERIFY_FAILED")
        after = hashlib.sha256(after_source.encode()).hexdigest()
        receipt = {
            "sdk": "lark-oapi",
            "version": version,
            "scope": str(path),
            "state": state,
            "before_sha256": before,
            "after_sha256": after,
            "patch": "CARD frames use the same event dispatcher/response path as EVENT frames",
        }
        print(json.dumps(receipt, sort_keys=True))
        return 0
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError) as exc:
        print(type(exc).__name__ + ":" + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
