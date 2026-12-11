"""Command-line interface for sessionsearch."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess  # nosec B404
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from sessionsearch.models import SearchOptions, SessionMatch
from sessionsearch.providers import SessionProvider, default_providers, resolve_providers
from sessionsearch.text import (
    AGENT_COLORS,
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_RED,
    colorize,
    format_timestamp,
    highlight_match,
    shorten_path,
)
from sessionsearch.viewer import open_in_browser, write_session_html

Launcher = Callable[[list[str], Path | None], int]
BrowserOpener = Callable[[Path], bool]
InputFn = Callable[[str], str]

_MIN_DT = datetime.min.replace(tzinfo=UTC)
DEFAULT_LIMIT = 10


def search_sessions(
    providers: Sequence[SessionProvider],
    options: SearchOptions,
) -> list[SessionMatch]:
    """Search across all selected providers and return results sorted newest-first."""
    matches: list[SessionMatch] = []
    for provider in providers:
        if not provider.has_data():
            continue
        matches.extend(provider.search(options))

    matches.sort(key=lambda m: m.updated_at or _MIN_DT, reverse=True)
    if options.limit > 0:
        return matches[: options.limit]
    return matches


def format_command(cmd: Sequence[str], cwd: Path | None) -> str:
    """Format a shell-copyable command string, including cd if cwd differs."""
    quoted_cmd = shlex.join(cmd)
    if cwd is not None:
        try:
            current = Path.cwd().resolve()
            if cwd.resolve() != current:
                return f"cd {shlex.quote(str(cwd))} && {quoted_cmd}"
        except OSError:
            return f"cd {shlex.quote(str(cwd))} && {quoted_cmd}"
    return quoted_cmd


def _short_id(session_id: str) -> str:
    return session_id[:8] if len(session_id) > 12 else session_id


def format_match_entry(
    index: int,
    match: SessionMatch,
    *,
    query: str,
    case_sensitive: bool,
    use_color: bool,
) -> str:
    """Format a single match entry for terminal display."""
    idx_str = colorize(f"[{index}]", ANSI_BOLD, use_color=use_color)
    agent_color = AGENT_COLORS.get(match.agent, ANSI_CYAN)
    agent_badge = colorize(f"[{match.agent}]", agent_color, use_color=use_color)
    ts_str = colorize(format_timestamp(match.updated_at), ANSI_DIM, use_color=use_color)
    title_str = highlight_match(
        match.title,
        query,
        case_sensitive=case_sensitive,
        use_color=use_color,
    )
    lines = [f"{idx_str} {agent_badge} {ts_str}  {title_str}"]

    meta_parts: list[str] = []
    if match.cwd:
        cwd_display = shorten_path(match.cwd)
        branch = match.extra.get("branch")
        if branch:
            cwd_display = f"{cwd_display} ({branch})"
        meta_parts.append(cwd_display)
    elif match.extra.get("source"):
        meta_parts.append(f"source:{match.extra['source']}")
    meta_parts.append(f"id:{_short_id(match.session_id)}")
    lines.append("    " + colorize("  ".join(meta_parts), ANSI_DIM, use_color=use_color))

    if match.snippet:
        source_prefix = f"{match.match_source}: " if match.match_source else ""
        highlighted = highlight_match(
            match.snippet,
            query,
            case_sensitive=case_sensitive,
            use_color=use_color,
        )
        lines.append(f"    {colorize(source_prefix, ANSI_DIM, use_color=use_color)}{highlighted}")

    return "\n".join(lines)


def prompt_selection(
    count: int,
    *,
    input_fn: InputFn = input,
    err_stream: TextIO | None = None,
) -> int | None:
    """Prompt the user to pick a numbered session (1..count). Returns 0-based index or None."""
    err = err_stream if err_stream is not None else sys.stderr
    prompt = f"Select session [1-{count}] (q to cancel): "
    while True:
        try:
            raw = input_fn(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print("", file=err)
            return None

        if not raw or raw.lower() in ("q", "quit", "exit"):
            return None

        if raw.isdigit():
            choice = int(raw)
            if 1 <= choice <= count:
                return choice - 1

        print(f"Please enter a number between 1 and {count}, or 'q' to cancel.", file=err)


def _default_launcher(cmd: list[str], cwd: Path | None) -> int:
    if cwd is not None:
        os.chdir(cwd)
    if os.name == "posix":
        os.execvp(cmd[0], cmd)  # nosec B606
    completed = subprocess.run(cmd, check=False)  # nosec B603
    return completed.returncode


def resume_session(
    provider: SessionProvider,
    match: SessionMatch,
    *,
    dry_run: bool = False,
    use_color: bool = False,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    launcher: Launcher | None = None,
) -> int:
    """Resume the selected session using its agent CLI (or print command on dry_run)."""
    out = out_stream if out_stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    cmd = provider.resume_command(match)
    cwd = provider.resume_cwd(match)
    formatted_cmd = format_command(cmd, cwd)

    if dry_run:
        print(formatted_cmd, file=out)
        return 0

    if launcher is None and shutil.which(cmd[0]) is None:
        print(
            f"Error: '{cmd[0]}' was not found on PATH.\nRun manually: {formatted_cmd}",
            file=err,
        )
        return 127

    agent_color = AGENT_COLORS.get(match.agent, ANSI_CYAN)
    badge = colorize(f"[{match.agent}]", agent_color, use_color=use_color)
    print(
        f"Resuming {badge} {match.title} ({_short_id(match.session_id)})",
        file=err,
    )
    run_fn = launcher if launcher is not None else _default_launcher
    return run_fn(cmd, cwd)


def view_session(
    provider: SessionProvider,
    match: SessionMatch,
    *,
    query: str = "",
    dry_run: bool = False,
    use_color: bool = False,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    browser_opener: BrowserOpener | None = None,
    output_dir: Path | None = None,
) -> int:
    """Render the selected session to a static HTML file and open it in the browser."""
    out = out_stream if out_stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    transcript = provider.load_session(match)
    resume_cmd = format_command(provider.resume_command(match), provider.resume_cwd(match))
    html_path = write_session_html(
        transcript,
        resume_cmd=resume_cmd,
        query=query,
        output_dir=output_dir,
    )

    if dry_run:
        print(str(html_path), file=out)
        return 0

    agent_color = AGENT_COLORS.get(match.agent, ANSI_CYAN)
    badge = colorize(f"[{match.agent}]", agent_color, use_color=use_color)
    print(
        f"Opening {badge} {match.title} ({_short_id(match.session_id)}) -> {html_path}",
        file=err,
    )
    open_fn = browser_opener if browser_opener is not None else open_in_browser
    if not open_fn(html_path):
        uri = html_path.resolve().as_uri()
        print(
            f"Error: could not open default browser.\nOpen manually: {uri}",
            file=err,
        )
        return 1
    return 0


def _print_agents_table(
    providers: Sequence[SessionProvider],
    *,
    use_color: bool,
    out: TextIO,
) -> None:
    header = f"{'AGENT':<13} {'CLI':<10} {'DATA':<10} LOCATION"
    print(colorize(header, ANSI_BOLD, use_color=use_color), file=out)
    for provider in providers:
        st = provider.status()
        cli_state = (
            colorize("found", ANSI_GREEN, use_color=use_color)
            if st.binary_path
            else colorize("missing", ANSI_RED, use_color=use_color)
        )
        data_state = (
            colorize("found", ANSI_GREEN, use_color=use_color)
            if st.data_found
            else colorize("none", ANSI_DIM, use_color=use_color)
        )
        cli_pad = " " * max(1, 11 - (5 if st.binary_path else 7))
        data_pad = " " * max(1, 11 - (5 if st.data_found else 4))
        line = f"{st.name:<13} {cli_state}{cli_pad}{data_state}{data_pad}{st.data_location}"
        print(line, file=out)


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="sessionsearch",
        description=(
            "Search AI agent sessions and resume matching conversations "
            "(Copilot CLI, Codex, Pi, Claude Code, OpenCode, Hermes, OpenClaw)."
        ),
    )
    parser.add_argument(
        "query",
        nargs="*",
        help=(
            "Search string (multiple words are joined with spaces). "
            "Omit to list the 10 most recent sessions."
        ),
    )
    parser.add_argument(
        "-a",
        "--agent",
        action="append",
        metavar="NAME",
        help=(
            "Filter by agent name (repeatable or comma-separated), e.g. "
            "copilot, codex, pi, claude-code, opencode, hermes, openclaw."
        ),
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List recent sessions (default when no query is provided).",
    )
    parser.add_argument(
        "--agents",
        action="store_true",
        help="Show supported agents, installed CLI status, and local data paths.",
    )
    parser.add_argument(
        "-c",
        "--case-sensitive",
        action="store_true",
        help="Perform case-sensitive substring matching.",
    )
    parser.add_argument(
        "--cwd",
        metavar="DIR",
        help="Only include sessions whose working directory is inside DIR.",
    )
    parser.add_argument(
        "--here",
        action="store_true",
        help="Only include sessions for the current working directory.",
    )
    parser.add_argument(
        "-n",
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Maximum number of sessions to show (default: {DEFAULT_LIMIT}; 0 for unlimited).",
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "-r",
        "--resume",
        action="store_true",
        help="Automatically resume the first (most recent) matching session.",
    )
    action_group.add_argument(
        "-p",
        "--pick",
        action="store_true",
        help=(
            "Prompt to pick a matching session by number "
            "(resumes by default, or opens in browser with --view)."
        ),
    )
    parser.add_argument(
        "-v",
        "--view",
        action="store_true",
        help=(
            "Render the matching session as a formatted static HTML page "
            "and open it in the default browser."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resume command (or generated HTML path with --view) without executing it.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output matches as JSON.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output.",
    )
    return parser


def run(
    argv: Sequence[str] | None = None,
    *,
    providers: list[SessionProvider] | None = None,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    input_fn: InputFn = input,
    is_tty: bool | None = None,
    launcher: Launcher | None = None,
    browser_opener: BrowserOpener | None = None,
    view_output_dir: Path | None = None,
) -> int:
    """Execute the sessionsearch CLI and return an exit status code."""
    out = out_stream if out_stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.resume and args.view:
        parser.error("argument -v/--view: not allowed with argument -r/--resume")

    all_providers = providers if providers is not None else default_providers()
    try:
        selected_providers = resolve_providers(args.agent, all_providers)
    except ValueError as exc:
        print(f"Error: {exc}", file=err)
        return 2

    interactive = is_tty if is_tty is not None else sys.stdin.isatty()
    stdout_tty = is_tty if is_tty is not None else out.isatty()
    use_color = not args.no_color and not os.environ.get("NO_COLOR") and stdout_tty

    if args.agents:
        _print_agents_table(selected_providers, use_color=use_color, out=out)
        return 0

    query = " ".join(args.query).strip()
    if args.limit < 0:
        print("Error: --limit must be >= 0.", file=err)
        return 2

    cwd_filter: str | None = args.cwd
    if args.here:
        cwd_filter = str(Path.cwd())

    options = SearchOptions(
        query=query,
        case_sensitive=args.case_sensitive,
        cwd_filter=cwd_filter,
        limit=args.limit,
    )
    matches = search_sessions(selected_providers, options)
    provider_by_name = {p.name: p for p in selected_providers}

    if args.json:
        payload = []
        for match in matches:
            item = match.to_dict()
            prov = provider_by_name[match.agent]
            item["resume_command"] = prov.resume_command(match)
            payload.append(item)
        print(json.dumps(payload, indent=2), file=out)
        return 0 if matches else 1

    if not matches:
        if query:
            print(f"No sessions found matching {query!r}.", file=err)
        else:
            print("No sessions found.", file=err)
        return 1

    if args.resume:
        match = matches[0]
        return resume_session(
            provider_by_name[match.agent],
            match,
            dry_run=args.dry_run,
            use_color=use_color,
            out_stream=out,
            err_stream=err,
            launcher=launcher,
        )

    if args.view and not args.pick:
        match = matches[0]
        return view_session(
            provider_by_name[match.agent],
            match,
            query=query,
            dry_run=args.dry_run,
            use_color=use_color,
            out_stream=out,
            err_stream=err,
            browser_opener=browser_opener,
            output_dir=view_output_dir,
        )

    for idx, match in enumerate(matches, start=1):
        entry = format_match_entry(
            idx,
            match,
            query=query,
            case_sensitive=args.case_sensitive,
            use_color=use_color,
        )
        if args.dry_run and not args.pick:
            prov = provider_by_name[match.agent]
            cmd_text = format_command(prov.resume_command(match), prov.resume_cwd(match))
            entry = f"{entry}\n    {colorize('cmd: ', ANSI_DIM, use_color=use_color)}{cmd_text}"
        print(entry, file=out)
        if idx < len(matches):
            print("", file=out)

    if not args.pick:
        return 0

    if not interactive:
        print("Error: --pick requires an interactive terminal.", file=err)
        return 2

    print("", file=out)
    picked_index = prompt_selection(len(matches), input_fn=input_fn, err_stream=err)
    if picked_index is None:
        return 0

    chosen = matches[picked_index]
    if args.view:
        return view_session(
            provider_by_name[chosen.agent],
            chosen,
            query=query,
            dry_run=args.dry_run,
            use_color=use_color,
            out_stream=out,
            err_stream=err,
            browser_opener=browser_opener,
            output_dir=view_output_dir,
        )

    return resume_session(
        provider_by_name[chosen.agent],
        chosen,
        dry_run=args.dry_run,
        use_color=use_color,
        out_stream=out,
        err_stream=err,
        launcher=launcher,
    )


def main() -> None:
    """Console script entry point."""
    raise SystemExit(run())
