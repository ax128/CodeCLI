# P2-1: Event parsing layer — separate from transport.
# Provider-specific parsers convert raw JSON/text to unified AgentEvent.
# Transport (process.py) should only do IO; parsing moves here over time.

from typing import Iterator, Protocol, runtime_checkable

from ..protocol import AgentEvent


@runtime_checkable
class EventParser(Protocol):
    """Parse provider-specific output into unified AgentEvents."""

    def parse_line(self, line: str, session_id: int | None = None) -> AgentEvent | None:
        """Parse one line (e.g. NDJSON) into one AgentEvent or None if not applicable."""
        ...

    def parse_chunk(self, chunk: str, session_id: int | None = None) -> Iterator[AgentEvent]:
        """Parse a chunk of output into zero or more AgentEvents."""
        ...


def noop_parse_line(_line: str, session_id: int | None = None) -> AgentEvent | None:
    """Default: no parsing."""
    return None


def noop_parse_chunk(chunk: str, session_id: int | None = None) -> Iterator[AgentEvent]:
    """Default: no events from chunk."""
    return iter(())


class BaseEventParser:
    """Base implementation: parse_line returns None, parse_chunk yields nothing."""

    provider: str = "generic"

    def parse_line(self, line: str, session_id: int | None = None) -> AgentEvent | None:
        return noop_parse_line(line, session_id)

    def parse_chunk(self, chunk: str, session_id: int | None = None) -> Iterator[AgentEvent]:
        return noop_parse_chunk(chunk, session_id)
