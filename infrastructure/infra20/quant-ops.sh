#!/bin/sh
set -eu
repo=$(CDPATH='' cd -P "$(dirname "$0")/../.." && pwd)
case "$repo" in
    */releases/*) app=${repo%/releases/*} ;;
    *) app=$repo ;;
esac
for venv in "${VIRTUAL_ENV:-$repo/.venv}" "$app/venv"; do
    if [ -x "$venv/bin/python3" ]; then
        PATH="$venv/bin:$PATH"
        break
    fi
done
export PATH PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$repo/packages/quant_runtime/src${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m quant_runtime "$@"
