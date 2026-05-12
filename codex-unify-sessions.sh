#!/usr/bin/env sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
TOOL="$ROOT/tools/merge_codex_sessions.py"

if [ ! -f "$TOOL" ]; then
  echo "ERROR: merge tool not found: $TOOL" >&2
  exit 2
fi

if command -v python3 >/dev/null 2>&1; then
  PYTHON_CMD=python3
elif command -v python >/dev/null 2>&1; then
  PYTHON_CMD=python
else
  echo "ERROR: Python was not found. Please install Python 3." >&2
  exit 2
fi

echo
echo "Syncing Codex local sessions across account/API modes..."
echo

if "$PYTHON_CMD" "$TOOL" --apply "$@"; then
  echo
  echo "OK. Restart Codex to refresh the session list."
else
  status=$?
  echo
  echo "ERROR: Session sync failed. Codex data was not forcibly changed." >&2
  exit "$status"
fi
