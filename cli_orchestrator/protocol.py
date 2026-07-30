# Standard API protocol layer: errors, events, request/response, transport.
# Request/approval models and the parser package remain preparatory; current runtime
# boundaries are documented in docs/architecture.md.

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable


# --- P0-1: 统一错误模型 ---

class AgentErrorCode(str, Enum):
    INVALID_REQUEST = "INVALID_REQUEST"
    CONFIG_ERROR = "CONFIG_ERROR"
    EXECUTABLE_NOT_FOUND = "EXECUTABLE_NOT_FOUND"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_BUSY = "SESSION_BUSY"
    UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
    PERMISSION_REQUIRED = "PERMISSION_REQUIRED"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH_ERROR = "AUTH_ERROR"
    CONTEXT_LIMIT = "CONTEXT_LIMIT"
    NETWORK_ERROR = "NETWORK_ERROR"
    SANDBOX_ERROR = "SANDBOX_ERROR"
    PROVIDER_PROTOCOL_ERROR = "PROVIDER_PROTOCOL_ERROR"
    PROCESS_EXIT_ERROR = "PROCESS_EXIT_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class AgentErrorCategory(str, Enum):
    CONFIG = "config"
    PROVIDER = "provider"
    SESSION = "session"
    RUNTIME = "runtime"


@dataclass
class AgentError:
    """Structured error for API/agent use. Do not rely on reply text for failure detection."""
    code: str  # AgentErrorCode value or custom
    category: AgentErrorCategory | str
    message: str
    retryable: bool = False
    provider: str | None = None
    provider_code: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category.value if isinstance(self.category, AgentErrorCategory) else self.category,
            "message": self.message,
            "retryable": self.retryable,
            "provider": self.provider,
            "provider_code": self.provider_code,
            "details": self.details,
        }


class AgentErrorException(Exception):
    """Exception wrapper used when command handlers want to return a structured AgentError."""

    def __init__(self, error: AgentError):
        super().__init__(error.message)
        self.error = error


def agent_error_from_exception(e: BaseException, provider: str | None = None) -> AgentError:
    """Map common exceptions to AgentError. Prefer explicit AgentError at call sites when known."""
    if isinstance(e, AgentErrorException):
        error = e.error
        if provider and not error.provider:
            error.provider = provider
        return error
    if isinstance(e, KeyError):
        return AgentError(
            code=AgentErrorCode.SESSION_NOT_FOUND.value,
            category=AgentErrorCategory.SESSION,
            message=str(e) or "Session not found",
            retryable=False,
            provider=provider,
            details={"exception_type": type(e).__name__},
        )
    if isinstance(e, RuntimeError):
        msg = str(e) or "Runtime error"
        if "not running" in msg.lower() or "stopped" in msg.lower():
            return AgentError(
                code=AgentErrorCode.SESSION_BUSY.value,
                category=AgentErrorCategory.SESSION,
                message=msg,
                retryable=False,
                provider=provider,
                details={"exception_type": type(e).__name__},
            )
        return AgentError(
            code=AgentErrorCode.INTERNAL_ERROR.value,
            category=AgentErrorCategory.RUNTIME,
            message=msg,
            retryable=False,
            provider=provider,
            details={"exception_type": type(e).__name__},
        )
    if isinstance(e, FileNotFoundError):
        return AgentError(
            code=AgentErrorCode.EXECUTABLE_NOT_FOUND.value,
            category=AgentErrorCategory.CONFIG,
            message=str(e) or "Executable not found",
            retryable=False,
            provider=provider,
            details={"exception_type": type(e).__name__},
        )
    if isinstance(e, PermissionError):
        return AgentError(
            code=AgentErrorCode.PERMISSION_REQUIRED.value,
            category=AgentErrorCategory.RUNTIME,
            message=str(e) or "Permission required",
            retryable=False,
            provider=provider,
            details={"exception_type": type(e).__name__},
        )
    if isinstance(e, ValueError):
        return AgentError(
            code=AgentErrorCode.INTERNAL_ERROR.value,
            category=AgentErrorCategory.RUNTIME,
            message=str(e) or "Invalid input",
            retryable=False,
            provider=provider,
            details={"exception_type": type(e).__name__},
        )
    return AgentError(
        code=AgentErrorCode.INTERNAL_ERROR.value,
        category=AgentErrorCategory.RUNTIME,
        message=str(e) or type(e).__name__,
        retryable=False,
        provider=provider,
        details={"exception_type": type(e).__name__},
    )


# --- P0-2: 统一事件模型（最小集）---

class AgentEventKind(str, Enum):
    SESSION_STARTED = "session.started"
    TURN_STARTED = "turn.started"
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    TOOL_STARTED = "tool.started"
    TOOL_PROGRESS = "tool.progress"
    TOOL_COMPLETED = "tool.completed"
    APPROVAL_REQUIRED = "approval.required"
    STATE_CHANGED = "state.changed"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    SESSION_STOPPED = "session.stopped"


@dataclass
class AgentEvent:
    """Unified event for watcher, logs, and API. Map provider-specific JSON to this."""
    kind: AgentEventKind | str
    session_id: int | None = None
    provider: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value if isinstance(self.kind, AgentEventKind) else self.kind,
            "session_id": self.session_id,
            "provider": self.provider,
            "payload": self.payload,
        }


# --- P0-3: SessionTransport 显式协议 ---

@runtime_checkable
class SessionTransport(Protocol):
    """Explicit contract for session process wrappers. Replaces duck-typing in manager."""

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def is_running(self) -> bool: ...
    def interrupt(self) -> None: ...
    def get_screen(self) -> str: ...
    def send(self, key: str) -> None: ...
    def sendline(self, text: str) -> None: ...

    def get_session_id(self) -> str | None: ...
    def set_session_id(self, session_id: str | None) -> None: ...


# Optional: processes that support TUI-style input
class SessionTransportTUI(SessionTransport, Protocol):
    def clear_input(self, clear_keys: list[str] | None = None) -> None: ...
    def send_tui(self, text: str, submit: bool = True, submit_delay: float = 0.15) -> None: ...


# --- P1-2: 平台能力模型化 ---

@dataclass
class ProviderCapability:
    """Explicit capability per provider for routing, risk control, and fallback."""
    allow_file_write: bool = True
    allow_command: bool = True
    allow_network: bool = False
    supports_resume: bool = False
    supports_tool_events: bool = False
    supports_usage: bool = False
    supports_json_mode: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "allow_file_write": self.allow_file_write,
            "allow_command": self.allow_command,
            "allow_network": self.allow_network,
            "supports_resume": self.supports_resume,
            "supports_tool_events": self.supports_tool_events,
            "supports_usage": self.supports_usage,
            "supports_json_mode": self.supports_json_mode,
        }


# --- P1-3: 审批流标准化 ---

class ApprovalType(str, Enum):
    FILE_WRITE = "file_write"
    COMMAND_EXEC = "command_exec"
    NETWORK = "network"
    EXTERNAL_SCOPE = "external_scope"


@dataclass
class ApprovalRequired:
    """Standard approval event payload."""
    approval_type: ApprovalType | str
    reason: str = ""
    risk_level: str = "medium"
    provider_payload: dict[str, Any] = field(default_factory=dict)


# --- P2: 统一请求/响应模型 ---

@dataclass
class AgentRequest:
    """Unified request for API kernel. CLI/Telegram/LangChain are facades."""
    request_id: str = ""
    session_id: int | None = None
    provider: str | None = None
    external_session_id: str | None = None
    cwd: str = ""
    mode: str = ""  # create_session | send_turn | interrupt_turn | approve_turn | deny_turn | get_session | list_sessions | stop_session | stream_events
    message: str = ""
    stream: bool = False
    capabilities: dict[str, bool] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResponse:
    """Unified response for API kernel."""
    ok: bool = True
    request_id: str = ""
    session_id: int | None = None
    provider: str | None = None
    state: str = ""
    final_message: str | None = None
    usage: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
