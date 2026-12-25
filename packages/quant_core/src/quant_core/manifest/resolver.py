"""Pure-stdlib fail-closed artifact path resolution (zero importlib usage)."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from ..portfolio_v2 import CandidateManifestV2
from .models import TRUSTED_PLUGIN_NAMESPACE, ManifestLoadError
from .policy import resolve_relative_path


def resolve_explicit_plugin_path(
    manifest: CandidateManifestV2,
    plugin_path: Path | str,
    *,
    manifest_path: Path | None,
    approved_roots: tuple[Path, ...],
    plugins_root: Path,
    is_trusted_module: Callable[[str], bool],
) -> Path:
    raw_p = Path(plugin_path)
    if ".." in raw_p.parts:
        raise ManifestLoadError(
            "UNAPPROVED_ARTIFACT_ROOT",
            f"Path traversal forbidden in plugin_path={plugin_path!r}",
        )
    resolved = resolve_relative_path(
        plugin_path, base_dir=manifest_path.parent if manifest_path is not None else None
    )
    allowed_for_file = (
        approved_roots
        if approved_roots
        else ((plugins_root,) if is_trusted_module(manifest.plugin_module) else ())
    )
    if not any(resolved.is_relative_to(root) for root in allowed_for_file):
        raise ManifestLoadError(
            "UNAPPROVED_ARTIFACT_ROOT",
            f"Artifact {resolved} is outside approved roots {[str(r) for r in allowed_for_file]}",
        )
    if not resolved.is_file():
        raise ManifestLoadError("ARTIFACT_NOT_FOUND", str(resolved))
    return resolved


def resolve_module_artifact_without_importlib(
    mod_name: str,
    *,
    approved_roots: tuple[Path, ...],
    plugins_root: Path,
    is_trusted_module: Callable[[str], bool],
) -> tuple[Path | None, tuple[Path, ...]]:
    """Resolve plugin_module from approved roots, trusted namespace, or sys.modules.

    Returns ``(resolved_path_or_none, trusted_roots)`` so ``ManifestLoader.resolve_artifact_path``
    can perform the allowlisted ``importlib.util.find_spec`` fallback when needed.
    """
    if ".." in mod_name or "/" in mod_name or "\\" in mod_name:
        raise ManifestLoadError("UNAPPROVED_ARTIFACT_ROOT", mod_name)

    if mod_name.endswith(".py"):
        if not approved_roots:
            raise ManifestLoadError(
                "UNAPPROVED_ARTIFACT_ROOT",
                f"No approved artifact roots configured for plugin file {mod_name!r}",
            )
        for base in approved_roots:
            raw_cand = base / mod_name
            if raw_cand.exists() or raw_cand.is_symlink():
                cand = raw_cand.resolve()
                if not any(cand.is_relative_to(r) for r in approved_roots):
                    raise ManifestLoadError(
                        "UNAPPROVED_ARTIFACT_ROOT",
                        f"Plugin file {raw_cand} resolves to {cand} outside approved roots",
                    )
                if cand.is_file():
                    return cand, approved_roots
        raise ManifestLoadError(
            "ARTIFACT_NOT_FOUND",
            f"Cannot locate plugin file {mod_name!r} under {[str(d) for d in approved_roots]}",
        )

    # Dotted module path: check explicit approved_roots first without executing module.
    rel_parts = Path(*mod_name.split("."))
    for root in approved_roots:
        for suffix_path in (
            root / rel_parts.with_suffix(".py"),
            root / rel_parts / "__init__.py",
        ):
            if suffix_path.exists() or suffix_path.is_symlink():
                resolved = suffix_path.resolve()
                if not any(resolved.is_relative_to(r) for r in approved_roots):
                    raise ManifestLoadError(
                        "UNAPPROVED_ARTIFACT_ROOT",
                        f"Module file {suffix_path} resolves outside approved roots",
                    )
                if resolved.is_file():
                    return resolved, approved_roots

    if not is_trusted_module(mod_name):
        raise ManifestLoadError(
            "UNAPPROVED_ARTIFACT_ROOT",
            f"Dotted module {mod_name!r} is outside approved roots and trusted namespaces",
        )

    # Trusted namespace (default quant_core.plugins): must still resolve inside
    # plugins_root or approved_roots.
    trusted_roots = (*approved_roots, plugins_root)
    if mod_name.startswith(TRUSTED_PLUGIN_NAMESPACE + "."):
        sub_parts = Path(*mod_name.split(".")[2:])
        for suffix_path in (
            plugins_root / sub_parts.with_suffix(".py"),
            plugins_root / sub_parts / "__init__.py",
        ):
            if suffix_path.exists() or suffix_path.is_symlink():
                resolved = suffix_path.resolve()
                if resolved.is_relative_to(plugins_root) and resolved.is_file():
                    return resolved, trusted_roots

    existing = sys.modules.get(mod_name)
    if existing is not None and getattr(existing, "__file__", None):
        resolved = Path(str(existing.__file__)).resolve()
        if not any(resolved.is_relative_to(r) for r in trusted_roots):
            raise ManifestLoadError(
                "UNAPPROVED_ARTIFACT_ROOT",
                f"Module {mod_name!r} origin {resolved} is outside approved roots",
            )
        if resolved.is_file():
            return resolved, trusted_roots

    return None, trusted_roots
