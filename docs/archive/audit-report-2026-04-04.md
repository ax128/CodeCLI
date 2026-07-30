# CodeCLI 审计报告

> 历史快照（2026-04-04）：本报告保留审计当时的结论和后续勘误，不再维护，也不代表当前缺陷状态。当前行为请以 [README](../../README_CN.md)、[命令参考](../command-reference.md)、[架构](../architecture.md) 与现行测试为准。

> 审计范围：当前仓库快照中的核心实现、配置加载、远程通道、会话恢复与测试基线
> 审计日期：2026-04-04
> 审计依据：[docs/audit-prompt.md](../audit-prompt.md)
> 状态更新（后续版本）：文中行号为审计当时快照，可能与当前代码有偏差。各项当前状态：
>
> - **① 恢复态旧 PID：部分修复。** `manager.py` 已在保存前将 `restore_info.process_id` 置空。但需更正本报告原描述：`_cleanup_persisted_sessions()` 与 `restore_sessions()` **并不调用** `terminate_stored_pid()`，所以当前代码里不存在“启动/恢复时误杀被复用 PID”这条链路；`terminate_stored_pid()` 目前是一个仅由测试覆盖的公开辅助函数。该函数自身的防护已收紧（移除 `bash`/`agent` 这类过宽 token，且在无法核实身份时 fail-closed），但“启动 nonce / 父 PID / 启动时间”这类更强身份校验**尚未实现**；身份核实依赖 `/proc`，仅 Linux 有效。
> - **② turn-complete 队首饥饿：已修复。** 投递增加失败计数与上限，超限丢弃。
> - **③ 临时通道状态无界增长：已修复。** `_prune_ephemeral_channels` 做 LRU + idle TTL 清理，逐出时同步调用 `HTTPChannel.discard_sender()` 清掉该 sender 的事件与丢弃计数（否则 sender **总数**仍会无上限增长）；HTTP 事件的每 sender 上限与可选持久化已由 `channels.http.<name>.maxEventsPerSender` / `eventsStorePath` 接入配置。
> - **④ WeChat fire-and-forget：已修复。** 发送 Future 经 `_observe_background_delivery_future` 记录异常。

## 结论摘要

本轮未发现“基础回归立即失败”的问题，但发现 4 个高价值缺陷，集中在恢复链路、结果投递、远程通道资源增长和 WeChat 出站可观测性。它们都更偏向长期运行或异常路径问题，因此现有测试全绿并不能覆盖这些风险。

已执行验证：

```bash
python -m pytest -q
```

结果：`524 passed, 1 skipped`

## 审计发现

### 1. [MUST FIX] 恢复态会保留旧 PID，清理/恢复阶段可能误杀无关进程

- 位置：
  - `cli_orchestrator/manager.py:440`
  - `cli_orchestrator/manager.py:462`
  - `cli_orchestrator/manager.py:468`
  - `cli_orchestrator/manager_features/restore.py:35`
  - `cli_orchestrator/manager_features/restore.py:127`
  - `cli_orchestrator/store.py:42`
- 描述：
  - `SessionManager.stop(..., preserve_state=True)` 会先复制 `SessionInfo` 生成 `restore_info`，随后才把运行态 `info.process_id` 清空。
  - 这导致写回磁盘的恢复文件仍然保留旧的 `process_id`。
  - 后续 `_cleanup_persisted_sessions()` 或 `restore_sessions()` 会调用 `terminate_stored_pid()` 终止这个 PID。
  - `terminate_stored_pid()` 的保护条件只有“目标进程命令行包含 codex/claude/opencode/cursor/bash/agent 等 token”，不能抵御 PID 复用。
  - （更正）上述“会调用 `terminate_stored_pid()`”在当前代码中并不成立，详见报告头部状态更新。
- 影响：
  - 一旦旧 PID 已被系统复用给另一个同名 CLI 进程，CodeCLI 启动或恢复时可能错误终止用户后续启动的无关进程。
  - 这是恢复链路中的高风险正确性问题，也会造成跨任务误伤。
- 复现证据：
  - 最小复现中，`stop(..., preserve_state=True)` 后落盘的 `session_audit_1.json` 内 `process_id` 仍为旧值 `4321`，未被清空。
- 建议：
  - 在保存恢复态前显式设置 `restore_info.process_id = None`。
  - 将 PID 保护从“命令名包含”提升为更强身份校验，例如启动 nonce、父 PID、启动时间或受控 pidfile。

### 2. [MUST FIX] turn-complete 投递失败会让后续回复永久饥饿

- 位置：
  - `cli_orchestrator/chat.py:1462`
  - `cli_orchestrator/chat.py:1467`
  - `cli_orchestrator/chat.py:1489`
  - `cli_orchestrator/chat.py:1492`
- 描述：
  - `_on_turn_complete()` 每次只取当前 session 最早的一条 `undelivered pending send`。
  - 如果 `_send_channel_message()` 抛异常，代码只记录 warning 后直接返回，不会把这条 pending 标记失败，也不会移除。
  - 下一次 turn complete 仍会命中同一条最老 pending，后面的 pending 永远没有机会被投递。
- 影响：
  - 某个 remote/telegram/weixin channel 一旦出现持续性发送异常，就会把该 session 后续所有结果卡死在队首。
  - 这是明显的消息中心死锁/饥饿问题。
- 复现证据：
  - 最小复现中，第一条 pending 对应的 reply 回调持续抛错；连续两次调用 `_on_turn_complete()` 后，`m1` 和 `m2` 都仍保持未投递状态，后续回复被永久阻塞。
- 建议：
  - 为 pending 增加失败计数与上限。
  - 达到阈值后将其标记为 failed 或直接丢弃，避免阻塞队首。
  - 同时建议记录 dead-letter 事件，便于追查真实丢失原因。

### 3. [SHOULD FIX] HTTP / WeChat 按发送者持有的运行态没有总量上限，长期运行会持续膨胀

- 位置：
  - `cli_orchestrator/http_channel.py:47`
  - `cli_orchestrator/http_channel.py:80`
  - `cli_orchestrator/http_channel.py:150`
  - `cli_orchestrator/chat.py:1899`
  - `cli_orchestrator/chat.py:1904`
  - `cli_orchestrator/chat.py:2009`
  - `cli_orchestrator/chat.py:2027`
  - `cli_orchestrator/chat.py:2040`
- 描述：
  - HTTP 通道只限制“每个 sender 的事件数”，但不限制 sender 总数。
  - `_events`、`_dropped_events`、`registered_keys` 和 `ChannelRegistry` 都会随新的 sender 持续增长。
  - WeChat 通道里的 `user_reply_cache` 与 `registered_keys` 也没有 TTL、LRU 或总量上限。
- 影响：
  - 拿到 HTTP token 的客户端只要轮换 sender，就能制造无限增长的内存状态和持久化事件文件。
  - WeChat 长跑实例面对大量历史用户时也会持续保留无用状态。
  - 这属于资源管理缺陷，最终表现为内存增长、磁盘增长和启动恢复变慢。
- 建议：
  - 增加 sender 总量上限。
  - 对长时间不活跃的 sender 做 TTL/LRU 清理。
  - `drain_events()` 后同步清理对应 sender 的 dropped 计数和不再使用的 channel runtime 状态。

### 4. [SHOULD FIX] WeChat 出站发送是 fire-and-forget，异常会静默丢结果

- 位置：
  - `cli_orchestrator/chat.py:2014`
  - `cli_orchestrator/chat.py:2020`
  - `cli_orchestrator/weixin_channel.py:204`
  - `cli_orchestrator/weixin_channel.py:226`
- 描述：
  - WeChat `reply()` 使用 `asyncio.run_coroutine_threadsafe(...)` 发送消息，但完全忽略返回的 `Future`。
  - `WeixinApiClient.send_message()` 对非 200 只记日志；而网络异常、超时等异常会直接向外抛出。
  - 由于上层不消费 `Future`，这些异常不会形成可观测失败，也不会触发重试。
- 影响：
  - 用户看起来只是“偶尔收不到结果”，但系统既没有重试，也没有失败回执，排障困难。
  - 在远程控制场景里，这会直接削弱“只看最终结果”的核心价值。
- 建议：
  - 保存并检查 `Future`，为其注册 `done_callback` 统一记录异常。
  - 对可恢复错误增加有限重试或 dead-letter 机制。
  - 将发送失败纳入通道级可观测事件，而不仅是日志。

## 说明

- 本轮重点检查了 `Chat`、`SessionManager`、`process.py`、HTTP/Telegram/WeChat 通道、配置与持久化层，以及对应测试基线。
- 现有测试未暴露失败并不表示上述问题不存在；这 4 项都位于恢复、投递失败或长期运行路径，属于典型的“线下回归全绿、线上慢性出问题”的缺陷。
