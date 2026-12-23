"""Offline strategy research. Public controller verbs are loaded lazily for Step 4 compatibility."""

from importlib import import_module

__all__ = [
    "batch",
    "cancel",
    "catalog",
    "compare",
    "replay",
    "resume",
    "run_strategy",
    "status",
    "submit",
]


def __getattr__(name):
    if name in __all__:
        return getattr(import_module(".api", __name__), name)
    raise AttributeError(name)
