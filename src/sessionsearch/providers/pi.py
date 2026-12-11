"""Pi coding agent session provider."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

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


class PiProvider(SessionProvider):
    """Provider for Pi coding agent (~/.pi/agent/sessions/*/*.jsonl)."""

    name = "pi"
    aliases = ("pi-agent",)
    cli_binary = "pi"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_dir = os.environ.get("PI_CODING_AGENT_DIR")
            self._base_dir = (
                Path(env_dir).expanduser() if env_dir else Path.home() / ".pi" / "agent"
            )

    @property
    def sessions_dir(self) -> Path:
        return self._base_dir / "sessions"

    def data_location(self) -> str:
        return shorten_path(str(self.sessions_dir))

    def has_data(self) -> bool:
        return self.sessions_dir.is_dir()

    def resume_command(self, match: SessionMatch) -> list[str]:
        target = match.resume_target or match.session_id
        return [self.cli_binary, "--session", target]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        if not self.sessions_dir.is_dir():
            return []

        matches: list[SessionMatch] = []
        for path in self.sessions_dir.rglob("*.jsonl"):
            match = self._parse_session_file(path, options)
            if match is not None:
                matches.append(match)
        return matches

    def _parse_session_file(self, path: Path, options: SearchOptions) -> SessionMatch | None:
        sid = ""
        cwd: str | None = None
        session_name = ""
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

                    ev_type = obj.get("type")
                    if ev_type == "session":
                        sid = str(obj.get("id") or sid)
                        raw_cwd = obj.get("cwd")
                        if isinstance(raw_cwd, str) and raw_cwd:
                            cwd = raw_cwd
                            if not cwd_matches(cwd, options.cwd_filter):
                                return None
                    elif ev_type == "session_info":
                        name_val = obj.get("name")
                        if isinstance(name_val, str) and name_val.strip():
                            session_name = name_val.strip()
                            if (
                                query
                                and best_source is None
                                and contains_query(session_name, query, case_sensitive=cs)
                            ):
                                best_source = "summary"
                                best_snippet = extract_snippet(
                                    session_name, query, case_sensitive=cs
                                )
                    elif ev_type == "message":
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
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

        if not sid:
            sid = path.stem
        if not cwd_matches(cwd, options.cwd_filter):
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
        elif not session_name and not first_user_msg:
            return None

        if updated_at is None:
            try:
                updated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                updated_at = None

        return SessionMatch(
            agent=self.name,
            session_id=sid,
            title=clean_title(session_name or first_user_msg),
            updated_at=updated_at,
            cwd=cwd,
            snippet=best_snippet,
            match_source=best_source,
            resume_target=str(path),
        )

    def _find_session_file(self, match: SessionMatch) -> Path | None:
        if match.resume_target:
            candidate = Path(match.resume_target)
            if candidate.is_file():
                return candidate
        if self.sessions_dir.is_dir():
            for path in self.sessions_dir.rglob("*.jsonl"):
                if match.session_id in path.stem:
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
                    ts = parse_timestamp(obj.get("timestamp"))
                    if created_at is None and ts is not None:
                        created_at = ts
                    ev_type = obj.get("type")
                    if ev_type == "model_change":
                        m = obj.get("modelId") or obj.get("model")
                        if isinstance(m, str) and m:
                            model = m
                    elif ev_type == "message":
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        role = str(msg.get("role") or "")
                        if role not in ("user", "assistant", "toolResult", "tool"):
                            continue
                        if isinstance(msg.get("model"), str) and msg["model"]:
                            model = msg["model"]
                        if role in ("toolResult", "tool"):
                            cid = str(msg.get("toolCallId") or "") or None
                            tname = str(msg.get("toolName") or "") or None
                            text = extract_text_from_content(msg.get("content"))
                            is_err = bool(msg.get("isError"))
                            events.append(
                                SessionEvent(
                                    kind="tool_result",
                                    title=tname,
                                    content=text,
                                    call_id=cid,
                                    status="error" if is_err else "ok",
                                    timestamp=ts,
                                )
                            )
                        else:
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
