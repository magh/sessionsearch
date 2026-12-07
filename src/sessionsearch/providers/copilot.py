"""GitHub Copilot CLI session provider."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sessionsearch.models import SearchOptions, SessionMatch
from sessionsearch.providers.base import (
    SessionProvider,
    open_sqlite_readonly,
    sql_contains_expr,
    sqlite_table_exists,
)
from sessionsearch.text import (
    clean_title,
    contains_query,
    cwd_matches,
    extract_snippet,
    parse_timestamp,
    shorten_path,
)

_SOURCE_PRIORITY = {
    "user": 1,
    "assistant": 2,
    "summary": 3,
    "checkpoint": 4,
    "file": 5,
    "metadata": 6,
}


def _parse_workspace_yaml(path: Path) -> dict[str, str]:
    """Parse simple flat key: value metadata from Copilot workspace.yaml."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key:
                    result[key] = value
    except OSError:
        return {}
    return result


class CopilotProvider(SessionProvider):
    """Provider for GitHub Copilot CLI (~/.copilot/session-store.db and session-state/)."""

    name = "copilot"
    aliases = ("copilot-cli", "gh-copilot")
    cli_binary = "copilot"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_home = os.environ.get("COPILOT_HOME")
            self._base_dir = Path(env_home).expanduser() if env_home else Path.home() / ".copilot"

    @property
    def db_path(self) -> Path:
        return self._base_dir / "session-store.db"

    @property
    def state_dir(self) -> Path:
        return self._base_dir / "session-state"

    def data_location(self) -> str:
        if not self.db_path.is_file() and self.state_dir.is_dir():
            return shorten_path(str(self.state_dir))
        return shorten_path(str(self.db_path))

    def has_data(self) -> bool:
        return self.db_path.is_file() or self.state_dir.is_dir()

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, f"--resume={match.session_id}"]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        results: list[SessionMatch] = []
        seen_ids: set[str] = set()

        db_matches, db_ids = self._search_sqlite(options)
        results.extend(db_matches)
        seen_ids.update(db_ids)

        fs_matches = self._search_session_state(options, skip_ids=seen_ids)
        results.extend(fs_matches)
        return results

    def _search_sqlite(self, options: SearchOptions) -> tuple[list[SessionMatch], set[str]]:
        conn = open_sqlite_readonly(self.db_path)
        if conn is None:
            return [], set()

        try:
            if not sqlite_table_exists(conn, "sessions"):
                return [], set()

            all_db_ids = {
                str(row["id"])
                for row in conn.execute("SELECT id FROM sessions").fetchall()
                if row["id"]
            }

            if not options.query:
                return self._list_sqlite_sessions(conn, options), all_db_ids

            return self._query_sqlite_sessions(conn, options), all_db_ids
        except sqlite3.Error:
            return [], set()
        finally:
            conn.close()

    def _list_sqlite_sessions(
        self,
        conn: sqlite3.Connection,
        options: SearchOptions,
    ) -> list[SessionMatch]:
        has_turns = sqlite_table_exists(conn, "turns")
        first_msg_sql = (
            """(
                SELECT t.user_message FROM turns t
                WHERE t.session_id = s.id
                  AND t.user_message IS NOT NULL
                  AND t.user_message != ''
                ORDER BY t.turn_index ASC
                LIMIT 1
            )"""
            if has_turns
            else "NULL"
        )
        rows = conn.execute(
            f"""
            SELECT s.id, s.cwd, s.repository, s.branch, s.summary, s.created_at, s.updated_at,
                   {first_msg_sql} AS first_user_message
            FROM sessions s
            ORDER BY COALESCE(s.updated_at, s.created_at) DESC
            """  # nosec B608
        ).fetchall()

        matches: list[SessionMatch] = []
        for row in rows:
            cwd = row["cwd"]
            if not cwd_matches(cwd, options.cwd_filter):
                continue
            title = clean_title(row["summary"] or row["first_user_message"])
            extra: dict[str, str] = {}
            if row["branch"]:
                extra["branch"] = str(row["branch"])
            if row["repository"]:
                extra["repository"] = str(row["repository"])
            matches.append(
                SessionMatch(
                    agent=self.name,
                    session_id=str(row["id"]),
                    title=title,
                    updated_at=parse_timestamp(row["updated_at"] or row["created_at"]),
                    cwd=str(cwd) if cwd else None,
                    snippet=None,
                    match_source=None,
                    extra=extra,
                )
            )
        return matches

    def _query_sqlite_sessions(
        self,
        conn: sqlite3.Connection,
        options: SearchOptions,
    ) -> list[SessionMatch]:
        query = options.query
        cs = options.case_sensitive
        hits: dict[str, tuple[int, str, str]] = {}

        def record_hit(session_id: str, source: str, text: str) -> None:
            priority = _SOURCE_PRIORITY.get(source, 99)
            existing = hits.get(session_id)
            if existing is not None and existing[0] <= priority:
                return
            snippet = extract_snippet(text, query, case_sensitive=cs)
            hits[session_id] = (priority, source, snippet)

        # 1. Search sessions metadata
        meta_cols = ("summary", "cwd", "repository", "branch", "id")
        meta_where = " OR ".join(sql_contains_expr(col, case_sensitive=cs) for col in meta_cols)
        meta_rows = conn.execute(
            f"SELECT id, summary, cwd, repository, branch FROM sessions WHERE {meta_where}",  # nosec B608
            tuple(query for _ in meta_cols),
        ).fetchall()
        for row in meta_rows:
            sid = str(row["id"])
            if contains_query(row["summary"], query, case_sensitive=cs):
                record_hit(sid, "summary", str(row["summary"]))
            else:
                for col in ("repository", "branch", "cwd", "id"):
                    val = row[col]
                    if contains_query(val, query, case_sensitive=cs):
                        record_hit(sid, "metadata", f"{col}: {val}")
                        break

        # 2. Search conversation turns
        if sqlite_table_exists(conn, "turns"):
            u_expr = sql_contains_expr("user_message", case_sensitive=cs)
            a_expr = sql_contains_expr("assistant_response", case_sensitive=cs)
            turn_rows = conn.execute(
                f"""
                SELECT session_id, user_message, assistant_response
                FROM turns
                WHERE {u_expr} OR {a_expr}
                ORDER BY turn_index DESC
                """,  # nosec B608
                (query, query),
            ).fetchall()
            for row in turn_rows:
                sid = str(row["session_id"])
                if contains_query(row["user_message"], query, case_sensitive=cs):
                    record_hit(sid, "user", str(row["user_message"]))
                elif contains_query(row["assistant_response"], query, case_sensitive=cs):
                    record_hit(sid, "assistant", str(row["assistant_response"]))

        # 3. Search checkpoints
        if sqlite_table_exists(conn, "checkpoints"):
            cp_cols = (
                "title",
                "overview",
                "work_done",
                "technical_details",
                "history",
                "next_steps",
                "important_files",
            )
            cp_where = " OR ".join(sql_contains_expr(col, case_sensitive=cs) for col in cp_cols)
            cp_rows = conn.execute(
                f"""
                SELECT session_id, {", ".join(cp_cols)}
                FROM checkpoints
                WHERE {cp_where}
                ORDER BY checkpoint_number DESC
                """,  # nosec B608
                tuple(query for _ in cp_cols),
            ).fetchall()
            for row in cp_rows:
                sid = str(row["session_id"])
                for col in cp_cols:
                    val = row[col]
                    if contains_query(val, query, case_sensitive=cs):
                        record_hit(sid, "checkpoint", str(val))
                        break

        # 4. Search session_files
        if sqlite_table_exists(conn, "session_files"):
            f_expr = sql_contains_expr("file_path", case_sensitive=cs)
            file_rows = conn.execute(
                f"SELECT session_id, file_path FROM session_files WHERE {f_expr}",  # nosec B608
                (query,),
            ).fetchall()
            for row in file_rows:
                record_hit(str(row["session_id"]), "file", str(row["file_path"]))

        if not hits:
            return []

        has_turns = sqlite_table_exists(conn, "turns")
        first_msg_sql = (
            """(
                SELECT t.user_message FROM turns t
                WHERE t.session_id = s.id
                  AND t.user_message IS NOT NULL
                  AND t.user_message != ''
                ORDER BY t.turn_index ASC
                LIMIT 1
            )"""
            if has_turns
            else "NULL"
        )

        hit_ids = list(hits.keys())
        matches: list[SessionMatch] = []
        chunk_size = 400
        for idx in range(0, len(hit_ids), chunk_size):
            chunk = hit_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT s.id, s.cwd, s.repository, s.branch, s.summary, s.created_at, s.updated_at,
                       {first_msg_sql} AS first_user_message
                FROM sessions s
                WHERE s.id IN ({placeholders})
                """,  # nosec B608
                tuple(chunk),
            ).fetchall()
            for row in rows:
                cwd = row["cwd"]
                if not cwd_matches(cwd, options.cwd_filter):
                    continue
                sid = str(row["id"])
                _, source, snippet = hits[sid]
                extra: dict[str, str] = {}
                if row["branch"]:
                    extra["branch"] = str(row["branch"])
                if row["repository"]:
                    extra["repository"] = str(row["repository"])
                matches.append(
                    SessionMatch(
                        agent=self.name,
                        session_id=sid,
                        title=clean_title(row["summary"] or row["first_user_message"]),
                        updated_at=parse_timestamp(row["updated_at"] or row["created_at"]),
                        cwd=str(cwd) if cwd else None,
                        snippet=snippet or None,
                        match_source=source,
                        extra=extra,
                    )
                )
        return matches

    def _search_session_state(
        self,
        options: SearchOptions,
        *,
        skip_ids: set[str],
    ) -> list[SessionMatch]:
        if not self.state_dir.is_dir():
            return []

        matches: list[SessionMatch] = []
        try:
            entries = list(self.state_dir.iterdir())
        except OSError:
            return []

        for entry in entries:
            if not entry.is_dir():
                continue
            sid = entry.name
            if sid in skip_ids:
                continue
            match = self._inspect_state_dir(entry, options)
            if match is not None:
                matches.append(match)
        return matches

    def _inspect_state_dir(
        self,
        session_dir: Path,
        options: SearchOptions,
    ) -> SessionMatch | None:
        meta = _parse_workspace_yaml(session_dir / "workspace.yaml")
        events_path = session_dir / "events.jsonl"
        has_events = events_path.is_file() and events_path.stat().st_size > 0
        if not meta and not has_events:
            return None

        sid = meta.get("id") or session_dir.name
        cwd = meta.get("cwd") or None
        if cwd is not None and not cwd_matches(cwd, options.cwd_filter):
            return None

        title_candidate = meta.get("name") or meta.get("summary") or ""
        branch = meta.get("branch") or ""
        repository = meta.get("repository") or ""
        updated_at = parse_timestamp(meta.get("updated_at") or meta.get("created_at"))

        query = options.query
        cs = options.case_sensitive
        best_priority = 999
        best_source: str | None = None
        best_snippet: str | None = None
        first_user_msg = ""

        def consider(source: str, text: str) -> None:
            nonlocal best_priority, best_source, best_snippet
            if not query or not contains_query(text, query, case_sensitive=cs):
                return
            prio = _SOURCE_PRIORITY.get(source, 99)
            if prio < best_priority:
                best_priority = prio
                best_source = source
                best_snippet = extract_snippet(text, query, case_sensitive=cs)

        if query:
            if title_candidate:
                consider("summary", title_candidate)
            for label, val in (
                ("repository", repository),
                ("branch", branch),
                ("cwd", cwd or ""),
                ("id", sid),
            ):
                if val:
                    consider("metadata", f"{label}: {val}")

        if has_events:
            try:
                with events_path.open(encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            event = json.loads(raw_line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        ev_type = event.get("type")
                        data = event.get("data")
                        if not isinstance(data, dict):
                            continue
                        ev_ts = parse_timestamp(event.get("timestamp"))
                        if ev_ts is not None and (updated_at is None or ev_ts > updated_at):
                            updated_at = ev_ts

                        if ev_type == "session.start":
                            ctx = data.get("context")
                            if isinstance(ctx, dict):
                                cwd = cwd or ctx.get("cwd")
                                branch = branch or str(ctx.get("branch") or "")
                                repository = repository or str(ctx.get("repository") or "")
                        elif ev_type == "user.message":
                            content = data.get("content")
                            if isinstance(content, str) and content.strip():
                                if not first_user_msg:
                                    first_user_msg = content
                                consider("user", content)
                        elif ev_type == "assistant.message":
                            content = data.get("content")
                            if isinstance(content, str) and content.strip():
                                consider("assistant", content)
            except OSError:
                pass

        if not cwd_matches(cwd, options.cwd_filter):
            return None

        if query:
            if best_source is None:
                return None
        elif not title_candidate and not first_user_msg:
            return None

        if updated_at is None:
            ref_file = events_path if has_events else session_dir / "workspace.yaml"
            try:
                updated_at = datetime.fromtimestamp(ref_file.stat().st_mtime, tz=UTC)
            except OSError:
                updated_at = None

        extra: dict[str, str] = {}
        if branch:
            extra["branch"] = branch
        if repository:
            extra["repository"] = repository

        return SessionMatch(
            agent=self.name,
            session_id=sid,
            title=clean_title(title_candidate or first_user_msg),
            updated_at=updated_at,
            cwd=cwd,
            snippet=best_snippet,
            match_source=best_source,
            extra=extra,
        )
