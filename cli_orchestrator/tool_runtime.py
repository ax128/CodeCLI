from __future__ import annotations

import shlex


_ACTION_MAP = {
    "/claude": "start_session",
    "/cursor": "start_session",
    "/cursor-plan": "start_session",
    "/cursor-ask": "start_session",
    "/cursor-resume": "start_session",
    "/cursor-worktree": "start_session",
    "/cursor-model": "start_session",
    "/codex": "start_session",
    "/opencode": "start_session",
    "/bash": "start_session",
    "/start": "start_session",
    "/stop": "stop_session",
    "/kill": "stop_session",
    "/stopall": "stop_all_sessions",
    "/exit": "stop_all_sessions",
    "/reboot": "reboot",
    "/restart": "restart_session",
    "/status": "inspect_session",
    "/s": "inspect_session",
    "/output": "inspect_output",
    "/o": "inspect_output",
    "/screen": "inspect_output",
    "/logs": "inspect_logs",
    "/log": "inspect_logs",
    "/lg": "inspect_logs",
    "/watch": "watch_session",
    "/unwatch": "unwatch_session",
    "/send": "send_message",
    "/mode": "configure_output_mode",
    "/cd": "set_workdir",
    "/pwd": "inspect_workdir",
    "/ls": "list_files",
    "/paths": "inspect_paths",
    "/pathadd": "update_paths",
    "/pathdel": "update_paths",
    "/pathclear": "update_paths",
    "/use": "select_session",
    "/ping": "healthcheck",
    "/help": "help",
    "/file": "file_transfer",
}

_TOOL_START_SUGGESTIONS = (
    "/claude <path>",
    "/codex <path>",
    "/help",
)


def tool_action_from_input(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return "noop"
    if not stripped.startswith("/"):
        return "send_message"
    try:
        parts = shlex.split(stripped)
    except ValueError:
        return "command"
    if not parts:
        return "noop"
    cmd = parts[0].lower().split("@")[0]
    if len(cmd) >= 2 and cmd[0] == "/" and cmd[1:].isdigit():
        return "send_message"
    return _ACTION_MAP.get(cmd, "command")


def tool_kind_from_action(action: str) -> str:
    if action in {
        "start_session",
        "restart_session",
        "send_message",
        "stop_session",
        "stop_all_sessions",
        "reboot",
    }:
        return "mutation"
    if action in {
        "inspect_session",
        "inspect_output",
        "inspect_logs",
        "inspect_workdir",
        "inspect_paths",
        "list_files",
        "healthcheck",
        "help",
    }:
        return "observation"
    if action in {
        "watch_session",
        "unwatch_session",
        "set_workdir",
        "update_paths",
        "select_session",
        "file_transfer",
        "configure_output_mode",
    }:
        return "control"
    return "command"


def tool_next_suggested_commands(
    action: str, active_session: dict | None, status: str
) -> list[str]:
    if status == "error":
        return ["/help", "/status"] if active_session else list(_TOOL_START_SUGGESTIONS)
    turn_state = active_session.get("turn_state") if active_session else None
    session_state = active_session.get("session_state") if active_session else None
    legacy_state = active_session.get("state") if active_session else None
    if action == "configure_output_mode":
        return (
            ["send your next task", "/status", "/watch"]
            if active_session
            else list(_TOOL_START_SUGGESTIONS)
        )
    need_confirm = (
        turn_state == "awaiting_approval" or legacy_state == "need_confirmation"
    )
    if need_confirm:
        return ["/y", "/n", "/status", "/output"]
    waiting = turn_state == "awaiting_input" or legacy_state == "waiting_input"
    if waiting:
        return ["send your next task", "/status", "/output"]
    idle = (
        turn_state == "completed" and session_state == "ready"
    ) or legacy_state == "idle"
    if idle and action == "inspect_session":
        return ["send your next task", "/watch", "/status"]
    completed = turn_state == "completed" or legacy_state == "completed"
    if completed:
        return ["send your next task", "/logs 50", "/stop"]
    failed = (
        session_state == "error"
        or turn_state == "failed"
        or legacy_state == "error"
    )
    if failed:
        return ["/logs 50", "/output", "/restart"]
    running = turn_state == "running" or legacy_state == "running"
    if running:
        return ["/status", "/output", "/logs 50", "/watch"]
    if legacy_state == "starting":
        return ["/status", "/output", "/watch"]
    if action == "start_session":
        return ["/status", "/output", "/logs 50"]
    if action == "send_message":
        return ["/status", "/output", "/logs 50", "/watch"]
    if action in {"inspect_session", "inspect_output", "inspect_logs"}:
        return ["/watch", "/status"] if active_session else list(
            _TOOL_START_SUGGESTIONS
        )
    if action == "set_workdir":
        return [
            "/claude <path>",
            "/codex <path>",
            "/start <tool> --cwd <path>",
        ]
    if action in {"stop_session", "stop_all_sessions"}:
        return list(_TOOL_START_SUGGESTIONS)
    if action == "healthcheck":
        return list(_TOOL_START_SUGGESTIONS)
    if active_session:
        return ["/status", "/output", "/logs 50"]
    return list(_TOOL_START_SUGGESTIONS)


def tool_next_suggested_reason(
    action: str, active_session: dict | None, status: str
) -> str:
    if status == "error":
        return "The last tool call looks unsuccessful, so the safest next step is help text or a fresh session check."
    turn_state = active_session.get("turn_state") if active_session else None
    session_state = active_session.get("session_state") if active_session else None
    legacy_state = active_session.get("state") if active_session else None
    if action == "configure_output_mode":
        return "The output mode was updated, so the next useful step is to send work or inspect the session with the new delivery policy."
    need_confirm = (
        turn_state == "awaiting_approval" or legacy_state == "need_confirmation"
    )
    if need_confirm:
        return "The active session is waiting for an explicit yes/no confirmation before it can continue."
    if turn_state == "awaiting_input" or legacy_state == "waiting_input":
        return "The active session is idle and explicitly waiting for the next user instruction."
    idle = (
        turn_state == "completed" and session_state == "ready"
    ) or legacy_state == "idle"
    if idle and action == "inspect_session":
        return "The active session is ready for more work, so the next task or lightweight monitoring commands are appropriate."
    if turn_state == "completed" or legacy_state == "completed":
        return "The active session reports completion, so the natural next step is a follow-up task, logs review, or stop."
    if session_state == "error" or turn_state == "failed" or legacy_state == "error":
        return "The active session reports an error state, so logs, output, or restart are the most useful follow-ups."
    if turn_state == "running" or legacy_state == "running":
        return "The active session is still running, so status, output, logs, or watch help track progress without interrupting it."
    if legacy_state == "starting":
        return "The session has started but is not ready yet, so lightweight polling commands are best."
    if action == "start_session":
        return "A new session was just created, so the next best step is to inspect readiness or early output."
    if action == "send_message":
        return "A task was just sent to the active session, so monitoring commands help confirm progress and output."
    if action in {"inspect_session", "inspect_output", "inspect_logs"}:
        return "This was an inspection step, so the next action should either continue monitoring or start a session if none exists."
    if action == "set_workdir":
        return "The working directory is ready, so the next meaningful step is to start a tool session there."
    if action in {"stop_session", "stop_all_sessions"}:
        return "There is no running work to continue, so the next step is usually to start a fresh session."
    if action == "healthcheck":
        return "The system is reachable, so the next step is to start a session or inspect available commands."
    if active_session:
        return "An active session exists, so follow-up inspection commands are usually the safest next move."
    return "No active session is available, so the next step is typically to start one or inspect help."
