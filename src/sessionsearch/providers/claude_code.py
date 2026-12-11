"""Claude Code CLI session provider."""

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


class ClaudeCodeProvider(SessionProvider):
    """Provider for Claude Code CLI (~/.claude/projects/*/*.jsonl)."""

    name = "claude-code"
    aliases = ("claude", "claudecode")
    cli_binary = "claude"

    def __init__(self, base_dir: Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = base_dir
        else:
            env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
            self._base_dir = Path(env_dir).expanduser() if env_dir else Path.home() / ".claude"

    @property
    def projects_dir(self) -> Path:
        return self._base_dir / "projects"

    def data_location(self) -> str:
        return shorten_path(str(self.projects_dir))

    def has_data(self) -> bool:
        return self.projects_dir.is_dir()

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, "--resume", match.session_id]

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        if not self.projects_dir.is_dir():
            return []

        matches: list[SessionMatch] = []
        for path in self.projects_dir.rglob("*.jsonl"):
            # Skip subagent sidechain transcript files.
            if path.name.startswith("agent-"):
                continue
            match = self._parse_session_file(path, options)
            if match is not None:
                matches.append(match)
        return matches

    def _parse_session_file(self, path: Path, options: SearchOptions) -> SessionMatch | None:
        sid = path.stem
        cwd: str | None = None
        branch = ""
        summary = ""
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
                    if obj.get("isSidechain") is True:
                        continue

                    ts = parse_timestamp(obj.get("timestamp"))
                    if ts is not None and (updated_at is None or ts > updated_at):
                        updated_at = ts

                    if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                        sid = obj["sessionId"]
                    if cwd is None and isinstance(obj.get("cwd"), str) and obj["cwd"]:
                        cwd = obj["cwd"]
                        if not cwd_matches(cwd, options.cwd_filter):
                            return None
                    if not branch and isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                        branch = obj["gitBranch"]

                    rec_type = obj.get("type")
                    if rec_type == "summary":
                        sum_val = obj.get("summary")
                        if isinstance(sum_val, str) and sum_val.strip():
                            summary = sum_val.strip()
                            if (
                                query
                                and best_source is None
                                and contains_query(summary, query, case_sensitive=cs)
                            ):
                                best_source = "summary"
                                best_snippet = extract_snippet(summary, query, case_sensitive=cs)
                    elif rec_type in ("user", "assistant"):
                        msg = obj.get("message")
                        if isinstance(msg, dict):
                            text = extract_text_from_content(msg.get("content"))
                        else:
                            text = extract_text_from_content(obj.get("content"))
                        if not text.strip():
                            continue
                        if rec_type == "user" and not first_user_msg:
                            first_user_msg = text
                        if query and contains_query(text, query, case_sensitive=cs):
                            if rec_type == "user" and best_source != "user":
                                best_source = "user"
                                best_snippet = extract_snippet(text, query, case_sensitive=cs)
                            elif rec_type == "assistant" and best_source not in (
                                "user",
                                "assistant",
                            ):
                                best_source = "assistant"
                                best_snippet = extract_snippet(text, query, case_sensitive=cs)
        except OSError:
            return None

        if not cwd_matches(cwd, options.cwd_filter):
            return None

        if query:
            if best_source is None:
                if cwd and contains_query(cwd, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = extract_snippet(cwd, query, case_sensitive=cs)
                elif branch and contains_query(branch, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = f"branch: {branch}"
                elif contains_query(sid, query, case_sensitive=cs):
                    best_source = "metadata"
                    best_snippet = sid
                else:
                    return None
        elif not summary and not first_user_msg:
            return None

        if updated_at is None:
            try:
                updated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                updated_at = None

        extra: dict[str, str] = {}
        if branch:
            extra["branch"] = branch

        return SessionMatch(
            agent=self.name,
            session_id=sid,
            title=clean_title(summary or first_user_msg),
            updated_at=updated_at,
            cwd=cwd,
            snippet=best_snippet,
            match_source=best_source,
            resume_target=str(path),
            extra=extra,
        )

    def _find_session_file(self, match: SessionMatch) -> Path | None:
        if match.resume_target:
            candidate = Path(match.resume_target)
            if candidate.is_file():
                return candidate
        if self.projects_dir.is_dir():
            for path in self.projects_dir.rglob(f"{match.session_id}.jsonl"):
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
        metadata: dict[str, str] = dict(match.extra)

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
                    if not isinstance(obj, dict) or obj.get("isSidechain") is True:
                        continue
                    ts = parse_timestamp(obj.get("timestamp"))
                    if created_at is None and ts is not None:
                        created_at = ts
                    if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                        metadata.setdefault("branch", obj["gitBranch"])
                    rec_type = obj.get("type")
                    if rec_type == "summary":
                        sum_val = obj.get("summary")
                        if isinstance(sum_val, str) and sum_val.strip():
                            events.append(
                                SessionEvent(
                                    kind="info",
                                    title="Summary",
                                    content=sum_val.strip(),
                                    timestamp=ts,
                                )
                            )
                    elif rec_type in ("user", "assistant"):
                        msg = obj.get("message")
                        ev_meta: dict[str, str] = {}
                        if isinstance(msg, dict):
                            msg_model = msg.get("model")
                            if isinstance(msg_model, str) and msg_model:
                                model = msg_model
                                ev_meta["model"] = msg_model
                            content = msg.get("content")
                        else:
                            content = obj.get("content")
                        events.extend(
                            extract_content_events(
                                str(rec_type), content, timestamp=ts, metadata=ev_meta
                            )
                        )
        except OSError:
            return super().load_session(match)

        return SessionTranscript(
            match=match,
            events=tuple(events),
            created_at=created_at,
            model=model,
            source_path=str(path),
            metadata=metadata,
        )
