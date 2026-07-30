# CodeCLI Architecture

本文档描述项目结构、模块边界与当前实现状态。README 只保留入口信息，结构细节以本文为准。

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
│   ├── api_standardization_report.md
│   ├── audit-prompt.md
│   ├── audit-report.md
│   └── archive/                # 历史审计快照（不再维护）
│       ├── audit-prompt-v1.md
│       └── audit-report-2026-03-20.md
├── config/
├── logs/
├── sessions/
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
    ├── store.py
    ├── telegram_bot.py
    ├── http_channel.py
    ├── weixin_channel.py
    ├── weixin_auth.py
    ├── weixin_login.py
    ├── langchain_tool.py
    ├── tool_runtime.py
    ├── adapters.py
    ├── models.py
    ├── detector.py
    ├── commands/
    ├── chat_features/
    ├── manager_features/
    ├── parsers/
    └── tools/
```

## 模块职责

- `main.py`
  程序入口，按配置或命令行参数启动 `cli`、`codecli`、`telegram`、`http`、`weixin`、`tool`

- `cli_orchestrator/chat.py`
  统一会话门面与通道运行入口，负责消息接入、命令分发、通道注册、capability-aware reply helper、session ownership 路由策略、output mode 解析（`result` / `stream`），以及 Telegram / HTTP / WeChat / Tool 的 bootstrap

- `cli_orchestrator/channels.py`
  通道边界与能力源：`ChannelRegistry` / `ChannelContext` 显式记录 `kind`、`supports_parse_mode`、`supports_reply_markup`、`allow_unknown_slash_fallback`、`allow_file_transfer`、`quiet_direct_send_ack`

- `cli_orchestrator/http_channel.py`
  第二远程消息渠道的 stdlib HTTP/JSON adapter，负责入站鉴权、消息映射、出站事件轮询与 sender 级 reply callback

- `cli_orchestrator/commands/`
  命令分发层，按 provider、session、workspace、system 四类拆分处理逻辑

- `cli_orchestrator/chat_features/`
  `Chat` 的辅助能力，例如路径索引、文件命令、帮助文案、provider 启动辅助、消息门控

- `cli_orchestrator/manager.py`
  会话生命周期主类，负责启动、停止、状态查询和与 process 层的胶水逻辑

- `cli_orchestrator/manager_features/`
  `SessionManager` 的通知、恢复清理、watcher 循环等内部职责拆分

- `cli_orchestrator/process.py`
  `pexpect` TUI 进程管理与各工具的 structured/headless 会话包装；当前多数 provider 输出解析仍在这里

- `cli_orchestrator/protocol.py`
  统一协议层，定义 `AgentError`、`AgentEvent`、`SessionTransport`、`ProviderCapability`、`AgentRequest`、`AgentResponse`

- `cli_orchestrator/parsers/`
  事件解析抽象层，目前主要提供协议与占位实现，尚未完全取代 `process.py` 内的 provider 解析逻辑

- `cli_orchestrator/tools/`
  各工具适配层：Claude、Cursor、Codex、OpenCode、Bash

- `cli_orchestrator/store.py`
  会话元数据持久化，包括最小 session metadata（如 restore 所需的 output mode）

- `cli_orchestrator/logger.py`
  全局日志与审计字段；全局日志只记录状态与元数据，具体会话输出写入各 session 日志文件

- `cli_orchestrator/langchain_tool.py`
  LangChain Tool 封装与适配器工厂

- `cli_orchestrator/tool_runtime.py`
  Tool 模式下的动作分类、建议命令与状态提示辅助逻辑

## 当前边界说明

- Tool 模式行为与结构化返回以 `CODECLI_TOOL.md` 为准
- 协议层和事件标准化背景见 `docs/api_standardization_report.md`
- 命令行为与对外用法见 `docs/command-reference.md`

## Channel Boundary

- `cli_orchestrator/channels.py` 是消息通道能力的单一事实来源。CLI、Telegram、HTTP、Tool 以及未来的 remote channel 都先注册 `kind + capability`，再进入共享的 `Chat._handle_message()`、command router 和 session orchestration。
- Telegram 专有能力现在收口在 channel boundary 上，而不是散落在共享命令模块里：
  - HTML `parse_mode`
  - reply markup / 快捷键盘
  - unknown slash fallback
  - `/file` Markdown 文件回传
  - direct-send quiet ack（发送后不立刻回 `[session N] sent`）
- HTTP 第二渠道保持 `kind="remote"`：
  - transport、auth、sender/message 字段映射收口在 `http_channel.py` 与 `config.py`
  - `Chat.run_http()` 只负责把 `sender + text` 接入 `_handle_message()`，并把 reply callback 注册进 `ChannelRegistry`
  - 异步结果通过 HTTP `events` 轮询接口回投，而不是修改 `SessionManager` / `process.py`
- session owner / result-owner 同样留在 channel boundary：
  - ownership ledger 存在 `Chat` 层，而不是 `SessionManager`
  - 新 session 默认把启动通道设为 owner / result-owner
  - `/handoff` / `/claim` 只改变默认状态通知归属，不改变 pending-send / turn-complete 对原始发送通道的优先级
- output mode 也留在 channel boundary：
  - `effective mode = per-message override > session default > automatic policy > result`
  - `/send --output ...` 冻结在 `PendingSend` 上，只影响当前一条消息
  - `/mode` 只设置 session 默认 delivery policy，不改变 manager/process 的输出采集方式
  - automatic policy 通过 chat-layer resolver 在高置信测试、全局搜索和明显长任务上切到 `stream`
  - `config.py` 负责把 `output_policy.rules` 校验为 typed schema；`Chat` 只消费归一化规则，不直接解析原始 JSON
  - 短问答、控制输入和普通短任务继续保持 `result` 或默认回退
  - automatic policy 只是 chat-layer resolver 的补充层，不覆盖显式命令
  - `/status`、`/info`、Tool structured response 复用同一份 resolver 事实来源，暴露 `mode + source (+ rule)`，而不是各自重算
  - `/watch` 仍是显式旁路，不是 output mode 的别名
- `commands/` 与 `chat_features/` 里的共享逻辑应该通过 `Chat` 的 channel-aware helper 查询能力，不再自己解析 `telegram:` 前缀或写 `if is_tg` 格式分支。

## 新增 Channel 的改动面

新增消息通道时，优先改这些位置：

1. 在 `chat.py` 的对应入口注册 channel，并声明 `kind` / capability / metadata。
2. 提供该通道的 transport reply callback；如果支持富文本或交互控件，让 callback 明确接受 `parse_mode`、`reply_markup` 等参数。
3. 如需通道专有认证、上传或按钮行为，把实现留在 channel boundary 或 transport adapter，不要扩散到 `SessionManager`、watcher 或 provider transport。

不需要为了新增 channel 去重写这些层：

- `cli_orchestrator/manager.py`
- `cli_orchestrator/manager_features/*`
- `cli_orchestrator/process.py`
- `cli_orchestrator/tools/*`

## 当前实现特征

- CLI、Telegram、HTTP、WeChat、Tool 五个入口共用 `Chat._handle_message()`
- Channel capability 决策统一走 `ChannelRegistry`，共享命令层默认不再直接依赖 Telegram 特例分支
- 会话恢复能力存在于 manager/store 层，但默认启动流程不会自动恢复旧 session
- Tool 模式不会读 stdin；它是一个等待外部调用的本地 runtime
- `parsers/` 仍处于演进中，实际 provider 解析大多尚未迁出 `process.py`
