中文 | [English](README.md)

# CodeCLI

**终端 AI 编程工具的统一会话编排器。**

CodeCLI 把 Claude Code、Cursor Agent、OpenAI Codex CLI、OpenCode、Bash 包装到同一个控制层，让你可以同时运行多个 AI 会话，并通过本地终端、Telegram、微信、HTTP 消息桥或 LangChain Tool 统一管理——共用同一套命令体系。

## 解决什么问题

同时开多个 AI CLI 时，你很容易遇到这些情况：

- 每个工具一个终端窗口，切来切去很乱
- 出门在外看不到会话状态
- 工具卡在 `y/n` 确认，不在电脑前没法处理
- TUI 输出在消息 App 里一团乱码
- 不同工具没有统一的管理方式

CodeCLI 把所有 AI 会话放到一个命令入口后面，在哪都能操作。

## 支持的工具

| 工具 | 启动命令 | 默认可执行文件 |
| --- | --- | --- |
| Claude Code | `/claude [cwd]` | `claude` |
| Cursor Agent | `/cursor [cwd]` | `agent` |
| OpenAI Codex CLI | `/codex [cwd]` | `codex` |
| OpenCode | `/opencode [cwd]` | `opencode` |
| Bash | `/bash [cwd] [cmd]` | `bash` |

CodeCLI 不负责安装这些工具——你自己装好，CodeCLI 负责启动、托管和编排。

## 通道

| 通道 | 启动方式 | 用途 |
| --- | --- | --- |
| 本地 CLI | `python main.py cli` | 直接在终端操作 |
| Telegram | `python main.py telegram` | 手机远程控制 |
| 微信 | `python main.py weixin` | 微信扫码远程控制 |
| HTTP | `python main.py http` | 外部系统对接 |
| 嵌入式 Tool / LangChain | `create_tool_adapter()` | 进程内 Agent 集成 |

所有 transport 共用消息路由，但能力和投递行为按通道区分。`python main.py tool` 只是生命周期模式，不是独立 RPC 服务。

## 快速开始

**环境要求：** Python 3.10+，至少安装了一个 AI CLI 工具。

```bash
# 克隆仓库
git clone https://github.com/ax128/CodeCLI.git
cd CodeCLI

# 安装依赖
pip install -r requirements.lock   # 固定版本，便于复现
# 或：pip install -r requirements.txt

# 生成运行时配置（必需）
cp config/codecli.example.json config/codecli.json

# 本地启动
python main.py cli

# 启动 Claude 会话
/claude /path/to/project

# 发送任务
帮我审查这个项目，列出潜在问题

# 查看状态
/status

# 查看输出
/output
```

### 通过 Telegram 远程控制

1. 在 [@BotFather](https://t.me/BotFather) 创建 Bot，拿到 Token
2. 复制配置：`cp config/codecli.example.json config/codecli.json`
3. 选择一个 Telegram 配置名 `<name>`（例如 `agent`），并把 `default_channel.chat` 设为 `<name>`
4. 设置 `channels.telegram.<name>.enabled=true`，并填写 `botToken`
5. 若 `chatId` 为空，运行 `python main.py telegram` 后在 120 秒内向 Bot 发送任意消息即可自动发现并写回 `chatId`
6. 可选：设置 `channels.telegram.<name>.bindToken`（或 `bindTokenEnv`）后，需改为发送 `/bind <token>` 完成绑定，防止发现期间被他人抢先绑定
7. 如需启用 `/file`，把 `fileTransferPassword` 设置为强且非占位的口令；留空即禁用文件传输

### 通过微信远程控制

```bash
python main.py weixin
# 首次运行：终端直接显示二维码（先装依赖：pip install -e .[weixin]，或 pip install Pillow qrcode），用微信扫码登录，凭据自动保存
# 后续运行：直接连接，无需重复扫码
```

也可以单独登录：`python -m cli_orchestrator.weixin_login`

微信通道默认返回精简版移动端 `/help`；如需 Cursor 高级命令，使用 `/help cursor`。

注意：微信通道目前仅支持文本消息（不支持图片/文件/语音等媒体）。

### 通过 HTTP bridge 远程控制

1. 在 `config/codecli.json` 中设置 `channels.http.<name>.enabled=true`
2. 配置强 `authToken`，或配置 `authTokenEnv` 并确保对应环境变量存在；使用内联 token 时须把 `authTokenEnv` 留空
3. 运行 `python main.py http`（使用 `default_channel.http`）或 `python main.py http:<name>`
4. POST 消息并轮询事件（模板默认 `127.0.0.1:8787`、`/message`、`/events`；鉴权通过 `X-CodeCLI-Token` 或 `Authorization: Bearer ...`；均可在 config 中调整）：

```bash
# 发送一条消息
curl -sS -X POST "http://127.0.0.1:8787/message" \
  -H "Content-Type: application/json" \
  -H "X-CodeCLI-Token: <authToken>" \
  -d '{"sender":"alice","text":"/status"}'

# 拉取事件（会 drain 掉该 sender 的队列）
curl -sS "http://127.0.0.1:8787/events?sender=alice" \
  -H "X-CodeCLI-Token: <authToken>"
```

返回值：`POST /message` 返回 `{"ok": true, "accepted": true, "channel_key": "..."}`；`GET /events` 返回 `{"ok": true, "events": [{"text": "...", ...}]}`（events 会被 drain）。

未消费事件按 sender 受 `maxEventsPerSender` 限制（默认 100，超出丢最旧）。设置
`eventsStorePath` 可让队列跨重启持久化；留空则只保存在内存。当前投递属于 best effort：
内存中的 pending reply、事件队列和临时 sender 注册均有上限，可能因过期、容量压力、
通道关闭或连续传输失败而被丢弃。

### 服务器部署

```bash
./start.sh telegram        # Telegram 后台常驻
./start.sh weixin          # 微信后台常驻
./start.sh                 # 用配置文件的默认通道
```

这个 Bash/Linux 脚本会用 `nohup` 启动实例，把 PID、Linux 进程启动时间 token 和日志
写入 `logs/`，并自动 `tail -f logs/codecli.out`。它只会停止本 checkout 记录且 `/proc`
能核对工作目录、精确 Python argv 和已存启动 token 的进程；身份无法验证时会直接退出，
不删除 PID 文件，也不启动重复实例。按 Ctrl+C 只退出日志查看，CodeCLI 继续运行。

## 核心功能

**多会话并行** — 同时运行多个 AI 会话，用 `/use <id>` 切换，用 `/1 text` 直接向指定会话发消息。

**输出清洗** — 自动去除 TUI 边框、ANSI 控制码、spinner 动画。Telegram 和微信默认静默发送并等待有效结果；HTTP 保留显式请求确认。

**输出模式控制** — `result` 模式（默认）只投递完成结果；`stream` 模式投递增量更新；automatic policy 对测试命令等长任务自动切换为 `stream`。

**按键注入** — `/enter`、`/esc`、`/tab`、`/y`、`/n`、`/key ctrl+c`——远程处理确认提示和 TUI 导航。

**状态检测** — 自动识别 `running`、`idle`、`completed`、`need_confirmation`、`error`、`stopped`。

**跨通道归属** — 会话记录启动它的通道，用 `/handoff` 和 `/claim` 在通道间转交归属权。

**消息验证门控** — 可选的密码保护，支持 TTL 和启动宽限期。

**LangChain 集成** — 可作为 LangChain Tool 或 LangGraph ToolNode 使用，返回结构化数据，包含 `status_hint`、`next_suggested_commands` 和归一化会话状态。

## 命令速查

下表只提供摘要。别名、Cursor 高级命令、通道差异和错误行为见
[完整命令参考](docs/command-reference.md)。

| 分类 | 命令 |
| --- | --- |
| **启动** | `/claude`、`/cursor`、`/codex`、`/opencode`、`/bash`、`/start <cmd>` |
| **发送** | 直接输入文本、`/1 text`、`/send [id\|#id] [--output result\|stream] <text>`、`/send [id] -- <text>` |
| **确认** | `/y`、`/n`、`/enter`、`/esc`、`/tab`、`/key <name>` |
| **监控** | `/status`、`/output`、`/screen`、`/logs`、`/watch`、`/list`、`/all` |
| **模式** | `/mode [id] [result\|stream]` |
| **管理** | `/use <id>`、`/stop`、`/stopall`、`/kill <id>`、`/restart` |
| **路径** | `/cd`、`/pwd`、`/ls [--all] [path]`、`/paths`、`/cat <file>` |
| **归属** | `/owner`、`/handoff`、`/claim` |
| **系统** | `/ping`、`/info`、`/help`、`/reboot`、`/exit` |

所有带 `[id]` 的命令省略时默认作用于当前活跃会话。

## 配置

```bash
cp config/codecli.example.json config/codecli.json
```

`config/codecli.json` 对所有模式都是必需的。Telegram 和 HTTP 通道必须把对应配置段的 `enabled` 设为 `true` 才会启动（HTTP 还要求通过 `authToken` 或 `authTokenEnv` 提供强且非占位的 token）。

`config/codecli.json` 主要配置段：

| 配置段 | 作用 |
| --- | --- |
| `default_channel` | 默认启动的通道 |
| `channels.telegram` | Bot Token、Chat ID、文件传输口令 |
| `channels.weixin` | 微信 Token、Account ID（扫码后自动填入） |
| `channels.http` | HTTP 桥监听地址、端口、鉴权口令 |
| `cli_path` | 覆盖各工具的可执行文件路径 |
| `security.verification` | 可选的消息密码门控 |
| `output_policy.rules` | 自定义自动输出模式规则 |
| `worked_path` | 已保存的目录别名（`p1`、`p2`、...） |

完整模板见 `config/codecli.example.json`。

## LangChain / Tool 集成

LangChain 是可选依赖，不包含在 `requirements.txt` / `requirements.lock` 中。使用 `create_langchain_tool(...)` 前需自行安装（例如 `pip install langchain pydantic`）。

```python
from cli_orchestrator import create_langchain_tool

tool = create_langchain_tool(response_format="content")
result = tool.invoke({"message": "/claude /workspace/project"})
print(result["reply_text"])
print(result["active_session"])
```

LangGraph `ToolNode` 用 `response_format="content_and_artifact"`。完整结构化返回和
best-effort 投递限制见[嵌入式 Tool API 契约](CODECLI_TOOL.md)。

## 文档

- [命令参考](docs/command-reference.md) — 命令、别名、路径与通道行为
- [架构](docs/architecture.md) — 模块职责、数据流与当前限制
- [嵌入式 Tool API](CODECLI_TOOL.md) — Python/LangChain 契约和返回结构
- [审计提示词](docs/audit-prompt.md) — 项目专用审查清单

## 架构

`Chat` 把各通道消息送入共享命令和 session 层，`SessionManager` 负责生命周期与有序通知。
Provider adapter 会选择 structured headless subprocess（Claude、Cursor、Codex、OpenCode）
或 PTY transport（主要是 Bash 和自定义命令）。通道能力和现存兼容逻辑详见
[架构文档](docs/architecture.md)。

## 开发检查

先安装可选开发工具链：

```bash
pip install -e ".[dev]"
```

再运行与改动相关的检查：

```bash
python -m compileall cli_orchestrator      # 编译检查
python -m pip check                        # 依赖检查
python -m mypy cli_orchestrator            # 静态类型检查
python -m pytest                           # 测试套件
```

发布前使用的完整门禁为：

```bash
python -m compileall -q cli_orchestrator
python -m mypy cli_orchestrator
python -m pytest --cov=cli_orchestrator --cov-report=term
pip-audit -r requirements.lock
python -m build
```

`tests/` 下的测试套件记录了预期的行为契约（命令、通道、进程包装、安全边界）。

## 安全提示

- 不要提交 `config/codecli.json`——里面可能包含真实的 Token 和密码
- `config/codecli.example.json` 是安全的模板，可以提交
- `logs/` 和 `sessions/` 属于本地运行时数据，不应作为发布内容
- 消息验证门控为远程通道提供可选的密码保护
- 嵌入式 Tool API 会绕过消息门控（用于进程内程序化调用）
- Telegram `fileTransferPassword` 留空即禁用 `/file`；禁止使用 `CHANGE_ME`
- Claude 会话使用 `--permission-mode acceptEdits` 加显式 `--allowedTools` 白名单
  （`Read,Write,Edit,Glob,Grep,Bash,WebFetch`）启动，而不是 `bypassPermissions`。
  白名单之外的工具仍会触发确认提示，CodeCLI 会把它呈现为 `need_confirmation`。
  该列表在 `cli_orchestrator/tools/claude.py`（`CLAUDE_ALLOWED_TOOLS`）单点定义，
  交互启动、print 模式与会话进程共用；需要更严格的策略就改这一处。
- 微信 `token` 可以通过 `channels.weixin.<name>.tokenEnv`（环境变量名）带外提供，
  与 HTTP 通道的 `authTokenEnv` 一致

## License

MIT License，详见 `LICENSE`。
