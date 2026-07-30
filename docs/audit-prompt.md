# CodeCLI 项目专用审计提示词

你是一名高级代码审计工程师，正在审计当前仓库快照中的 **CodeCLI**。你的目标不是复述架构，而是基于真实源码、配置、测试和对外文档，找出 **正确性缺陷、安全边界问题、并发与恢复漏洞、资源管理问题、文档与实现偏差**。请以源码为准，`README.md`、`CODECLI_TOOL.md`、`docs/*.md` 与 `tests/*.py` 只作为行为契约和回归线索，不要反过来假设实现一定正确。

## 审计边界与事实基线

- 仓库语言与运行时：Python `>=3.10`
- 核心运行依赖与版本范围：以 `pyproject.toml` 和 `requirements.txt` 为准
- 可复现运行依赖：以 `requirements.lock` 的当前精确版本为准
- 构建与打包：`setuptools>=68`、`wheel`
- 测试与质量工具：`pytest`、`pytest-asyncio`、`pytest-cov`、`mypy`、`python -m compileall`、`python -m pip check`
- CI：检查当前快照是否有自动化配置；没有 CI 本身不是缺陷，关键是文档不得宣称不存在的质量门禁
- 外部集成：本地 AI CLI 可执行文件、Telegram Bot API、WeChat `ilinkai.weixin.qq.com` HTTP API、本地 HTTP bridge、LangChain tool wrapper、本地文件系统

## 建议优先阅读文件

- `main.py`
- `cli_orchestrator/__main__.py`
- `cli_orchestrator/chat.py`
- `cli_orchestrator/channels.py`
- `cli_orchestrator/command_dispatch.py`
- `cli_orchestrator/commands/`
- `cli_orchestrator/chat_features/`
- `cli_orchestrator/manager.py`
- `cli_orchestrator/manager_features/`
- `cli_orchestrator/process.py`
- `cli_orchestrator/tools/`
- `cli_orchestrator/http_channel.py`
- `cli_orchestrator/telegram_bot.py`
- `cli_orchestrator/weixin_channel.py`
- `cli_orchestrator/weixin_auth.py`
- `cli_orchestrator/langchain_tool.py`
- `cli_orchestrator/tool_runtime.py`
- `cli_orchestrator/config.py`
- `cli_orchestrator/store.py`
- `cli_orchestrator/io_utils.py`
- `cli_orchestrator/logger.py`
- `cli_orchestrator/models.py`
- `cli_orchestrator/protocol.py`
- `config/codecli.example.json`
- `README.md`
- `README_CN.md`
- `CODECLI_TOOL.md`
- `docs/architecture.md`
- `docs/command-reference.md`
- `tests/`

## 功能模块地图

| 模块 | 主要文件 | 职责 | 风险预估 |
|---|---|---|---|
| 启动与进程入口 | `main.py`, `cli_orchestrator/__main__.py`, `start.sh` | 选择通道、启动事件循环、处理信号与退出 | 中 |
| 统一聊天门面 | `cli_orchestrator/chat.py`, `cli_orchestrator/channels.py` | 所有消息统一入口、通道能力、active session、pending send、ownership、output policy | 极高 |
| 命令分发层 | `cli_orchestrator/command_dispatch.py`, `cli_orchestrator/commands/*` | slash 命令解析、provider/session/workspace/system 路由 | 高 |
| 路径/文件/帮助特性 | `cli_orchestrator/chat_features/*` | `/cat`、`/file`、worked_path、help、message gate、provider 启动辅助 | 高 |
| 会话管理 | `cli_orchestrator/manager.py`, `cli_orchestrator/manager_features/*` | session 生命周期、watch、notify、restore、事件队列 | 极高 |
| 进程与协议包装 | `cli_orchestrator/process.py`, `cli_orchestrator/detector.py`, `cli_orchestrator/parsers/*` | PTY 控制、JSON stream 会话、状态识别，以及尚未接入生产链路的预备 parser | 极高 |
| Provider 适配层 | `cli_orchestrator/tools/*`, `cli_orchestrator/adapters.py` | Claude/Cursor/Codex/OpenCode/Bash 的命令、状态、输入策略 | 极高 |
| 配置与持久化 | `cli_orchestrator/config.py`, `cli_orchestrator/store.py`, `cli_orchestrator/io_utils.py` | 配置解析、session 文件、原子写、日志 tail、snapshot | 高 |
| 协议与模型 | `cli_orchestrator/protocol.py`, `cli_orchestrator/models.py`, `cli_orchestrator/logger.py` | 错误模型、事件模型、状态机、日志规范 | 高 |
| Telegram 通道 | `cli_orchestrator/telegram_bot.py` | 长轮询、发送消息、文件发送、chat 绑定 | 高 |
| HTTP 通道 | `cli_orchestrator/http_channel.py` | 入站认证、消息接入、事件回投、事件持久化 | 极高 |
| WeChat 通道 | `cli_orchestrator/weixin_channel.py`, `cli_orchestrator/weixin_auth.py`, `cli_orchestrator/weixin_login.py` | 二维码登录、轮询、消息发送、sync buf/context token | 高 |
| Tool / LangChain 集成 | `cli_orchestrator/tool_runtime.py`, `cli_orchestrator/langchain_tool.py` | 结构化响应、action/kind、tool mode 契约 | 高 |
| 文档与测试契约 | `README.md`, `CODECLI_TOOL.md`, `docs/*.md`, `tests/*.py` | 行为说明、回归意图、实现对照 | 中 |

## A. 项目概要

CodeCLI 是一个基于 Python 3.10+ 的多通道终端 AI CLI 编排器，用统一的 `Chat` 门面把 CLI、Telegram、WeChat、HTTP bridge 和 Tool/LangChain 接口收敛到同一套命令系统。系统核心链路是：消息进入 `Chat._handle_message()` 后，经命令路由和会话所有权逻辑，驱动 `SessionManager` 与 `process.py` / `tools/*.py` 管理的外部 AI CLI 会话，再通过 watch、state change、turn complete 等回调把结果投递回对应通道。项目大量依赖线程、asyncio、锁、队列、文件持久化和外部 CLI/HTTP 协议，因此并发一致性、恢复正确性、认证边界和资源回收是本次审计的高风险重点。除本地 CLI 可执行文件外，系统还直接接入 Telegram Bot API、WeChat HTTP API、本地 HTTP server、配置文件、日志文件和 session 快照文件，因此任何输入校验或状态机失真都可能跨越多个模块放大成用户可见故障。

## B. 功能板块逐一审计清单

### 1. 启动与运行入口

涉及文件：`main.py`、`cli_orchestrator/__main__.py`、`start.sh`

- 业务逻辑正确性：核对默认通道读取、命令行通道覆盖、`http:<name>` / `weixin:<name>` / `tool` 等入口分支是否与文档一致。
- 异常与错误处理：检查 `KeyboardInterrupt`、`SystemExit`、信号处理、子线程异常、重启失败、后台启动失败时是否会留下半启动状态。
- 输入校验：确认非法通道名、空参数、后台脚本中的通道参数和日志路径是否被显式处理而不是隐式回退。
- 安全性：审查 `start.sh` 的旧进程清理、日志暴露、后台启动参数是否可能误杀非本项目进程或泄露敏感运行信息。
- 资源管理：检查退出时是否总能停止托管 session、关闭 HTTP server、关闭 WeChat monitor、回收事件循环和后台线程。

### 2. 配置与运行时数据

涉及文件：`cli_orchestrator/config.py`、`config/codecli.example.json`、`requirements.txt`、`requirements.lock`、`pyproject.toml`

不要读取或引用操作者真实的 `config/codecli.json`；若用户明确授权检查，只报告脱敏后的类型和结构。

- 业务逻辑正确性：核对 `default_channel`、`channels.*`、`security.verification`、`cli_path`、`output_policy.rules`、`worked_path` 的默认值与实现消费方式是否一致。
- 异常与错误处理：检查超大配置、非法 JSON、非 object 根、占位值 `CHANGE_ME`、非法端口、非法 path、非法规则 selector 是否 fail-closed。
- 输入校验：重点验证 `authTokenEnv`、`botToken`、`bindTokenEnv`、`passwordEnv`、`messagePath`、`eventsPath`、`commandMode`、`template` 等字段的类型、归一化与空值处理。
- 安全性：确认敏感配置优先从环境变量读取，不会被写回文档、日志或错误文本；检查启用 HTTP/Telegram file transfer 时占位密钥是否会被拒绝。
- 资源管理：审计配置写回是否原子、是否存在并发覆盖、是否会把运行态脏数据长久写入配置文件。

### 3. 统一消息门面与通道能力

涉及文件：`cli_orchestrator/chat.py`、`cli_orchestrator/channels.py`

- 业务逻辑正确性：检查 `Chat._handle_message()` 对命令、unknown slash fallback、bare command、direct text、tool mode 的分流是否准确。
- 异常与错误处理：核查 `_command_error()`、`_raise_or_reply_exception()`、tool structured error、fallback reply 是否存在吞错、误报成功或重复回包。
- 输入校验：确认空消息、畸形 slash 命令、`/status@bot`、过长文本、数字开头消息、跨通道 active session 查找等边界输入均进入正确路径。
- 安全性：重点审查 `ChannelRegistry` capability 隔离是否可靠，防止 remote/tool/telegram/weixin 共享路径误用富文本、文件发送或 slash fallback。
- 资源管理：检查 `_active`、`_session_ownership`、`_pending_sends`、tool reply buffer、tool lock 的锁保护、过期清理和异常路径回收。

### 4. 命令分发与工作区控制

涉及文件：`cli_orchestrator/command_dispatch.py`、`cli_orchestrator/commands/router.py`、`cli_orchestrator/commands/provider.py`、`cli_orchestrator/commands/provider_parsing.py`、`cli_orchestrator/commands/session.py`、`cli_orchestrator/commands/workspace.py`、`cli_orchestrator/commands/system.py`

- 业务逻辑正确性：逐一核对 `/claude`、`/cursor*`、`/codex`、`/opencode`、`/bash`、`/start`、`/send`、`/mode`、`/logs`、`/watch`、`/kill`、`/reboot` 的解析与行为。
- 异常与错误处理：确认 session 缺失、cwd 非法、provider 不存在、restart/kill/stopall 部分失败、logs 不存在、reboot spawn 失败时的返回是否准确。
- 输入校验：重点检查 `--cwd`、numeric payload / session id 歧义、Cursor 高级子命令、`/start` shell grouping、path alias、`/ls --all [path]` 等边界。
- 安全性：审查 generic `/start` 是否会引入额外命令注入面、tool mode 显式 cwd 约束是否始终生效、系统命令是否在远程通道上过宽。
- 资源管理：检查 `/kill all`、`/stopall`、`/restart`、`/watch` / `/unwatch` 是否正确清理 session、watcher、active state 和输出模式状态。

### 5. 路径、文件读取与文件传输

涉及文件：`cli_orchestrator/chat_features/paths.py`、`cli_orchestrator/chat_features/files.py`

- 业务逻辑正确性：核对 `worked_path` alias、`/cd`、`/paths`、`/cat`、`/file` 的解析、确认流和展示结果是否符合帮助文案。
- 异常与错误处理：检查目录不存在、权限不足、文件过大、二进制文件、行号越界、grep 无结果、Telegram bot 未就绪等失败路径。
- 输入校验：重点审计 `pN` alias、相对路径、绝对路径、`..`、symlink、`.md` 扩展名、密码参数、`from N` / `grep keyword` 的边界值。
- 安全性：必须重点检查 `/file` 的 path traversal、防 symlink 绕过、allowed roots 判定、`hmac.compare_digest` 的使用、真实密码是否可能泄露到日志或错误消息。
- 资源管理：确认大文件读取限制、`_pending_cat` 生命周期、Telegram 附件读取及失败回滚不会造成状态泄漏或内存放大。

### 6. 消息验证与访问控制

涉及文件：`cli_orchestrator/chat_features/message_gate.py`、`cli_orchestrator/chat.py` 中 channel/ownership/output routing 逻辑

- 业务逻辑正确性：核对 message gate 启用条件、启动宽限期、TTL 刷新、tool mode bypass、owner/result-owner/claim/handoff 逻辑是否自洽。
- 异常与错误处理：检查错误密码、prefix 解析失败、quoted password、跨通道 claim、channel 注销后 ownership 残留等路径是否会留下错误状态。
- 输入校验：重点检查 `/auth` 兼容旧字段、新字段、大小写、带 `@bot` 命令、空密码和非字符串密码。
- 安全性：审查 message gate 只跳过 tool mode 是否合理；检查 ownership/pending send 组合是否可能把一条会话结果投递到错误通道。
- 资源管理：确认验证状态、ownership 状态和 active session 状态会在 stop/kill/reboot/channel unregister 后被清理。

### 7. 会话生命周期、通知与恢复

涉及文件：`cli_orchestrator/manager.py`、`cli_orchestrator/manager_features/notify.py`、`cli_orchestrator/manager_features/watcher.py`、`cli_orchestrator/manager_features/restore.py`

- 业务逻辑正确性：审查 `start_cli()`、`send()`、`send_key()`、`interrupt()`、`stop()`、`restart()`、`kill()`、`restore_sessions()`、watch/notify/turn-complete 顺序是否正确。
- 异常与错误处理：检查 watcher setup 失败、proc 已停止、rollback stop 失败、restore 遇到坏 session 文件、事件队列满、watch 回调异常等路径。
- 输入校验：核对最大 session 数、事件队列容量、restore TTL、状态迁移、output baseline 维护、`SessionTransport` 契约校验。
- 安全性：重点审查 stored pid 清理是否 fail-closed、防 PID reuse 误杀、跨通道 watch 推送是否会泄露其他用户会话结果。
- 资源管理：必须检查 task cancel、snapshot 删除、stopped session 惰性清理、事件队列背压、日志写入、watcher 退出和长任务 pending 的生命周期。

### 8. 进程传输层与外部 CLI 包装

涉及文件：`cli_orchestrator/process.py`、`cli_orchestrator/detector.py`、`cli_orchestrator/parsers/__init__.py`

- 业务逻辑正确性：分别审查 `CLIProcess` 与 `_BaseJsonSessionProcess` 的启动、发送、读取、interrupt、stop、resume/session id/thread id 逻辑。
- 异常与错误处理：检查 `pexpect.TIMEOUT/EOF`、`subprocess.Popen` 失败、JSON decode 错误、非零退出、interrupt/terminate/kill 超时、stdout 异常编码处理。
- 输入校验：重点验证命令拆分、executable 存在性检查、JSON line 解析、tool event 结构解析、turn output/reset 语义、空输出与残缺输出边界。
- 安全性：确认日志摘要不包含 prompt 正文；检查是否过度信任外部 CLI JSON 字段，导致状态伪造、session id 注入或结果串线。
- 资源管理：审计 `_request_proc`、`_output_queue`、`_pending_inputs`、screen buffer、线程 drain 循环和 stop 后子进程回收，防止僵尸进程与内存泄漏。

### 9. Provider 适配器与协议漂移风险

涉及文件：`cli_orchestrator/tools/__init__.py`、`cli_orchestrator/tools/claude.py`、`cli_orchestrator/tools/cursor.py`、`cli_orchestrator/tools/codex.py`、`cli_orchestrator/tools/opencode.py`、`cli_orchestrator/tools/bash.py`、`cli_orchestrator/adapters.py`

- 业务逻辑正确性：检查每个 adapter 的 `command`、`args`、`tui/json mode`、`send_message()`、`detect_state()`、`process_output()`、`interrupt_keys` 是否匹配当前外部 CLI 契约。
- 异常与错误处理：重点核查 provider JSON/TUI 格式变化时是否会误判 completed/idle/need_confirmation，或把错误输出当正常完成。
- 输入校验：核对 build_command、CLI path override、resume 参数、workspace 参数解析、tool capability 声明是否与实际执行行为一致。
- 安全性：重点审查 `ProviderCapability` 是否真实反映命令/写文件/网络权限，避免在远程控制场景下把高危能力错误暴露为低风险能力。
- 资源管理：确认 adapter 输出清洗和状态检测不会导致无限日志、过度轮询、重复状态转换或 preview 错删用户真实结果。

### 10. 协议、模型、持久化与日志基础设施

涉及文件：`cli_orchestrator/protocol.py`、`cli_orchestrator/models.py`、`cli_orchestrator/store.py`、`cli_orchestrator/io_utils.py`、`cli_orchestrator/logger.py`

- 业务逻辑正确性：检查 `AgentError`、`AgentEvent`、`SessionInfo`、`State -> SessionState/TurnState` 映射、session JSON、snapshot、日志轮转是否自洽。
- 异常与错误处理：核查坏 session 文件、非法 JSON、无效字段类型、日志目录不可写、atomic write 失败、rotation 失败、tail 参数异常时的 fail-safe 行为。
- 输入校验：重点审计 `SessionInfo.from_dict()`、`load_all()`、`terminate_stored_pid()` token 过滤、tail/rotation 参数、config/runtime file 的尺寸与类型上限。
- 安全性：检查日志是否只记录长度、argc、状态元数据，不记录 prompt 正文、密码、token、文件内容等敏感数据。
- 资源管理：确认 snapshot、旧日志、旧 session 文件和 rotate backup 不会无限增长；检查 stale session 清理与 current process 保护。

### 11. Telegram 通道

涉及文件：`cli_orchestrator/telegram_bot.py`

- 业务逻辑正确性：核对 `get_updates()`、`run_receive_loop()`、`send_msg()`、`send_document()`、`discover_chat_id()`、`set_commands()`、`flush_pending()` 行为。
- 异常与错误处理：检查 HTTPError、URLError、TimeoutError、409 冲突、`ok=false`、超长消息拆分、plain-text fallback、重试与退避逻辑是否稳健。
- 输入校验：重点审查 `chat_id`、bind token、reply markup、multipart filename、parse_mode、edited_message/channel_post 等来源的处理。
- 安全性：确认绑定流程不会被非目标聊天劫持；检查 bot token、bind token、file transfer password 是否可能泄露到日志、异常文本或错误回包。
- 资源管理：检查长轮询重试、旧消息 flush、超长消息拆分、附件读取与发送失败时是否会重复消费或无限重放。

### 12. HTTP 远程桥

涉及文件：`cli_orchestrator/http_channel.py`

- 业务逻辑正确性：检查 `/message` 与 `/events` 路由、sender 级 channel key、reply callback、event drain/persist/reload，以及 sender 逐出是否闭环。
- 异常与错误处理：核对 body 解析错误、认证失败、`on_message` 抛错、events store 读写失败、public bind 地址下的启动/关闭行为。
- 输入校验：必须检查 `Content-Length`、UTF-8、JSON object、sender/text 非空、query sender、custom field 名称、event 长度与事件数量上限。
- 安全性：重点审查 `X-CodeCLI-Token` / `Authorization: Bearer` 校验是否覆盖所有入口，是否使用常量时间比较，错误响应是否泄露内部实现。
- 资源管理：检查 `_events`、`_dropped_events`、持久化文件、每 sender 的事件上限、临时 sender TTL/容量逐出和多线程锁使用；逐出不得静默删除仍待消费事件。

### 13. WeChat 登录与消息通道

涉及文件：`cli_orchestrator/weixin_channel.py`、`cli_orchestrator/weixin_auth.py`、`cli_orchestrator/weixin_login.py`

- 业务逻辑正确性：审查二维码获取、扫码确认、token/account_id 写回配置、长轮询 getUpdates、context token 缓存、按用户回包的完整链路。
- 异常与错误处理：检查二维码过期刷新、登录超时、session expired、API timeout、send_message 非 200、monitor task cancel、网络异常后的恢复逻辑；transport callback 失败必须回传到 pending/retry，而不是只记录日志。
- 输入校验：核对 `base_url`、token、account_id、state_dir、返回 JSON 字段、消息 item 类型、context token 为空等边界。
- 安全性：重点检查 WeChat token/account_id 的保存方式、context token 复用、伪造 from_user_id/context_token 导致串话或越权回包的可能性。
- 资源管理：确认 aiohttp `ClientSession`、monitor task、sync buf 文件、context token LRU、backoff/retry 不会造成句柄泄漏或无限增长。

### 14. Tool mode 与 LangChain 集成

涉及文件：`cli_orchestrator/tool_runtime.py`、`cli_orchestrator/langchain_tool.py`、`cli_orchestrator/chat.py` 中 tool structured response 逻辑

- 业务逻辑正确性：核对 tool mode 显式 cwd 约束、structured response、`action/kind/status_hint`、`next_suggested_commands` 是否与真实 session 状态一致。
- 异常与错误处理：检查 tool reply buffer、tool channel lock、LangChain 缺依赖、runtime metadata 缺失、command parse 失败时是否仍返回结构化错误。
- 输入校验：确认 tool mode 不会因为 plain text 自动建 session，slash command 异常不会误分类为成功 mutation。
- 安全性：重点审查 tool mode 绕过 message gate 的边界是否只影响 tool channel，不会污染其他 channel 的 active session、ownership 或 reply 路由。
- 资源管理：检查 tool loop 线程、per-channel lock/buffer 的生命周期和高频调用下的 stale state 堆积。

### 15. 文档、帮助与测试契约

涉及文件：`README.md`、`README_CN.md`、`CODECLI_TOOL.md`、`docs/architecture.md`、`docs/command-reference.md`、`tests/*.py`

- 业务逻辑正确性：检查文档描述的命令、帮助文本、tool mode 契约、HTTP/WeChat/Telegram 行为是否与实现一致。
- 异常与错误处理：确认测试是否覆盖错误路径、HTTP 安全边界、restore、process/logging、tool runtime、Telegram/WeChat 网络异常和 watcher 审计链路。
- 输入校验：查看 tests 是否覆盖非法路径、过大 body、错误 token、符号链接、二进制文件、坏 session 文件、未知 session id、数字消息歧义。
- 安全性：检查文档示例和测试样例是否泄露真实 secret，或鼓励默认危险配置。
- 资源管理：关注 tests 是否覆盖队列上限、日志轮转、snapshot 清理、stop/restart/restore 后的资源释放和无重复投递。

## C. 关键链路审计

至少沿以下 3 条核心链路做端到端追踪。每个节点都要明确写出“这里要检查什么风险”，不要只看入口和终点。

### 链路 1：启动新会话

```text
入口消息(/claude /cursor /codex /start)
  ↓ 检查点：channel 是否正确识别；Telegram/WeChat unknown slash fallback 是否误判
参数校验(provider_parsing / _resolve_dir_path / tool mode cwd 约束)
  ↓ 检查点：cwd、path alias、/start shell grouping、tool mode 显式 cwd 是否 fail-closed
认证鉴权(message gate / HTTP token / Telegram bind / tool bypass)
  ↓ 检查点：远程通道是否在未验证时仍能启动会话；tool bypass 是否仅限 tool channel
业务处理(ChatProviderMixin._start_tool_session -> SessionManager.start_cli)
  ↓ 检查点：command build、tool adapter 选择、session limit、watcher 启动失败回滚
数据持久化(SessionStore.save / worked_path / log path)
  ↓ 检查点：session 元数据是否原子写入；失败是否留下脏 session 文件
响应返回(_reply_status / tool structured response)
  ↓ 检查点：状态、cwd、provider、output mode source 是否准确；错误是否结构化
```

### 链路 2：向现有会话发送任务并接收结果

```text
入口消息(plain text / /send / /1 text / /y / /n)
  ↓ 检查点：active session 解析、数字前缀歧义、confirmation 命令路由是否正确
参数校验(output mode override / payload 非空 / known command fallback)
  ↓ 检查点：/send --output 是否只影响当前 turn；空 payload 是否被拒绝
认证鉴权(message gate / ownership / channel capability)
  ↓ 检查点：跨通道发送是否越权；owner/result-owner/claim/handoff 是否导致串话
业务处理(Chat.send_to_session -> SessionManager.send -> ToolAdapter.send_message -> Process)
  ↓ 检查点：send 与 watcher 的竞态、pending queue、busy session、interrupt 行为
数据持久化(buffer/log/tui snapshot/session preview)
  ↓ 检查点：delta baseline、per-turn output、日志截断、snapshot 清理是否一致
响应返回(watcher -> state change -> turn complete -> channel delivery)
  ↓ 检查点：pending 必须与稳定 turn identity 绑定；重试不得消费下一 turn 的 pending；检查重复通知、错通道、旧内容回放和 stream/result 策略
```

### 链路 3：HTTP 远程桥接入与结果回投

```text
入口请求(POST /message)
  ↓ 检查点：路由 path 是否严格匹配；Content-Length、UTF-8、JSON object 是否校验
参数校验(sender/text/custom field)
  ↓ 检查点：空 sender、空 text、超长 body、错误字段名是否被拒绝
认证鉴权(X-CodeCLI-Token / Authorization: Bearer)
  ↓ 检查点：是否全部入口都要求 token；是否使用常量时间比较；错误响应是否最小暴露
业务处理(HTTPChannel.on_message -> Chat._handle_message)
  ↓ 检查点：sender 级 channel key 是否稳定；同 sender 多次请求是否串线
数据持久化(reply_callback -> events store)
  ↓ 检查点：events store 原子写、事件上限、丢弃计数、重启恢复后 drain 行为
响应返回(GET /events)
  ↓ 检查点：是否仅返回对应 sender 的事件；drain 后是否真正清空；是否重复回放旧事件
```

可选补充链路：`/file` 文件传输链路、WeChat 二维码登录链路、restore_sessions 链路。如果发现前 3 条链路存在明显缺陷，应继续把补充链路纳入审计。

## D. 潜在风险分析

### 并发与竞态条件

- `Chat.send_to_session()` 与 `SessionManager._watch()` 之间的 baseline 竞态，可能导致旧输出回放或错配 reply。
- `_pending_sends`、`_session_ownership`、`_active`、tool reply buffer、HTTP event queue、watch subscriber 集合的并发读写是否有锁保护缺口。
- HTTP `ThreadingHTTPServer` 的 request thread 与 async/channel loop 是否并发读写 sender 注册、ownership 和 event map；锁是否覆盖复合操作。
- 单事件队列同时承载 notify / turn / watch 时，顺序保证是否在所有异常路径下仍成立。
- WeChat monitor、HTTP worker thread、tool loop thread 与主 asyncio loop 的交互是否会引入交叉线程状态污染。

### 数据一致性与事务完整性

- session stop / kill / restart / restore / reboot 之间的 session 文件、snapshot、process_id、ownership、output mode 是否能保持一致。
- `save_config()`、HTTP events store、session store、TUI snapshot 的写入是否原子，失败后是否可能留下半写入文件。
- `restore_sessions()` 在部分 session 坏文件、子进程残留、PID 复用情况下是否会恢复出错误状态。

### 性能瓶颈

- watch 轮询、pyte screen 清洗、regex state detection、preview 清理、`_compute_delta_preview()` 在长输出和高并发 session 下的 CPU 开销。
- `_events`、`_pending_sends`、buffer、screen text、日志文件、snapshot 文件在长任务和高频回包场景下的增长上限。
- HTTP / WeChat / Telegram 长轮询和重试策略是否会在网络抖动时退化为 busy loop。

### 密钥与凭证管理

- Telegram bot token、bind token、file transfer password、HTTP auth token、WeChat token、message gate password 是否仅从受控配置或环境变量读取。
- 日志、异常、帮助文本、structured response 中是否直接暴露 secret、password、raw token、用户消息正文或文件正文。
- placeholder 值 `CHANGE_ME` 是否在所有高风险通道上被拒绝，而不是仅警告。

### 依赖安全与供应链风险

- `aiohttp`、`pexpect`、`pyte` 的使用方式是否存在已知高风险模式，例如超时、资源泄漏、错误 SSL/HTTP handling。
- `langchain` 为可选依赖且未在主依赖中锁定，需检查导入失败和行为漂移的风险。
- 更高风险的是外部 AI CLI 协议漂移：Claude/Cursor/Codex/OpenCode 的 JSON/TUI 输出一旦变化，可能让本项目出现状态误判、结果串线或错误静默。

### 项目特有风险

- 通道能力隔离失真：Telegram 特有能力被 remote/tool/cli 误继承，造成 parse mode 注入、quiet ack 丢失或文件发送越权。
- output policy / stream-result 策略失真：automatic policy、session default、per-message override 优先级一旦错误，会直接影响结果投递与用户感知。
- 会话结果归属失真：ownership + pending send + turn-complete 去重逻辑一旦出错，会把 A 通道的结果发给 B 通道；pending 若只按 session 而非 turn 绑定，重试还可能把旧请求关联到下一 turn。
- 临时 sender 逐出失真：HTTP sender / WeChat user 若仍有 active session、pending result 或未消费事件，不得仅因容量或 idle TTL 被注销。
- `/file` 与 `/cat` 的路径校验一旦失败，远程用户可读取或发送不在允许目录内的文件。
- public HTTP bind (`0.0.0.0` / `::`) 配合弱 token 时，会把本地 AI CLI 会话暴露成远程控制面。

## E. 问题分级标准

| 级别 | 定义 | 典型场景 |
|------|------|---------|
| **P0 致命** | 必须立即修复，阻塞交付 | 远程未授权执行命令、路径穿越读敏感文件、会话结果串发给错误用户、数据损坏、服务完全不可用 |
| **P1 严重** | 应尽快修复，影响核心功能 | 核心状态机错误、恢复链路错误、重复/遗漏结果投递、严重资源泄漏、关键边界缺失 |
| **P2 一般** | 需要修复，但不阻塞交付 | 非核心功能缺陷、异常处理不完整、文档与实现不一致、测试缺失导致回归风险 |
| **P3 建议** | 改进项，提升质量和可维护性 | 命名、结构、可观测性、死代码、重复逻辑、帮助文案优化 |

## F. 输出格式

对每个问题都按以下格式输出：

```text
[P等级] 模块名 - 问题标题

位置：文件路径:行号
描述：具体问题是什么
影响：会导致什么后果
建议：如何修复
```

额外要求：

- 先给问题清单，再给摘要；不要先写大段总体印象。
- 问题按严重程度排序，同级别内按影响面排序。
- 每条问题必须指向具体文件和尽量精确的行号。
- 如果某条问题只在特定通道或特定 provider 下触发，必须写明触发条件。
- 如果某条问题已被测试覆盖但实现仍有漏洞，写清“测试为何未覆盖到真实风险”。
- 如果没有发现问题，明确写出“未发现实质性缺陷”，同时列出残余风险与未验证区域。

审计报告结尾必须包含：

```text
问题统计：
- P0: X
- P1: X
- P2: X
- P3: X

高风险模块排名：
1. 模块名 - 原因
2. 模块名 - 原因
3. 模块名 - 原因

优先修复建议：
1. ...
2. ...
3. ...
4. ...
5. ...
```

## 执行要求

- 以当前源码为主，不要凭 README 推断实现。
- 至少交叉验证 `chat.py`、`manager.py`、`process.py`、`tools/*`、`http_channel.py`、`chat_features/files.py`、`chat_features/message_gate.py`、`telegram_bot.py`、`weixin_*`、`tests/`。
- 若运行测试，默认只运行与发现或改动直接相关的测试文件/用例；执行仓库全量测试前先取得明确授权。优先测试簇包括：`tests/test_chat_commands.py`、`tests/test_process_and_logging.py`、`tests/test_manager_restore.py`、`tests/test_http_channel_security.py`、`tests/test_tool_runtime.py`、`tests/test_telegram_bot.py`、`tests/test_weixin_channel.py`、`tests/test_robustness.py`。
- 审计重点不是代码风格，而是行为正确性、安全性、并发一致性、恢复可靠性和资源回收。
