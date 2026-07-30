# 审计报告

> 注：本文件是 2026-03-20 的审计快照，后续代码与测试可能已修复其中部分问题。当前行为请以 `README.md`、`docs/command-reference.md`、`CODECLI_TOOL.md` 与现行测试为准。

**审计日期：** 2026-03-20
**审计对象：** CodeCLI 当前代码基线（未提供具体 diff，按仓库现状审计）
**审计范围：** 聚焦统一消息入口、显式建会话边界、Tool 模式 cwd 契约、消息门控、`/file` 路径边界、watch/turn-complete 投递、日志敏感信息与相关测试覆盖。不在本次审计范围内：第三方 AI CLI 自身正确性、真实网络/Telegram 联通性、性能压测。

## 1. 总体判断
- 结论：暂不建议通过
- 一句话理由：核心链路总体稳定，但 Tool 模式下 `Cursor` 高级启动命令仍可隐式回退到默认目录，直接破坏“显式 path”契约；同时日志仍写入敏感标识和会话内容。
- 风险等级：高

## 2. 方案摘要（审计员自述）
- 本方案要做什么：本次不是审某个明确补丁，而是按仓库当前实现审查 CodeCLI 是否满足既定架构边界与安全/兼容要求。
- 涉及哪些模块/链路：`cli_orchestrator/chat.py`、`cli_orchestrator/commands/provider.py`、`cli_orchestrator/chat_features/files.py`、`cli_orchestrator/manager.py`、`cli_orchestrator/manager_features/*`、`README.md`、`CODECLI_TOOL.md`、相关测试。
- 预期收益：确认统一入口、显式建会话、Tool 结构化返回、文件边界、watch/turn-complete 投递和消息门控是否真实落地，并提前暴露会导致误操作或泄露的点。
- 关键假设（方案成立的前提条件）：当前工作目录就是待审版本；未提供 git 历史或变更说明，因此本报告只能做“当前基线审计”，不能做提交级增量归因。

## 3. 主要问题

### [MUST FIX]
1. **Tool 模式下 `/cursor-resume` 与 `/cursor-worktree` 仍可隐式使用默认 cwd**
   - 现象：`cli_orchestrator/commands/provider.py:96-114` 用 `len(parts) > 1` 判断是否“已显式传 cwd”，而 `cli_orchestrator/chat_features/files.py:370-392` 中 `_parse_cursor_resume()` / `_parse_cursor_worktree()` 在只有一个参数时会把该参数当成 chat-id 或 worktree 名称，并回退到 `self._work_dir`。
   - 风险原因：这与 README、`CODECLI_TOOL.md` 和审计基准里“Tool 模式 AI CLI 启动必须显式传 path”的契约冲突。调用方发送 `/cursor-resume chat_123` 或 `/cursor-worktree feature-a` 时，本应收到错误，却会静默在默认目录起会话。
   - 最坏后果：代理在错误仓库恢复旧会话或创建 worktree，随后执行读取、修改、提交等操作，造成跨项目误操作，且调用方难以及时察觉。
   - 建议修复：不要再用 `len(parts)` 这种启发式判断 cwd 是否显式提供。应让解析函数返回 `cwd_explicit`，或在 provider 层先把“标识参数”和“路径参数”拆开再校验。修复后补充 tool 通道测试，覆盖 `/cursor-resume chat_123` 与 `/cursor-worktree feature-a` 必须报错、`/cursor-resume chat_123 /repo` 与 `/cursor-worktree feature-a /repo` 才允许启动。

### [SHOULD FIX]
1. **Telegram 自动发现 `chatId` 时把真实标识写入全局日志**
   - 现象：`cli_orchestrator/chat.py:808-812` 在自动发现后直接 `logger.info("chatId auto-discovered and saved: %s", chat_id)`。
   - 风险：`chatId` 属于敏感标识；写入共享日志后会扩大暴露面，也与审计基准中的“不要泄露 chat id”方向冲突。
   - 建议：日志只保留“已自动发现并保存 chatId”这一事件，不记录原值；如必须追踪，可只记录后 4 位或哈希。

2. **全局审计日志默认记录用户输入与会话输出片段，敏感内容泄露面过大**
   - 现象：`cli_orchestrator/manager.py:298-302` 会记录用户输入前 80 字；`cli_orchestrator/chat.py:112-125` 会把投递给用户的输出前 2000 字写入全局日志。
   - 风险：这会把 prompt、代码片段、CLI 回复、潜在密钥或敏感业务文本复制到第二套日志流里，超出“每会话日志”的最小必要范围，后续很难做统一脱敏和保留策略。
   - 建议：默认只记录元数据（session_id、provider、channel、长度、状态），正文改为关闭；如确需排障，改成显式配置项开启，并对常见敏感模式做脱敏。

3. **针对本次契约漏洞缺少回归测试，现有通过结果不能覆盖真实风险**
   - 现象：现有测试覆盖了 CLI 通道的 `/cursor-resume chat_123 p1`、`/cursor-worktree feature-a p1`，以及 Tool 模式下 `/claude`、`/cursor-plan`、`/start` 的显式 cwd 约束，但没有覆盖 Tool 模式的 `/cursor-resume <chat-id>`、`/cursor-worktree <name>` 缺失 cwd 场景。可见 `tests/test_chat_commands.py:307-330`、`:403-417`、`:1272-1279`、`:1918-1924`。
   - 风险：当前 MUST FIX 就是在这块空白里漏出来的，说明测试矩阵对“高级 Cursor 启动命令 + Tool 通道”仍有盲区。
   - 建议：补齐上述场景，并增加日志脱敏测试，至少覆盖 `chatId` 不入日志、`/auth` 与 `/file` 之外的会话正文默认不入全局日志。

### [NICE TO HAVE]
1. **删除或重新定位未接入启动流程的恢复入口**
   - 内容：`Chat._restore_saved_sessions()` 仍存在，但默认 CLI / Telegram / Tool 启动流程都明确“不自动恢复旧 session”。
   - 收益：减少维护者对“到底支不支持自动恢复”的认知负担，避免未来误接线带来语义漂移。

## 4. 六类专项审查

### 4.1 边界审查
- 统一入口基本守住了：CLI、Telegram、Tool 都汇入 `Chat._handle_message()`，未发现绕过命令路由或 Tool 结构化返回的捷径。
- 普通文本、`/send`、`/status` 等非启动命令不会隐式创建 session，这一点与文档一致。
- `worked_path`、`/cat`、`/file` 的边界控制总体完整：`/file` 仅 Telegram 可用、限制 `.md`、限制在 `/cd` 或 `worked_path` 根下、拒绝符号链接。
- 唯一实质性边界破坏点是 Tool 模式下 `/cursor-resume`、`/cursor-worktree` 的隐式 cwd 回退，它把本应由编排层强制保证的契约退化成“调用方自己记得一定要传 path”。

### 4.2 接口与兼容性审查
- `reply_text`、`status`、`kind`、`action`、`active_session`、`status_hint` 等 Tool 字段语义整体稳定，且 README 与 `CODECLI_TOOL.md` 基本一致。
- `/exit`、`/reboot` 在嵌入式 Tool 模式被禁止，`/bash` 允许沿用当前默认目录，这些兼容规则实现正确。
- CLI / Telegram / Tool 三通道的主要差异是明确设计出来的，而不是偶发分叉。
- 兼容性破口仍然是 Cursor 高级启动命令在 Tool 模式下未完整贯彻显式 path 要求。

### 4.3 执行链路与失败路径审查
- 正常链路闭环基本成立：消息接入、命令解析、session 派发、watch 轮询、状态推进、turn-complete 投递都能串起来。
- `SessionManager` 用单一事件队列顺序处理 notify / turn / watch，能降低状态通知与回复投递乱序的概率，这是合理设计。
- 外部 CLI 启动失败、解析失败、session 不存在、Telegram 超时等失败路径大多有显式报错，相关测试也覆盖到了。
- 当前高风险失败路径是“Tool 调用方漏传 cwd 时没有失败，反而在默认目录成功启动”，这类错误比显式失败更危险。

### 4.4 测试可验证性审查
- 我实际运行了与本次范围直接相关的测试：`pytest -q tests/test_chat_commands.py tests/test_process_and_logging.py tests/test_manager_restore.py tests/test_tool_runtime.py tests/test_tool_adapters_behavior.py tests/test_adapters.py tests/test_cat_command.py tests/test_bash_command.py tests/test_telegram_bot.py tests/test_watcher_audit_flow.py`，结果为 `273 passed in 8.24s`。
- 主路径与多个失败路径已有覆盖，尤其是 Tool 返回字段、文件边界、恢复逻辑、watch/notify 链路。
- 但 Tool 模式下 `Cursor` 高级启动命令的显式 cwd 约束没有形成完整矩阵，这是当前阻断问题漏检的直接原因。
- 日志敏感信息策略几乎没有针对性测试，尤其缺少“chatId 不入日志”“会话正文默认不入全局日志”的断言。

### 4.5 稳定性与安全性审查
- `/auth` 与 Telegram `/file` 口令在接收日志里有脱敏，Tool 通道默认绕过门控，符合既定设计。
- `/file` 对 Markdown、工作目录边界和符号链接的限制实现得比较严。
- watch/turn-complete 只向相关通道投递的思路是对的，没有看到明显的跨通道串发实现缺陷。
- 安全侧主要问题不是路径穿透，而是日志泄露：`chatId`、用户输入、CLI 输出都还会进入全局日志。

### 4.6 过度设计审查
- `manager_features`、`chat_features`、`commands` 的拆分总体克制，至少对应了真实职责边界，不属于无场景抽象。
- 单事件队列统一状态通知和 turn-complete，也是在解决真实竞态，不算过度设计。
- 过度设计问题不突出。
- 但“保留未接线恢复入口”属于轻度历史包袱，后续应清理。

## 5. 替代方案

### 替代方案 A
- 做法：把所有 provider 启动命令统一收敛到一个显式 `LaunchSpec` 解析层，解析结果至少包含 `tool`、`extra_args`、`cwd`、`cwd_explicit`，禁止在 provider 分支里再用 `len(parts)` 推断“是否传了 path”。
- 优点：能一次性消除 `/claude`、`/cursor-*`、`/start` 各自用不同启发式判断 cwd 的问题，文档和测试矩阵也更容易对齐。
- 缺点：需要重构一层启动解析逻辑，短期改动面比点修复更大。
- 适用条件：准备继续扩展 provider 启动变体，或希望把 Tool 模式契约彻底做成统一规则时。

## 6. 给维护者 / CTO 的建议
- 建议裁决：暂不建议通过
- 建议重点关注：
  1. Tool 模式“显式 path 才能启动 AI CLI 会话”是否在所有 Cursor 高级命令上都严格成立。
  2. 全局日志是否真的需要保存用户输入、会话输出和 Telegram `chatId` 这类敏感数据。
  3. 测试矩阵是否覆盖了“同一命令在 CLI / Telegram / Tool 三通道下的差异化契约”。
- 建议派发：（按模块或责任人拆分 MUST FIX）
  1. `commands/provider.py` 与 `chat_features/files.py`：修复 `/cursor-resume`、`/cursor-worktree` 的 cwd 显式校验，禁止 Tool 模式隐式回退 `_work_dir`。
  2. `tests/test_chat_commands.py`：补 Tool 模式缺失 cwd 的回归测试，以及修复后的正向启动测试。
  3. `chat.py` / `manager.py` / 日志策略：去掉 `chatId` 明文日志，评估并收紧全局日志中的正文记录。

## 7. 架构层面观察（可选）
超出当前方案范围的架构问题，不作为本次阻断项，供后续迭代参考。

- 当前仓库同时保留了“可恢复 session 的 manager/store 能力”和“默认启动绝不自动恢复”的产品语义。两者并存不是问题，但 `Chat._restore_saved_sessions()` 这种未接线入口会持续制造歧义，建议要么删除，要么显式下沉成维护命令而不是保留在主聊天门面里。
