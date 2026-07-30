# CodeCLI Architecture

本文档是项目结构、模块职责和当前实现边界的事实来源。命令行为见
[command-reference.md](command-reference.md)，嵌入式 Tool API 契约见
[CODECLI_TOOL.md](../CODECLI_TOOL.md)。

## 总体结构

```text
codecli/
├── main.py
├── README.md
├── README_CN.md
├── CODECLI_TOOL.md
├── docs/
│   ├── architecture.md
│   ├── command-reference.md
│   ├── audit-prompt.md
│   └── archive/                # 带日期的历史审计资料，不再维护
├── config/
├── tests/
└── cli_orchestrator/
    ├── __main__.py
    ├── chat.py
    ├── channels.py
    ├── command_dispatch.py
    ├── config.py
    ├── io_utils.py
    ├── manager.py
    ├── process.py
    ├── protocol.py
    ├── logger.py
    ├── models.py
    ├── store.py
    ├── telegram_bot.py
    ├── http_channel.py
    ├── weixin_channel.py
    ├── weixin_auth.py
    ├── weixin_login.py
    ├── langchain_tool.py
    ├── tool_runtime.py
    ├── adapters.py
    ├── detector.py              # 未接入生产调用链的旧状态检测实现
    ├── commands/
    ├── chat_features/
    ├── manager_features/
    ├── parsers/                 # 预留解析协议，尚未接入 provider 运行链
    └── tools/
```

`config/codecli.json`、`logs/` 和 `sessions/` 是本地运行时数据，不是源代码或发布文档。

## 模块职责

- `main.py` / `cli_orchestrator/__main__.py`
  程序入口、信号处理和最终 session 清理；通道选择委托给 `Chat.run()`。

- `cli_orchestrator/chat.py`
  统一消息门面。负责通道 bootstrap、命令接入、active session、消息验证、ownership、
  pending send、output policy 和 Tool 结构化返回。

- `cli_orchestrator/channels.py`
  `ChannelRegistry` / `ChannelContext` 能力注册中心，记录富文本、reply markup、未知 slash
  fallback、文件传输和静默确认等能力。当前仍保留 `is_tg` 兼容参数和少量 Telegram
  分支，完全 capability-driven 是目标态而非已完成状态。

- `cli_orchestrator/commands/` / `cli_orchestrator/chat_features/`
  命令路由与 Chat 辅助能力。前者按 provider、session、workspace、system 拆分；后者承载
  help、路径、文件、消息门控和 provider 启动辅助。

- `cli_orchestrator/manager.py` / `cli_orchestrator/manager_features/`
  session 生命周期、统一事件队列、watch、通知、状态迁移和显式恢复能力。默认启动流程
  不调用 `restore_sessions()`。

- `cli_orchestrator/process.py` / `cli_orchestrator/tools/`
  provider 传输和适配。Claude、Cursor、Codex、OpenCode 主要使用逐轮 headless/structured
  subprocess；Bash 和自定义命令主要使用 `pexpect` + `pyte` PTY。provider 事件解析当前
  仍主要在 `process.py`，不是独立 parser 层。

- `cli_orchestrator/protocol.py` / `cli_orchestrator/models.py`
  当前实际使用的错误、事件、transport、provider capability 和状态模型。`AgentRequest`、
  `AgentResponse`、审批模型以及 `parsers/` 仍是预备结构，不构成已落地的统一 API kernel。

- `cli_orchestrator/config.py` / `cli_orchestrator/io_utils.py` / `cli_orchestrator/store.py`
  配置校验、原子写和 session 元数据持久化。

- `cli_orchestrator/telegram_bot.py`
  Telegram Bot API 长轮询、消息/文档发送、chat 绑定和命令菜单。

- `cli_orchestrator/http_channel.py`
  stdlib HTTP/JSON adapter，负责 token 鉴权、sender/message 映射和 sender 级事件队列。

- `cli_orchestrator/weixin_channel.py` / `weixin_auth.py` / `weixin_login.py`
  WeChat 二维码登录、凭据保存、长轮询、context token 和文本消息发送。

- `cli_orchestrator/langchain_tool.py` / `tool_runtime.py`
  进程内 Tool/LangChain adapter、动作分类、建议命令和状态提示。`python main.py tool`
  只启动同一 `Chat` 对象的生命周期循环，不提供 IPC、HTTP 或 stdin 请求协议。

## 入口与数据流

CLI、Telegram、HTTP 和 WeChat transport，以及进程内 Tool adapter，最终都调用
`Chat._handle_message()`：

```text
channel transport / embedded adapter
  -> Chat._handle_message()
  -> command router or direct session send
  -> SessionManager
  -> ToolAdapter + process transport
  -> state/watch/turn callbacks
  -> originating channel reply callback
```

通道差异由 `ChannelContext` 能力和 transport callback 处理：

- Telegram：HTML、reply markup、未知 slash fallback、Markdown 文件传输、静默发送确认。
- WeChat：文本、未知 slash fallback、静默发送确认；不支持媒体或富文本。
- HTTP：同步接受请求并通过 `/events` 轮询回复；保留即时发送确认。
- CLI：终端文本输入输出。
- Tool：进程内同步调用返回结构化 payload，异步通知暂存在内存 buffer 中。

## Ownership 与投递

- 新 session 的启动通道成为 control owner 和 result owner。
- `/handoff` / `/claim` 改变默认 ownership，不覆盖一条已发送消息的来源信息。
- output mode 优先级为：单次 `/send --output` > session `/mode` > automatic policy > `result`。
- `/watch` 是显式高噪声旁路，不是 output mode 的别名。

当前投递是 **best effort**，不是持久化 exactly-once 保证：

- pending send 只存在内存中，并有 TTL/容量限制。
- Tool async buffer 也只存在内存中，但当前没有 TTL 或容量限制；调用方长期不轮询会导致内存增长，进程重启会丢失内容。
- 通道注销、事件队列满或连续发送失败可能丢弃通知或结果。
- HTTP 每 sender 队列默认最多 100 条事件；临时 HTTP sender / WeChat user 状态还受
  256 条目和 1 小时 idle TTL 限制。逐出会删除该 sender 的未消费 HTTP 事件。

需要无损投递时，应另行实现结果与 pending 的稳定绑定、持久 outbox、ACK 和 dead-letter
查询；不能把当前内存队列描述为无漏投保证。

## 协议标准化状态

已落地：

- `AgentError` / `AgentEvent`
- `SessionTransport`
- `ProviderCapability` 状态暴露
- legacy `State` 到 `SessionState` / `TurnState` 的映射

尚未落地：

- `AgentRequest` / `AgentResponse` 作为所有通道的统一请求边界
- `ApprovalRequired` 驱动实际审批流程
- `parsers/` 解析 provider 事件
- HTTP 与 Tool 共用完全一致的 response envelope

在这些结构获得生产消费者前，应把它们视为候选设计，避免据此宣称 provider parsing
已经解耦。

## 新增 Channel 的改动面

1. 在 `chat.py` 添加 transport bootstrap 并注册 `kind`、capability 和 metadata。
2. 实现 reply callback；富文本、交互控件或文件传输必须显式声明能力。
3. 在 `config.py` 和配置模板增加该 transport 的 typed 配置边界。
4. 增加通道级启动、错误、关闭及路由测试。

通常不需要修改 `SessionManager`、provider process 或 ToolAdapter；若新通道要求可靠投递、
持久队列或不同认证模型，则应先定义跨层契约，不能只在 `Chat` 中增加特例。
