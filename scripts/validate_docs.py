#!/usr/bin/env python3
"""Validate the QUANT engineering documentation surface using Python stdlib only."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs" / "archive"
CANONICAL = [
    "README.md",
    "AGENTS.md",
    "docs/INDEX.md",
    "docs/RESEARCH_REGISTRY.md",
    "docs/project/CURRENT_CONTEXT.md",
    "docs/project/PROJECT_STATE.md",
    "docs/project/ACTIVE_QUEUE.md",
    "docs/project/PRODUCT_ROADMAP.md",
    "docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md",
    "docs/project/MODULE_CATALOG.md",
    "docs/project/DECISION_LOG.md",
    "docs/governance/AUTHORITY_AND_BOUNDARIES.md",
    "docs/governance/ROLE_AND_DELIVERABLE_CONTRACT.md",
    "docs/governance/MODEL_AND_RESOURCE_ROUTING.md",
    "docs/architecture/SYSTEM_OVERVIEW.md",
    "docs/architecture/INFRA20_CONTRACTS.md",
    "docs/architecture/RUNTIME_DATA_CONSOLIDATION.md",
    "docs/architecture/HERMES_INTEGRATION.md",
    "docs/architecture/TRADE_EXECUTION_CONTRACT.md",
    "docs/architecture/STRATEGY_RUNTIME_AND_RESEARCH.md",
    "docs/prompts/bootstrap/SOL_WEB.md",
    "docs/prompts/bootstrap/NEON_WEB.md",
    "docs/prompts/bootstrap/SOL_WEB_RESEARCH.md",
    "docs/prompts/bootstrap/NEON_WEB_RESEARCH.md",
    "docs/prompts/bootstrap/ENGINEERING_WORKER.md",
]
BOOTSTRAPS = [
    "docs/prompts/bootstrap/SOL_WEB.md",
    "docs/prompts/bootstrap/NEON_WEB.md",
    "docs/prompts/bootstrap/SOL_WEB_RESEARCH.md",
    "docs/prompts/bootstrap/NEON_WEB_RESEARCH.md",
    "docs/prompts/bootstrap/ENGINEERING_WORKER.md",
]
CJK = re.compile(r"[\u4e00-\u9fff]")
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{24,}"),
]
PRIVATE_PATH = re.compile(r"(?i)(?:/root/|/home/|/mnt/data/|/tmp/quant|/var/tmp/|/etc/quant|[A-Z]:\\Users\\)")
PRIVATE_T3 = re.compile(r"https://app\.t3\.codes/threads/")
ARCHIVE_BANNER = "> ARCHIVED HISTORICAL DOCUMENT"

def fail(message: str) -> None:
    errors.append(message)

errors: list[str] = []
markdown = sorted(p for p in ROOT.rglob("*.md") if ".git" not in p.parts)
active_markdown = [
    p for p in markdown
    if ARCHIVE not in p.parents and p != ARCHIVE
]

# Canonical file existence.
for rel in CANONICAL:
    if not (ROOT / rel).is_file():
        fail(f"missing canonical file: {rel}")

# English-only Markdown, including archived Markdown.
cjk_files = []
for path in markdown:
    if CJK.search(path.read_text(encoding="utf-8", errors="replace")):
        cjk_files.append(path.relative_to(ROOT).as_posix())
for rel in cjk_files:
    fail(f"CJK text remains in Markdown: {rel}")

# Active relative Markdown links must resolve.
for path in active_markdown:
    text = path.read_text(encoding="utf-8", errors="replace")
    for raw in LINK.findall(text):
        target = raw.strip().split()[0].strip("<>")
        parsed = urlsplit(target)
        if parsed.scheme or target.startswith("#") or not target:
            continue
        target_path = unquote(parsed.path)
        if not target_path:
            continue
        candidate = (path.parent / target_path).resolve()
        if candidate.is_dir():
            candidate = candidate / "README.md"
        if not candidate.exists():
            fail(f"broken active link: {path.relative_to(ROOT)} -> {target}")

# Archived relative file links are required to resolve as well.
archive_links = 0
for path in ARCHIVE.rglob("*.md"):
    # The pre-V2 snapshot preserves files at their original relative paths;
    # their links intentionally resolve from the original repository root.
    if "pre-v2-snapshot-20261208" in path.parts:
        continue
    for raw in LINK.findall(path.read_text(encoding="utf-8")):
        target = raw.strip().split()[0].strip("<>")
        parsed = urlsplit(target)
        if parsed.scheme or not parsed.path:
            continue
        archive_links += 1
        if not (path.parent / unquote(parsed.path)).exists():
            fail(f"broken archive link: {path.relative_to(ROOT)} -> {target}")
print(f"Archive relative links checked: {archive_links}")

# Archive banner check.
for path in (ARCHIVE / "legacy").rglob("*.md"):
    first = path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
    if not first or not first[0].startswith(ARCHIVE_BANNER):
        fail(f"missing archive banner: {path.relative_to(ROOT)}")

# Archived Markdown must also be free of host-specific paths and private T3 links.
for path in (ARCHIVE / "legacy").rglob("*.md"):
    body = path.read_text(encoding="utf-8", errors="replace")
    if PRIVATE_PATH.search(body):
        fail(f"host-specific absolute path in archive: {path.relative_to(ROOT)}")
    if PRIVATE_T3.search(body):
        fail(f"private T3 thread URL in archive: {path.relative_to(ROOT)}")

# Public-safety checks: all text-like files for credential patterns;
# active docs additionally reject private paths and private T3 thread URLs.
text_suffixes = {".md", ".json", ".yaml", ".yml", ".toml", ".py", ".txt", ".tsv"}
for path in ROOT.rglob("*"):
    if not path.is_file() or ".git" in path.parts or path.suffix.lower() not in text_suffixes:
        continue
    body = path.read_text(encoding="utf-8", errors="replace")
    if ARCHIVE in path.parents:
        # The exact snapshot includes the original validator source, whose regex
        # literals intentionally contain host-path patterns; still scan all
        # snapshot Markdown and other payloads for actual private path values.
        snapshot_validator = "pre-v2-snapshot-20261208" in path.parts and path.suffix.lower() == ".py"
        if not snapshot_validator:
            if PRIVATE_PATH.search(body):
                fail(f"host-specific absolute path in archived payload: {path.relative_to(ROOT)}")
            if PRIVATE_T3.search(body):
                fail(f"private T3 thread URL in archived payload: {path.relative_to(ROOT)}")
    for pattern in SECRET_PATTERNS:
        if pattern.search(body):
            fail(f"possible credential pattern: {path.relative_to(ROOT)} ({pattern.pattern})")
for path in active_markdown:
    body = path.read_text(encoding="utf-8", errors="replace")
    if PRIVATE_PATH.search(body):
        fail(f"host-specific absolute path in active doc: {path.relative_to(ROOT)}")
    if PRIVATE_T3.search(body):
        fail(f"private T3 thread URL in active doc: {path.relative_to(ROOT)}")

# Verify that core detection patterns actually match positive controls.
assert LINK.findall("[example](missing.md)") == ["missing.md"]
assert not LINK.findall("![image](missing.png)")
assert CJK.search(chr(0x4e00))
assert PRIVATE_T3.search("https://" + "app.t3.codes/threads/" + "synthetic")
assert PRIVATE_PATH.search("/" + "root/" + "synthetic")
assert SECRET_PATTERNS[0].search("sk-" + "X" * 24)

# Bootstrap length guardrail: compact but self-contained.
for rel in BOOTSTRAPS:
    path = ROOT / rel
    if not path.is_file():
        continue
    words = len(path.read_text(encoding="utf-8").split())
    if not 450 <= words <= 700:
        fail(f"bootstrap word count outside 450-700: {rel} ({words})")

# Active research entry must not target the archived R21 blueprint.
for rel in BOOTSTRAPS:
    body = (ROOT / rel).read_text(encoding="utf-8")
    if "STRATEGY_RESEARCH_2_1_BLUEPRINT.md" in body or "Research 2.1 lane:" in body:
        fail(f"stale research bootstrap: {rel}")

# Clean root layout.
allowed_root = {".git", "README.md", "AGENTS.md", "docs", "scripts"}
actual_root = {p.name for p in ROOT.iterdir()}
unexpected = sorted(actual_root - allowed_root)
for name in unexpected:
    fail(f"unexpected top-level entry: {name}")

print(f"Markdown files: {len(markdown)}")
print(f"Active Markdown files: {len(active_markdown)}")
print(f"Canonical active files: {sum((ROOT / p).is_file() for p in CANONICAL)}/{len(CANONICAL)}")
print(f"CJK Markdown files: {len(cjk_files)}")
print(f"Archive Markdown files: {sum(1 for _ in (ARCHIVE / 'legacy').rglob('*.md'))}")
print(f"Bootstrap word counts: " + ", ".join(
    f"{Path(rel).name}={len((ROOT / rel).read_text(encoding='utf-8').split())}"
    for rel in BOOTSTRAPS if (ROOT / rel).is_file()
))
if errors:
    print(f"FAIL: {len(errors)} issue(s)")
    for item in errors:
        print(f"- {item}")
    sys.exit(1)
print("PASS: canonical files, English Markdown, active links, archive banners, public-safety patterns, bootstraps and root layout.")
