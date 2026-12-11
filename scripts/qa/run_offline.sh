#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo"
umask 077
attempt=$(realpath -e -- "${QUANT_QA_DIR:-$(mktemp -d /tmp/quant-offline-qa.XXXXXXXX)}")
if [[ ! -d "$attempt" ]] || git -C "$attempt" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    printf 'Use an existing QA directory outside Git checkouts\n' >&2
    exit 2
fi
for name in tests pytest.xml pytest.log non-loopback-attempt.log; do
    if [[ -e "$attempt/$name" || -L "$attempt/$name" ]]; then
        printf 'The QA directory already contains output\n' >&2
        exit 2
    fi
done
export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PHASE01_AUDIT_MARKER="$attempt/non-loopback-attempt.log"
export PYTHONPATH="$repo/tests/phase01/qa_hook"
export QUANT_QA_SYNTHETIC_ROOT="$attempt/tests"
(
    # The config permission regression deliberately creates a mode-0644 fixture.
    umask 022
    python -B -m pytest --basetemp "$attempt/tests" --junitxml "$attempt/pytest.xml" "$@"
) 2>&1 | tee "$attempt/pytest.log"
if [[ -e "$PHASE01_AUDIT_MARKER" ]]; then
    printf 'A non-loopback network attempt was blocked\n' >&2
    exit 3
fi
printf 'Offline QA evidence %s\n' "$attempt"
