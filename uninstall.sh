#!/usr/bin/env bash
set -euo pipefail

if [[ "${PREFIX:-}" == *"com.termux"* ]] || [[ -d "/data/data/com.termux" ]]; then
    TARGET_BIN="${PREFIX:-/data/data/com.termux/files/usr}/bin/agm"
else
    TARGET_BIN="$HOME/.local/bin/agm"
fi

# Stop desktop widget & remove autostart entry if present
WIDGET_PID_FILE="${AGM_HOME:-$HOME/.config/agm}/widget.pid"
if [[ -f "$WIDGET_PID_FILE" ]]; then
    WPID="$(cat "$WIDGET_PID_FILE" 2>/dev/null || true)"
    if [[ -n "$WPID" ]] && kill -0 "$WPID" 2>/dev/null; then
        kill "$WPID" 2>/dev/null || true
        echo "✓ Stopped desktop widget (PID $WPID)"
    fi
    rm -f "$WIDGET_PID_FILE"
fi

AUTOSTART_FILE="$HOME/.config/autostart/agm-widget.desktop"
if [[ -f "$AUTOSTART_FILE" ]]; then
    rm -f "$AUTOSTART_FILE"
    echo "✓ Removed $AUTOSTART_FILE"
fi

if [[ -L "$TARGET_BIN" || -f "$TARGET_BIN" ]]; then
    rm -f "$TARGET_BIN"
    echo "✓ Removed $TARGET_BIN"
else
    echo "• $TARGET_BIN not found"
fi

if [[ -d "$HOME/.agm" ]]; then
    rm -rf "$HOME/.agm"
    echo "✓ Removed $HOME/.agm"
fi

echo "✓ AGM uninstalled."
