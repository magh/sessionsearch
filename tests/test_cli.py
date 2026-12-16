"""Tests for CLI behavior: listing, --resume, --view, filtering, flags, and errors."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sessionsearch.cli import run
from sessionsearch.models import SearchOptions, SessionMatch
from sessionsearch.providers.base import SessionProvider
from sessionsearch.text import contains_query, cwd_matches, extract_snippet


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
            if not cwd_matches(match.cwd, options.cwd_filter):
                continue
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


def test_default_prints_matches_without_resuming(tmp_path: Path) -> None:
    launched: list[list[str]] = []

    def fake_launcher(cmd: list[str], _cwd: Path | None) -> int:
        launched.append(cmd)
        return 0

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-n", "beta"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=True,
        launcher=fake_launcher,
    )
    assert code == 0
    assert launched == []
    assert "[1] [copilot]" in out.getvalue()
    assert "Unique beta cleanup" in out.getvalue()


def test_resume_defaults_to_top_result_and_accepts_optional_index(tmp_path: Path) -> None:
    launched: list[tuple[list[str], Path | None]] = []

    def fake_launcher(cmd: list[str], cwd: Path | None) -> int:
        launched.append((cmd, cwd))
        return 0

    # -r without number selects #1 (newest: codex at 10:00)
    err = io.StringIO()
    code = run(
        ["-n", "-r", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=io.StringIO(),
        err_stream=err,
        is_tty=False,
        launcher=fake_launcher,
    )
    assert code == 0
    assert launched[-1] == (["codex", "--resume", "cdx-3333-cccc"], tmp_path / "proj_b")
    assert "Resuming [codex]" in err.getvalue()

    # -r 2 selects #2 (copilot at 09:00), across argument positions and forms
    for argv in (
        ["-r", "2", "alpha"],
        ["-r2", "alpha"],
        ["--resume", "2", "alpha"],
        ["--resume=2", "alpha"],
        ["alpha", "-r", "2"],
    ):
        launched.clear()
        code = run(
            argv,
            providers=_sample_providers(tmp_path),
            out_stream=io.StringIO(),
            err_stream=io.StringIO(),
            is_tty=False,
            launcher=fake_launcher,
        )
        assert code == 0
        assert launched == [(["copilot", "--resume", "cop-1111-aaaa"], tmp_path / "proj_a")]

    # -r with no query resumes the most recent session; -r 3 resumes the 3rd most recent
    launched.clear()
    assert (
        run(
            ["-r"],
            providers=_sample_providers(tmp_path),
            out_stream=io.StringIO(),
            err_stream=io.StringIO(),
            is_tty=False,
            launcher=fake_launcher,
        )
        == 0
    )
    assert launched[-1] == (["codex", "--resume", "cdx-3333-cccc"], tmp_path / "proj_b")

    assert (
        run(
            ["-r", "3"],
            providers=_sample_providers(tmp_path),
            out_stream=io.StringIO(),
            err_stream=io.StringIO(),
            is_tty=False,
            launcher=fake_launcher,
        )
        == 0
    )
    assert launched[-1] == (["copilot", "--resume", "cop-2222-bbbb"], tmp_path / "proj_a")


def test_resume_and_view_bundled_flags_and_numeric_query_after_double_dash(tmp_path: Path) -> None:
    provider = FakeProvider(
        "copilot",
        [
            SessionMatch(
                agent="copilot",
                session_id="cop-404",
                title="Fix HTTP 404 error",
                updated_at=datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
                cwd=str(tmp_path),
                snippet="Returning 404 on valid route",
            ),
        ],
    )

    # Bundled -rd prints resume command for #1 matching "404" after --
    out = io.StringIO()
    code = run(
        ["-rd", "--", "404"],
        providers=[provider],
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    assert "copilot --resume cop-404" in out.getvalue()

    # Bundled -dr2 selects #2 with dry-run
    out2 = io.StringIO()
    code2 = run(
        ["-dr2", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out2,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code2 == 0
    assert "copilot --resume cop-1111-aaaa" in out2.getvalue()


def test_selection_out_of_range_and_beyond_default_limit(tmp_path: Path) -> None:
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

    # Selecting #12 works even without passing -l 12
    out = io.StringIO()
    code = run(
        ["-r", "12", "-d"],
        providers=[provider],
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    assert "copilot --resume cop-0003" in out.getvalue()

    # Out-of-range index reports available count and exits with 1
    err = io.StringIO()
    code_oor = run(
        ["-r", "20", "-d"],
        providers=[provider],
        out_stream=io.StringIO(),
        err_stream=err,
        is_tty=False,
    )
    assert code_oor == 1
    assert "Session #20 not found (only 15 matching sessions)." in err.getvalue()

    # Zero or non-integer index fails argument parsing with exit code 2
    for bad_argv in (["-r", "0"], ["-r0"], ["--resume=0"], ["--resume=abc"], ["-v", "0"]):
        with pytest.raises(SystemExit) as exc_info:
            run(bad_argv, providers=[provider])
        assert exc_info.value.code == 2


def test_dry_run_and_json_and_agent_filtering(tmp_path: Path) -> None:
    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-r", "-d", "-a", "copilot", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=err,
        is_tty=True,
    )
    assert code == 0
    assert "copilot --resume cop-1111-aaaa" in out.getvalue()

    json_out = io.StringIO()
    json_code = run(
        ["-j", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=json_out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert json_code == 0
    parsed = json.loads(json_out.getvalue())
    assert [item["session_id"] for item in parsed] == ["cdx-3333-cccc", "cop-1111-aaaa"]
    assert parsed[0]["resume_command"] == ["codex", "--resume", "cdx-3333-cccc"]


def test_workdir_filter_supports_explicit_and_relative_dot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = _sample_providers(tmp_path)

    out = io.StringIO()
    code = run(
        ["-n", "-w", str(tmp_path / "proj_a"), "alpha"],
        providers=providers,
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    assert "cop-1111" in out.getvalue()
    assert "cdx-3333" not in out.getvalue()

    monkeypatch.chdir(tmp_path / "proj_b")
    out_dot = io.StringIO()
    code_dot = run(
        ["-n", "-w", ".", "alpha"],
        providers=providers,
        out_stream=out_dot,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code_dot == 0
    assert "cdx-3333" in out_dot.getvalue()
    assert "cop-1111" not in out_dot.getvalue()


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


def test_status_flag_and_alias_resolution(tmp_path: Path) -> None:
    out = io.StringIO()
    code = run(
        ["-s", "-a", "claude"],
        providers=_sample_providers(tmp_path),
        out_stream=out,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code == 0
    assert "claude-code" in out.getvalue()


def test_skill_is_standalone_markdown_without_provider_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sessionsearch.cli.default_providers", pytest.fail)
    out = io.StringIO()
    assert run(["--skill"], out_stream=out, is_tty=True) == 0
    header, body = out.getvalue().split("\n---\n", 1)
    assert header.startswith("---\nname: sessionsearch\ndescription: ")
    assert "sessionsearch --json" in body
    assert "\x1b" not in out.getvalue()


@pytest.mark.parametrize(
    ("shell", "flags", "setup", "probe"),
    [
        (
            "bash",
            ["--noprofile", "--norc"],
            "",
            """complete -p sessionsearch ssearch || exit 1
COMP_WORDS=(ssearch -a copilot,gh-)
COMP_CWORD=2
_sessionsearch
[[ ${COMPREPLY[0]} == copilot,gh-copilot ]]
""",
        ),
        (
            "zsh",
            ["-f"],
            "autoload -Uz compinit && compinit -i -D\n",
            "[[ -n $_comps[sessionsearch] && $_comps[sessionsearch] == $_comps[ssearch] ]]\n",
        ),
        (
            "fish",
            ["--no-config"],
            "",
            """complete -C 'sessionsearch --completion ba' | string match -q 'bash*'
and complete -C 'ssearch -a copilot,gh-' | string match -q 'copilot,gh-copilot*'
and complete -C 'ssearch --agent=pi,gh-' | string match -q -- '--agent=pi,gh-copilot*'
""",
        ),
    ],
)
def test_shell_completion(
    shell: str, flags: list[str], setup: str, probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sessionsearch.cli.default_providers", pytest.fail)
    out = io.StringIO()
    assert run(["--completion", shell], out_stream=out, is_tty=True) == 0
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is not installed")
    subprocess.run(
        [executable, *flags], input=setup + out.getvalue() + probe, text=True, check=True
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["--completion", "unknown"],
        ["--skill", "--completion", "bash"],
        ["--completion", "zsh", "--resume"],
        ["--skill", "--json"],
    ],
)
def test_invalid_setup_options(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run(argv)
    assert exc_info.value.code == 2


def test_dry_run_without_action_prints_commands(tmp_path: Path) -> None:
    out = io.StringIO()
    code = run(
        ["-n", "-d", "alpha"],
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
        ["-n"],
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
        ["-n", "-l", "12"],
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
        ["-n", "alpha"],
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
        ["-n", "-l", "12", "alpha"],
        providers=[provider],
        out_stream=out_custom,
        err_stream=io.StringIO(),
        is_tty=False,
    )
    assert code_custom == 0
    assert "[12] [copilot]" in out_custom.getvalue()
    assert "[13]" not in out_custom.getvalue()


def test_view_flag_defaults_to_first_and_supports_index(tmp_path: Path) -> None:
    opened: list[Path] = []

    def fake_open(path: Path) -> bool:
        opened.append(path)
        return True

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-n", "-v", "alpha"],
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

    opened.clear()
    code2 = run(
        ["-v", "2", "alpha"],
        providers=_sample_providers(tmp_path),
        out_stream=io.StringIO(),
        err_stream=io.StringIO(),
        is_tty=False,
        browser_opener=fake_open,
        view_output_dir=tmp_path / "views",
    )
    assert code2 == 0
    assert len(opened) == 1
    assert "Fix alpha parser bug" in opened[0].read_text(encoding="utf-8")


def test_view_dry_run_browser_failure_and_mutually_exclusive_actions(tmp_path: Path) -> None:
    def fail_open(_path: Path) -> bool:
        raise AssertionError("dry-run should not open browser")

    out = io.StringIO()
    err = io.StringIO()
    code = run(
        ["-vd", "beta"],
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
        ["-v", "beta"],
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

    for conflict in (["-r", "-v", "alpha"], ["-rv", "alpha"], ["-r", "-j", "alpha"]):
        with pytest.raises(SystemExit) as exc_info:
            run(conflict, providers=_sample_providers(tmp_path))
        assert exc_info.value.code == 2
