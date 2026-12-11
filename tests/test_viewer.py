"""Tests for static HTML rendering, markdown safety, and browser launching."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from sessionsearch.models import SessionEvent, SessionMatch, SessionTranscript
from sessionsearch.viewer import (
    open_in_browser,
    render_markdown,
    render_session_html,
    write_session_html,
)


def test_render_markdown_formats_blocks_and_escapes_xss() -> None:
    md = "\n".join(
        [
            "# Heading <script>alert(1)</script>",
            "",
            "Use **bold**, *italic*, `code_with_*stars*`, and [docs](https://example.com/a?b=1&c=2).",
            "Bad link: [click](javascript:alert(1))",
            "",
            "- item one",
            "- item two",
            "",
            "| Col A | Col B |",
            "| --- | --- |",
            "| val 1 | val 2 |",
            "",
            "```python",
            "print('<tag>')",
            "```",
        ]
    )
    rendered = render_markdown(md)
    assert "<script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<strong>bold</strong>" in rendered
    assert "<em>italic</em>" in rendered
    assert "<code>code_with_*stars*</code>" in rendered
    assert 'href="https://example.com/a?b=1&amp;amp;c=2"' in rendered or (
        'href="https://example.com/a?b=1&amp;c=2"' in rendered
    )
    assert "javascript:alert" not in rendered or '<a href="javascript:' not in rendered
    assert "<ul><li>item one</li><li>item two</li></ul>" in rendered
    assert "<table><thead><tr><th>Col A</th><th>Col B</th></tr></thead>" in rendered
    assert '<span class="code-lang">python</span>' in rendered
    assert "print(&#x27;&lt;tag&gt;&#x27;)" in rendered or "print('&lt;tag&gt;')" in rendered


def test_render_session_html_pairs_tools_and_includes_view_controls_and_bottom_scroll() -> None:
    match = SessionMatch(
        agent="copilot",
        session_id="sess-1234",
        title="Investigate scrollback",
        updated_at=datetime(2026, 12, 11, 11, 0, tzinfo=UTC),
        cwd="/home/user/project",
        extra={"branch": "main"},
    )
    transcript = SessionTranscript(
        match=match,
        created_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
        model="gpt-5",
        source_path="/home/user/.copilot/session-state/sess-1234/events.jsonl",
        metadata={"branch": "main"},
        events=(
            SessionEvent(
                kind="user",
                content="Check failing test",
                timestamp=datetime(2026, 12, 11, 10, 1, tzinfo=UTC),
            ),
            SessionEvent(
                kind="reasoning",
                title="Reasoning",
                content="Let me run pytest first.",
                timestamp=datetime(2026, 12, 11, 10, 2, tzinfo=UTC),
            ),
            SessionEvent(
                kind="tool_call",
                title="bash",
                content="Run pytest",
                call_id="call_1",
                detail='{"command": "pytest"}',
                timestamp=datetime(2026, 12, 11, 10, 2, tzinfo=UTC),
            ),
            SessionEvent(
                kind="tool_result",
                content="1 failed, 3 passed",
                call_id="call_1",
                status="error",
                timestamp=datetime(2026, 12, 11, 10, 3, tzinfo=UTC),
            ),
            SessionEvent(
                kind="assistant",
                content="The failure is in `test_parser.py`.",
                timestamp=datetime(2026, 12, 11, 10, 4, tzinfo=UTC),
                metadata={"model": "gpt-5"},
            ),
        ),
    )

    doc = render_session_html(
        transcript,
        resume_cmd="copilot --resume=sess-1234",
        query="</script><img onerror=1>",
    )
    assert "<!DOCTYPE html>" in doc
    assert 'data-mode-btn="full"' in doc
    assert 'data-mode-btn="conversation"' in doc
    assert 'data-mode-btn="compact"' in doc
    assert 'data-mode-btn="raw"' in doc
    assert "scrollToBottom(true)" in doc
    # Paired tool call + result rendered once with error badge and both arguments and output
    assert doc.count('class="event ev-tool"') == 1
    assert "status-err" in doc
    assert "1 failed, 3 passed" in doc
    assert "Run pytest" in doc
    assert "copilot --resume=sess-1234" in doc
    # Script-breaking sequence escaped in embedded initialQuery JSON
    assert "\\u003c/script>" in doc


def test_write_session_html_sanitizes_filename_and_writes_file(tmp_path: Path) -> None:
    match = SessionMatch(
        agent="copilot",
        session_id="../../etc/passwd",
        title="Weird id",
        updated_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
    )
    transcript = SessionTranscript(
        match=match,
        events=(SessionEvent(kind="user", content="hello"),),
    )
    written = write_session_html(transcript, output_dir=tmp_path)
    assert written.parent == tmp_path
    assert written.suffix == ".html"
    assert written.is_file()
    assert "hello" in written.read_text(encoding="utf-8")


def test_open_in_browser_uses_webbrowser_and_xdg_fallback(tmp_path: Path) -> None:
    html_file = tmp_path / "view.html"
    html_file.write_text("<html></html>", encoding="utf-8")

    with patch("sessionsearch.viewer.webbrowser.open", return_value=True) as mock_open:
        assert open_in_browser(html_file) is True
        mock_open.assert_called_once_with(html_file.resolve().as_uri(), new=2)

    with (
        patch("sessionsearch.viewer.webbrowser.open", return_value=False),
        patch("sessionsearch.viewer.shutil.which", return_value="/usr/bin/xdg-open"),
        patch("sessionsearch.viewer.subprocess.Popen", return_value=MagicMock()) as mock_popen,
    ):
        assert open_in_browser(html_file) is True
        mock_popen.assert_called_once()
        assert mock_popen.call_args[0][0] == ["/usr/bin/xdg-open", html_file.resolve().as_uri()]

    with (
        patch("sessionsearch.viewer.webbrowser.open", return_value=False),
        patch("sessionsearch.viewer.shutil.which", return_value=None),
    ):
        assert open_in_browser(html_file) is False
