"""Tests for CLI behavior: default listing, --resume, --pick, flags, and errors."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sessionsearch.cli import run
from sessionsearch.models import SearchOptions, SessionMatch
from sessionsearch.providers.base import SessionProvider
from sessionsearch.text import contains_query, extract_snippet


class FakeProvider(SessionProvider):
    """In-memory provider for deterministic CLI testing."""

    def __init__(
        self,
        name: str,
        matches: list[SessionMatch],
        *,
        aliases: tuple[str, ...] = (),
        cli_binary: str | None = None,
    ) -> None:
        self.name = name
        self.aliases = aliases
        self.cli_binary = cli_binary or name
        self._matches = matches

    def data_location(self) -> str:
        return f"/fake/{self.name}"

    def has_data(self) -> bool:
        return bool(self._matches)

    def search(self, options: SearchOptions) -> list[SessionMatch]:
        out: list[SessionMatch] = []
        for match in self._matches:
            if not options.query:
                out.append(match)
                continue
            haystack = f"{match.title} {match.snippet or ''}"
            if contains_query(haystack, options.query, case_sensitive=options.case_sensitive):
                snippet = extract_snippet(
                    match.snippet or match.title,
                    options.query,
                    case_sensitive=options.case_sensitive,
                )
                out.append(
                    SessionMatch(
                        agent=match.agent,
                        session_id=match.session_id,
                        title=match.title,
                        updated_at=match.updated_at,
                        cwd=match.cwd,
                        snippet=snippet,
                        match_source=match.match_source or "user",
                        resume_target=match.resume_target,
                        extra=dict(match.extra),
                    )
                )
        return out

    def resume_command(self, match: SessionMatch) -> list[str]:
        return [self.cli_binary, "--resume", match.session_id]


def _sample_providers(tmp_path: Path) -> list[SessionProvider]:
    proj_a = tmp_path / "proj_a"
    proj_a.mkdir(exist_ok=True)
    proj_b = tmp_path / "proj_b"
    proj_b.mkdir(exist_ok=True)
    return [
        FakeProvider(
            "copilot",
            [
                SessionMatch(
                    agent="copilot",
                    session_id="cop-1111-aaaa",
                    title="Fix alpha parser bug",
                    updated_at=datetime(2026, 12, 7, 9, 0, tzinfo=UTC),
                    cwd=str(proj_a),
                    snippet="Investigate alpha input parsing failure",
                    extra={"branch": "main"},
                ),
                SessionMatch(
                    agent="copilot",
                    session_id="cop-2222-bbbb",
                    title="Unique beta cleanup",
                    updated_at=datetime(2026, 12, 6, 14, 0, tzinfo=UTC),
                    cwd=str(proj_a),
                    snippet="Clean up beta worker pool",
                ),
            ],
        ),
        FakeProvider(
            "codex",
            [
                SessionMatch(
                    agent="codex",
                    session_id="cdx-3333-cccc",
                    title="Review alpha issue list",
                    updated_at=datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
                    cwd=str(proj_b),
                    snippet="Check alpha test coverage",
                ),
            ],
        ),
        FakeProvider("claude-code", [], aliases=("claude",), cli_binary="claude"),
    ]


def test_default_prints_matches_without_resuming_or_prompting(tmp_path: Path) -> None:
    launched: list[list[str]] = []

    def fake_launcher(cmd: list[str], _cwd: Path | None) -> int:
        launched.append(cmd)
        return 0

    def fail_input(_prompt: str) -> str:
        raise AssertionError("default mode should not prompt")

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "beta"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        input_fn=fail_input,
        is_tty=True,
        launcher=fake_launcher,
    )
    assert code == 0
    assert launched == []
    assert "[1] [copilot]" in out.getvalue()
    assert "Unique beta cleanup" in out.getvalue()


def test_resume_flag_resumes_first_match_in_list(tmp_path: Path) -> None:
    launched: list[tuple[list[str], Path | None]] = []

    def fake_launcher(cmd: list[str], cwd: Path | None) -> int:
        launched.append((cmd, cwd))
        return 0

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "-r", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=True,
        launcher=fake_launcher,
    )
    assert code == 0
    # Multiple matches exist; -r takes the first (newest: codex at 10:00)
    assert launched == [(["codex", "--resume", "cdx-3333-cccc"], tmp_path / "proj_b")]
    assert "Resuming [codex]" in err.getvalue()


def test_pick_flag_prompts_and_resumes_selected(tmp_path: Path) -> None:
    launched: list[tuple[list[str], Path | None]] = []
    answers = iter(["invalid", "2"])

    def fake_launcher(cmd: list[str], cwd: Path | None) -> int:
        launched.append((cmd, cwd))
        return 0

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "--pick", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        input_fn=lambda _: next(answers),
        is_tty=True,
        launcher=fake_launcher,
    )
    assert code == 0
    # Sorted newest-first: [1] is codex (10:00), [2] is copilot (09:00)
    output_text = out.getvalue()
    assert "[1] [codex]" in output_text
    assert "[2] [copilot]" in output_text
    assert "Please enter a number between 1 and 2" in err.getvalue()
    assert launched == [(["copilot", "--resume", "cop-1111-aaaa"], tmp_path / "proj_a")]


def test_pick_cancel_returns_zero_without_launching(tmp_path: Path) -> None:
    launched: list[list[str]] = []

    def fake_launcher(cmd: list[str], _cwd: Path | None) -> int:
        launched.append(cmd)
        return 0

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-p", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        input_fn=lambda _: "q",
        is_tty=True,
        launcher=fake_launcher,
    )
    assert code == 0
    assert launched == []


def test_dry_run_and_json_and_agent_filtering(tmp_path: Path) -> None:
    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-r", "--dry-run", "-a", "copilot", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=True,
    )
    assert code == 0
    assert "copilot --resume cop-1111-aaaa" in out.getvalue()

    json_out = io.StringIO()
    json_code = run(
        ["--json", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=json_out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert json_code == 0
    parsed = json.loads(json_out.getvalue())
    assert [item["session_id"] for item in parsed] == ["cdx-3333-cccc", "cop-1111-aaaa"]
    assert parsed[0]["resume_command"] == ["codex", "--resume", "cdx-3333-cccc"]


def test_no_matches_and_unknown_agent_exit_codes(tmp_path: Path) -> None:
    err = io.StringIO()
    assert (
        run(
            ["nonexistent-query-xyz"],
            providers=_sample_providers(tmp_path),
            out_stream=io.StringIO(),
            err_stream=err,
            is_tty=False,
        )
        == 1
    )
    assert "No sessions found" in err.getvalue()

    err2 = io.StringIO()
    assert (
        run(
            ["-a", "unknown-bot", "foo"],
            providers=_sample_providers(tmp_path),
            out_stream=io.StringIO(),
            err_stream=err2,
            is_tty=False,
        )
        == 2
    )
    assert "Unknown agent(s): unknown-bot" in err2.getvalue()


def test_agents_status_and_alias_resolution(tmp_path: Path) -> None:
    out = io.StringIO()
    code = run(
        ["--agents", "-a", "claude"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    assert "claude-code" in out.getvalue()


def test_pick_requires_tty_and_resume_pick_mutually_exclusive(tmp_path: Path) -> None:
    err = io.StringIO()
    code = run(
        ["--no-color", "-p", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=io.StringIO(),
        err_stream=err,
        is_tty=False,
    )
    assert code == 2
    assert "--pick requires an interactive terminal" in err.getvalue()

    with pytest.raises(SystemExit) as exc_info:
        run(["-r", "-p", "alpha"], providers=_sample_providers(tmp_path))
    assert exc_info.value.code == 2


def test_dry_run_without_resume_prints_commands(tmp_path: Path) -> None:
    out = io.StringIO()
    code = run(
        ["--no-color", "--dry-run", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    text = out.getvalue()
    assert "cmd:" in text
    assert "codex --resume cdx-3333-cccc" in text
    assert "copilot --resume cop-1111-aaaa" in text


def test_no_query_lists_last_10_sessions_by_default(tmp_path: Path) -> None:
    many_sessions = [
        SessionMatch(
            agent="copilot",
            session_id=f"cop-{i:04d}",
            title=f"Session {i:02d}",
            cwd=str(tmp_path),
            updated_at=datetime(2026, 6, 1, 0, i, tzinfo=UTC),
        )
        for i in range(15)
    ]
    provider = FakeProvider("copilot", many_sessions)

    out = io.StringIO()
    code = run(
        ["--no-color"],
        providers=[provider],
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    text = out.getvalue()
    assert "[1] [copilot]" in text
    assert "Session 14" in text
    assert "[10] [copilot]" in text
    assert "Session 05" in text
    assert "[11]" not in text
    assert "Session 04" not in text

    # Explicit --limit still overrides the 10-session default
    out_custom = io.StringIO()
    code_custom = run(
        ["--no-color", "-n", "12"],
        providers=[provider],
        out_stream=out_custom,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code_custom == 0
    assert "[12] [copilot]" in out_custom.getvalue()
    assert "[13]" not in out_custom.getvalue()


def test_search_defaults_to_10_results_with_blank_lines_between_results(tmp_path: Path) -> None:
    many_sessions = [
        SessionMatch(
            agent="copilot",
            session_id=f"cop-{i:04d}",
            title=f"Alpha session {i:02d}",
            cwd=str(tmp_path),
            updated_at=datetime(2026, 6, 1, 0, i, tzinfo=UTC),
            snippet=f"Matched alpha item {i:02d}",
        )
        for i in range(15)
    ]
    provider = FakeProvider("copilot", many_sessions)

    out = io.StringIO()
    code = run(
        ["--no-color", "alpha"],
        providers=[provider],
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    text = out.getvalue()
    assert len(text.strip().split("\n\n")) == 10
    assert "[1] [copilot]" in text
    assert "Alpha session 14" in text
    assert "[10] [copilot]" in text
    assert "Alpha session 05" in text
    assert "[11]" not in text
    assert "Alpha session 04" not in text

    out_custom = io.StringIO()
    code_custom = run(
        ["--no-color", "-n", "12", "alpha"],
        providers=[provider],
        out_stream=out_custom,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code_custom == 0
    assert "[12] [copilot]" in out_custom.getvalue()
    assert "[13]" not in out_custom.getvalue()


def test_view_flag_opens_first_match_in_browser(tmp_path: Path) -> None:
    opened: list[Path] = []

    def fake_open(path: Path) -> bool:
        opened.append(path)
        return True

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "--view", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=False,
        browser_opener=fake_open,
        view_output_dir=tmp_path / "views",
    )
    assert code == 0
    assert len(opened) == 1
    assert opened[0].is_file()
    html_text = opened[0].read_text(encoding="utf-8")
    assert "Review alpha issue list" in html_text
    assert "scrollToBottom(true)" in html_text
    assert "Opening [codex]" in err.getvalue()


def test_view_with_pick_opens_selected_session(tmp_path: Path) -> None:
    opened: list[Path] = []

    def fake_open(path: Path) -> bool:
        opened.append(path)
        return True

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "-p", "-v", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        input_fn=lambda _: "2",
        is_tty=True,
        browser_opener=fake_open,
        view_output_dir=tmp_path / "views",
    )
    assert code == 0
    assert len(opened) == 1
    assert "Fix alpha parser bug" in opened[0].read_text(encoding="utf-8")


def test_view_dry_run_and_browser_failure_and_resume_conflict(tmp_path: Path) -> None:
    def fail_open(_path: Path) -> bool:
        raise AssertionError("dry-run should not open browser")

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["--no-color", "--view", "--dry-run", "beta"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=False,
        browser_opener=fail_open,
        view_output_dir=tmp_path / "views",
    )
    assert code == 0
    generated = Path(out.getvalue().strip())
    assert generated.is_file()
    assert "Unique beta cleanup" in generated.read_text(encoding="utf-8")

    err_fail = io.StringIO()
    fail_code = run(
        ["--no-color", "--view", "beta"],
        providers=_sample_providers(tmp_path),
        out_stream=io.StringIO(),
        err_stream=err_fail,
        is_tty=False,
        browser_opener=lambda _: False,
        view_output_dir=tmp_path / "views",
    )
    assert fail_code == 1
    assert "could not open default browser" in err_fail.getvalue()
    assert "file://" in err_fail.getvalue()

    with pytest.raises(SystemExit) as exc_info:
        run(["-r", "-v", "alpha"], providers=_sample_providers(tmp_path))
    assert exc_info.value.code == 2
