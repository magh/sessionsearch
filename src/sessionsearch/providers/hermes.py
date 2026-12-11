"""Hermes agent session provider."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sessionsearch.models import SearchOptions, SessionEvent, SessionMatch, SessionTranscript
from sessionsearch.providers.base import (
    SessionProvider,
    extract_content_events,
    format_json_detail,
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


class HermesProvider(SessionProvider):
    """Provider for Hermes agent (~/.hermes/state.db and ~/.hermes/sessions/*.jsonl)."""

    name = "hermes"
    aliases = ("hermes-agent",)
    cli_binary = "hermes"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_home = os.environ.get("HERMES_HOME")
            self._base_dir = Path(env_home).expanduser() if env_home else Path.home() / ".hermes"

    @property
    def db_path(self) -> Path:
        return self._base_dir / "state.db"

    @property
    def sessions_dir(self) -> Path:
        return self._base_dir / "sessions"

    def data_location(self) -> str:
        if not self.db_path.is_file() and self.sessions_dir.is_dir():
            return shorten_path(str(self.sessions_dir))
        return shorten_path(str(self.db_path))

    def has_data(self) -> bool:
        return self.db_path.is_file() or self.sessions_dir.is_dir()

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, "--resume", match.session_id]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        if self.db_path.is_file():
            matches, seen_ids = self._search_sqlite(options)
            if self.sessions_dir.is_dir():
                matches.extend(self._search_jsonl(options, skip_ids=seen_ids))
            return matches
        return self._search_jsonl(options, skip_ids=set())

    def _search_sqlite(self, options: SearchOptions) -> tuple[list[SessionMatch], set[str]]:
        conn = open_sqlite_readonly(self.db_path)
        if conn is None:
            return [], set()

        try:
            if not sqlite_table_exists(conn, "sessions"):
                return [], set()

            s_cols = sqlite_table_columns(conn, "sessions")
            has_messages = sqlite_table_exists(conn, "messages")

            select_cols = [
                c
                for c in ("id", "source", "model", "title", "cwd", "started_at", "ended_at")
                if c in s_cols
            ]
            first_msg_sql = (
                """(
                    SELECT m.content FROM messages m
                    WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                    ORDER BY m.timestamp ASC, m.id ASC
                    LIMIT 1
                )"""
                if has_messages
                else "NULL"
            )
            if has_messages and "ended_at" in s_cols:
                last_ts_sql = (
                    "COALESCE("
                    "(SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),"
                    " s.ended_at, s.started_at)"
                )
            elif "ended_at" in s_cols:
                last_ts_sql = "COALESCE(s.ended_at, s.started_at)"
            else:
                last_ts_sql = "s.started_at"
            rows = conn.execute(
                f"""
                SELECT {', '.join(f's.{c}' for c in select_cols)},
                       {first_msg_sql} AS first_user_message,
                       {last_ts_sql} AS last_active
                FROM sessions s
                """  # nosec B608
            ).fetchall()

            all_ids = {str(row["id"]) for row in rows if row["id"]}

            query = options.query
            cs = options.case_sensitive
            msg_hits: dict[str, tuple[str, str]] = {}
            if query and has_messages:
                expr = sql_contains_expr("content", case_sensitive=cs)
                m_rows = conn.execute(
                    f"""
                    SELECT session_id, role, content
                    FROM messages
                    WHERE role IN ('user', 'assistant') AND {expr}
                    ORDER BY timestamp DESC, id DESC
                    """,  # nosec B608
                    (query,),
                ).fetchall()
                for mrow in m_rows:
                    sid = str(mrow["session_id"])
                    role = str(mrow["role"])
                    content = str(mrow["content"] or "")
                    if not contains_query(content, query, case_sensitive=cs):
                        continue
                    if sid in msg_hits and msg_hits[sid][0] == "user":
                        continue
                    msg_hits[sid] = (role, extract_snippet(content, query, case_sensitive=cs))
        except sqlite3.Error:
            return [], set()
        finally:
            conn.close()

        matches: list[SessionMatch] = []
        for row in rows:
            row_keys = set(row.keys())
            sid = str(row["id"])
            cwd = str(row["cwd"]) if "cwd" in row_keys and row["cwd"] else None
            if not cwd_matches(cwd, options.cwd_filter):
                continue

            title_val = str(row["title"]) if "title" in row_keys and row["title"] else ""
            first_msg = str(row["first_user_message"] or "")
            source_val = str(row["source"]) if "source" in row_keys and row["source"] else ""
            updated_at = parse_timestamp(row["last_active"])

            extra: dict[str, str] = {}
            if source_val:
                extra["source"] = source_val

            if not query:
                matches.append(
                    SessionMatch(
                        agent=self.name,
                        session_id=sid,
                        title=clean_title(title_val or first_msg),
                        updated_at=updated_at,
                        cwd=cwd,
                        extra=extra,
                    )
                )
                continue

            hit_source: str | None = None
            hit_snippet: str | None = None
            if sid in msg_hits:
                hit_source, hit_snippet = msg_hits[sid]
            elif title_val and contains_query(title_val, query, case_sensitive=cs):
                hit_source = "summary"
                hit_snippet = extract_snippet(title_val, query, case_sensitive=cs)
            elif contains_query(sid, query, case_sensitive=cs):
                hit_source = "metadata"
                hit_snippet = sid

            if hit_source is None:
                continue

            matches.append(
                SessionMatch(
                    agent=self.name,
                    session_id=sid,
                    title=clean_title(title_val or first_msg),
                    updated_at=updated_at,
                    cwd=cwd,
                    snippet=hit_snippet,
                    match_source=hit_source,
                    extra=extra,
                )
            )
        return matches, all_ids

    def _search_jsonl(
        self,
        options: SearchOptions,
        *,
        skip_ids: set[str],
    ) -> list[SessionMatch]:
        if not self.sessions_dir.is_dir():
            return []
        matches: list[SessionMatch] = []
        for path in self.sessions_dir.glob("*.jsonl"):
            sid = path.stem
            if sid in skip_ids:
                continue
            match = self._parse_jsonl_file(path, options)
            if match is not None:
                matches.append(match)
        return matches

    def _parse_jsonl_file(self, path: Path, options: SearchOptions) -> SessionMatch | None:
        if options.cwd_filter:
            return None
        sid = path.stem
        first_user_msg = ""
        updated_at: datetime | None = None
        best_source: str | None = None
        best_snippet: str | None = None
        query = options.query
        cs = options.case_sensitive

        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts = parse_timestamp(obj.get("timestamp"))
                    if ts is not None and (updated_at is None or ts > updated_at):
                        updated_at = ts
                    role = obj.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    text = extract_text_from_content(obj.get("content"))
                    if not text.strip():
                        continue
                    if role == "user" and not first_user_msg:
                        first_user_msg = text
                    if query and contains_query(text, query, case_sensitive=cs):
                        if role == "user" and best_source != "user":
                            best_source = "user"
                            best_snippet = extract_snippet(text, query, case_sensitive=cs)
                        elif role == "assistant" and best_source is None:
                            best_source = "assistant"
                            best_snippet = extract_snippet(text, query, case_sensitive=cs)
        except OSError:
            return None

        if query:
            if best_source is None:
                if contains_query(sid, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = sid
                else:
                    return None
        elif not first_user_msg:
            return None

        if updated_at is None:
            try:
                updated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                updated_at = None

        return SessionMatch(
            agent=self.name,
            session_id=sid,
            title=clean_title(first_user_msg),
            updated_at=updated_at,
            snippet=best_snippet,
            match_source=best_source,
        )

    def load_session(self, match: SessionMatch) -> SessionTranscript:
        if self.db_path.is_file():
            transcript = self._load_from_sqlite(match)
            if transcript is not None:
                return transcript
        jsonl_path = self.sessions_dir / f"{match.session_id}.jsonl"
        if jsonl_path.is_file():
            return self._load_from_jsonl(match, jsonl_path)
        return super().load_session(match)

    def _load_from_sqlite(self, match: SessionMatch) -> SessionTranscript | None:
        conn = open_sqlite_readonly(self.db_path)
        if conn is None:
            return None
        try:
            if not sqlite_table_exists(conn, "sessions"):
                return None
            s_cols = sqlite_table_columns(conn, "sessions")
            select_cols = [c for c in ("id", "source", "model", "started_at") if c in s_cols]
            s_row = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM sessions WHERE id = ?",  # nosec B608
                (match.session_id,),
            ).fetchone()
            if s_row is None:
                return None
            row_keys = set(s_row.keys())
            created_at = (
                parse_timestamp(s_row["started_at"]) if "started_at" in row_keys else None
            )
            model = str(s_row["model"]) if "model" in row_keys and s_row["model"] else None
            metadata = dict(match.extra)
            if "source" in row_keys and s_row["source"]:
                metadata["source"] = str(s_row["source"])

            events: list[SessionEvent] = []
            if sqlite_table_exists(conn, "messages"):
                m_cols = sqlite_table_columns(conn, "messages")
                extra_cols = [
                    c for c in ("tool_name", "tool_call_id", "tool_calls") if c in m_cols
                ]
                sel = ", ".join(["role", "content", "timestamp", *extra_cols])
                m_rows = conn.execute(
                    f"""
                    SELECT {sel}
                    FROM messages
                    WHERE session_id = ?
                    ORDER BY timestamp ASC, id ASC
                    """,  # nosec B608
                    (match.session_id,),
                ).fetchall()
                for mrow in m_rows:
                    mkeys = set(mrow.keys())
                    ts = parse_timestamp(mrow["timestamp"])
                    role = str(mrow["role"] or "")
                    content = str(mrow["content"] or "")
                    if role in ("user", "assistant"):
                        if content.strip():
                            events.append(SessionEvent(kind=role, content=content, timestamp=ts))
                        if "tool_calls" in mkeys and mrow["tool_calls"]:
                            try:
                                tcs = json.loads(str(mrow["tool_calls"]))
                            except json.JSONDecodeError:
                                tcs = None
                            if isinstance(tcs, list):
                                for tc in tcs:
                                    if not isinstance(tc, dict):
                                        continue
                                    fn = tc.get("function")
                                    if isinstance(fn, dict):
                                        tname = str(fn.get("name") or "tool")
                                        targs = fn.get("arguments")
                                    else:
                                        tname = str(tc.get("name") or "tool")
                                        targs = tc.get("arguments")
                                    cid = str(tc.get("id") or "") or None
                                    events.append(
                                        SessionEvent(
                                            kind="tool_call",
                                            title=tname,
                                            content="",
                                            call_id=cid,
                                            detail=format_json_detail(targs) or None,
                                            timestamp=ts,
                                        )
                                    )
                    elif role == "tool" and content.strip():
                        tool_title = (
                            str(mrow["tool_name"])
                            if "tool_name" in mkeys and mrow["tool_name"]
                            else None
                        )
                        tool_cid = (
                            str(mrow["tool_call_id"])
                            if "tool_call_id" in mkeys and mrow["tool_call_id"]
                            else None
                        )
                        events.append(
                            SessionEvent(
                                kind="tool_result",
                                title=tool_title,
                                content=content,
                                call_id=tool_cid,
                                status="ok",
                                timestamp=ts,
                            )
                        )

            return SessionTranscript(
                match=match,
                events=tuple(events),
                created_at=created_at,
                model=model,
                source_path=str(self.db_path),
                metadata=metadata,
            )
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _load_from_jsonl(self, match: SessionMatch, path: Path) -> SessionTranscript:
        events: list[SessionEvent] = []
        created_at: datetime | None = None
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts = parse_timestamp(obj.get("timestamp"))
                    if created_at is None and ts is not None:
                        created_at = ts
                    role = str(obj.get("role") or "")
                    if role in ("user", "assistant", "tool"):
                        events.extend(
                            extract_content_events(role, obj.get("content"), timestamp=ts)
                        )
        except OSError:
            pass
        return SessionTranscript(
            match=match,
            events=tuple(events),
            created_at=created_at,
            source_path=str(path),
            metadata=dict(match.extra),
        )
