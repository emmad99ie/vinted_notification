#!/bin/bash
# Vinted Monitor — install script
#
# What this does:
#   1. Installs the `requests` Python package (user site).
#   2. Copies the launchd plist to ~/Library/LaunchAgents/.
#   3. Loads the launchd job so it starts running every 5 minutes.
#
# Run from this directory:
#     bash setup.sh

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLIST_NAME="com.emma.vinted-monitor.plist"
SRC_PLIST="$PROJECT_DIR/$PLIST_NAME"
DST_PLIST="$HOME/Library/LaunchAgents/$PLIST_NAME"

echo "==> Project dir: $PROJECT_DIR"

# 1. Sanity-check config.json
CONFIG="$PROJECT_DIR/config.json"
if grep -q "REPLACE_WITH" "$CONFIG"; then
    echo "!! config.json still has placeholder credentials."
    echo "   Edit $CONFIG and fill in your notifier settings (ntfy topic or Pushover keys)."
    echo "   (Continuing anyway — script will run but won't send pushes until you do.)"
fi

# 2. Create venv + install dependencies
VENV_DIR="$PROJECT_DIR/.venv"
if [ ! -x "$VENV_DIR/bin/python3" ]; then
    echo "==> Creating virtual environment at $VENV_DIR"
    python3 -m venv "$VENV_DIR"
fi
echo "==> Installing python dependencies into venv"
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet -r "$PROJECT_DIR/requirements.txt"

# 3. Smoke-test the script
echo "==> Compile-checking vinted_monitor.py"
"$VENV_DIR/bin/python3" -m py_compile "$PROJECT_DIR/vinted_monitor.py"

# 4. Install the launchd plist
echo "==> Installing launchd job at $DST_PLIST"
mkdir -p "$HOME/Library/LaunchAgents"
cp "$SRC_PLIST" "$DST_PLIST"

# Unload first in case it's already there from a previous install
launchctl unload "$DST_PLIST" 2>/dev/null || true
launchctl load "$DST_PLIST"

echo "==> Loaded. Verifying:"
launchctl list | grep com.emma.vinted-monitor || echo "   (not yet registered — try again in a few seconds)"

echo
INTERVAL_SEC=$(/usr/libexec/PlistBuddy -c "Print :StartInterval" "$DST_PLIST" 2>/dev/null || echo "?")
echo "Done. The monitor will poll Vinted every $INTERVAL_SEC seconds."
echo "Logs:"
echo "  $PROJECT_DIR/vinted_monitor.log     (script log)"
echo "  $PROJECT_DIR/launchd.out.log         (stdout from launchd)"
echo "  $PROJECT_DIR/launchd.err.log         (stderr from launchd)"
echo
echo "To stop:    launchctl unload \"$DST_PLIST\""
echo "To remove:  launchctl unload \"$DST_PLIST\" && rm \"$DST_PLIST\""
echo "To run once now (smoke test):"
echo "  python3 \"$PROJECT_DIR/vinted_monitor.py\" --dry-run"
