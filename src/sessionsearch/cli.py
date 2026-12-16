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
from importlib.resources import files
from pathlib import Path
from typing import TextIO

from sessionsearch.completions import SHELLS, completion_script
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

_MIN_DT = datetime.min.replace(tzinfo=UTC)
DEFAULT_LIMIT = 10

_VALUE_SHORT_OPTS = frozenset({"a", "w", "l"})
_VALUE_LONG_OPTS = frozenset({"--agent", "--workdir", "--limit", "--completion"})
_OPTIONAL_INDEX_SHORT_TO_LONG = {"r": "--resume", "v": "--view"}
_OPTIONAL_INDEX_LONG_OPTS = frozenset({"--resume", "--view"})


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


def _is_ascii_digits(arg: str) -> bool:
    return bool(arg) and arg.isascii() and arg.isdigit()


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid positive integer: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {value}")
    return value


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Normalize optional numeric arguments on -r/--resume and -v/--view.

    Allows `-r query` (defaults to #1) alongside `-r 3 query`, `-r3 query`,
    `query -r 3`, and bundled short flags like `-rd query` or `-dr 3 query`.
    """
    normalized: list[str] = []
    i = 0
    total = len(argv)

    while i < total:
        arg = argv[i]
        if arg == "--":
            normalized.extend(argv[i:])
            break

        if arg in _VALUE_LONG_OPTS:
            normalized.append(arg)
            if i + 1 < total:
                normalized.append(argv[i + 1])
                i += 2
            else:
                i += 1
            continue

        if arg in _OPTIONAL_INDEX_LONG_OPTS:
            if i + 1 < total and _is_ascii_digits(argv[i + 1]):
                normalized.append(f"{arg}={argv[i + 1]}")
                i += 2
            else:
                normalized.append(f"{arg}=1")
                i += 1
            continue

        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            cluster = arg[1:]
            consumed_next = False
            for pos, ch in enumerate(cluster):
                rest = cluster[pos + 1 :]
                if ch in _VALUE_SHORT_OPTS:
                    if rest:
                        normalized.append(f"-{ch}{rest}")
                    else:
                        normalized.append(f"-{ch}")
                        if i + 1 < total:
                            normalized.append(argv[i + 1])
                            consumed_next = True
                    break
                if ch in _OPTIONAL_INDEX_SHORT_TO_LONG:
                    long_opt = _OPTIONAL_INDEX_SHORT_TO_LONG[ch]
                    if rest and _is_ascii_digits(rest):
                        normalized.append(f"{long_opt}={rest}")
                        break
                    if rest:
                        normalized.append(f"{long_opt}=1")
                        continue
                    if i + 1 < total and _is_ascii_digits(argv[i + 1]):
                        normalized.append(f"{long_opt}={argv[i + 1]}")
                        consumed_next = True
                    else:
                        normalized.append(f"{long_opt}=1")
                    break
                normalized.append(f"-{ch}")
            i += 2 if consumed_next else 1
            continue

        normalized.append(arg)
        i += 1

    return normalized


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="sessionsearch",
        description=(
            "Search AI agent sessions and view or resume matching conversations "
            "(Copilot CLI, Codex, Pi, Claude Code, OpenCode, Hermes, OpenClaw)."
        ),
    )
    parser.add_argument(
        "query",
        nargs="*",
        help=(
            "Search string (multiple words are joined with spaces). "
            f"Omit to list the {DEFAULT_LIMIT} most recent sessions."
        ),
    )
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const=1,
        type=_positive_int,
        metavar="N",
        help="Resume session #N from the results (default: 1, most recent match).",
    )
    action_group.add_argument(
        "-v",
        "--view",
        nargs="?",
        const=1,
        type=_positive_int,
        metavar="N",
        help=(
            "Render session #N as a formatted static HTML page and open it "
            "in the default browser (default: 1, most recent match)."
        ),
    )
    action_group.add_argument(
        "-j",
        "--json",
        action="store_true",
        help="Output matches as JSON.",
    )
    action_group.add_argument(
        "--skill",
        action="store_true",
        help="Print an agent skill in SKILL.md format and exit.",
    )
    action_group.add_argument(
        "--completion",
        choices=SHELLS,
        help="Print a shell completion script for sessionsearch and ssearch and exit.",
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
        "-w",
        "--workdir",
        metavar="DIR",
        help="Only include sessions inside DIR (use '.' for the current working directory).",
    )
    parser.add_argument(
        "-c",
        "--case-sensitive",
        action="store_true",
        help="Perform case-sensitive substring matching.",
    )
    parser.add_argument(
        "-l",
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        metavar="N",
        help=f"Maximum number of sessions to show (default: {DEFAULT_LIMIT}; 0 for unlimited).",
    )
    parser.add_argument(
        "-d",
        "--dry-run",
        action="store_true",
        help="Print the resume command (or generated HTML path with -v) without executing it.",
    )
    parser.add_argument(
        "-s",
        "--status",
        action="store_true",
        help="Show supported agents, installed CLI status, and local data paths.",
    )
    parser.add_argument(
        "-n",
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
    is_tty: bool | None = None,
    launcher: Launcher | None = None,
    browser_opener: BrowserOpener | None = None,
    view_output_dir: Path | None = None,
) -> int:
    """Execute the sessionsearch CLI and return an exit status code."""
    out = out_stream if out_stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_intermixed_args(_normalize_argv(raw_argv))

    if args.skill:
        out.write(files("sessionsearch").joinpath("SKILL.md").read_text(encoding="utf-8"))
        return 0
    if args.completion:
        out.write(completion_script(args.completion, parser))
        return 0

    all_providers = providers if providers is not None else default_providers()
    try:
        selected_providers = resolve_providers(args.agent, all_providers)
    except ValueError as exc:
        print(f"Error: {exc}", file=err)
        return 2

    stdout_tty = is_tty if is_tty is not None else out.isatty()
    use_color = not args.no_color and not os.environ.get("NO_COLOR") and stdout_tty

    if args.status:
        _print_agents_table(selected_providers, use_color=use_color, out=out)
        return 0

    query = " ".join(args.query).strip()
    if args.limit < 0:
        print("Error: --limit must be >= 0.", file=err)
        return 2

    selected_index: int | None = args.resume if args.resume is not None else args.view
    search_limit = selected_index if selected_index is not None else args.limit

    options = SearchOptions(
        query=query,
        case_sensitive=args.case_sensitive,
        cwd_filter=args.workdir,
        limit=search_limit,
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

    if selected_index is not None:
        if selected_index > len(matches):
            noun = "session" if len(matches) == 1 else "sessions"
            print(
                f"Session #{selected_index} not found (only {len(matches)} matching {noun}).",
                file=err,
            )
            return 1
        chosen = matches[selected_index - 1]
        if args.view is not None:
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

    for idx, match in enumerate(matches, start=1):
        entry = format_match_entry(
            idx,
            match,
            query=query,
            case_sensitive=args.case_sensitive,
            use_color=use_color,
        )
        if args.dry_run:
            prov = provider_by_name[match.agent]
            cmd_text = format_command(prov.resume_command(match), prov.resume_cwd(match))
            entry = f"{entry}\n    {colorize('cmd: ', ANSI_DIM, use_color=use_color)}{cmd_text}"
        print(entry, file=out)
        if idx < len(matches):
            print("", file=out)

    return 0


def main() -> None:
    """Console script entry point."""
    raise SystemExit(run())
