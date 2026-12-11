"""Base interface and shared helpers for agent session providers."""

from __future__ import annotations

import json
import shutil
import sqlite3
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from sessionsearch.models import (
    AgentStatus,
    SearchOptions,
    SessionEvent,
    SessionMatch,
    SessionTranscript,
)


def open_sqlite_readonly(path: Path) -> sqlite3.Connection | None:
    """Open a SQLite database in read-only mode, returning None if unavailable."""
    if not path.is_file():
        return None
    try:
        encoded = quote(str(path.resolve()), safe="/:")
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def sqlite_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True if a table or view with table_name exists in conn."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table_name,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def sqlite_table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the set of column names for a SQLite table."""
    if not table_name.replace("_", "").isalnum():
        return set()
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row["name"]) for row in rows}


def sql_contains_expr(column: str, *, case_sensitive: bool) -> str:
    """Return a SQLite expression testing whether column contains a bound substring."""
    if case_sensitive:
        return f"instr(COALESCE({column}, ''), ?) > 0"
    return f"instr(lower(COALESCE({column}, '')), lower(?)) > 0"


def format_json_detail(value: object) -> str:
    """Format a structured tool argument/output object as readable text."""
    if value is None:
        return ""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ""
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return value
        return json.dumps(parsed, indent=2, ensure_ascii=False)
    try:
        return json.dumps(value, indent=2, ensure_ascii=False)
    except TypeError:
        return str(value)


def extract_content_events(
    role: str,
    content: object,
    *,
    timestamp: datetime | None = None,
    metadata: dict[str, str] | None = None,
) -> list[SessionEvent]:
    """Convert common message content shapes into normalized SessionEvent entries."""
    meta = dict(metadata) if metadata else {}
    if isinstance(content, str):
        if not content.strip():
            return []
        kind = "tool_result" if role in ("tool", "toolResult") else role
        return [SessionEvent(kind=kind, content=content, timestamp=timestamp, metadata=meta)]

    if not isinstance(content, list):
        text = format_json_detail(content)
        if not text.strip():
            return []
        kind = "tool_result" if role in ("tool", "toolResult") else role
        return [SessionEvent(kind=kind, content=text, timestamp=timestamp, metadata=meta)]

    events: list[SessionEvent] = []
    text_parts: list[str] = []

    def flush_text() -> None:
        if not text_parts:
            return
        combined = "\n".join(p for p in text_parts if p).strip()
        text_parts.clear()
        if combined:
            kind = "tool_result" if role in ("tool", "toolResult") else role
            events.append(
                SessionEvent(kind=kind, content=combined, timestamp=timestamp, metadata=meta)
            )

    for item in content:
        if isinstance(item, str):
            if item.strip():
                text_parts.append(item)
            continue
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "")
        if item_type in ("", "text", "input_text", "output_text"):
            text_val = item.get("text")
            if isinstance(text_val, str) and text_val.strip():
                text_parts.append(text_val)
        elif item_type in ("thinking", "reasoning"):
            flush_text()
            think_val = item.get("thinking") or item.get("text") or item.get("summary")
            if isinstance(think_val, str) and think_val.strip():
                events.append(
                    SessionEvent(
                        kind="reasoning",
                        content=think_val,
                        timestamp=timestamp,
                        title="Reasoning",
                        metadata=meta,
                    )
                )
        elif item_type in ("tool_use", "toolCall", "tool_call", "function_call"):
            flush_text()
            name = str(item.get("name") or item.get("toolName") or "tool")
            call_id_raw = item.get("id") or item.get("call_id") or item.get("toolCallId")
            call_id = str(call_id_raw) if call_id_raw else None
            args = item.get("input")
            if args is None:
                args = item.get("arguments")
            events.append(
                SessionEvent(
                    kind="tool_call",
                    content="",
                    timestamp=timestamp,
                    title=name,
                    call_id=call_id,
                    detail=format_json_detail(args) or None,
                    metadata=meta,
                )
            )
        elif item_type in ("tool_result", "toolResult", "function_call_output"):
            flush_text()
            call_id_raw = (
                item.get("tool_use_id") or item.get("call_id") or item.get("toolCallId")
            )
            call_id = str(call_id_raw) if call_id_raw else None
            raw_out = item.get("content")
            if raw_out is None:
                raw_out = item.get("output")
            if isinstance(raw_out, str):
                out_text = raw_out
            elif isinstance(raw_out, list):
                out_chunks: list[str] = []
                for sub in raw_out:
                    if isinstance(sub, str):
                        out_chunks.append(sub)
                    elif isinstance(sub, dict) and isinstance(sub.get("text"), str):
                        out_chunks.append(sub["text"])
                    else:
                        out_chunks.append(format_json_detail(sub))
                out_text = "\n".join(c for c in out_chunks if c)
            else:
                out_text = format_json_detail(raw_out)
            is_err = bool(item.get("is_error") or item.get("isError"))
            events.append(
                SessionEvent(
                    kind="tool_result",
                    content=out_text,
                    timestamp=timestamp,
                    title=str(item.get("name") or item.get("toolName") or "") or None,
                    call_id=call_id,
                    status="error" if is_err else "ok",
                    metadata=meta,
                )
            )
        elif isinstance(item.get("content"), str) and item["content"].strip():
            text_parts.append(item["content"])

    flush_text()
    return events


class SessionProvider(ABC):
    """Abstract provider for searching and resuming sessions of a specific agent."""

    name: str
    aliases: tuple[str, ...] = ()
    cli_binary: str

    @abstractmethod
    def data_location(self) -> str:
        """Human-readable path where this agent stores its sessions."""

    @abstractmethod
    def has_data(self) -> bool:
        """Return True if local session data exists for this provider."""

    @abstractmethod
    def search(self, options: SearchOptions) -> list[SessionMatch]:
        """Search local sessions for options.query and return matching sessions."""

    @abstractmethod
    def resume_command(self, match: SessionMatch) -> list[str]:
        """Build the CLI argv required to resume the given session match."""

    def resume_cwd(self, match: SessionMatch) -> Path | None:
        """Return the directory to chdir into before resuming, if it exists."""
        if not match.cwd:
            return None
        candidate = Path(match.cwd).expanduser()
        return candidate if candidate.is_dir() else None

    def load_session(self, match: SessionMatch) -> SessionTranscript:
        """Load the full transcript for match. Subclasses override for rich data."""
        events: list[SessionEvent] = []
        if match.snippet:
            events.append(
                SessionEvent(
                    kind=match.match_source or "info",
                    content=match.snippet,
                    timestamp=match.updated_at,
                )
            )
        return SessionTranscript(match=match, events=tuple(events))

    def status(self) -> AgentStatus:
        """Inspect binary and local session-store availability for this provider."""
        return AgentStatus(
            name=self.name,
            aliases=self.aliases,
            cli_binary=self.cli_binary,
            binary_path=shutil.which(self.cli_binary),
            data_found=self.has_data(),
            data_location=self.data_location(),
        )
