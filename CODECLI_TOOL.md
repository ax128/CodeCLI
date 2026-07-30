# CodeCLI Embedded Tool API

This document is the public contract for agents that embed CodeCLI through
`create_tool_adapter()` or the LangChain-compatible wrapper.

## Integration Boundary

The supported integration is an in-process Python API:

- Shared message entry: `Chat._handle_message()`
- Structured adapter: `cli_orchestrator.langchain_tool.create_tool_adapter()`
- LangChain wrapper: `cli_orchestrator.langchain_tool.create_langchain_tool()`

`python main.py tool` starts an internal lifecycle wait loop. It does not expose IPC, HTTP,
or stdin JSON, so launching that command in a separate process does not create a callable
tool service.

## Key Behavior

- Only explicit start commands create sessions: `/claude <path>`, `/cursor <path>`,
  `/cursor-plan <path>`, `/cursor-ask <path>`, `/cursor-resume [chat-id] <path>`,
  `/cursor-worktree [name] <path>`, `/cursor-model <model> <path>`, `/codex <path>`,
  `/opencode <path>`, `/bash`, and `/start ... --cwd <path>`.
- In Tool mode, every AI CLI start command requires an explicit working directory.
  `/bash` is the exception and may use the current default directory.
- Plain text never creates a session implicitly.
- Sessions are not restored automatically when a new `Chat` or adapter is created.
- `/stop` interrupts the current task but retains the session.
- `/exit` and `/reboot` return `UNSUPPORTED_OPERATION` instead of terminating the host.
- Tool channels bypass the message verification gate.
- Immediate replies and current state are returned as a structured object. Notifications
  received outside the request window are buffered in memory and returned in
  `async_messages` on a later call.

Delivery is best effort. Pending responses and asynchronous messages exist only in memory.
Pending responses have capacity and TTL limits, while `ToolReplyBuffer` currently has no
capacity or expiry limit; callers should poll often enough to drain it. Process restart or
channel shutdown loses buffered data. Callers that require durable delivery must persist
requests/results outside this adapter or wait for a future outbox/ACK contract.

## Recommended Flow

1. Start an AI CLI session with an explicit path, for example
   `/claude /workspace/project` or `/start codex --cwd /workspace/project`.
2. Send the task as plain text or `/send ...`.
3. Inspect progress with `/status`, `/output`, `/logs`, or `/watch`.
4. Use `/stop` to interrupt work, `/kill <id>` to destroy a session, or `/stopall` to
   interrupt all managed work.

Setting `/cd <path>` changes the default working directory but does not remove the explicit
path requirement for AI CLI starts in Tool mode.

## Direct Adapter

```python
from cli_orchestrator import create_tool_adapter

adapter = create_tool_adapter()

started = adapter.invoke("/codex /workspace/codecli")
print(started["action"], started["active_session"])

sent = adapter.invoke("Add focused tests for the latest change.")
print(sent["status_hint"])

print(adapter.invoke("/logs 40")["reply_text"])
print(adapter.invoke("/stop")["reply_text"])
```

## LangChain

LangChain is optional. Install it separately before creating a LangChain tool.

```python
from cli_orchestrator import create_langchain_tool

codecli_tool = create_langchain_tool(response_format="content")
result = codecli_tool.invoke({"message": "/claude /workspace/codecli"})
print(result["reply_text"])
```

For LangChain Agent or LangGraph `ToolNode`, use content plus artifact mode:

```python
codecli_tool = create_langchain_tool(response_format="content_and_artifact")
```

In this mode, tool content is `reply_text` (falling back to `status_hint`) and the full
structured payload is attached as the artifact. A direct LangChain `invoke()` may expose
content only, depending on the runtime.

When `ToolRuntime.stream_writer` is available, CodeCLI emits input length and action/state
metadata; it does not stream the raw input text. The returned payload still includes the
original `input`, so callers must treat artifacts as potentially sensitive.

## Structured Response

`create_tool_adapter()` and `response_format="content"` return this shape:

```json
{
  "ok": true,
  "status": "ok",
  "kind": "mutation",
  "action": "start_session",
  "channel": "tool:default",
  "input": "/claude /workspace/project",
  "reply_text": "...",
  "replies": ["..."],
  "async_messages": [],
  "active_session": {
    "session_id": 1,
    "tool": "claude",
    "cwd": "/workspace/project",
    "running": true,
    "state": "starting",
    "session_state": "busy",
    "turn_state": "running",
    "display_text": "starting",
    "last_output_preview": "",
    "default_output_mode": "result",
    "default_output_source": "default",
    "default_output_rule": null,
    "effective_output_mode": "result",
    "effective_output_source": "default",
    "effective_output_rule": null
  },
  "status_hint": "Session 1 is starting. The request was accepted; poll with /status, /output, /logs, or /watch if you need more progress.",
  "next_suggested_commands": ["/status", "/output", "/logs 50", "/watch"],
  "next_suggested_reason": "The active session is still running, so status, output, logs, or watch help track progress without interrupting it.",
  "gate_bypassed": true,
  "error": null
}
```

`active_session` is a normalized state subset, not the complete internal `SessionInfo`.
Use `session_state` and `turn_state` for branching; `state` remains for compatibility.

On failure, `ok` is `false`, `status` is `"error"`, and `error` follows
`cli_orchestrator.protocol.AgentError`:

```json
{
  "code": "SESSION_NOT_FOUND",
  "category": "session",
  "message": "Session 99 not found.",
  "retryable": false,
  "provider": null,
  "provider_code": null,
  "details": {}
}
```

Do not infer failure from `reply_text`.

## Action And Kind

Session-creating commands, including `/bash` and Cursor advanced starts, return
`action="start_session"` and `kind="mutation"`. Common actions include:

- `start_session`, `restart_session`, `send_message`
- `inspect_session`, `inspect_output`, `inspect_logs`
- `configure_output_mode`, `set_workdir`, `update_paths`
- `stop_session`, `stop_all_sessions`, `reboot`

Unknown or uncategorized slash commands use `action="command"` and `kind="command"`.
`next_suggested_commands` is state-aware. When no session exists, start suggestions include
an explicit `<path>` placeholder so they remain valid under Tool mode rules.

## Output Policy Fields

`default_output_source` and `effective_output_source` use the coarse values `default`,
`session`, `explicit`, and `automatic`. `*_output_rule` identifies the matching built-in or
configured automatic rule. Precedence is:

```text
per-message /send --output > session /mode > automatic policy > result
```

`/watch` remains a separate explicit subscription.

## Configuration

`config/codecli.json` is required because each adapter creates a normal `Chat` instance.
The adapter reads provider paths, output policy, and other shared settings, but
`default_channel.default` does not need to be `tool`; direct `adapter.invoke()` calls use
the Tool channel explicitly. Do not launch `python main.py tool` expecting a standalone
request endpoint.

## Invalid Examples

```text
Fix this repository.
```

No active session exists, and plain text does not create one.

```text
/claude
```

AI CLI starts require an explicit path in Tool mode.

```text
/reboot
Continue where you left off.
```

Embedded Tool mode cannot reboot the host and does not auto-restore sessions.
