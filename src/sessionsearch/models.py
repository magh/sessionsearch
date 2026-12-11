"""Data models for sessionsearch."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Parameters controlling a session search across providers."""

    query: str
    case_sensitive: bool = False
    cwd_filter: str | None = None
    limit: int = 10


@dataclass(frozen=True, slots=True)
class SessionMatch:
    """A matching session discovered by a provider."""

    agent: str
    session_id: str
    title: str
    updated_at: datetime | None
    cwd: str | None = None
    snippet: str | None = None
    match_source: str | None = None
    resume_target: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this match to a JSON-friendly dictionary."""
        return {
            "agent": self.agent,
            "session_id": self.session_id,
            "title": self.title,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "cwd": self.cwd,
            "snippet": self.snippet,
            "match_source": self.match_source,
            "resume_target": self.resume_target,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True, slots=True)
class SessionEvent:
    """A single normalized entry in a session transcript."""

    kind: str
    content: str
    timestamp: datetime | None = None
    title: str | None = None
    call_id: str | None = None
    detail: str | None = None
    status: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionTranscript:
    """Full normalized transcript for a single session."""

    match: SessionMatch
    events: tuple[SessionEvent, ...]
    created_at: datetime | None = None
    model: str | None = None
    source_path: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AgentStatus:
    """Discovery status of a single agent provider on the current machine."""

    name: str
    aliases: tuple[str, ...]
    cli_binary: str
    binary_path: str | None
    data_found: bool
    data_location: str
