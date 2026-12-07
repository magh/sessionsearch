"""OpenCode CLI session provider."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from sessionsearch.models import SearchOptions, SessionMatch
from sessionsearch.providers.base import (
    SessionProvider,
    open_sqlite_readonly,
    sql_contains_expr,
    sqlite_table_columns,
    sqlite_table_exists,
)
from sessionsearch.text import (
    clean_title,
    contains_query,
    cwd_matches,
    extract_snippet,
    extract_text_from_content,
    parse_timestamp,
    shorten_path,
)


def _extract_part_text(raw_json: str) -> str:
    """Extract text from an OpenCode part.data or message.data JSON blob."""
    try:
        obj = json.loads(raw_json)
    except json.JSONDecodeError:
        return ""
    if not isinstance(obj, dict):
        return extract_text_from_content(obj)
    for key in ("text", "content", "summary", "title"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return extract_text_from_content(obj.get("parts"))


class OpenCodeProvider(SessionProvider):
    """Provider for OpenCode (~/.local/share/opencode/opencode.db)."""

    name = "opencode"
    aliases = ()
    cli_binary = "opencode"

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is not None:
            self._db_path = db_path
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME")
            data_root = (
                Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
            )
            self._db_path = data_root / "opencode" / "opencode.db"

    def data_location(self) -> str:
        return shorten_path(str(self._db_path))

    def has_data(self) -> bool:
        return self._db_path.is_file()

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, "--session", match.session_id]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        conn = open_sqlite_readonly(self._db_path)
        if conn is None:
            return []

        try:
            if sqlite_table_exists(conn, "session"):
                return self._search_v2_schema(conn, options)
            if sqlite_table_exists(conn, "sessions"):
                return self._search_legacy_schema(conn, options)
            return []
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _search_v2_schema(
        self,
        conn: sqlite3.Connection,
        options: SearchOptions,
    ) -> list[SessionMatch]:
        cols = sqlite_table_columns(conn, "session")
        select_cols = [
            c
            for c in ("id", "title", "directory", "time_created", "time_updated", "time_archived")
            if c in cols
        ]
        where_clause = "WHERE time_archived IS NULL" if "time_archived" in cols else ""
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM session {where_clause}"  # nosec B608
        ).fetchall()

        query = options.query
        cs = options.case_sensitive
        part_hits: dict[str, tuple[str, str]] = {}

        if query:
            if sqlite_table_exists(conn, "part"):
                expr = sql_contains_expr("data", case_sensitive=cs)
                p_rows = conn.execute(
                    f"""
                    SELECT session_id, data
                    FROM part
                    WHERE {expr}
                    ORDER BY time_created DESC
                    """,  # nosec B608
                    (query,),
                ).fetchall()
                for prow in p_rows:
                    sid = str(prow["session_id"])
                    if sid in part_hits:
                        continue
                    text = _extract_part_text(str(prow["data"]))
                    if contains_query(text, query, case_sensitive=cs):
                        part_snippet = extract_snippet(text, query, case_sensitive=cs)
                        part_hits[sid] = ("message", part_snippet)

            if sqlite_table_exists(conn, "message"):
                expr = sql_contains_expr("data", case_sensitive=cs)
                m_rows = conn.execute(
                    f"""
                    SELECT session_id, data
                    FROM message
                    WHERE {expr}
                    ORDER BY time_created DESC
                    """,  # nosec B608
                    (query,),
                ).fetchall()
                for mrow in m_rows:
                    sid = str(mrow["session_id"])
                    if sid in part_hits:
                        continue
                    text = _extract_part_text(str(mrow["data"]))
                    if contains_query(text, query, case_sensitive=cs):
                        msg_snippet = extract_snippet(text, query, case_sensitive=cs)
                        part_hits[sid] = ("message", msg_snippet)

        matches: list[SessionMatch] = []
        for row in rows:
            row_keys = set(row.keys())
            sid = str(row["id"])
            cwd = str(row["directory"]) if "directory" in row_keys and row["directory"] else None
            if not cwd_matches(cwd, options.cwd_filter):
                continue
            title_val = str(row["title"]) if "title" in row_keys and row["title"] else ""
            ts_raw = (
                row["time_updated"]
                if "time_updated" in row_keys and row["time_updated"]
                else (row["time_created"] if "time_created" in row_keys else None)
            )
            updated_at = parse_timestamp(ts_raw)

            if not query:
                matches.append(
                    SessionMatch(
                        agent=self.name,
                        session_id=sid,
                        title=clean_title(title_val),
                        updated_at=updated_at,
                        cwd=cwd,
                    )
                )
                continue

            source: str | None = None
            snippet: str | None = None
            if sid in part_hits:
                source, snippet = part_hits[sid]
            elif contains_query(title_val, query, case_sensitive=cs):
                source = "summary"
                snippet = extract_snippet(title_val, query, case_sensitive=cs)
            elif cwd and contains_query(cwd, query, case_sensitive=cs):
                source = "metadata"
                snippet = extract_snippet(cwd, query, case_sensitive=cs)
            elif contains_query(sid, query, case_sensitive=cs):
                source = "metadata"
                snippet = sid

            if source is None:
                continue

            matches.append(
                SessionMatch(
                    agent=self.name,
                    session_id=sid,
                    title=clean_title(title_val),
                    updated_at=updated_at,
                    cwd=cwd,
                    snippet=snippet,
                    match_source=source,
                )
            )
        return matches

    def _search_legacy_schema(
        self,
        conn: sqlite3.Connection,
        options: SearchOptions,
    ) -> list[SessionMatch]:
        cols = sqlite_table_columns(conn, "sessions")
        select_cols = [
            c for c in ("id", "title", "summary", "updated_at", "created_at") if c in cols
        ]
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM sessions"  # nosec B608
        ).fetchall()

        query = options.query
        cs = options.case_sensitive
        msg_hits: dict[str, tuple[str, str]] = {}
        if query and sqlite_table_exists(conn, "messages"):
            expr = sql_contains_expr("parts", case_sensitive=cs)
            m_rows = conn.execute(
                f"SELECT session_id, role, parts FROM messages WHERE {expr}",  # nosec B608
                (query,),
            ).fetchall()
            for mrow in m_rows:
                sid = str(mrow["session_id"])
                role = str(mrow["role"] or "message")
                text = _extract_part_text(str(mrow["parts"]))
                if not contains_query(text, query, case_sensitive=cs):
                    continue
                if sid in msg_hits and msg_hits[sid][0] == "user":
                    continue
                msg_hits[sid] = (role, extract_snippet(text, query, case_sensitive=cs))

        matches: list[SessionMatch] = []
        for row in rows:
            if options.cwd_filter:
                continue
            row_keys = set(row.keys())
            sid = str(row["id"])
            title_val = str(row["title"]) if "title" in row_keys and row["title"] else ""
            summary_val = str(row["summary"]) if "summary" in row_keys and row["summary"] else ""
            ts_raw = (
                row["updated_at"]
                if "updated_at" in row_keys and row["updated_at"]
                else (row["created_at"] if "created_at" in row_keys else None)
            )
            updated_at = parse_timestamp(ts_raw)

            if not query:
                matches.append(
                    SessionMatch(
                        agent=self.name,
                        session_id=sid,
                        title=clean_title(title_val or summary_val),
                        updated_at=updated_at,
                    )
                )
                continue

            source: str | None = None
            snippet: str | None = None
            if sid in msg_hits:
                source, snippet = msg_hits[sid]
            elif contains_query(title_val, query, case_sensitive=cs):
                source = "summary"
                snippet = extract_snippet(title_val, query, case_sensitive=cs)
            elif contains_query(summary_val, query, case_sensitive=cs):
                source = "summary"
                snippet = extract_snippet(summary_val, query, case_sensitive=cs)
            elif contains_query(sid, query, case_sensitive=cs):
                source = "metadata"
                snippet = sid

            if source is None:
                continue

            matches.append(
                SessionMatch(
                    agent=self.name,
                    session_id=sid,
                    title=clean_title(title_val or summary_val),
                    updated_at=updated_at,
                    snippet=snippet,
                    match_source=source,
                )
            )
        return matches
