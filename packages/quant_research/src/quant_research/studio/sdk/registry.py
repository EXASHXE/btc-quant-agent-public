"""Declarative strategy registry and plugin discovery for Studio SDK."""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class StrategyRegistration:
    """Declarative metadata and policy builder for a registered Studio strategy."""

    name: str
    builder: Callable[..., dict[str, Any]]
    family: str
    needs_24_context: bool = False
    extended_panel: bool = False
    swarm_panel: bool = False
    pass_raw_params: bool = False
    normalize_params: Callable[..., dict[str, Any]] | None = None


class StrategyRegistry:
    """Insertion-ordered, fail-closed registry mapping strategy names to registrations."""

    def __init__(self) -> None:
        self._entries: dict[str, StrategyRegistration] = {}
        self._loaded_plugins: set[str] = set()

    def register(self, reg: StrategyRegistration) -> None:
        """Register one strategy; fail closed on invalid or duplicate names."""
        if not isinstance(reg.name, str) or not reg.name.strip():
            raise ValueError(f"strategy name must be a non-empty string, got {reg.name!r}")
        if not callable(reg.builder):
            raise TypeError(f"strategy builder for {reg.name!r} must be callable")
        if reg.name in self._entries:
            raise ValueError(f"duplicate strategy registration: {reg.name!r}")
        self._entries[reg.name] = reg

    def register_many(self, regs: Iterable[StrategyRegistration]) -> None:
        """Register multiple strategies in order, failing closed on any duplicate."""
        for reg in regs:
            self.register(reg)

    def get(self, name: str) -> StrategyRegistration:
        """Return registration for name or raise KeyError if absent."""
        return self._entries[name]

    def contains(self, name: str) -> bool:
        """Return True iff name is registered."""
        return name in self._entries

    def names(self) -> tuple[str, ...]:
        """Return registered strategy names in deterministic registration order."""
        return tuple(self._entries.keys())

    def market_flags(self, name: str) -> tuple[bool, bool, bool, bool]:
        """Return (is_registered, needs_24_context, extended_panel, swarm_panel)."""
        reg = self._entries.get(name)
        if reg is None:
            return (False, False, False, False)
        return (True, reg.needs_24_context, reg.extended_panel, reg.swarm_panel)

    def discover_plugins(
        self,
        package_name: str | None = None,
        *,
        path: Path | str | None = None,
    ) -> list[str]:
        """Discover and load plugin modules exposing ``register(registry)``.

        Supports either an importable package name (via ``pkgutil.iter_modules``)
        or a filesystem directory ``path`` (for isolated plugin testing).
        Already-loaded module keys are skipped so repeated calls are idempotent.
        """
        loaded: list[str] = []
        if path is not None:
            plugin_dir = Path(path)
            if not plugin_dir.is_dir():
                return loaded
            for py_file in sorted(plugin_dir.glob("*.py")):
                if py_file.name.startswith("_"):
                    continue
                mod_key = f"file:{py_file.resolve()}"
                if mod_key in self._loaded_plugins:
                    continue
                spec = importlib.util.spec_from_file_location(
                    f"_studio_plugin_{py_file.stem}", py_file
                )
                if spec is None or spec.loader is None:
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                reg_fn = getattr(mod, "register", None)
                if callable(reg_fn):
                    reg_fn(self)
                self._loaded_plugins.add(mod_key)
                loaded.append(py_file.stem)
            return loaded

        if package_name is None:
            return loaded
        pkg = importlib.import_module(package_name)
        pkg_paths = getattr(pkg, "__path__", None)
        if pkg_paths is None:
            return loaded
        for mod_info in sorted(pkgutil.iter_modules(pkg_paths), key=lambda m: m.name):
            if mod_info.name.startswith("_"):
                continue
            full_name = f"{package_name}.{mod_info.name}"
            if full_name in self._loaded_plugins:
                continue
            mod = importlib.import_module(full_name)
            reg_fn = getattr(mod, "register", None)
            if callable(reg_fn):
                reg_fn(self)
            self._loaded_plugins.add(full_name)
            loaded.append(full_name)
        return loaded


__all__ = ["StrategyRegistration", "StrategyRegistry"]
