"""Static HTML session viewer and cross-platform browser launcher."""

from __future__ import annotations

import contextlib
import html
import json
import os
import re
import shutil
import subprocess  # nosec B404
import tempfile
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sessionsearch.models import SessionEvent, SessionTranscript
from sessionsearch.text import clean_title, format_timestamp, shorten_path

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^\s*\d+\.\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD_RE = re.compile(r"\*\*([^\n*]+(?:\*(?!\*)[^\n*]*)*)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^\n*]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^\n~]+)~~")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_AGENT_ACCENTS: dict[str, str] = {
    "copilot": "#0ea5e9",
    "codex": "#10b981",
    "pi": "#a855f7",
    "claude-code": "#f59e0b",
    "opencode": "#3b82f6",
    "hermes": "#06b6d4",
    "openclaw": "#ef4444",
}


def _render_inline(raw_text: str) -> str:
    """Render safe inline Markdown from plain text."""
    code_slots: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_slots)
        code_slots.append(f"<code>{html.escape(match.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    escaped = html.escape(raw_text, quote=False)
    escaped = _INLINE_CODE_RE.sub(_stash_code, escaped)

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = html.escape(match.group(2), quote=True)
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{label}</a>'

    escaped = _LINK_RE.sub(_replace_link, escaped)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)
    escaped = _STRIKE_RE.sub(r"<del>\1</del>", escaped)

    for idx, code_html in enumerate(code_slots):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", code_html)
    return escaped


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def render_markdown(text: str) -> str:
    """Convert Markdown text into safe HTML without external dependencies."""
    if not text:
        return ""

    lines = text.splitlines()
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()

        if not stripped:
            idx += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip().split()[0] if stripped[3:].strip() else ""
            code_lines: list[str] = []
            idx += 1
            while idx < total and not lines[idx].strip().startswith("```"):
                code_lines.append(lines[idx])
                idx += 1
            if idx < total:
                idx += 1
            code_body = html.escape("\n".join(code_lines))
            lang_label = html.escape(lang) if lang else "text"
            out.append(
                '<div class="code-block">'
                '<div class="code-header">'
                f'<span class="code-lang">{lang_label}</span>'
                '<button type="button" class="copy-btn" data-copy-code>Copy</button>'
                "</div>"
                f"<pre><code>{code_body}</code></pre>"
                "</div>"
            )
            continue

        # Heading
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = min(len(heading_match.group(1)), 6)
            out.append(f"<h{level}>{_render_inline(heading_match.group(2).strip())}</h{level}>")
            idx += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append("<hr>")
            idx += 1
            continue

        # Table
        if "|" in line and idx + 1 < total and _TABLE_SEP_RE.match(lines[idx + 1]):
            headers = _split_table_row(line)
            idx += 2
            body_rows: list[list[str]] = []
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                body_rows.append(_split_table_row(lines[idx]))
                idx += 1
            head_html = "".join(f"<th>{_render_inline(h)}</th>" for h in headers)
            rows_html = "".join(
                "<tr>" + "".join(f"<td>{_render_inline(c)}</td>" for c in row) + "</tr>"
                for row in body_rows
            )
            out.append(
                '<div class="table-wrap"><table>'
                f"<thead><tr>{head_html}</tr></thead>"
                f"<tbody>{rows_html}</tbody>"
                "</table></div>"
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while idx < total and lines[idx].strip().startswith(">"):
                qline = lines[idx].strip()[1:]
                quote_lines.append(qline[1:] if qline.startswith(" ") else qline)
                idx += 1
            quoted_html = render_markdown("\n".join(quote_lines))
            out.append(f"<blockquote>{quoted_html}</blockquote>")
            continue

        # Unordered list
        if _UL_RE.match(line):
            items: list[str] = []
            while idx < total:
                m = _UL_RE.match(lines[idx])
                if not m:
                    break
                items.append(f"<li>{_render_inline(m.group(1))}</li>")
                idx += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if _OL_RE.match(line):
            items = []
            while idx < total:
                m = _OL_RE.match(lines[idx])
                if not m:
                    break
                items.append(f"<li>{_render_inline(m.group(1))}</li>")
                idx += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Paragraph
        para_lines: list[str] = []
        while idx < total:
            cur = lines[idx]
            cur_stripped = cur.strip()
            if (
                not cur_stripped
                or cur_stripped.startswith("```")
                or _HEADING_RE.match(cur)
                or _HR_RE.match(cur)
                or cur_stripped.startswith(">")
                or _UL_RE.match(cur)
                or _OL_RE.match(cur)
                or ("|" in cur and idx + 1 < total and _TABLE_SEP_RE.match(lines[idx + 1]))
            ):
                break
            para_lines.append(_render_inline(cur))
            idx += 1
        out.append(f"<p>{'<br>'.join(para_lines)}</p>")

    return "\n".join(out)


@dataclass(frozen=True, slots=True)
class _DisplayItem:
    """Internal renderable item after pairing tool calls with their results."""

    kind: str  # user, assistant, reasoning, tool, checkpoint, info
    content: str
    timestamp: datetime | None
    title: str | None = None
    arguments: str | None = None
    output: str | None = None
    status: str | None = None
    model: str | None = None
    raw_text: str = ""


def _build_display_items(events: tuple[SessionEvent, ...]) -> list[_DisplayItem]:
    """Pair tool_call and tool_result events by call_id while preserving chronology."""
    results_by_id: dict[str, list[SessionEvent]] = {}
    for ev in events:
        if ev.kind == "tool_result" and ev.call_id:
            results_by_id.setdefault(ev.call_id, []).append(ev)

    consumed_results: set[int] = set()
    items: list[_DisplayItem] = []

    for idx, ev in enumerate(events):
        if ev.kind == "tool_result":
            if idx in consumed_results:
                continue
            items.append(
                _DisplayItem(
                    kind="tool",
                    title=ev.title or "tool result",
                    content="",
                    output=ev.content,
                    status=ev.status or "ok",
                    timestamp=ev.timestamp,
                    raw_text=ev.content,
                )
            )
            continue

        if ev.kind == "tool_call":
            paired_output: str | None = None
            paired_status: str | None = None
            if ev.call_id and ev.call_id in results_by_id:
                for r_idx, candidate in enumerate(events):
                    if (
                        r_idx not in consumed_results
                        and candidate.kind == "tool_result"
                        and candidate.call_id == ev.call_id
                    ):
                        consumed_results.add(r_idx)
                        paired_output = candidate.content
                        paired_status = candidate.status or "ok"
                        break
            raw_parts = [p for p in (ev.title, ev.content, ev.detail, paired_output) if p]
            items.append(
                _DisplayItem(
                    kind="tool",
                    title=ev.title or "tool",
                    content=ev.content,
                    arguments=ev.detail,
                    output=paired_output,
                    status=paired_status or ev.status,
                    timestamp=ev.timestamp,
                    raw_text="\n".join(raw_parts),
                )
            )
            continue

        normalized_kind = (
            ev.kind
            if ev.kind in ("user", "assistant", "reasoning", "checkpoint")
            else "info"
        )
        items.append(
            _DisplayItem(
                kind=normalized_kind,
                title=ev.title,
                content=ev.content,
                status=ev.status,
                model=ev.metadata.get("model"),
                timestamp=ev.timestamp,
                raw_text=ev.content,
            )
        )

    return items


def _format_ts_full(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _safe_json_for_script(value: object) -> str:
    """Serialize JSON safely for embedding inside a <script> tag."""
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


def _render_item_html(index: int, item: _DisplayItem, turn_number: int | None) -> str:
    ts_str = _format_ts_full(item.timestamp)
    ts_html = f'<span class="ev-ts">{html.escape(ts_str)}</span>' if ts_str else ""
    item_id = f"ev-{index}"

    if item.kind == "tool":
        tool_name = html.escape(item.title or "tool")
        subtitle = (
            f' <span class="tool-subtitle">{html.escape(item.content)}</span>'
            if item.content
            else ""
        )
        status_cls = "status-err" if item.status == "error" else "status-ok"
        status_label = "error" if item.status == "error" else ("ok" if item.status else "call")
        status_html = f'<span class="badge {status_cls}">{status_label}</span>'

        sections: list[str] = []
        if item.arguments:
            sections.append(
                '<div class="tool-section">'
                '<div class="tool-section-header">'
                "<span>Arguments</span>"
                '<button type="button" class="copy-btn" data-copy-pre>Copy</button>'
                "</div>"
                f"<pre>{html.escape(item.arguments)}</pre>"
                "</div>"
            )
        if item.output is not None and item.output != "":
            sections.append(
                '<div class="tool-section">'
                '<div class="tool-section-header">'
                "<span>Output</span>"
                '<button type="button" class="copy-btn" data-copy-pre>Copy</button>'
                "</div>"
                f"<pre>{html.escape(item.output)}</pre>"
                "</div>"
            )
        body_inner = "".join(sections) or '<p class="muted">No tool details recorded.</p>'
        raw_escaped = html.escape(item.raw_text)
        return (
            f'<article id="{item_id}" class="event ev-tool" data-kind="tool">'
            "<details class=\"collapsible\">"
            "<summary>"
            '<span class="role-pill pill-tool">Tool</span>'
            f'<span class="tool-name">{tool_name}</span>{subtitle}'
            f"{status_html}{ts_html}"
            "</summary>"
            f'<div class="ev-body formatted-body">{body_inner}</div>'
            "</details>"
            f'<pre class="raw-body">{raw_escaped}</pre>'
            "</article>"
        )

    if item.kind == "reasoning":
        preview = html.escape(clean_title(item.content, max_len=90))
        formatted = render_markdown(item.content)
        raw_escaped = html.escape(item.raw_text)
        return (
            f'<article id="{item_id}" class="event ev-reasoning" data-kind="reasoning">'
            '<details class="collapsible">'
            "<summary>"
            '<span class="role-pill pill-reasoning">Reasoning</span>'
            f'<span class="summary-preview">{preview}</span>'
            f"{ts_html}"
            "</summary>"
            f'<div class="ev-body formatted-body markdown">{formatted}</div>'
            "</details>"
            f'<pre class="raw-body">{raw_escaped}</pre>'
            "</article>"
        )

    if item.kind in ("checkpoint", "info"):
        label = html.escape(item.title or ("Checkpoint" if item.kind == "checkpoint" else "Info"))
        pill_cls = "pill-checkpoint" if item.kind == "checkpoint" else "pill-info"
        pill_text = "Checkpoint" if item.kind == "checkpoint" else "Info"
        err_cls = " ev-error" if item.status == "error" else ""
        formatted = render_markdown(item.content)
        raw_escaped = html.escape(item.raw_text)
        return (
            f'<article id="{item_id}" class="event ev-meta{err_cls}" data-kind="meta">'
            '<details class="collapsible" open>'
            "<summary>"
            f'<span class="role-pill {pill_cls}">{pill_text}</span>'
            f'<span class="meta-title">{label}</span>'
            f"{ts_html}"
            "</summary>"
            f'<div class="ev-body formatted-body markdown">{formatted}</div>'
            "</details>"
            f'<pre class="raw-body">{raw_escaped}</pre>'
            "</article>"
        )

    # user or assistant message
    is_user = item.kind == "user"
    role_label = "User" if is_user else "Assistant"
    pill_cls = "pill-user" if is_user else "pill-assistant"
    card_cls = "ev-user" if is_user else "ev-assistant"
    turn_badge = (
        f'<span class="turn-num">#{turn_number}</span>' if turn_number is not None else ""
    )
    model_badge = (
        f'<span class="badge badge-model">{html.escape(item.model)}</span>'
        if item.model and not is_user
        else ""
    )
    preview = html.escape(clean_title(item.content, max_len=110))
    formatted = render_markdown(item.content)
    raw_escaped = html.escape(item.raw_text)
    return (
        f'<article id="{item_id}" class="event {card_cls}" data-kind="{item.kind}">'
        '<div class="ev-header" data-toggle-compact>'
        f'<span class="role-pill {pill_cls}">{role_label}</span>'
        f"{turn_badge}{model_badge}"
        f'<span class="compact-preview">{preview}</span>'
        '<span class="header-spacer"></span>'
        f"{ts_html}"
        '<button type="button" class="copy-btn" data-copy-raw>Copy</button>'
        "</div>"
        f'<div class="ev-body formatted-body markdown">{formatted}</div>'
        f'<pre class="raw-body">{raw_escaped}</pre>'
        "</article>"
    )


def render_session_html(
    transcript: SessionTranscript,
    *,
    resume_cmd: str | None = None,
    query: str = "",
) -> str:
    """Render a self-contained interactive HTML document for a session transcript."""
    match = transcript.match
    items = _build_display_items(transcript.events)

    accent = _AGENT_ACCENTS.get(match.agent, "#0ea5e9")
    page_title = f"[{match.agent}] {match.title}"

    user_count = sum(1 for it in items if it.kind == "user")
    assistant_count = sum(1 for it in items if it.kind == "assistant")
    tool_count = sum(1 for it in items if it.kind == "tool")
    reasoning_count = sum(1 for it in items if it.kind == "reasoning")

    turn_options: list[str] = ['<option value="">Jump to turn…</option>']
    event_cards: list[str] = []
    turn_idx = 0
    for idx, item in enumerate(items):
        turn_num: int | None = None
        if item.kind == "user":
            turn_idx += 1
            turn_num = turn_idx
            opt_label = html.escape(f"#{turn_idx}: {clean_title(item.content, max_len=65)}")
            turn_options.append(f'<option value="ev-{idx}">{opt_label}</option>')
        event_cards.append(_render_item_html(idx, item, turn_num))

    if not event_cards:
        event_cards.append(
            '<div class="empty-state">'
            "No detailed transcript events were found for this session."
            "</div>"
        )

    meta_items: list[tuple[str, str]] = [
        ("Session ID", match.session_id),
    ]
    if match.cwd:
        meta_items.append(("Directory", shorten_path(match.cwd)))
    branch = transcript.metadata.get("branch") or match.extra.get("branch")
    if branch:
        meta_items.append(("Branch", branch))
    repo = transcript.metadata.get("repository") or match.extra.get("repository")
    if repo:
        meta_items.append(("Repository", repo))
    if transcript.model:
        meta_items.append(("Model", transcript.model))
    if transcript.created_at:
        meta_items.append(("Started", format_timestamp(transcript.created_at)))
    if match.updated_at:
        meta_items.append(("Updated", format_timestamp(match.updated_at)))
    if transcript.source_path:
        meta_items.append(("Source", shorten_path(transcript.source_path)))
    for key, val in sorted(transcript.metadata.items()):
        if key in ("branch", "repository") or not val:
            continue
        meta_items.append((key.replace("_", " ").title(), val))

    meta_html_parts: list[str] = []
    for label, val in meta_items:
        copy_btn = (
            ' <button type="button" class="copy-btn inline-copy" data-copy-text="'
            f'{html.escape(val, quote=True)}">Copy</button>'
            if label == "Session ID"
            else ""
        )
        meta_html_parts.append(
            '<div class="meta-chip">'
            f'<span class="meta-key">{html.escape(label)}</span>'
            f'<span class="meta-val">{html.escape(val)}</span>{copy_btn}'
            "</div>"
        )

    resume_html = ""
    if resume_cmd:
        resume_html = (
            '<div class="resume-bar">'
            '<span class="meta-key">Resume</span>'
            f'<code class="resume-cmd">{html.escape(resume_cmd)}</code>'
            '<button type="button" class="copy-btn" data-copy-text="'
            f'{html.escape(resume_cmd, quote=True)}">Copy</button>'
            "</div>"
        )

    stats_text = (
        f"{user_count} prompts · {assistant_count} replies · "
        f"{tool_count} tool calls · {reasoning_count} reasoning blocks"
    )
    initial_query_json = _safe_json_for_script(query)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(page_title)}</title>
<style>
:root {{
  --accent: {accent};
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --border: #e2e8f0;
  --text: #0f172a;
  --text-muted: #64748b;
  --code-bg: #0f172a;
  --code-text: #e2e8f0;
  --inline-code-bg: #e2e8f0;
  --user-bg: #eff6ff;
  --user-border: #bfdbfe;
  --assistant-bg: #ffffff;
  --assistant-border: #e2e8f0;
  --tool-bg: #f8fafc;
  --tool-border: #cbd5e1;
  --reasoning-bg: #faf5ff;
  --reasoning-border: #e9d5ff;
  --meta-bg: #fffbeb;
  --meta-border: #fde68a;
  --mark-bg: #fde047;
  --mark-active: #fb923c;
  --mark-text: #0f172a;
  --ok-bg: #dcfce7;
  --ok-text: #166534;
  --err-bg: #fee2e2;
  --err-text: #991b1b;
  --shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
}}
:root[data-theme="dark"] {{
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #1f2937;
  --text: #e5e7eb;
  --text-muted: #94a3b8;
  --code-bg: #020617;
  --code-text: #e2e8f0;
  --inline-code-bg: #1e293b;
  --user-bg: #0f1f3a;
  --user-border: #1e3a5f;
  --assistant-bg: #111827;
  --assistant-border: #1f2937;
  --tool-bg: #0f172a;
  --tool-border: #334155;
  --reasoning-bg: #1b132b;
  --reasoning-border: #4c1d95;
  --meta-bg: #231c0d;
  --meta-border: #78350f;
  --mark-bg: #a16207;
  --mark-active: #ea580c;
  --mark-text: #ffffff;
  --ok-bg: #052e16;
  --ok-text: #86efac;
  --err-bg: #450a0a;
  --err-text: #fca5a5;
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}}
* {{ box-sizing: border-box; }}
html, body {{
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  line-height: 1.55;
}}
.toolbar {{
  position: sticky;
  top: 0;
  z-index: 50;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 10px 16px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  align-items: center;
  box-shadow: var(--shadow);
}}
.btn-group {{
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
  background: var(--surface-alt);
}}
.btn-group button {{
  border: 0;
  background: transparent;
  color: var(--text-muted);
  padding: 5px 10px;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
}}
.btn-group button.active {{
  background: var(--accent);
  color: #ffffff;
}}
.tool-btn, .filter-chip, .turn-select {{
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  border-radius: 7px;
  padding: 5px 9px;
  font-size: 12.5px;
  cursor: pointer;
}}
.filter-chip {{
  display: inline-flex;
  align-items: center;
  gap: 5px;
  user-select: none;
}}
.filter-chip input {{ margin: 0; accent-color: var(--accent); }}
.search-box {{
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--surface-alt);
  padding: 2px 6px;
}}
.search-box input {{
  border: 0;
  outline: none;
  background: transparent;
  color: var(--text);
  font-size: 12.5px;
  width: 170px;
  padding: 3px 4px;
}}
.search-count {{
  font-size: 11.5px;
  color: var(--text-muted);
  min-width: 44px;
  text-align: center;
}}
.search-nav {{
  border: 0;
  background: transparent;
  color: var(--text);
  cursor: pointer;
  padding: 2px 5px;
  border-radius: 4px;
  font-size: 12px;
}}
.search-nav:hover, .tool-btn:hover {{ background: var(--border); }}
.turn-select {{ max-width: 240px; }}
.toolbar-spacer {{ flex: 1 1 auto; }}

.container {{
  max-width: 1080px;
  margin: 0 auto;
  padding: 18px 18px 64px;
}}
.session-header {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-top: 4px solid var(--accent);
  border-radius: 12px;
  padding: 16px 20px;
  margin-bottom: 18px;
  box-shadow: var(--shadow);
}}
.header-top {{
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}}
.agent-badge {{
  background: var(--accent);
  color: #ffffff;
  font-weight: 700;
  font-size: 12px;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  padding: 3px 9px;
  border-radius: 999px;
}}
.session-title {{
  margin: 0;
  font-size: 19px;
  font-weight: 700;
  line-height: 1.3;
}}
.stats-line {{
  font-size: 12.5px;
  color: var(--text-muted);
  margin-bottom: 10px;
}}
.meta-grid {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}}
.meta-chip {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 3px 8px;
  font-size: 12px;
}}
.meta-key {{
  color: var(--text-muted);
  font-weight: 600;
}}
.meta-val {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  word-break: break-all;
}}
.resume-bar {{
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 12.5px;
}}
.resume-cmd {{
  flex: 1 1 auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  word-break: break-all;
}}

.timeline {{
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.event {{
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface);
  box-shadow: var(--shadow);
  overflow: hidden;
}}
.ev-user {{
  background: var(--user-bg);
  border-color: var(--user-border);
}}
.ev-assistant {{
  background: var(--assistant-bg);
  border-color: var(--assistant-border);
}}
.ev-tool {{
  background: var(--tool-bg);
  border-color: var(--tool-border);
}}
.ev-reasoning {{
  background: var(--reasoning-bg);
  border-color: var(--reasoning-border);
}}
.ev-meta {{
  background: var(--meta-bg);
  border-color: var(--meta-border);
}}
.ev-error {{
  border-color: var(--err-text);
}}
.ev-header, .collapsible > summary {{
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 14px;
  font-size: 13px;
  border-bottom: 1px solid var(--border);
  background: rgba(148, 163, 184, 0.06);
}}
.collapsible > summary {{
  cursor: pointer;
  list-style: none;
  border-bottom: 0;
}}
.collapsible[open] > summary {{
  border-bottom: 1px solid var(--border);
}}
.collapsible > summary::-webkit-details-marker {{ display: none; }}
.collapsible > summary::before {{
  content: "▸";
  font-size: 11px;
  color: var(--text-muted);
  transition: transform 0.15s ease;
}}
.collapsible[open] > summary::before {{ transform: rotate(90deg); }}

.role-pill {{
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  padding: 2px 7px;
  border-radius: 5px;
  flex-shrink: 0;
}}
.pill-user {{ background: #2563eb; color: #fff; }}
.pill-assistant {{ background: #0f766e; color: #fff; }}
.pill-tool {{ background: #475569; color: #fff; }}
.pill-reasoning {{ background: #7e22ce; color: #fff; }}
.pill-checkpoint {{ background: #b45309; color: #fff; }}
.pill-info {{ background: #64748b; color: #fff; }}

.turn-num {{
  font-size: 12px;
  font-weight: 700;
  color: var(--text-muted);
}}
.badge {{
  font-size: 11px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
}}
.badge-model {{
  background: var(--surface-alt);
  border: 1px solid var(--border);
  color: var(--text-muted);
}}
.status-ok {{ background: var(--ok-bg); color: var(--ok-text); }}
.status-err {{ background: var(--err-bg); color: var(--err-text); }}
.tool-name {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-weight: 600;
}}
.tool-subtitle, .summary-preview, .meta-title {{
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1 1 auto;
}}
.compact-preview {{
  display: none;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1 1 auto;
}}
.header-spacer {{ flex: 1 1 auto; }}
.ev-ts {{
  font-size: 11.5px;
  color: var(--text-muted);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  flex-shrink: 0;
}}
.copy-btn {{
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-muted);
  border-radius: 5px;
  padding: 2px 7px;
  font-size: 11.5px;
  cursor: pointer;
  flex-shrink: 0;
}}
.copy-btn:hover {{ color: var(--text); border-color: var(--accent); }}
.inline-copy {{ padding: 1px 5px; font-size: 11px; }}

.ev-body {{
  padding: 12px 16px;
  overflow-wrap: anywhere;
}}
.markdown > :first-child {{ margin-top: 0; }}
.markdown > :last-child {{ margin-bottom: 0; }}
.markdown p {{ margin: 0.55em 0; }}
.markdown h1, .markdown h2, .markdown h3, .markdown h4 {{
  margin: 0.9em 0 0.45em;
  line-height: 1.3;
}}
.markdown h1 {{ font-size: 1.35em; }}
.markdown h2 {{ font-size: 1.2em; }}
.markdown h3 {{ font-size: 1.08em; }}
.markdown ul, .markdown ol {{ margin: 0.5em 0; padding-left: 1.5em; }}
.markdown li {{ margin: 0.2em 0; }}
.markdown blockquote {{
  margin: 0.6em 0;
  padding: 0.3em 0.9em;
  border-left: 3px solid var(--accent);
  color: var(--text-muted);
  background: rgba(148, 163, 184, 0.08);
  border-radius: 0 6px 6px 0;
}}
.markdown code {{
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.9em;
  background: var(--inline-code-bg);
  padding: 1px 5px;
  border-radius: 4px;
}}
.markdown a {{ color: var(--accent); }}
.markdown hr {{ border: 0; border-top: 1px solid var(--border); margin: 1em 0; }}
.code-block {{
  margin: 0.7em 0;
  border-radius: 8px;
  overflow: hidden;
  border: 1px solid var(--border);
  background: var(--code-bg);
}}
.code-header {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 4px 10px;
  background: rgba(255, 255, 255, 0.06);
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
}}
.code-lang {{
  font-size: 11px;
  color: #94a3b8;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
.code-block pre {{
  margin: 0;
  padding: 10px 12px;
  overflow-x: auto;
  max-height: 520px;
  color: var(--code-text);
  font-size: 12.5px;
  line-height: 1.45;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
.code-block pre code {{
  background: transparent;
  padding: 0;
  color: inherit;
}}
.table-wrap {{ overflow-x: auto; margin: 0.7em 0; }}
.markdown table {{
  border-collapse: collapse;
  width: 100%;
  font-size: 13px;
}}
.markdown th, .markdown td {{
  border: 1px solid var(--border);
  padding: 6px 10px;
  text-align: left;
}}
.markdown th {{ background: var(--surface-alt); }}

.tool-section {{ margin-bottom: 10px; }}
.tool-section:last-child {{ margin-bottom: 0; }}
.tool-section-header {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-muted);
  margin-bottom: 4px;
}}
.tool-section pre {{
  margin: 0;
  padding: 10px 12px;
  border-radius: 7px;
  background: var(--code-bg);
  color: var(--code-text);
  font-size: 12px;
  line-height: 1.45;
  max-height: 420px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
.muted {{ color: var(--text-muted); font-size: 13px; margin: 0; }}
.raw-body {{
  display: none;
  margin: 0;
  padding: 12px 16px;
  background: var(--code-bg);
  color: var(--code-text);
  font-size: 12.5px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  max-height: 560px;
  overflow: auto;
}}
.empty-state {{
  padding: 32px;
  text-align: center;
  color: var(--text-muted);
  border: 1px dashed var(--border);
  border-radius: 10px;
}}

/* View Modes */
body[data-mode="conversation"] .event[data-kind="tool"],
body[data-mode="conversation"] .event[data-kind="reasoning"],
body[data-mode="conversation"] .event[data-kind="meta"] {{
  display: none;
}}
body[data-mode="compact"] .ev-header {{ cursor: pointer; border-bottom: 0; }}
body[data-mode="compact"] .event:not(.expanded) > .formatted-body {{ display: none; }}
body[data-mode="compact"] .event:not(.expanded) .compact-preview {{ display: inline; }}
body[data-mode="compact"] .event:not(.expanded) .header-spacer {{ display: none; }}
body[data-mode="compact"] .event.expanded > .ev-header {{ border-bottom: 1px solid var(--border); }}

body[data-mode="raw"] .formatted-body {{ display: none; }}
body[data-mode="raw"] .raw-body {{ display: block; }}

body.hide-tool .event[data-kind="tool"] {{ display: none; }}
body.hide-reasoning .event[data-kind="reasoning"] {{ display: none; }}
body.hide-meta .event[data-kind="meta"] {{ display: none; }}

mark.hl {{
  background: var(--mark-bg);
  color: var(--mark-text);
  padding: 0 2px;
  border-radius: 3px;
}}
mark.hl.hl-active {{
  background: var(--mark-active);
  color: #ffffff;
  outline: 2px solid var(--mark-active);
}}
.bottom-anchor {{ height: 1px; }}
</style>
</head>
<body data-mode="full">
<nav class="toolbar" aria-label="Session view controls">
  <div class="btn-group" role="group" aria-label="View mode">
    <button type="button" data-mode-btn="full" class="active">Full</button>
    <button type="button" data-mode-btn="conversation">Conversation</button>
    <button type="button" data-mode-btn="compact">Compact</button>
    <button type="button" data-mode-btn="raw">Raw</button>
  </div>

  <label class="filter-chip">
    <input type="checkbox" id="flt-tool" checked>Tools ({tool_count})
  </label>
  <label class="filter-chip">
    <input type="checkbox" id="flt-reasoning" checked>Reasoning ({reasoning_count})
  </label>
  <label class="filter-chip"><input type="checkbox" id="flt-meta" checked>Meta</label>

  <button type="button" class="tool-btn" id="btn-toggle-all">Expand All</button>

  <select class="turn-select" id="turn-jump" aria-label="Jump to turn">
    {"".join(turn_options)}
  </select>

  <div class="search-box">
    <input type="search" id="search-input" placeholder="Search (/)" aria-label="Search transcript">
    <span class="search-count" id="search-count"></span>
    <button type="button" class="search-nav" id="search-prev"
      title="Previous match (Shift+Enter)">▲</button>
    <button type="button" class="search-nav" id="search-next"
      title="Next match (Enter)">▼</button>
  </div>

  <span class="toolbar-spacer"></span>

  <button type="button" class="tool-btn" id="btn-top" title="Scroll to top">Top</button>
  <button type="button" class="tool-btn" id="btn-bottom" title="Scroll to bottom">Bottom</button>
  <button type="button" class="tool-btn" id="btn-theme" title="Toggle theme">Theme</button>
</nav>

<main class="container">
  <header class="session-header">
    <div class="header-top">
      <span class="agent-badge">{html.escape(match.agent)}</span>
      <h1 class="session-title">{html.escape(match.title)}</h1>
    </div>
    <div class="stats-line">{html.escape(stats_text)}</div>
    <div class="meta-grid">{"".join(meta_html_parts)}</div>
    {resume_html}
  </header>

  <section class="timeline" id="timeline">
    {"".join(event_cards)}
  </section>
  <div id="bottom-anchor" class="bottom-anchor"></div>
</main>

<script>
(() => {{
  const root = document.documentElement;
  const body = document.body;
  const timeline = document.getElementById("timeline");

  // Theme initialization
  const prefersDark = Boolean(
    window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
  );
  root.setAttribute("data-theme", prefersDark ? "dark" : "light");
  document.getElementById("btn-theme").addEventListener("click", () => {{
    const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
  }});

  // View modes
  const modeBtns = Array.from(document.querySelectorAll("[data-mode-btn]"));
  function setMode(mode) {{
    body.setAttribute("data-mode", mode);
    modeBtns.forEach((b) => b.classList.toggle("active", b.dataset.modeBtn === mode));
    if (mode === "raw") {{
      document.querySelectorAll("details.collapsible").forEach((d) => {{ d.open = true; }});
    }}
    if (searchInput && searchInput.value.trim()) {{
      highlightMatches(searchInput.value, false);
    }}
  }}
  modeBtns.forEach((btn) => btn.addEventListener("click", () => setMode(btn.dataset.modeBtn)));

  // Compact click-to-expand on message headers
  document.querySelectorAll("[data-toggle-compact]").forEach((hdr) => {{
    hdr.addEventListener("click", (e) => {{
      if (e.target.closest("button")) return;
      if (body.getAttribute("data-mode") === "compact") {{
        hdr.closest(".event").classList.toggle("expanded");
      }}
    }});
  }});

  // Filters
  const filters = [
    ["flt-tool", "hide-tool"],
    ["flt-reasoning", "hide-reasoning"],
    ["flt-meta", "hide-meta"],
  ];
  filters.forEach(([id, cls]) => {{
    const cb = document.getElementById(id);
    cb.addEventListener("change", () => body.classList.toggle(cls, !cb.checked));
  }});

  // Expand / collapse all
  const toggleAllBtn = document.getElementById("btn-toggle-all");
  let allExpanded = false;
  toggleAllBtn.addEventListener("click", () => {{
    allExpanded = !allExpanded;
    document.querySelectorAll("details.collapsible").forEach((d) => {{ d.open = allExpanded; }});
    document.querySelectorAll(".event").forEach((ev) => {{
      ev.classList.toggle("expanded", allExpanded);
    }});
    toggleAllBtn.textContent = allExpanded ? "Collapse All" : "Expand All";
  }});

  // Turn jump
  const turnJump = document.getElementById("turn-jump");
  turnJump.addEventListener("change", () => {{
    const id = turnJump.value;
    if (!id) return;
    const el = document.getElementById(id);
    if (el) {{
      el.classList.add("expanded");
      el.scrollIntoView({{ behavior: "smooth", block: "start" }});
    }}
    turnJump.value = "";
  }});

  // Scroll controls
  function scrollToBottom(instant) {{
    window.scrollTo({{
      top: document.documentElement.scrollHeight,
      behavior: instant ? "instant" : "smooth",
    }});
  }}
  document.getElementById("btn-top").addEventListener("click", () => {{
    window.scrollTo({{ top: 0, behavior: "smooth" }});
  }});
  document.getElementById("btn-bottom").addEventListener("click", () => scrollToBottom(false));

  // Copy helpers
  async function copyText(text, btn) {{
    const prev = btn.textContent;
    try {{
      await navigator.clipboard.writeText(text);
      btn.textContent = "Copied";
    }} catch {{
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      btn.textContent = "Copied";
    }}
    setTimeout(() => {{ btn.textContent = prev; }}, 1200);
  }}
  document.addEventListener("click", (e) => {{
    const btn = e.target.closest(".copy-btn");
    if (!btn) return;
    e.stopPropagation();
    if (btn.dataset.copyText !== undefined) {{
      copyText(btn.dataset.copyText, btn);
    }} else if (btn.hasAttribute("data-copy-code")) {{
      const code = btn.closest(".code-block")?.querySelector("pre code")?.textContent || "";
      copyText(code, btn);
    }} else if (btn.hasAttribute("data-copy-pre")) {{
      const pre = btn.closest(".tool-section")?.querySelector("pre")?.textContent || "";
      copyText(pre, btn);
    }} else if (btn.hasAttribute("data-copy-raw")) {{
      const raw = btn.closest(".event")?.querySelector(".raw-body")?.textContent || "";
      copyText(raw, btn);
    }}
  }});

  // In-page search & highlight
  const searchInput = document.getElementById("search-input");
  const searchCount = document.getElementById("search-count");
  let marks = [];
  let activeIdx = -1;

  function clearHighlights() {{
    timeline.querySelectorAll("mark.hl").forEach((m) => {{
      const parent = m.parentNode;
      parent.replaceChild(document.createTextNode(m.textContent), m);
      parent.normalize();
    }});
    marks = [];
    activeIdx = -1;
    searchCount.textContent = "";
  }}

  function highlightMatches(term, jumpToFirst) {{
    clearHighlights();
    const q = term.trim();
    if (!q) return;
    const lowerQ = q.toLowerCase();
    const walker = document.createTreeWalker(timeline, NodeFilter.SHOW_TEXT, {{
      acceptNode(node) {{
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const el = node.parentElement;
        const isRaw = body.getAttribute("data-mode") === "raw";
        if (!el || el.closest("button") || (el.classList.contains("raw-body") && !isRaw)) {{
          return NodeFilter.FILTER_REJECT;
        }}
        if (el.closest(".formatted-body") && isRaw) {{
          return NodeFilter.FILTER_REJECT;
        }}
        return NodeFilter.FILTER_ACCEPT;
      }}
    }});
    const textNodes = [];
    while (walker.nextNode()) textNodes.push(walker.currentNode);

    for (const node of textNodes) {{
      const text = node.nodeValue;
      const lower = text.toLowerCase();
      let pos = lower.indexOf(lowerQ);
      if (pos === -1) continue;
      const frag = document.createDocumentFragment();
      let last = 0;
      while (pos !== -1) {{
        if (pos > last) frag.appendChild(document.createTextNode(text.slice(last, pos)));
        const mark = document.createElement("mark");
        mark.className = "hl";
        mark.textContent = text.slice(pos, pos + q.length);
        frag.appendChild(mark);
        marks.push(mark);
        last = pos + q.length;
        pos = lower.indexOf(lowerQ, last);
      }}
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      node.parentNode.replaceChild(frag, node);
    }}

    if (marks.length === 0) {{
      searchCount.textContent = "0 / 0";
      return;
    }}
    searchCount.textContent = `0 / ${{marks.length}}`;
    if (jumpToFirst) focusMatch(0);
  }}

  function focusMatch(idx) {{
    if (!marks.length) return;
    if (activeIdx >= 0 && marks[activeIdx]) marks[activeIdx].classList.remove("hl-active");
    activeIdx = ((idx % marks.length) + marks.length) % marks.length;
    const m = marks[activeIdx];
    m.classList.add("hl-active");
    const details = m.closest("details");
    if (details) details.open = true;
    const ev = m.closest(".event");
    if (ev) ev.classList.add("expanded");
    m.scrollIntoView({{ behavior: "smooth", block: "center" }});
    searchCount.textContent = `${{activeIdx + 1}} / ${{marks.length}}`;
  }}

  searchInput.addEventListener("input", () => highlightMatches(searchInput.value, true));
  searchInput.addEventListener("keydown", (e) => {{
    if (e.key === "Enter") {{
      e.preventDefault();
      if (!marks.length) highlightMatches(searchInput.value, true);
      else focusMatch(e.shiftKey ? activeIdx - 1 : activeIdx + 1);
    }} else if (e.key === "Escape") {{
      searchInput.value = "";
      clearHighlights();
      searchInput.blur();
    }}
  }});
  document.getElementById("search-prev").addEventListener("click", () => focusMatch(activeIdx - 1));
  document.getElementById("search-next").addEventListener("click", () => focusMatch(activeIdx + 1));

  document.addEventListener("keydown", (e) => {{
    const plainSlash = e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey;
    if (plainSlash && document.activeElement !== searchInput) {{
      e.preventDefault();
      searchInput.focus();
      searchInput.select();
    }}
  }});

  // Pre-fill initial search query (highlighted without overriding scroll-to-bottom)
  const initialQuery = {initial_query_json};
  if (initialQuery) {{
    searchInput.value = initialQuery;
    highlightMatches(initialQuery, false);
  }}

  // Automatically scroll to the bottom where the final result is logged
  function initScroll() {{
    requestAnimationFrame(() => {{
      scrollToBottom(true);
    }});
  }}
  if (document.readyState === "complete") initScroll();
  else window.addEventListener("load", initScroll, {{ once: true }});
}})();
</script>
</body>
</html>
"""


def default_view_dir() -> Path:
    """Return a private temporary directory for generated static session views."""
    base = Path(tempfile.gettempdir())
    uid = os.getuid() if hasattr(os, "getuid") else None
    dirname = f"sessionsearch-{uid}" if uid is not None else "sessionsearch"
    target = base / dirname
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            target.chmod(0o700)
    return target


def _safe_filename(agent: str, session_id: str) -> str:
    raw = f"{agent}-{session_id}"
    cleaned = _SAFE_FILENAME_RE.sub("_", raw).strip("._-") or "session"
    return f"{cleaned[:120]}.html"


def write_session_html(
    transcript: SessionTranscript,
    *,
    resume_cmd: str | None = None,
    query: str = "",
    output_dir: Path | None = None,
) -> Path:
    """Render transcript to a static HTML file and return its path."""
    target_dir = output_dir if output_dir is not None else default_view_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / _safe_filename(transcript.match.agent, transcript.match.session_id)
    content = render_session_html(transcript, resume_cmd=resume_cmd, query=query)
    out_path.write_text(content, encoding="utf-8")
    if os.name == "posix":
        with contextlib.suppress(OSError):
            out_path.chmod(0o600)
    return out_path


def open_in_browser(path: Path) -> bool:
    """Open a local HTML file in the user's default browser (cross-platform)."""
    uri = path.resolve().as_uri()
    try:
        if webbrowser.open(uri, new=2):
            return True
    except webbrowser.Error:
        pass

    if os.name == "posix":
        xdg_open = shutil.which("xdg-open")
        if xdg_open:
            try:
                subprocess.Popen(  # nosec B603
                    [xdg_open, uri],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except OSError:
                return False
    return False
