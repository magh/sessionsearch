"""Base interface and shared helpers for agent session providers."""

from __future__ import annotations

import shutil
import sqlite3
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import quote

from sessionsearch.models import AgentStatus, SearchOptions, SessionMatch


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
