from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from .chat import Chat, CONFIG_PATH


LangChainResponseFormat = Literal["content", "content_and_artifact"]


@dataclass
class CodeCLIToolAdapter:
    chat: Chat
    channel_key: str = "tool:default"

    def invoke(self, message: str) -> dict[str, Any]:
        return self.chat.handle_tool_message_structured(message, channel_key=self.channel_key)

    def invoke_text(self, message: str) -> str:
        return self.invoke(message)["reply_text"]

    def __call__(self, message: str) -> dict[str, Any]:
        return self.invoke(message)

    def as_langchain_tool(
        self,
        name: str = "codecli_tool",
        description: str | None = None,
        response_format: LangChainResponseFormat = "content",
    ):
        try:
            from langchain.tools import ToolRuntime, tool as langchain_tool
            from pydantic import BaseModel, Field
        except ImportError as e:
            raise RuntimeError(
                "LangChain is not installed. Install `langchain` to export a LangChain-compatible tool."
            ) from e

        if response_format not in {"content", "content_and_artifact"}:
            raise ValueError("response_format must be 'content' or 'content_and_artifact'.")

        class CodeCLIToolInput(BaseModel):
            message: str = Field(
                ...,
                description=(
                    "One CodeCLI command or plain-text task message. "
                    "Start AI CLI sessions explicitly with a working directory in tool mode, "
                    "for example '/codex /workspace/project' before sending normal task text."
                ),
            )

        adapter = self
        decorator = langchain_tool(
            name,
            description=description,
            args_schema=CodeCLIToolInput,
            response_format=response_format,
        )

        @decorator
        def codecli_tool(message: str, runtime: ToolRuntime | None = None) -> dict[str, Any] | tuple[str, dict[str, Any]]:
            """Route one CodeCLI message through the shared orchestrator and return a structured tool response."""

            writer = getattr(runtime, "stream_writer", None) if runtime is not None else None
            if callable(writer):
                writer(f"CodeCLI received input ({len(message)} chars)")

            result = adapter.invoke(message)

            if callable(writer):
                writer(
                    f"CodeCLI action={result.get('action')} kind={result.get('kind')} status={result.get('status')}"
                )
                active_session = result.get("active_session") or {}
                if active_session:
                    writer(
                        f"Active session {active_session.get('session_id')} state: "
                        f"{active_session.get('state')} - {active_session.get('display_text')}"
                    )
                if result.get("status_hint"):
                    writer(result["status_hint"])

            runtime_metadata = {
                "tool_call_id": getattr(runtime, "tool_call_id", None) if runtime is not None else None,
                "has_context": getattr(runtime, "context", None) is not None if runtime is not None else False,
                "has_state": getattr(runtime, "state", None) is not None if runtime is not None else False,
                "has_store": getattr(runtime, "store", None) is not None if runtime is not None else False,
            }
            if runtime is not None:
                result = dict(result)
                result["langchain_runtime"] = runtime_metadata

            if response_format == "content_and_artifact":
                content = result.get("reply_text") or result.get("status_hint") or ""
                return content, result

            return result

        return codecli_tool


def create_tool_adapter(
    config_path: str = CONFIG_PATH,
    boot_ts: str | None = None,
    channel_key: str = "tool:default",
) -> CodeCLIToolAdapter:
    return CodeCLIToolAdapter(chat=Chat(config_path=config_path, boot_ts=boot_ts), channel_key=channel_key)


def create_langchain_tool(
    config_path: str = CONFIG_PATH,
    boot_ts: str | None = None,
    channel_key: str = "tool:default",
    name: str = "codecli_tool",
    description: str | None = None,
    response_format: LangChainResponseFormat = "content",
):
    return create_tool_adapter(
        config_path=config_path,
        boot_ts=boot_ts,
        channel_key=channel_key,
    ).as_langchain_tool(name=name, description=description, response_format=response_format)
