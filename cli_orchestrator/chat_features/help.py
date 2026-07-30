from __future__ import annotations

import html


class ChatHelpMixin:
    @staticmethod
    def _format_duration_compact(seconds: int) -> str:
        if seconds % 3600 == 0:
            return f"{seconds // 3600}h"
        if seconds % 60 == 0:
            return f"{seconds // 60}m"
        return f"{seconds}s"

    @staticmethod
    def _format_duration_zh(seconds: int) -> str:
        if seconds % 3600 == 0:
            return f"{seconds // 3600} 小时"
        if seconds % 60 == 0:
            return f"{seconds // 60} 分钟"
        return f"{seconds} 秒"

    def _reply_help_tg(self, reply_fn):
        verify_hint = ""
        if self._message_gate_enabled():
            ttl_text = self._format_duration_zh(self._get_message_gate_ttl_seconds())
            verify_hint = (
                f"<code>{html.escape(self._get_message_gate_prefix())} &lt;password&gt;</code>"
                f" - 验证（验证一次 {ttl_text}有效）\n"
            )
        reply_fn(
            "<b>Quick Start</b>\n"
            "Tool mode: start commands require <code>&lt;path&gt;</code>, e.g. <code>/claude /workspace/project</code>.\n"
            "<code>/claude [cwd]</code> - Start Claude\n"
            "<code>/cursor [cwd]</code> - Start Cursor\n"
            "<code>/codex [cwd]</code> - Start Codex\n"
            "<code>/opencode [cwd]</code> - Start OpenCode\n"
            "<code>/bash [cwd] [cmd]</code> - 启动 Bash 终端（可附带初始命令）\n"
            "<code>/help cursor</code> - Cursor advanced commands\n"
            "\n<b>Send &amp; Confirm</b>\n"
            f"{verify_hint}"
            "直接打字 - 发到当前会话\n"
            "Telegram 中：已知 <code>/...</code> 走控制命令；未知 <code>/...</code> 会按原文发到当前会话\n"
            "Telegram 默认只在任务完成/确认节点回有效结果，不再立刻回 <code>[session N] sent</code>\n"
            "CLI / Tool 继续保留即时发送确认；如需实时流式输出，请显式使用 <code>/watch</code>\n"
            "输出优先级：<code>/send --output</code> &gt; <code>/mode</code> &gt; automatic policy &gt; <code>result</code>\n"
            "automatic policy 会对高置信测试、搜索和长任务自动放大到 <code>stream</code>；显式 <code>/send --output</code> / <code>/mode</code> 仍更高\n"
            "automatic policy 只补充当前 turn 的粒度判断，不会替代显式 <code>/watch</code>\n"
            "<code>/status</code> / <code>/info</code> 现在会显示当前 output mode 的 source；automatic 命中时可看到内建规则或配置规则名\n"
            "<code>/1 text</code> - 发到会话1\n"
            "<code>/2 text</code> - 发到会话2\n"
            "<code>/y /a [id]</code> - 确认(y)\n"
            "<code>/n /q [id]</code> - 拒绝(n)\n"
            "<code>/send [id|#id] [--output result|stream] text</code> - 发送消息\n"
            "<code>/send &lt;id&gt; -- text</code> - 发到指定会话（消除数字歧义）\n"
            "<code>/mode [id] [result|stream]</code> - 查看或设置 session 默认 output mode\n"
            "<code>/enter [id]</code> - 回车\n"
            "<code>/esc [id]</code> - Esc键\n"
            "<code>/tab [id]</code> - Tab键\n"
            "<code>/key [id] name</code> - 其他按键\n"
            "\n<b>Monitor</b>\n"
            "<code>/s [id]</code> - 状态\n"
            "<code>/o [id]</code> - 最近输出\n"
            "<code>/screen [id]</code> - TUI屏幕\n"
            "<code>/l</code> - 列出会话\n"
            "<code>/all</code> - 所有会话详情\n"
            "<code>/logs [id] [n]</code> - 日志 (<code>/log</code>, <code>/lg</code>)\n"
            "<code>/watch [id]</code> - 订阅实时输出\n"
            "<code>/unwatch [id]</code> - 取消订阅\n"
            "<code>/owner [id]</code> - 查看当前 owner / result-owner\n"
            "<code>/claim [id]</code> - 显式接管可认领会话\n"
            "<code>/handoff [id]</code> - 释放 owner，允许其他通道 claim\n"
            "<code>/paths</code> - 工作目录别名 (<code>p1</code>, <code>p2</code>)\n"
            "<code>/pathadd path</code> - 手动添加工作目录\n"
            "<code>/pathdel pN</code> - 删除一个目录别名\n"
            "<code>/pathclear</code> - 清空目录别名\n"
            "<code>/cat &lt;file&gt; [from N] [grep 关键词]</code> - 查看文件内容（带行号）\n"
            "<code>/file path password</code> 或 <code>/file pN subpath password</code> - 推送 Markdown 文件\n"
            "\n<b>Manage</b>\n"
            "<code>/use id</code> - 切换会话\n"
            "<code>/i [id]</code> - 中断(Ctrl+C)\n"
            "<code>/r [id]</code> - 重启\n"
            "<code>/stop [id]</code> - 中断当前任务（session 保留）\n"
            "<code>/stopall</code> - 中断所有任务\n"
            "<code>/kill &lt;id&gt;</code> 或 <code>/kill all</code> - 销毁会话（从列表移除）\n"
            "\n<b>System</b>\n"
            "<code>/cd path</code> - 设置工作目录\n"
            "<code>/pwd</code> - 当前目录\n"
            "<code>/ls [--all] [path]</code> - 文件列表（默认隐藏 . 开头）\n"
            "<code>/info</code> - 系统信息\n"
            "<code>/ping</code> - 连通测试\n"
            "<code>/reboot</code> - 重启\n"
            "<code>/exit</code> - 退出",
            parse_mode="HTML",
        )

    def _reply_help_weixin(self, reply_fn):
        verify_hint = ""
        if self._message_gate_enabled():
            ttl_text = self._format_duration_zh(self._get_message_gate_ttl_seconds())
            verify_hint = f"验证: {self._get_message_gate_prefix()} <password>（一次有效 {ttl_text}）\n"
        reply_fn(
            "微信常用命令\n"
            "启动: /claude [cwd] | /codex [cwd] | /cursor [cwd]\n"
            "发送: 直接发文本 | /1 text | /2 text | /send [id|#id] text | /send <id> -- text\n"
            "查看: /s [id] | /o [id] | /l | /watch [id]\n"
            "确认: /y [id] | /n [id] | /enter [id] | /i [id]\n"
            "管理: /use id | /stop [id] | /kill <id>\n"
            "路径: /paths | /cd path | /ls [--all] [path] | /cat <file>\n"
            "说明: 微信默认静默发送，只在完成/确认节点回结果\n"
            f"{verify_hint}"
            "更多: /help cursor"
        )

    def _reply_help_cursor_tg(self, reply_fn):
        reply_fn(
            "<b>Cursor Advanced</b>\n"
            "<code>/cursor-plan [cwd]</code> - Start Cursor in plan mode\n"
            "<code>/cursor-ask [cwd]</code> - Start Cursor in ask mode\n"
            "<code>/cursor-resume [chat-id] [cwd]</code> - Resume latest or specific Cursor chat\n"
            "<code>/cursor-worktree [name] [cwd]</code> - Start Cursor in a git worktree\n"
            "<code>/cursor-model &lt;model&gt; [cwd]</code> - Start Cursor with a specific model\n"
            "<code>/cursor-ls</code> - List resumable Cursor chats\n"
            "<code>/cursor-models</code> - List available Cursor models\n"
            "<code>/start cursor ...</code> - Pass official Cursor CLI args directly\n"
            "\nUse <code>/help</code> to return to the common command list.",
            parse_mode="HTML",
        )

    def _reply_help_cursor_weixin(self, reply_fn):
        reply_fn(
            "Cursor 高级命令\n"
            "/cursor-plan [cwd] - 计划模式\n"
            "/cursor-ask [cwd] - 提问模式\n"
            "/cursor-resume [chat-id] [cwd] - 恢复会话\n"
            "/cursor-worktree [name] [cwd] - 在 git worktree 启动\n"
            "/cursor-model <model> [cwd] - 指定模型启动\n"
            "/cursor-ls - 列出可恢复会话\n"
            "/cursor-models - 列出可用模型\n"
            "返回: /help"
        )

    def _reply_help_cli(self, reply_fn):
        verify_hint = ""
        if self._message_gate_enabled():
            ttl_text = self._format_duration_compact(
                self._get_message_gate_ttl_seconds()
            )
            verify_hint = f"Verify: {self._get_message_gate_prefix()} <password> - access lasts {ttl_text} after verification\n"
        reply_fn(
            "Commands that show [id] can target a session; omit it to use the active session.\n"
            "Start:  /claude /cursor /codex /opencode /bash [cwd]\n"
            "        /bash [cwd] [cmd] — Bash 终端（可附带初始命令）\n"
            "        (Tool mode requires path: e.g. /claude <path> or /start claude --cwd <path>)\n"
            f"{verify_hint}"
            "Send:   /1 text | /2 text | direct text | /send [id|#id] [--output result|stream] text | /send <id> -- text\n"
            "        Telegram 默认静默发送，等待 turn 完成/确认节点回结果；CLI / Tool 仍立即回 [session N] sent\n"
            "Mode:   /mode [id] [result|stream] — session 默认 output mode\n"
            "        precedence: per-message override > session default > automatic policy > result\n"
            "        automatic policy: high-confidence tests/search/long tasks -> stream; short asks/control input stay result/fallback\n"
            "        automatic policy 只补充当前 turn 的粒度判断，不替代 /watch\n"
            "        /status 和 /info 会显示当前 output source；automatic 命中时会附带规则名\n"
            "Keys:   /y /a /n /q /enter /esc /tab /key [id] name\n"
            "View:   /s /o /screen /l /all /logs|/log|/lg [id] [lines]\n"
            "File:   /cat <file> [from N] [grep keyword] — 查看文件（带行号）\n"
            "Paths:  /paths | /pathadd <path> | /pathdel pN | /pathclear\n"
            "        use p1/p2/... as saved directory aliases\n"
            "Watch:  /watch [id] — subscribe high-noise live output | /unwatch [id] — unsubscribe\n"
            "Owner:  /owner [id] | /claim [id] | /handoff [id]\n"
            "Manage: /stop [id] — 中断当前任务 | /stopall | /kill <id>|all — 销毁会话\n"
            "        /start <tool|cmd...> [--cwd] | /use <id> | /i /r\n"
            "System: /cd /pwd /ls /info /ping /reboot /exit\n"
            "TG only: /file <path> <password> or /file pN <subpath> <password>\n"
            "More:   /help cursor"
        )

    def _reply_help_cursor_cli(self, reply_fn):
        reply_fn(
            "Cursor advanced commands:\n"
            "  /cursor-plan [cwd] - Start Cursor in plan mode\n"
            "  /cursor-ask [cwd] - Start Cursor in ask mode\n"
            "  /cursor-resume [chat-id] [cwd] - Resume latest or specific Cursor chat\n"
            "  /cursor-worktree [name] [cwd] - Start Cursor in a git worktree\n"
            "  /cursor-model <model> [cwd] - Start Cursor with a specific model\n"
            "  /cursor-ls - List resumable Cursor chats\n"
            "  /cursor-models - List available Cursor models\n"
            "  /start cursor ... - Pass official Cursor CLI args directly\n"
            "Use /help to return to the common command list."
        )
