# API Standardization Report

这是一个轻量占位文档，用来承接 `cli_orchestrator/protocol.py` 顶部注释中的引用，并说明当前实现状态。

## 当前状态

- `cli_orchestrator/protocol.py` 已定义统一错误模型、事件模型、传输协议与请求/响应数据结构。
- `cli_orchestrator/parsers/` 目前主要提供解析协议与基础占位实现。
- provider 的实际 JSON/事件解析逻辑当前仍主要在 `cli_orchestrator/process.py` 中。

## 设计目标

- 对 CLI、Telegram、Tool 三个入口统一错误和响应语义
- 为不同 provider 提供一致的事件与状态抽象
- 为后续把解析逻辑从 `process.py` 迁移到独立 parser 模块预留边界

## 当前边界

- `protocol.py`：定义统一数据结构
- `process.py`：执行 IO、维护 provider-specific 运行时、解析多数 provider 输出
- `parsers/`：预留为后续独立事件解析层

## 后续建议

- 若继续推进标准化，可逐步把 Claude、Codex、Cursor、OpenCode 的事件解析迁移到 `cli_orchestrator/parsers/`
- 在迁移完成前，README 和代码注释应明确说明 `parsers/` 仍处于演进中，而非已经完全解耦
