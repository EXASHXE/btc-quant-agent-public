#!/usr/bin/env bash
set -euo pipefail

# Non-destructive verification for QUANT Terminal Android build environment and
# zero-Firebase / zero-GMS static dependency guard.
# Supports: --static-only

STATIC_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --static-only)
      STATIC_ONLY=1
      ;;
    -h|--help)
      echo "Usage: $0 [--static-only]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TERMINAL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 1. Static guard: Firebase=0 & GMS=0
TARGETS=(
  "${TERMINAL_DIR}/package.json"
  "${TERMINAL_DIR}/android/build.gradle"
  "${TERMINAL_DIR}/android/app/build.gradle"
  "${TERMINAL_DIR}/android/app/capacitor.build.gradle"
  "${TERMINAL_DIR}/android/app/src/main/AndroidManifest.xml"
)
if [[ -d "${TERMINAL_DIR}/android-native" ]]; then
  while IFS= read -r file; do
    TARGETS+=("$file")
  done < <(find "${TERMINAL_DIR}/android-native" -type f | sort)
fi

FIREBASE_RE='com\.google\.firebase|firebase-messaging|firebase-core|firebase_messaging|@capacitor-firebase'
GMS_RE='com\.google\.gms|play-services|google-services'

FIREBASE_COUNT=0
GMS_COUNT=0
for target in "${TARGETS[@]}"; do
  [[ -f "$target" ]] || continue
  fb_hits=$(grep -Eic "$FIREBASE_RE" "$target" || true)
  gms_hits=$(grep -Eic "$GMS_RE" "$target" || true)
  FIREBASE_COUNT=$((FIREBASE_COUNT + fb_hits))
  GMS_COUNT=$((GMS_COUNT + gms_hits))
done

echo "FIREBASE_COUNT=${FIREBASE_COUNT}"
echo "GMS_COUNT=${GMS_COUNT}"

if [[ "$FIREBASE_COUNT" -ne 0 || "$GMS_COUNT" -ne 0 ]]; then
  echo "FAIL: Forbidden Firebase/GMS dependency reference detected in apps/terminal" >&2
  exit 1
fi

if [[ "$STATIC_ONLY" -eq 1 ]]; then
  echo "STATIC_GUARD=PASS (Firebase=0, GMS=0)"
  exit 0
fi

# 2. Non-destructive host build environment checks (OpenJDK 21 / ANDROID_HOME / build-tools;35.0.0)
FAILURES=0

JAVA_BIN=""
if [[ -n "${JAVA_HOME:-}" && -x "${JAVA_HOME}/bin/java" ]]; then
  JAVA_BIN="${JAVA_HOME}/bin/java"
elif command -v java >/dev/null 2>&1; then
  JAVA_BIN="$(command -v java)"
fi

if [[ -z "$JAVA_BIN" ]]; then
  echo "FAIL: OpenJDK 21 not found (JAVA_HOME unset and java missing from PATH)" >&2
  FAILURES=$((FAILURES + 1))
else
  JAVA_VER="$("$JAVA_BIN" -version 2>&1 | head -n 1)"
  echo "JAVA_VERSION=${JAVA_VER}"
  if ! echo "$JAVA_VER" | grep -Eq 'version "21(\.|")'; then
    echo "FAIL: Expected OpenJDK 21, found: ${JAVA_VER}" >&2
    FAILURES=$((FAILURES + 1))
  fi
fi

if [[ -z "${ANDROID_HOME:-}" || ! -d "${ANDROID_HOME}" ]]; then
  echo "FAIL: ANDROID_HOME is unset or directory does not exist" >&2
  FAILURES=$((FAILURES + 1))
else
  echo "ANDROID_HOME=${ANDROID_HOME}"
  if [[ -d "${ANDROID_HOME}/build-tools/35.0.0" ]]; then
    echo "BUILD_TOOLS_35_0_0=OK"
  else
    echo "FAIL: Missing ${ANDROID_HOME}/build-tools/35.0.0" >&2
    FAILURES=$((FAILURES + 1))
  fi
fi

if [[ "$FAILURES" -ne 0 ]]; then
  echo "ANDROID_BUILD_ENV=FAIL (${FAILURES} checks failed)" >&2
  exit 1
fi

echo "ANDROID_BUILD_ENV=PASS (OpenJDK 21, ANDROID_HOME, build-tools;35.0.0, Firebase=0, GMS=0)"
