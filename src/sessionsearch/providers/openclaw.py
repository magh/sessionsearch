"""OpenClaw agent session provider."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sessionsearch.models import SearchOptions, SessionEvent, SessionMatch, SessionTranscript
from sessionsearch.providers.base import SessionProvider, extract_content_events
from sessionsearch.text import (
    clean_title,
    contains_query,
    cwd_matches,
    extract_snippet,
    extract_text_from_content,
    parse_timestamp,
    shorten_path,
)


def _load_sessions_index(index_path: Path) -> dict[str, dict[str, Any]]:
    """Load OpenClaw sessions.json keyed by sessionId."""
    if not index_path.is_file():
        return {}
    try:
        raw = json.loads(index_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}

    by_session_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            sid = str(value.get("sessionId") or value.get("id") or key)
            entry = dict(value)
            entry.setdefault("_session_key", str(key))
            by_session_id[sid] = entry
    return by_session_id


class OpenClawProvider(SessionProvider):
    """Provider for OpenClaw (~/.openclaw/agents/<agentId>/sessions/*.jsonl)."""

    name = "openclaw"
    aliases = ()
    cli_binary = "openclaw"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_home = os.environ.get("OPENCLAW_HOME")
            self._base_dir = Path(env_home).expanduser() if env_home else Path.home() / ".openclaw"

    @property
    def agents_dir(self) -> Path:
        return self._base_dir / "agents"

    def data_location(self) -> str:
        return shorten_path(str(self.agents_dir))

    def has_data(self) -> bool:
        return self.agents_dir.is_dir()

    def resume_command(self, match: SessionMatch) -> list[str]:
        target = match.resume_target or match.session_id
        return [self.cli_binary, "resume", target]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        if not self.agents_dir.is_dir():
            return []

        matches: list[SessionMatch] = []
        try:
            agent_dirs = [p for p in self.agents_dir.iterdir() if p.is_dir()]
        except OSError:
            return []

        for agent_dir in agent_dirs:
            sessions_dir = agent_dir / "sessions"
            if not sessions_dir.is_dir():
                continue
            agent_id = agent_dir.name
            index = _load_sessions_index(sessions_dir / "sessions.json")
            for path in sessions_dir.glob("*.jsonl"):
                match = self._parse_session_file(
                    path,
                    agent_id=agent_id,
                    meta=index.get(path.stem, {}),
                    options=options,
                )
                if match is not None:
                    matches.append(match)
        return matches

    def _parse_session_file(
        self,
        path: Path,
        *,
        agent_id: str,
        meta: dict[str, Any],
        options: SearchOptions,
    ) -> SessionMatch | None:
        sid = str(meta.get("sessionId") or path.stem)
        session_key = str(meta.get("_session_key") or sid)
        cwd_raw = meta.get("cwd") or meta.get("workspace")
        cwd = str(cwd_raw) if isinstance(cwd_raw, str) and cwd_raw else None
        if cwd is not None and not cwd_matches(cwd, options.cwd_filter):
            return None

        title_candidate = str(meta.get("title") or meta.get("label") or "")
        updated_at = parse_timestamp(meta.get("updatedAt") or meta.get("lastActivityAt"))
        first_user_msg = ""
        best_source: str | None = None
        best_snippet: str | None = None
        query = options.query
        cs = options.case_sensitive

        if query and title_candidate and contains_query(title_candidate, query, case_sensitive=cs):
            best_source = "summary"
            best_snippet = extract_snippet(title_candidate, query, case_sensitive=cs)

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

                    ts = parse_timestamp(obj.get("timestamp") or obj.get("createdAt"))
                    if ts is not None and (updated_at is None or ts > updated_at):
                        updated_at = ts

                    if cwd is None and isinstance(obj.get("cwd"), str) and obj["cwd"]:
                        cwd = obj["cwd"]
                        if not cwd_matches(cwd, options.cwd_filter):
                            return None

                    raw_msg = obj.get("message")
                    msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else obj
                    role = msg.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    text = extract_text_from_content(msg.get("content"))
                    if not text.strip():
                        continue
                    if role == "user" and not first_user_msg:
                        first_user_msg = text
                    if query and contains_query(text, query, case_sensitive=cs):
                        if role == "user" and best_source != "user":
                            best_source = "user"
                            best_snippet = extract_snippet(text, query, case_sensitive=cs)
                        elif role == "assistant" and best_source not in ("user", "assistant"):
                            best_source = "assistant"
                            best_snippet = extract_snippet(text, query, case_sensitive=cs)
        except OSError:
            return None

        if not cwd_matches(cwd, options.cwd_filter):
            return None

        if query:
            if best_source is None:
                if contains_query(session_key, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = session_key
                elif contains_query(sid, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = sid
                else:
                    return None
        elif not title_candidate and not first_user_msg:
            return None

        if updated_at is None:
            try:
                updated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                updated_at = None

        return SessionMatch(
            agent=self.name,
            session_id=sid,
            title=clean_title(title_candidate or first_user_msg),
            updated_at=updated_at,
            cwd=cwd,
            snippet=best_snippet,
            match_source=best_source,
            resume_target=session_key,
            extra={"agent_id": agent_id},
        )

    def _find_session_file(self, match: SessionMatch) -> Path | None:
        agent_id = match.extra.get("agent_id")
        if agent_id:
            candidate = self.agents_dir / agent_id / "sessions" / f"{match.session_id}.jsonl"
            if candidate.is_file():
                return candidate
        if self.agents_dir.is_dir():
            for path in self.agents_dir.rglob(f"{match.session_id}.jsonl"):
                if path.is_file():
                    return path
        return None

    def load_session(self, match: SessionMatch) -> SessionTranscript:
        path = self._find_session_file(match)
        if path is None:
            return super().load_session(match)

        events: list[SessionEvent] = []
        created_at: datetime | None = None
        model: str | None = None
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
                    ts = parse_timestamp(obj.get("timestamp") or obj.get("createdAt"))
                    if created_at is None and ts is not None:
                        created_at = ts
                    raw_msg = obj.get("message")
                    msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else obj
                    role = str(msg.get("role") or "")
                    if isinstance(msg.get("model"), str) and msg["model"]:
                        model = msg["model"]
                    if role in ("user", "assistant", "tool", "toolResult"):
                        events.extend(
                            extract_content_events(role, msg.get("content"), timestamp=ts)
                        )
        except OSError:
            return super().load_session(match)

        return SessionTranscript(
            match=match,
            events=tuple(events),
            created_at=created_at,
            model=model,
            source_path=str(path),
            metadata=dict(match.extra),
        )
