"""Pure-stdlib declarative active-strategy registry loader and validator."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..portfolio_v2 import CandidateManifestV2
from ..strategy_contracts import require_contract
from ..strategy_v2 import parse_strict_decimal
from .models import (
    ACTIVE_MANIFESTS_SCHEMA,
    DEFAULT_SHADOW_CAPITAL_TIERS,
    LoadedPortfolioPlugin,
    ManifestLoadError,
    ManifestRegistry,
)
from .policy import assert_full_manifest_equality, resolve_relative_path


def validate_registry_instance(
    registry: ManifestRegistry,
    *,
    assert_not_hold: Callable[[str], None],
) -> ManifestRegistry:
    seen_shadow_ids: set[str] = set()
    for item in registry.shadow:
        assert_not_hold(item.strategy_id)
        assert_full_manifest_equality(item.manifest, item.plugin.manifest_v2)
        if item.strategy_id in seen_shadow_ids:
            raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", item.strategy_id)
        seen_shadow_ids.add(item.strategy_id)
    if registry.primary is not None:
        assert_not_hold(registry.primary.strategy_id)
        assert_full_manifest_equality(
            registry.primary.manifest, registry.primary.plugin.manifest_v2
        )
        for item in registry.shadow:
            if item.strategy_id == registry.primary.strategy_id and (
                item.spec_sha256 != registry.primary.spec_sha256
                or item.artifact_sha256 != registry.primary.artifact_sha256
            ):
                raise ManifestLoadError(
                    "DUPLICATE_REGISTRY_STRATEGY_ID",
                    f"Conflicting definitions for {item.strategy_id}",
                )
    return registry


def load_registry_from_config(
    loader: Any,
    config_source: Path | str | Mapping[str, Any],
    *,
    assert_not_hold: Callable[[str], None],
) -> ManifestRegistry:
    """Parse and verify a declarative active-strategy registry config."""
    config_path: Path | None = None
    base_dir: Path | None = None
    if isinstance(config_source, Mapping):
        raw = dict(config_source)
    elif isinstance(config_source, (Path, str)):
        if isinstance(config_source, str) and config_source.strip().startswith("{"):
            raw = json.loads(config_source)
        else:
            config_path = Path(config_source).resolve()
            if not config_path.is_file():
                raise ManifestLoadError("MANIFEST_CONFIG_NOT_FOUND", str(config_path))
            base_dir = config_path.parent
            raw = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        raise ManifestLoadError("UNSUPPORTED_MANIFEST_CONFIG", type(config_source).__name__)

    require_contract(isinstance(raw, Mapping), "INVALID_MANIFEST_CONFIG")
    schema = raw.get("schema_version")
    require_contract(schema == ACTIVE_MANIFESTS_SCHEMA, "INVALID_MANIFEST_CONFIG_SCHEMA")

    if "catalog" in raw:
        from ..plugins.composite import ActiveChildSpec, build_active_plugin
        from .store import ACTIVE_EXPOSURE_MODES, ManifestStore

        if config_path is None or base_dir is None:
            raise ManifestLoadError("MANIFEST_CONFIG_PATH_REQUIRED_FOR_CATALOG")
        store = ManifestStore(base_dir.parent if base_dir.name == "manifests" else base_dir)
        store.manifests_dir = base_dir
        store.config_path = config_path
        store_doc = store.load()
        shadows_cat: list[LoadedPortfolioPlugin] = []
        active_specs: list[ActiveChildSpec] = []
        for cat_entry in store_doc.catalog:
            if cat_entry.qualification != "QUALIFIED":
                continue
            assert_not_hold(cat_entry.strategy_id)
            if cat_entry.mode == "SHADOW":
                assert cat_entry.manifest_path is not None
                m_path = resolve_relative_path(cat_entry.manifest_path, base_dir=base_dir)
                shadows_cat.append(loader.load(m_path, observation_mode="SHADOW_OBSERVATION"))
            elif cat_entry.mode in ACTIVE_EXPOSURE_MODES and cat_entry.allocation > Decimal("0"):
                assert cat_entry.manifest_path is not None
                m_path = resolve_relative_path(cat_entry.manifest_path, base_dir=base_dir)
                loaded_child = loader.load(m_path, observation_mode="SIMULATION")
                if loaded_child.spec_sha256 != cat_entry.spec_sha256:
                    raise ManifestLoadError("REGISTRY_KEY_MISMATCH", cat_entry.strategy_id)
                active_specs.append(
                    ActiveChildSpec(
                        loaded=loaded_child,
                        allocation=cat_entry.allocation,
                        mode=cat_entry.mode,
                    )
                )
        primary_cat = build_active_plugin(active_specs)
        meta_cat = {
            "config_version": store_doc.config_version,
            "active_config_version": store_doc.active_config_version,
            "reload_required": store_doc.reload_required,
            "active_children": tuple(
                {
                    "strategy_id": c.loaded.strategy_id,
                    "allocation": str(c.allocation),
                    "mode": c.mode,
                }
                for c in active_specs
            ),
        }
        return ManifestRegistry(
            primary=primary_cat,
            shadow=tuple(shadows_cat),
            shadow_tiers_usdt=store_doc.shadow_tiers_usdt,
            config_path=config_path,
            metadata=MappingProxyType(meta_cat),
        )

    active_strategy_id: str | None = None
    if "active_strategy_id" in raw:
        raw_active = raw["active_strategy_id"]
        if type(raw_active) is not str or not raw_active.strip():
            raise ManifestLoadError("INVALID_ACTIVE_STRATEGY_ID", repr(raw_active))
        assert_not_hold(raw_active)
        active_strategy_id = raw_active

    def _load_entry(
        entry: Any,
        *,
        mode: str,
        expected_key: str | None = None,
    ) -> LoadedPortfolioPlugin:
        if expected_key is not None:
            assert_not_hold(expected_key)
        if isinstance(entry, LoadedPortfolioPlugin):
            assert_not_hold(entry.strategy_id)
            assert_full_manifest_equality(entry.manifest, entry.plugin.manifest_v2)
            loaded = entry
        elif isinstance(entry, CandidateManifestV2):
            loaded = loader.load(entry, observation_mode=mode)
        elif isinstance(entry, (str, Path)):
            m_path = resolve_relative_path(entry, base_dir=base_dir)
            loaded = loader.load(m_path, observation_mode=mode)
        elif isinstance(entry, Mapping):
            if "schema_version" in entry and "spec_sha256" in entry:
                p_path = entry.get("plugin_path")
                loaded = loader.load(
                    entry,
                    plugin_path=(
                        resolve_relative_path(p_path, base_dir=base_dir)
                        if p_path is not None
                        else None
                    ),
                    observation_mode=mode,
                )
            else:
                declared_sid = entry.get("strategy_id")
                if declared_sid is not None:
                    if type(declared_sid) is not str or not declared_sid.strip():
                        raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(declared_sid))
                    assert_not_hold(declared_sid)
                m_ref = entry.get("manifest_path") or entry.get("manifest")
                require_contract(m_ref is not None, "MISSING_MANIFEST_ENTRY_REF")
                p_ref = entry.get("plugin_path")
                resolved_m = (
                    resolve_relative_path(m_ref, base_dir=base_dir)
                    if isinstance(m_ref, (str, Path))
                    else m_ref
                )
                resolved_p = (
                    resolve_relative_path(p_ref, base_dir=base_dir)
                    if isinstance(p_ref, (str, Path))
                    else None
                )
                entry_mode = str(entry.get("observation_mode") or mode)
                loaded = loader.load(
                    resolved_m, plugin_path=resolved_p, observation_mode=entry_mode
                )
                if declared_sid is not None and declared_sid != loaded.strategy_id:
                    raise ManifestLoadError(
                        "REGISTRY_KEY_MISMATCH",
                        f"entry strategy_id={declared_sid!r} != manifest.strategy_id={loaded.strategy_id!r}",
                    )
        else:
            raise ManifestLoadError("INVALID_MANIFEST_REGISTRY_ENTRY", type(entry).__name__)

        if expected_key is not None and expected_key != loaded.strategy_id:
            raise ManifestLoadError(
                "REGISTRY_KEY_MISMATCH",
                f"registry key={expected_key!r} != manifest.strategy_id={loaded.strategy_id!r}",
            )
        return loaded

    # Optional keyed maps (`manifests` / `strategies`) for declarative multi-strategy registries.
    named_plugins: dict[str, LoadedPortfolioPlugin] = {}
    for map_field in ("manifests", "strategies"):
        raw_map = raw.get(map_field)
        if raw_map is None:
            continue
        require_contract(isinstance(raw_map, Mapping), "INVALID_MANIFEST_REGISTRY_MAP", map_field)
        for map_key, entry in raw_map.items():
            if type(map_key) is not str or not map_key.strip():
                raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(map_key))
            loaded_item = _load_entry(entry, mode="SHADOW_OBSERVATION", expected_key=map_key)
            if loaded_item.strategy_id in named_plugins:
                raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_item.strategy_id)
            named_plugins[loaded_item.strategy_id] = loaded_item

    primary: LoadedPortfolioPlugin | None = None
    if raw.get("primary_manifest") is not None:
        primary = _load_entry(raw["primary_manifest"], mode="SIMULATION")
        if primary.strategy_id in named_plugins:
            existing = named_plugins[primary.strategy_id]
            if (
                existing.spec_sha256 != primary.spec_sha256
                or existing.artifact_sha256 != primary.artifact_sha256
            ):
                raise ManifestLoadError(
                    "DUPLICATE_REGISTRY_STRATEGY_ID",
                    f"primary_manifest conflicts with registry entry for {primary.strategy_id}",
                )

    raw_shadows = raw.get("shadow_manifests")
    shadows: list[LoadedPortfolioPlugin] = []
    seen_shadow_ids: set[str] = set()
    if raw_shadows is not None:
        if isinstance(raw_shadows, Mapping):
            for map_key, item in raw_shadows.items():
                if type(map_key) is not str or not map_key.strip():
                    raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(map_key))
                loaded_sh = _load_entry(item, mode="SHADOW_OBSERVATION", expected_key=map_key)
                if loaded_sh.strategy_id in seen_shadow_ids:
                    raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_sh.strategy_id)
                seen_shadow_ids.add(loaded_sh.strategy_id)
                shadows.append(loaded_sh)
        else:
            require_contract(
                isinstance(raw_shadows, Sequence) and not isinstance(raw_shadows, (str, bytes)),
                "INVALID_SHADOW_MANIFESTS",
            )
            for item in raw_shadows:
                loaded_sh = _load_entry(item, mode="SHADOW_OBSERVATION")
                if loaded_sh.strategy_id in seen_shadow_ids:
                    raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_sh.strategy_id)
                seen_shadow_ids.add(loaded_sh.strategy_id)
                shadows.append(loaded_sh)
    elif named_plugins:
        for item in named_plugins.values():
            seen_shadow_ids.add(item.strategy_id)
            shadows.append(item)
    elif primary is not None:
        # Default: mirror primary in shadow lane automatically so Live vs Shadow parity works out of the box.
        seen_shadow_ids.add(primary.strategy_id)
        shadows.append(
            LoadedPortfolioPlugin(
                manifest=primary.manifest,
                plugin=primary.plugin,
                artifact_path=primary.artifact_path,
                verified_spec_sha256=primary.verified_spec_sha256,
                verified_artifact_sha256=primary.verified_artifact_sha256,
                manifest_path=primary.manifest_path,
                observation_mode="SHADOW_OBSERVATION",
            )
        )

    if primary is not None:
        for item in shadows:
            if item.strategy_id == primary.strategy_id and (
                item.spec_sha256 != primary.spec_sha256
                or item.artifact_sha256 != primary.artifact_sha256
            ):
                raise ManifestLoadError(
                    "DUPLICATE_REGISTRY_STRATEGY_ID",
                    f"Conflicting primary and shadow manifests for {primary.strategy_id}",
                )

    if active_strategy_id is not None:
        all_by_id: dict[str, LoadedPortfolioPlugin] = {s.strategy_id: s for s in shadows}
        all_by_id.update(named_plugins)
        if primary is not None:
            if primary.strategy_id != active_strategy_id:
                raise ManifestLoadError(
                    "ACTIVE_STRATEGY_ID_MISMATCH",
                    f"active_strategy_id={active_strategy_id!r} != primary={primary.strategy_id!r}",
                )
            all_by_id[primary.strategy_id] = primary
        elif active_strategy_id in all_by_id:
            chosen = all_by_id[active_strategy_id]
            primary = LoadedPortfolioPlugin(
                manifest=chosen.manifest,
                plugin=chosen.plugin,
                artifact_path=chosen.artifact_path,
                verified_spec_sha256=chosen.verified_spec_sha256,
                verified_artifact_sha256=chosen.verified_artifact_sha256,
                manifest_path=chosen.manifest_path,
                observation_mode="SIMULATION",
            )
        else:
            raise ManifestLoadError("ACTIVE_STRATEGY_ID_NOT_FOUND", active_strategy_id)

    raw_tiers = raw.get("shadow_tiers_usdt")
    if raw_tiers is None:
        tiers = DEFAULT_SHADOW_CAPITAL_TIERS
    else:
        require_contract(
            isinstance(raw_tiers, Sequence) and not isinstance(raw_tiers, (str, bytes)),
            "INVALID_SHADOW_TIERS",
        )
        parsed_tiers: list[Decimal] = []
        for t in raw_tiers:
            d = parse_strict_decimal(t, "shadow_tiers_usdt", positive=True)
            assert d is not None
            parsed_tiers.append(d)
        require_contract(len(parsed_tiers) > 0, "EMPTY_SHADOW_TIERS")
        tiers = tuple(sorted(set(parsed_tiers)))

    extra_meta = {
        k: v
        for k, v in raw.items()
        if k
        not in (
            "schema_version",
            "primary_manifest",
            "shadow_manifests",
            "shadow_tiers_usdt",
            "manifests",
            "strategies",
        )
    }
    return ManifestRegistry(
        primary=primary,
        shadow=tuple(shadows),
        shadow_tiers_usdt=tiers,
        config_path=config_path,
        metadata=MappingProxyType(extra_meta),
    )
