# CodeCLI Tool Mode

This document is for agents and tool runtimes that use CodeCLI through the `tool` channel or the LangChain-compatible tool wrapper.

## What Tool Mode Is

CodeCLI exposes the same message handling entrypoint used by CLI and Telegram as a reusable tool interface.

- Shared entry: `Chat._handle_message()`
- Tool wrapper: `cli_orchestrator/langchain_tool.py`
- Local tool runtime: `python main.py tool`

Tool mode does not change the command system. It only changes how input and output are delivered.

## Key Behavior

- A session is created only by explicit start commands such as `/claude <path>`, `/cursor <path>`, `/cursor-plan <path>`, `/cursor-ask <path>`, `/cursor-resume [chat-id] <path>`, `/cursor-worktree [name] <path>`, `/cursor-model <model> <path>`, `/codex <path>`, `/opencode <path>`, `/bash`, or `/start <tool> --cwd <path>` (or `/start <tool> <path>`)
- **In tool mode, AI CLI session startup requires an explicit working directory (path).** This applies to `/claude`, `/cursor`, `/cursor-plan`, `/cursor-ask`, `/cursor-resume`, `/cursor-worktree`, `/cursor-model`, `/codex`, `/opencode`, and `/start <tool> --cwd <path>`. Examples: `/claude /workspace/project`, `/cursor-plan /workspace/project`, `/cursor-model gpt-5 /workspace/project`, `/start claude --cwd /workspace/project`. If you omit the path, you will get a clear error message. In CLI and Telegram channels, path remains optional. `/bash` may still use the current default working directory.
- No previous session is auto-restored on startup, reboot, or stop
- Tool output is returned as a structured object with `reply_text`, `replies`, `active_session`, and `status_hint`
- When an active session exists, `active_session` also exposes default/effective output mode and source so a tool caller can see whether the current behavior came from session default, explicit override, or automatic policy
- Messages that are actually sent to a CLI session are recorded by the message center; when the session turn completes, the turn response is delivered only to the channel that sent that message (no duplicate or missed delivery)
- Tool mode bypasses the message verification gate so agents are not blocked by password prompts
- Existing commands like `/send`, `/status`, `/logs`, `/watch`, `/cd`, `/paths` still work
- `python main.py tool` starts a non-blocking local runtime and does not read stdin for requests

## Recommended Usage Pattern

When using CodeCLI as a tool, follow this flow:

1. Start a session with an **explicit path** for AI CLI tools (required in tool mode), e.g. `/claude /workspace/project`, `/cursor-plan /workspace/project`, `/cursor-model gpt-5 /workspace/project`, `/codex /path/to/repo`, or `/start claude --cwd /workspace/project`. Optionally set default dir first with `/cd <path>`.
2. Send normal task messages after the session exists.
3. Use `/status`, `/output`, `/logs`, `/watch` as needed.
4. When done, use `/stop` to interrupt the current task, `/kill` to destroy a session, or `/stopall` to interrupt all managed tasks. Embedded tool mode does not support terminating the host process with `/exit` or rebooting with `/reboot`.

If no active session exists, plain text input will not create one automatically. If you start an AI CLI session without a path in tool mode, including the Cursor advanced start commands, the tool will return an error asking you to supply the working directory.

## LangChain Example

```python
from cli_orchestrator import create_langchain_tool

codecli_tool = create_langchain_tool(response_format="content")

print(codecli_tool.invoke({"message": "/claude /mnt/d/agent_work/codecli"})["active_session"])
print(codecli_tool.invoke({"message": "Review this project and summarize risks."})["status_hint"])
print(codecli_tool.invoke({"message": "/status"})["reply_text"])
```

For LangChain Agent / LangGraph `ToolNode`, prefer the official content + artifact mode:

```python
from cli_orchestrator import create_langchain_tool

codecli_tool = create_langchain_tool(
    response_format="content_and_artifact",
)

# Direct invoke returns content only; the full structured payload is attached as artifact
# when the tool is executed inside an agent / graph runtime.
print(codecli_tool.invoke({"message": "/status"}))
```

## Adapter Example

```python
from cli_orchestrator import create_tool_adapter

adapter = create_tool_adapter()

print(adapter.invoke("/codex /mnt/d/agent_work/codecli"))
print(adapter.invoke("Add tests for the latest change.")["status_hint"])
print(adapter.invoke("/logs 40")["reply_text"])
print(adapter.invoke("/stop")["reply_text"])
```

## Config Expectations

`config/codecli.json` controls default startup mode.

```json
{
  "default_channel": {
    "default": "tool",
    "chat": "brain_agent"
  }
}
```

Supported default values:

- `cli`
- `codecli`
- `telegram`
- `tool`
- `http`
- `http:<name>` (e.g. `http:ops_bridge`)

## Constraints For Agents

- Do not assume a session already exists
- Do not rely on automatic restoration after restart or reboot
- Prefer explicit startup commands before task prompts
- Prefer `create_tool_adapter()` when you need a structured Python dict on every direct call
- Use `create_langchain_tool(response_format="content")` for backwards-compatible structured direct `invoke()`
- Use `create_langchain_tool(response_format="content_and_artifact")` for LangChain / LangGraph runtimes that support tool artifacts
- Expect structured tool payloads; `reply_text` is the human-readable summary and `active_session` carries current state plus output-policy visibility fields
- Use `kind` and `action` for deterministic branching in the agent loop
- Use `status_hint` as a keep-alive signal when the underlying CLI may continue running for a long time
- Use `next_suggested_commands` as the default shortlist for the next tool call; it is state-aware and changes for `need_confirmation`, `waiting_input`, `completed`, and other session states
- Tool mode does not require `/auth <password>` even if other channels enable message verification
- Expect `async_messages` for messages that arrive after the immediate request window
- Prefer `active_session.session_state` and `active_session.turn_state` when you need more stable branching than the legacy `state` field alone

## Structured Response Shape

This is the payload returned by `create_tool_adapter()` and by `create_langchain_tool(response_format="content")`:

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
    "cwd": "/workspace",
    "running": true,
    "state": "idle",
    "session_state": "ready",
    "turn_state": "completed",
    "display_text": "ready",
    "last_output_preview": "",
    "default_output_mode": "result",
    "default_output_source": "default",
    "default_output_rule": null,
    "effective_output_mode": "stream",
    "effective_output_source": "automatic",
    "effective_output_rule": "builtin:test_command"
  },
  "status_hint": "Session 1 is idle. The request was accepted; poll with /status, /output, /logs, or /watch if you need more progress.",
  "next_suggested_commands": ["/status", "/output", "/logs 50"],
  "next_suggested_reason": "A new session was just created, so the next best step is to inspect readiness or early output.",
  "gate_bypassed": true,
  "error": null
}
```

When the last tool call failed (e.g. session not found, not running), `status` is `"error"`, `ok` is `false`, and `error` is a structured object with `code`, `category`, `message`, `retryable`, and optional `provider` / `provider_code` (see `cli_orchestrator/protocol.AgentError`). Do not infer failure from `reply_text` alone.

When you use `create_langchain_tool(response_format="content_and_artifact")`:

- Tool content is `reply_text` (or `status_hint` when `reply_text` is empty)
- The full structured payload above is returned as the tool artifact
- If LangChain provides runtime metadata, artifact will also include `langchain_runtime.tool_call_id` and simple availability flags for context/state/store

`status_hint` is especially important after startup or message dispatch, because the external CLI may keep working after the tool call returns.
`next_suggested_commands` gives the agent a small deterministic shortlist for the next turn.
`next_suggested_reason` explains why that shortlist is the current best follow-up.
`default_output_source` / `effective_output_source` keep the coarse source (`default`, `session`, `explicit`, `automatic`), while `*_output_rule` carries the specific automatic rule name when one matched.

Common `action` values include `start_session`, `send_message`, `inspect_session`, `inspect_output`, `inspect_logs`, `set_workdir`, `stop_session`, and `stop_all_sessions`.
When a session is waiting for confirmation, the shortlist typically starts with `/y` and `/n`. When a session is waiting for input or has completed, the shortlist shifts toward the next task, logs, or stop commands.

## Demo Script

Demos live under `tests/`. Run from the project root:

```bash
PYTHONPATH=. python tests/langchain_tool_demo.py
```

Prints the structured response payload for a short end-to-end tool sequence.

Full LangChain agent example:

```bash
PYTHONPATH=. python tests/langchain_agent_demo.py
```

Uses `create_agent(...)` and drives CodeCLI as a LangChain tool.

LangGraph `ToolNode` example:

```bash
PYTHONPATH=. python tests/langgraph_toolnode_demo.py
```

Uses `ToolNode` and `tools_condition` so the graph can loop between the model and CodeCLI tool calls.

Multi-turn workflow:

```bash
PYTHONPATH=. python tests/langchain_multi_turn_demo.py
```

Shows repeated tool calls, structured payload per turn, and `next_suggested_commands` / `next_suggested_reason`.

## Good Examples

Tool mode requires an explicit path when starting an AI CLI session:

```text
/claude /mnt/d/agent_work/project
Inspect the test failures and propose a fix.
/status
```

Or with `/start` and `--cwd`:

```text
/start python -m http.server --cwd /tmp
/logs 20
/stop
```

Or a Bash session that intentionally uses the current default working directory:

```text
/cd /mnt/d/agent_work/project
/bash
pwd
```

## Bad Examples

```text
Fix this repository.
```

Reason: no session exists yet.

```text
/reboot
Continue where you left off.
```

Reason: embedded tool mode does not support rebooting the host runtime, and reboot does not restore prior sessions.
