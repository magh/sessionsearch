"""Text matching, snippet extraction, timestamp parsing, and terminal formatting helpers."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_CYAN = "\033[36m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[1;33m"
ANSI_MAGENTA = "\033[35m"
ANSI_BLUE = "\033[34m"
ANSI_RED = "\033[31m"

AGENT_COLORS: dict[str, str] = {
    "copilot": ANSI_CYAN,
    "codex": ANSI_GREEN,
    "pi": ANSI_MAGENTA,
    "claude-code": ANSI_YELLOW,
    "opencode": ANSI_BLUE,
    "hermes": ANSI_CYAN,
    "openclaw": ANSI_RED,
}


def parse_timestamp(value: str | int | float | None) -> datetime | None:
    """Parse ISO-8601, SQLite datetime, or Unix epoch (s/ms) into a UTC datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        # Heuristic: values >= 1e11 are milliseconds since epoch (post-1973).
        seconds = float(value) / 1000.0 if value >= 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None

    text = value.strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        pass
    else:
        return parse_timestamp(numeric)

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    # Python 3.11+ fromisoformat handles fractional seconds of up to 6 digits;
    # trim nanosecond precision (e.g. Codex 9-digit fractional seconds) safely.
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_timestamp(dt: datetime | None) -> str:
    """Format a UTC datetime in local time for compact display."""
    if dt is None:
        return "unknown"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def collapse_whitespace(text: str) -> str:
    """Collapse runs of whitespace/newlines into single spaces."""
    return " ".join(text.split())


def clean_title(text: str | None, max_len: int = 80) -> str:
    """Normalize a session title/summary to a compact single line."""
    if not text:
        return "(untitled)"
    cleaned = collapse_whitespace(text)
    if not cleaned:
        return "(untitled)"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def contains_query(text: str | None, query: str, *, case_sensitive: bool = False) -> bool:
    """Return True if query occurs as a substring of text."""
    if not query:
        return True
    if not text:
        return False
    if case_sensitive:
        return query in text
    return query.casefold() in text.casefold()


def extract_snippet(
    text: str,
    query: str,
    *,
    case_sensitive: bool = False,
    max_len: int = 120,
) -> str:
    """Extract a single-line excerpt centered around the first occurrence of query."""
    cleaned = collapse_whitespace(text)
    if not cleaned:
        return ""
    if not query:
        return cleaned if len(cleaned) <= max_len else cleaned[: max_len - 3].rstrip() + "..."

    if case_sensitive:
        idx = cleaned.find(query)
        match_len = len(query)
    else:
        idx = cleaned.lower().find(query.lower())
        match_len = len(query)
        if idx == -1:
            # Fallback for rare Unicode casefold length differences.
            if query.casefold() in cleaned.casefold():
                return (
                    cleaned
                    if len(cleaned) <= max_len
                    else cleaned[: max_len - 3].rstrip() + "..."
                )
            return ""

    if idx == -1:
        return ""
    if len(cleaned) <= max_len:
        return cleaned

    context = max((max_len - match_len) // 2, 16)
    start = max(0, idx - context)
    end = min(len(cleaned), idx + match_len + context)
    if end - start < max_len:
        if start == 0:
            end = min(len(cleaned), max_len)
        elif end == len(cleaned):
            start = max(0, len(cleaned) - max_len)

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(cleaned) else ""
    return f"{prefix}{cleaned[start:end].strip()}{suffix}"


def highlight_match(
    text: str,
    query: str,
    *,
    case_sensitive: bool = False,
    use_color: bool = True,
) -> str:
    """Highlight occurrences of query in text with ANSI bold yellow."""
    if not use_color or not query or not text:
        return text
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(query), flags)
    return pattern.sub(lambda m: f"{ANSI_YELLOW}{m.group(0)}{ANSI_RESET}", text)


def shorten_path(path: str | None) -> str:
    """Replace the user's home prefix with ~ for display."""
    if not path:
        return ""
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home) :]
    return path


def cwd_matches(session_cwd: str | None, cwd_filter: str | None) -> bool:
    """Return True if session_cwd is inside or equal to cwd_filter."""
    if not cwd_filter:
        return True
    if not session_cwd:
        return False
    norm_filter = os.path.normpath(os.path.expanduser(cwd_filter))
    norm_session = os.path.normpath(os.path.expanduser(session_cwd))
    if norm_session == norm_filter:
        return True
    return norm_session.startswith(norm_filter + os.sep)


def extract_text_from_content(content: object) -> str:
    """Extract plain text from common agent JSON message content shapes."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type")
                if item_type in (None, "text", "input_text", "output_text"):
                    text_val = item.get("text")
                    if isinstance(text_val, str) and text_val:
                        parts.append(text_val)
                elif "content" in item and isinstance(item["content"], str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(content, dict):
        text_val = content.get("text")
        if isinstance(text_val, str):
            return text_val
        inner = content.get("content")
        if isinstance(inner, (str, list)):
            return extract_text_from_content(inner)
    return ""


def colorize(text: str, code: str, *, use_color: bool) -> str:
    """Wrap text in an ANSI color sequence when color output is enabled."""
    if not use_color:
        return text
    return f"{code}{text}{ANSI_RESET}"
