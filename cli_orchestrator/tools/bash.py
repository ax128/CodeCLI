"""
Bash shell adapter.

Interactive bash session managed as a CodeCLI session, just like Claude/Cursor/Codex/OpenCode.
Uses pexpect PTY (CLIProcess) for full interactive shell with persistent state —
cd, conda activate, export, etc. all persist within the session.

Usage:
  /bash                  — start bash in current directory
  /bash <cwd>            — start in specified directory
  /bash <cwd> <cmd>      — start and immediately run a command
  Then type commands directly to interact with the bash session.
"""

from ..protocol import ProviderCapability
from . import ToolAdapter, register


class BashAdapter(ToolAdapter):
    def __init__(self):
        super().__init__(
            name="bash",
            command="bash",
            capability=ProviderCapability(
                allow_file_write=True,
                allow_command=True,
                allow_network=True,
                supports_resume=False,
                supports_tool_events=False,
                supports_usage=False,
                supports_json_mode=False,
            ),
            args=[],
            tui=True,  # 交互式 PTY，用 CLIProcess + pexpect
            clear_keys=[],
            submit_delay=0.05,
            interrupt_keys=["ctrl+c"],  # bash: Ctrl+C 中断当前命令
            prompt_re=r"[\$#>]\s*$",
            patterns={
                "completed": [],       # bash 没有 "完成" 概念，命令执行完回到 prompt 就是 idle
                "error": [
                    r"(?:^|\s)error[:!]\s",
                    r"command not found",
                    r"No such file or directory",
                    r"Permission denied",
                    r"segmentation fault",
                ],
                "waiting_input": [
                    r"[\$#>]\s*$",     # bash prompt
                ],
                "running": [],
            },
            chrome_patterns=[],
        )


_adapter = BashAdapter()
register(_adapter)
