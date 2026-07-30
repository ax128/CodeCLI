#!/usr/bin/env bash
# CodeCLI — server daemon launcher
# Usage: ./start.sh [channel]
# Example: ./start.sh telegram
#          ./start.sh weixin
#          ./start.sh              (uses default_channel from config)

set -euo pipefail
cd "$(dirname "$0")"

CHANNEL="${1:-}"
PROJECT_DIR="$(pwd -P)"
LOG_DIR="logs"
LOG_FILE="$LOG_DIR/codecli.out"
PID_FILE="$LOG_DIR/codecli.pid"

mkdir -p "$LOG_DIR"

is_codecli_process() {
    local pid="$1"
    local process_cwd
    local executable
    local arg
    local -a process_argv=()

    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    [ -d "/proc/$pid" ] || return 1
    process_cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
    [ "$process_cwd" = "$PROJECT_DIR" ] || return 1
    while IFS= read -r -d '' arg; do
        process_argv+=("$arg")
    done < "/proc/$pid/cmdline"
    [ "${#process_argv[@]}" -ge 2 ] || return 1
    executable="${process_argv[0]##*/}"
    [[ "$executable" =~ ^python([0-9]+(\.[0-9]+)*)?$ ]] || return 1
    [ "${process_argv[1]}" = "main.py" ]
}

get_process_state() {
    local pid="$1"
    local stat_line
    local stat_fields_text
    local -a stat_fields=()

    [ -r "/proc/$pid/stat" ] || return 1
    stat_line="$(< "/proc/$pid/stat")"
    stat_fields_text="${stat_line##*) }"
    read -r -a stat_fields <<< "$stat_fields_text"
    [ "${#stat_fields[@]}" -ge 20 ] || return 1
    printf '%s\n' "${stat_fields[0]}"
}

get_process_start_time() {
    local pid="$1"
    local stat_line
    local stat_fields_text
    local -a stat_fields=()

    [ -r "/proc/$pid/stat" ] || return 1
    stat_line="$(< "/proc/$pid/stat")"
    stat_fields_text="${stat_line##*) }"
    read -r -a stat_fields <<< "$stat_fields_text"
    [ "${#stat_fields[@]}" -ge 20 ] || return 1
    printf '%s\n' "${stat_fields[19]}"
}

is_live_process() {
    local pid="$1"
    local state

    kill -0 "$pid" 2>/dev/null || return 1
    state="$(get_process_state "$pid" || true)"
    [ -n "$state" ] && [ "$state" != "Z" ] && [ "$state" != "X" ]
}

# Only stop the process recorded by this checkout, and fail closed when its
# cwd, argv, and Linux process start time cannot be verified.
if [ -f "$PID_FILE" ]; then
    OLD_PID=""
    OLD_START_TIME=""
    read -r OLD_PID OLD_START_TIME _ < "$PID_FILE" || true
    if [ -n "$OLD_PID" ] && is_live_process "$OLD_PID"; then
        if ! is_codecli_process "$OLD_PID"; then
            echo "Refusing to stop PID $OLD_PID: it is not a verified CodeCLI process for $PROJECT_DIR" >&2
            exit 1
        fi
        if ! [[ "$OLD_START_TIME" =~ ^[0-9]+$ ]]; then
            echo "Refusing to stop PID $OLD_PID: PID file has no valid process start-time token" >&2
            exit 1
        fi
        CURRENT_START_TIME="$(get_process_start_time "$OLD_PID" || true)"
        if [ "$CURRENT_START_TIME" != "$OLD_START_TIME" ] || ! is_codecli_process "$OLD_PID"; then
            echo "Refusing to stop PID $OLD_PID: process identity changed during verification" >&2
            exit 1
        fi

        echo "Stopping previous CodeCLI (PID $OLD_PID)..."
        kill "$OLD_PID" 2>/dev/null || true
        sleep 1
        if is_live_process "$OLD_PID"; then
            CURRENT_START_TIME="$(get_process_start_time "$OLD_PID" || true)"
            if [ "$CURRENT_START_TIME" != "$OLD_START_TIME" ] || ! is_codecli_process "$OLD_PID"; then
                echo "Refusing to escalate PID $OLD_PID: process identity changed after SIGTERM" >&2
                exit 1
            fi
            kill -9 "$OLD_PID" 2>/dev/null || true
            sleep 0.1
        fi
        if is_live_process "$OLD_PID"; then
            echo "Refusing to start a duplicate: previous CodeCLI PID $OLD_PID is still alive" >&2
            exit 1
        fi
    fi
    rm -f "$PID_FILE"
fi

# ── 2. Start in background ──────────────────────────
echo "Starting CodeCLI${CHANNEL:+ ($CHANNEL)}..."
RUN_ARGS=()
if [ -n "$CHANNEL" ]; then
    RUN_ARGS+=("$CHANNEL")
fi
nohup python main.py "${RUN_ARGS[@]}" >> "$LOG_FILE" 2>&1 &
NEW_PID=$!
NEW_START_TIME="$(get_process_start_time "$NEW_PID" || true)"
if ! [[ "$NEW_START_TIME" =~ ^[0-9]+$ ]]; then
    echo "Failed to record CodeCLI process identity for PID $NEW_PID" >&2
    kill "$NEW_PID" 2>/dev/null || true
    exit 1
fi
PID_FILE_TMP="${PID_FILE}.tmp.$$"
printf '%s %s\n' "$NEW_PID" "$NEW_START_TIME" > "$PID_FILE_TMP"
mv "$PID_FILE_TMP" "$PID_FILE"
echo "CodeCLI started (PID $NEW_PID), log: $LOG_FILE"

# ── 3. Tail log ─────────────────────────────────────
sleep 0.5
echo "--- log output (Ctrl+C to detach, CodeCLI keeps running) ---"
tail -f "$LOG_FILE"
