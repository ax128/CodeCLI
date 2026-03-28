"""
Cursor Agent CLI adapter.

Cursor CLI exposes a documented non-interactive interface via `agent -p` with
`--output-format stream-json`, `--stream-partial-output`, and `--resume`.
For CodeCLI that path is more reliable than scraping the interactive TUI.

Relevant docs:
- https://cursor.com/docs/cli/using
- https://cursor.com/docs/cli/reference/output-format
- https://cursor.com/docs/cli/reference/permissions
"""

import re

from ..protocol import ProviderCapability
from . import ToolAdapter, register


class CursorAdapter(ToolAdapter):
    def __init__(self):
        super().__init__(
            name="cursor",
            command="agent",
            capability=ProviderCapability(
                allow_file_write=True,
                allow_command=True,
                allow_network=False,
                supports_resume=True,
                supports_tool_events=True,
                supports_usage=False,
                supports_json_mode=True,
            ),
            args=[],
            tui=False,
            clear_keys=[],
            submit_delay=0.1,
            prompt_re=r"[>❯\$]\s*$",
            patterns={
                "need_confirmation": [
                    r"Waiting for user input",
                ],
                "completed": [
                    r"Task completed",
                    r"Let me know",
                    r"anything else",
                ],
                "error": [
                    r"(?:^|\s)Error:",
                    r"Failed to (?:connect|load|start)",
                    r"Could not connect",
                    r"workspace not found",
                    r"permission denied",
                    r"API\s+(?:error|limit|timeout)",
                ],
                "waiting_input": [
                    r"Waiting for user input",
                    r"What.*(?:do|help|like)",
                    r"How can I help",
                ],
                "running": [
                    r"Thinking\.\.\.",
                    r"Read\s",
                    r"Running\s",
                    r"Writing\s",
                    r"Editing\s",
                    r"Deleting\s",
                    r"Finding files",
                    r"Searching content",
                    r"Listing directory",
                    r"Updating plan",
                    r"Using\s",
                ],
            },
            chrome_patterns=[
                re.compile(r"^\s*●?\s*Tip\s", re.IGNORECASE),
                re.compile(r"^\s*\d+\.\d+\.\d+\s*$"),
            ],
        )

    def create_process(self, command: str, cwd: str):
        from ..process import CursorSessionProcess

        return CursorSessionProcess(command, cwd)

    def supports_json_mode(self) -> bool:
        return True

    def json_command(self, prompt: str, cwd: str) -> list[str]:
        return [
            "agent",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--stream-partial-output",
            "--force",
        ]


_adapter = CursorAdapter()
register(_adapter)
