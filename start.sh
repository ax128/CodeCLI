#!/usr/bin/env bash
# CodeCLI — server daemon launcher
# Usage: ./start.sh [channel]
# Example: ./start.sh telegram
#          ./start.sh weixin
#          ./start.sh              (uses default_channel from config)

set -euo pipefail
cd "$(dirname "$0")"

CHANNEL="${1:-}"
LOG_DIR="logs"
LOG_FILE="$LOG_DIR/codecli.out"
PID_FILE="$LOG_DIR/codecli.pid"

mkdir -p "$LOG_DIR"

# ── 1. Kill leftover processes ───────────────────────
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        echo "Stopping previous CodeCLI (PID $OLD_PID)..."
        kill "$OLD_PID" 2>/dev/null || true
        sleep 1
        kill -0 "$OLD_PID" 2>/dev/null && kill -9 "$OLD_PID" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
fi

# Also catch orphaned python main.py processes
ORPHANS=$(pgrep -f "python.*main\.py" 2>/dev/null || true)
if [ -n "$ORPHANS" ]; then
    echo "Killing orphaned CodeCLI processes: $ORPHANS"
    echo "$ORPHANS" | xargs kill 2>/dev/null || true
    sleep 1
fi

# ── 2. Start in background ──────────────────────────
echo "Starting CodeCLI${CHANNEL:+ ($CHANNEL)}..."
nohup python main.py $CHANNEL >> "$LOG_FILE" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"
echo "CodeCLI started (PID $NEW_PID), log: $LOG_FILE"

# ── 3. Tail log ─────────────────────────────────────
sleep 0.5
echo "--- log output (Ctrl+C to detach, CodeCLI keeps running) ---"
tail -f "$LOG_FILE"
