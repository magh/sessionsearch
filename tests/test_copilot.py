"""Tests for the Copilot CLI session provider."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from sessionsearch.models import SearchOptions
from sessionsearch.providers.copilot import CopilotProvider


def _create_copilot_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            cwd TEXT,
            repository TEXT,
            host_type TEXT,
            branch TEXT,
            summary TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            turn_index INTEGER NOT NULL,
            user_message TEXT,
            assistant_response TEXT,
            timestamp TEXT
        );
        CREATE TABLE checkpoints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            checkpoint_number INTEGER NOT NULL,
            title TEXT,
            overview TEXT,
            history TEXT,
            work_done TEXT,
            technical_details TEXT,
            important_files TEXT,
            next_steps TEXT,
            created_at TEXT
        );
        CREATE TABLE session_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            file_path TEXT NOT NULL,
            tool_name TEXT,
            turn_index INTEGER,
            first_seen_at TEXT
        );
        """
    )
    conn.execute(
        """
        INSERT INTO sessions (id, cwd, repository, branch, summary, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "11111111-1111-1111-1111-111111111111",
            "/home/user/proj-alpha",
            "org/proj-alpha",
            "feat/auth",
            "Fix OAuth token refresh",
            "2026-12-01T10:00:00.000Z",
            "2026-12-01T11:30:00.000Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO turns (session_id, turn_index, user_message, assistant_response, timestamp)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            "11111111-1111-1111-1111-111111111111",
            0,
            "Investigate why PKCE refresh fails on expired cookies",
            "The refresh endpoint rejected stale state parameters.",
            "2026-12-01T10:05:00.000Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO sessions (id, cwd, repository, branch, summary, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "22222222-2222-2222-2222-222222222222",
            "/home/user/proj-beta",
            "org/proj-beta",
            "main",
            "Database migration notes",
            "2026-12-02T09:00:00.000Z",
            "2026-12-02T10:00:00.000Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO checkpoints (
            session_id, checkpoint_number, title, overview, work_done,
            technical_details, history, next_steps, important_files, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "22222222-2222-2222-2222-222222222222",
            1,
            "Flyway baseline",
            "Migrated legacy oracle_schema_v4 tables cleanly.",
            "",
            "",
            "",
            "",
            "",
            "2026-12-02T09:30:00.000Z",
        ),
    )
    conn.execute(
        """
        INSERT INTO session_files (session_id, file_path, tool_name, turn_index)
        VALUES (?, ?, ?, ?)
        """,
        (
            "22222222-2222-2222-2222-222222222222",
            "/home/user/proj-beta/migrations/V42__special_index.sql",
            "edit",
            1,
        ),
    )
    conn.commit()
    conn.close()


def test_copilot_searches_turns_checkpoints_files_and_unindexed_state(tmp_path: Path) -> None:
    _create_copilot_db(tmp_path / "session-store.db")

    # Add an unindexed session only present under session-state/
    unindexed = tmp_path / "session-state" / "33333333-3333-3333-3333-333333333333"
    unindexed.mkdir(parents=True)
    (unindexed / "workspace.yaml").write_text(
        "\n".join(
            [
                "id: 33333333-3333-3333-3333-333333333333",
                "cwd: /home/user/proj-gamma",
                "branch: dev",
                "name: Live unindexed session",
                "updated_at: 2026-12-05T14:00:00.000Z",
            ]
        ),
        encoding="utf-8",
    )
    (unindexed / "events.jsonl").write_text(
        json.dumps(
            {
                "type": "user.message",
                "timestamp": "2026-12-05T14:01:00.000Z",
                "data": {"content": "Please check the ZephyrFirmware build error"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    provider = CopilotProvider(base_dir=tmp_path)
    assert provider.has_data() is True

    # Match in turn user_message (case-insensitive)
    hits = provider.search(SearchOptions(query="pkce refresh"))
    assert len(hits) == 1
    assert hits[0].session_id == "11111111-1111-1111-1111-111111111111"
    assert hits[0].match_source == "user"
    assert provider.resume_command(hits[0]) == [
        "copilot",
        "--resume=11111111-1111-1111-1111-111111111111",
    ]

    # Case-sensitive search does not match wrong case
    assert provider.search(SearchOptions(query="pkce refresh", case_sensitive=True)) == []

    # Match in checkpoint overview (including underscores — must not act as SQL LIKE wildcards)
    cp_hits = provider.search(SearchOptions(query="oracle_schema_v4"))
    assert len(cp_hits) == 1
    assert cp_hits[0].match_source == "checkpoint"

    # Underscore wildcard regression check
    assert provider.search(SearchOptions(query="oracleXschemaXv4")) == []

    # Match in session_files
    file_hits = provider.search(SearchOptions(query="V42__special_index.sql"))
    assert len(file_hits) == 1
    assert file_hits[0].match_source == "file"

    # Match in unindexed session-state/events.jsonl
    fs_hits = provider.search(SearchOptions(query="zephyrfirmware"))
    assert len(fs_hits) == 1
    assert fs_hits[0].session_id == "33333333-3333-3333-3333-333333333333"
    assert fs_hits[0].title == "Live unindexed session"

    # List mode returns all 3 sessions, and cwd_filter narrows it
    all_sessions = provider.search(SearchOptions(query=""))
    assert len(all_sessions) == 3
    filtered = provider.search(SearchOptions(query="", cwd_filter="/home/user/proj-alpha"))
    assert [m.session_id for m in filtered] == ["11111111-1111-1111-1111-111111111111"]


def test_copilot_load_session_from_events_and_sqlite_fallback(tmp_path: Path) -> None:
    _create_copilot_db(tmp_path / "session-store.db")

    state_dir = tmp_path / "session-state" / "44444444-4444-4444-4444-444444444444"
    state_dir.mkdir(parents=True)
    (state_dir / "workspace.yaml").write_text(
        "id: 44444444-4444-4444-4444-444444444444\ncwd: /home/user/proj-delta\nbranch: feat/view\n",
        encoding="utf-8",
    )
    (state_dir / "events.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session.start",
                        "timestamp": "2026-12-10T09:00:00Z",
                        "data": {"selectedModel": "claude-sonnet-5", "copilotVersion": "1.0.124"},
                    }
                ),
                json.dumps(
                    {
                        "type": "user.message",
                        "timestamp": "2026-12-10T09:00:05Z",
                        "data": {"content": "Show disk usage"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant.message",
                        "timestamp": "2026-12-10T09:00:06Z",
                        "data": {
                            "model": "claude-sonnet-5",
                            "reasoningText": "Run df -h to check disk usage.",
                            "content": "Checking disk usage now.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool.execution_start",
                        "timestamp": "2026-12-10T09:00:07Z",
                        "data": {
                            "toolCallId": "tc-1",
                            "toolName": "bash",
                            "toolTitle": "Check disk",
                            "arguments": {"command": "df -h"},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "tool.execution_complete",
                        "timestamp": "2026-12-10T09:00:08Z",
                        "data": {
                            "toolCallId": "tc-1",
                            "success": True,
                            "result": {"content": "/dev/sda1 42%"},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    provider = CopilotProvider(base_dir=tmp_path)

    # Full load from events.jsonl
    ev_match = provider.search(SearchOptions(query="disk usage"))[0]
    transcript = provider.load_session(ev_match)
    assert transcript.model == "claude-sonnet-5"
    assert [e.kind for e in transcript.events] == [
        "user",
        "reasoning",
        "assistant",
        "tool_call",
        "tool_result",
    ]
    assert transcript.events[3].call_id == "tc-1"
    assert transcript.events[4].content == "/dev/sda1 42%"

    # Fallback load from session-store.db (no events.jsonl for this session)
    db_match = provider.search(SearchOptions(query="oracle_schema_v4"))[0]
    db_transcript = provider.load_session(db_match)
    kinds = [e.kind for e in db_transcript.events]
    assert "checkpoint" in kinds
    assert "info" in kinds  # Modified Files summary
