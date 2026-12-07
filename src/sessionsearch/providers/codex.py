"""OpenAI Codex CLI session provider."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import UTC, datetime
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

_VERSIONED_DB_RE = re.compile(r"^([a-z_]+)_(\d+)\.sqlite$")


def _latest_versioned_db(base_dir: Path, prefix: str) -> Path | None:
    """Return the highest-numbered `<prefix>_<N>.sqlite` file under base_dir."""
    if not base_dir.is_dir():
        return None
    best_num = -1
    best_path: Path | None = None
    try:
        for entry in base_dir.iterdir():
            if not entry.is_file():
                continue
            match = _VERSIONED_DB_RE.match(entry.name)
            if match and match.group(1) == prefix:
                num = int(match.group(2))
                if num > best_num:
                    best_num = num
                    best_path = entry
    except OSError:
        return None
    return best_path


def _extract_thread_item_text(item_type: str, item_json: str) -> str:
    """Extract human-readable text from a Codex thread_items JSON payload."""
    try:
        obj = json.loads(item_json)
    except json.JSONDecodeError:
        return ""
    if not isinstance(obj, dict):
        return ""
    if item_type == "userMessage":
        return extract_text_from_content(obj.get("content"))
    if item_type == "agentMessage":
        text = obj.get("text")
        if isinstance(text, str):
            return text
        return extract_text_from_content(obj.get("content"))
    return ""


class CodexProvider(SessionProvider):
    """Provider for Codex CLI (~/.codex/state_*.sqlite, thread_history_*.sqlite, sessions/)."""

    name = "codex"
    aliases = ("codex-cli",)
    cli_binary = "codex"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_home = os.environ.get("CODEX_HOME")
            self._base_dir = Path(env_home).expanduser() if env_home else Path.home() / ".codex"

    @property
    def sessions_dir(self) -> Path:
        return self._base_dir / "sessions"

    def data_location(self) -> str:
        state_db = _latest_versioned_db(self._base_dir, "state")
        if state_db is not None:
            return shorten_path(str(state_db))
        return shorten_path(str(self.sessions_dir))

    def has_data(self) -> bool:
        return (
            _latest_versioned_db(self._base_dir, "state") is not None
            or self.sessions_dir.is_dir()
        )

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, "resume", match.session_id]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        state_db = _latest_versioned_db(self._base_dir, "state")
        if state_db is not None:
            matches, seen_ids = self._search_sqlite(state_db, options)
            if self.sessions_dir.is_dir():
                matches.extend(self._search_rollouts(options, skip_ids=seen_ids))
            return matches
        return self._search_rollouts(options, skip_ids=set())

    def _search_sqlite(
        self,
        state_db: Path,
        options: SearchOptions,
    ) -> tuple[list[SessionMatch], set[str]]:
        conn = open_sqlite_readonly(state_db)
        if conn is None:
            return [], set()

        try:
            if not sqlite_table_exists(conn, "threads"):
                return [], set()
            cols = sqlite_table_columns(conn, "threads")
            select_cols = [
                c
                for c in (
                    "id",
                    "cwd",
                    "title",
                    "first_user_message",
                    "name",
                    "preview",
                    "updated_at",
                    "updated_at_ms",
                    "created_at",
                    "rollout_path",
                    "archived",
                    "git_branch",
                )
                if c in cols
            ]
            where_clause = "WHERE archived = 0" if "archived" in cols else ""
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM threads {where_clause}"  # nosec B608
            ).fetchall()
        except sqlite3.Error:
            return [], set()
        finally:
            conn.close()

        all_ids = {str(row["id"]) for row in rows if row["id"]}
        history_hits = self._search_thread_history(options) if options.query else {}

        matches: list[SessionMatch] = []
        query = options.query
        cs = options.case_sensitive

        for row in rows:
            sid = str(row["id"])
            row_keys = set(row.keys())
            cwd = str(row["cwd"]) if "cwd" in row_keys and row["cwd"] else None
            if not cwd_matches(cwd, options.cwd_filter):
                continue

            name = str(row["name"]) if "name" in row_keys and row["name"] else ""
            title_val = str(row["title"]) if "title" in row_keys and row["title"] else ""
            first_msg = (
                str(row["first_user_message"])
                if "first_user_message" in row_keys and row["first_user_message"]
                else ""
            )
            preview = str(row["preview"]) if "preview" in row_keys and row["preview"] else ""
            branch = (
                str(row["git_branch"]) if "git_branch" in row_keys and row["git_branch"] else ""
            )
            rollout_path = (
                str(row["rollout_path"])
                if "rollout_path" in row_keys and row["rollout_path"]
                else ""
            )

            ts_raw = None
            for col in ("updated_at_ms", "updated_at", "created_at"):
                if col in row_keys and row[col]:
                    ts_raw = row[col]
                    break
            updated_at = parse_timestamp(ts_raw)
            display_title = clean_title(name or title_val or first_msg or preview)

            extra: dict[str, str] = {}
            if branch:
                extra["branch"] = branch

            if not query:
                if not (name or title_val or first_msg or preview):
                    continue
                matches.append(
                    SessionMatch(
                        agent=self.name,
                        session_id=sid,
                        title=display_title,
                        updated_at=updated_at,
                        cwd=cwd,
                        extra=extra,
                    )
                )
                continue

            hit_source: str | None = None
            hit_snippet: str | None = None

            if sid in history_hits:
                hit_source, hit_snippet = history_hits[sid]
            else:
                for src, candidate in (
                    ("summary", name),
                    ("user", title_val),
                    ("user", first_msg),
                    ("summary", preview),
                    ("metadata", cwd or ""),
                    ("metadata", branch),
                    ("metadata", sid),
                ):
                    if candidate and contains_query(candidate, query, case_sensitive=cs):
                        hit_source = src
                        hit_snippet = extract_snippet(candidate, query, case_sensitive=cs)
                        break

            if hit_source is None and rollout_path:
                rollout_hit = self._search_single_rollout_content(Path(rollout_path), options)
                if rollout_hit is not None:
                    hit_source, hit_snippet = rollout_hit

            if hit_source is None:
                continue

            matches.append(
                SessionMatch(
                    agent=self.name,
                    session_id=sid,
                    title=display_title,
                    updated_at=updated_at,
                    cwd=cwd,
                    snippet=hit_snippet,
                    match_source=hit_source,
                    extra=extra,
                )
            )

        return matches, all_ids

    def _search_thread_history(self, options: SearchOptions) -> dict[str, tuple[str, str]]:
        history_db = _latest_versioned_db(self._base_dir, "thread_history")
        if history_db is None or not options.query:
            return {}
        conn = open_sqlite_readonly(history_db)
        if conn is None:
            return {}

        hits: dict[str, tuple[str, str]] = {}
        try:
            if not sqlite_table_exists(conn, "thread_items"):
                return {}
            expr = sql_contains_expr("item_json", case_sensitive=options.case_sensitive)
            rows = conn.execute(
                f"""
                SELECT thread_id, item_type, item_json
                FROM thread_items
                WHERE item_type IN ('userMessage', 'agentMessage')
                  AND {expr}
                ORDER BY rollout_ordinal DESC
                """,  # nosec B608
                (options.query,),
            ).fetchall()
            for row in rows:
                tid = str(row["thread_id"])
                item_type = str(row["item_type"])
                text = _extract_thread_item_text(item_type, str(row["item_json"]))
                if not contains_query(text, options.query, case_sensitive=options.case_sensitive):
                    continue
                source = "user" if item_type == "userMessage" else "assistant"
                existing = hits.get(tid)
                if existing is not None and existing[0] == "user":
                    continue
                snippet = extract_snippet(
                    text,
                    options.query,
                    case_sensitive=options.case_sensitive,
                )
                hits[tid] = (source, snippet)
        except sqlite3.Error:
            return {}
        finally:
            conn.close()
        return hits

    def _search_single_rollout_content(
        self,
        path: Path,
        options: SearchOptions,
    ) -> tuple[str, str] | None:
        if not path.is_file():
            return None
        query = options.query
        cs = options.case_sensitive
        assistant_hit: str | None = None
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    if not contains_query(raw_line, query, case_sensitive=cs):
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "response_item":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "message":
                        continue
                    role = payload.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    text = extract_text_from_content(payload.get("content"))
                    if not contains_query(text, query, case_sensitive=cs):
                        continue
                    if role == "user":
                        return ("user", extract_snippet(text, query, case_sensitive=cs))
                    if assistant_hit is None:
                        assistant_hit = extract_snippet(text, query, case_sensitive=cs)
        except OSError:
            return None
        if assistant_hit is not None:
            return ("assistant", assistant_hit)
        return None

    def _search_rollouts(
        self,
        options: SearchOptions,
        *,
        skip_ids: set[str],
    ) -> list[SessionMatch]:
        if not self.sessions_dir.is_dir():
            return []

        matches: list[SessionMatch] = []
        for path in self.sessions_dir.rglob("*.jsonl"):
            match = self._parse_rollout_file(path, options, skip_ids=skip_ids)
            if match is not None:
                matches.append(match)
        return matches

    def _parse_rollout_file(
        self,
        path: Path,
        options: SearchOptions,
        *,
        skip_ids: set[str],
    ) -> SessionMatch | None:
        sid = ""
        cwd: str | None = None
        updated_at: datetime | None = None
        first_user_msg = ""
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
                    ev_ts = parse_timestamp(obj.get("timestamp"))
                    if ev_ts is not None and (updated_at is None or ev_ts > updated_at):
                        updated_at = ev_ts

                    ev_type = obj.get("type")
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue

                    if ev_type == "session_meta":
                        sid = str(payload.get("id") or payload.get("session_id") or sid)
                        if sid and sid in skip_ids:
                            return None
                        raw_cwd = payload.get("cwd")
                        if isinstance(raw_cwd, str) and raw_cwd:
                            cwd = raw_cwd
                            if not cwd_matches(cwd, options.cwd_filter):
                                return None
                    elif ev_type == "response_item" and payload.get("type") == "message":
                        role = payload.get("role")
                        if role not in ("user", "assistant"):
                            continue
                        text = extract_text_from_content(payload.get("content"))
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

        if not sid:
            sid = path.stem
        if sid in skip_ids or not cwd_matches(cwd, options.cwd_filter):
            return None

        if query:
            if best_source is None:
                if cwd and contains_query(cwd, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = extract_snippet(cwd, query, case_sensitive=cs)
                elif contains_query(sid, query, case_sensitive=cs):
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
            cwd=cwd,
            snippet=best_snippet,
            match_source=best_source,
        )
