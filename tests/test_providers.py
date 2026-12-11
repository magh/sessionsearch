"""Tests for Codex, Pi, Claude Code, OpenCode, Hermes, and OpenClaw providers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from sessionsearch.models import SearchOptions
from sessionsearch.providers.claude_code import ClaudeCodeProvider
from sessionsearch.providers.codex import CodexProvider
from sessionsearch.providers.hermes import HermesProvider
from sessionsearch.providers.openclaw import OpenClawProvider
from sessionsearch.providers.opencode import OpenCodeProvider
from sessionsearch.providers.pi import PiProvider


def test_codex_provider_sqlite_and_rollout_fallback(tmp_path: Path) -> None:
    state_db = tmp_path / "state_5.sqlite"
    conn = sqlite3.connect(state_db)
    conn.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            cwd TEXT,
            title TEXT,
            first_user_message TEXT,
            name TEXT,
            preview TEXT,
            created_at INTEGER,
            updated_at INTEGER,
            rollout_path TEXT,
            archived INTEGER DEFAULT 0,
            git_branch TEXT
        );
        """
    )
    rollout = tmp_path / "sessions" / "2026" / "11" / "rollout-b.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-11-20T20:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "codex-2", "cwd": "/work/repo-b"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-11-20T20:01:00Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Found KubeletCert error"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    conn.execute(
        """
        INSERT INTO threads (id, cwd, title, first_user_message, name, preview,
                             created_at, updated_at, rollout_path, archived, git_branch)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "codex-1",
            "/work/repo-a",
            "Check Helm charts",
            "Check Helm charts",
            "Helm chart audit",
            "Check Helm charts",
            1795203000,
            1795203500,
            "",
            0,
            "main",
        ),
    )
    conn.execute(
        """
        INSERT INTO threads (id, cwd, title, first_user_message, name, preview,
                             created_at, updated_at, rollout_path, archived, git_branch)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "codex-2",
            "/work/repo-b",
            "Inspect node issue",
            "Inspect node issue",
            "Node certs",
            "Inspect node issue",
            1795203600,
            1795203700,
            str(rollout),
            0,
            "fix/certs",
        ),
    )
    conn.execute(
        """
        INSERT INTO threads (id, cwd, title, first_user_message, name, preview,
                             created_at, updated_at, rollout_path, archived, git_branch)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "codex-archived",
            "/work/repo-a",
            "Archived Helm chart note",
            "Archived Helm chart note",
            "Old archived",
            "",
            1795200000,
            1795200000,
            "",
            1,
            "old",
        ),
    )
    conn.commit()
    conn.close()

    hist_db = tmp_path / "thread_history_1.sqlite"
    hconn = sqlite3.connect(hist_db)
    hconn.executescript(
        """
        CREATE TABLE thread_items (
            thread_id TEXT,
            turn_id TEXT,
            item_id TEXT,
            rollout_ordinal INTEGER,
            created_at_ms INTEGER,
            item_json TEXT,
            item_type TEXT
        );
        """
    )
    hconn.execute(
        "INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "codex-1",
            "t1",
            "i1",
            1,
            1795203500000,
            json.dumps(
                {
                    "type": "userMessage",
                    "content": [{"type": "text", "text": "Audit Helm values for ingress TLS"}],
                }
            ),
            "userMessage",
        ),
    )
    hconn.commit()
    hconn.close()

    provider = CodexProvider(base_dir=tmp_path)
    hits = provider.search(SearchOptions(query="ingress tls"))
    assert len(hits) == 1
    assert hits[0].session_id == "codex-1"
    assert hits[0].title == "Helm chart audit"
    assert provider.resume_command(hits[0]) == ["codex", "resume", "codex-1"]

    # Archived thread is excluded
    helm_hits = provider.search(SearchOptions(query="helm"))
    assert [m.session_id for m in helm_hits] == ["codex-1"]

    # Rollout JSONL fallback finds thread not in thread_history
    cert_hits = provider.search(SearchOptions(query="kubeletcert"))
    assert len(cert_hits) == 1
    assert cert_hits[0].session_id == "codex-2"
    assert cert_hits[0].match_source == "assistant"


def test_pi_provider_ignores_system_prompt_and_resumes_by_file_path(tmp_path: Path) -> None:
    session_file = (
        tmp_path / "sessions" / "--home-user-app--" / "2026-11-20T19-15-59Z_pi-sess-1.jsonl"
    )
    session_file.parent.mkdir(parents=True)
    session_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session",
                        "version": 3,
                        "id": "pi-sess-1",
                        "timestamp": "2026-11-20T19:15:59.609Z",
                        "cwd": "/home/user/app",
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "timestamp": "2026-11-20T19:16:00.000Z",
                        "message": {
                            "role": "system",
                            "content": "You are a coding assistant with secret_system_token.",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "timestamp": "2026-11-20T19:17:00.000Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "Refactor the Redis cache layer"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    provider = PiProvider(base_dir=tmp_path)
    # System prompt content should not produce false matches
    assert provider.search(SearchOptions(query="secret_system_token")) == []

    hits = provider.search(SearchOptions(query="redis cache"))
    assert len(hits) == 1
    assert hits[0].session_id == "pi-sess-1"
    assert hits[0].cwd == "/home/user/app"
    assert provider.resume_command(hits[0]) == ["pi", "--session", str(session_file)]


def test_claude_code_provider_skips_sidechains(tmp_path: Path) -> None:
    proj_dir = tmp_path / "projects" / "-home-user-webapp"
    proj_dir.mkdir(parents=True)
    (proj_dir / "agent-sub1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sub-1",
                "message": {"role": "user", "content": "GraphQL schema check"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (proj_dir / "claude-uuid-1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "summary",
                        "summary": "GraphQL resolver fixes",
                        "sessionId": "claude-uuid-1",
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "claude-uuid-1",
                        "cwd": "/home/user/webapp",
                        "gitBranch": "fix/gql",
                        "timestamp": "2026-12-03T12:00:00Z",
                        "message": {
                            "role": "user",
                            "content": "Fix N+1 query in GraphQL batch loader",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    provider = ClaudeCodeProvider(base_dir=tmp_path)
    hits = provider.search(SearchOptions(query="graphql"))
    assert len(hits) == 1
    assert hits[0].session_id == "claude-uuid-1"
    assert hits[0].title == "GraphQL resolver fixes"
    assert hits[0].extra["branch"] == "fix/gql"
    assert provider.resume_command(hits[0]) == ["claude", "--resume", "claude-uuid-1"]


def test_opencode_provider_v2_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "opencode.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            slug TEXT NOT NULL,
            directory TEXT NOT NULL,
            title TEXT NOT NULL,
            version TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            time_archived INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_abc123",
            "p1",
            "slug-1",
            "/home/user/api",
            "OpenAPI generator tweaks",
            "2",
            1795200000000,
            1795203600000,
            None,
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "part_1",
            "msg_1",
            "ses_abc123",
            1795203600000,
            1795203600000,
            json.dumps({"type": "text", "text": "Update Swagger discriminator handling"}),
        ),
    )
    conn.commit()
    conn.close()

    provider = OpenCodeProvider(db_path=db_path)
    hits = provider.search(SearchOptions(query="swagger discriminator"))
    assert len(hits) == 1
    assert hits[0].session_id == "ses_abc123"
    assert hits[0].cwd == "/home/user/api"
    assert provider.resume_command(hits[0]) == ["opencode", "--session", "ses_abc123"]


def test_hermes_provider_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            model TEXT,
            started_at REAL NOT NULL,
            ended_at REAL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            timestamp REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        ("20261201_091523_a1b2c3d4", "cli", "gpt-5", 1796116523.0, 1796116900.0),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        (
            "20261201_091523_a1b2c3d4",
            "user",
            "Draft a cron schedule for nightly backups",
            1796116525.0,
        ),
    )
    conn.commit()
    conn.close()

    provider = HermesProvider(base_dir=tmp_path)
    hits = provider.search(SearchOptions(query="nightly backups"))
    assert len(hits) == 1
    assert hits[0].session_id == "20261201_091523_a1b2c3d4"
    assert hits[0].extra["source"] == "cli"
    assert provider.resume_command(hits[0]) == ["hermes", "--resume", "20261201_091523_a1b2c3d4"]


def test_openclaw_provider_index_and_transcript(tmp_path: Path) -> None:
    sess_dir = tmp_path / "agents" / "main" / "sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "sessions.json").write_text(
        json.dumps(
            {
                "agent:main:discord:dm:42": {
                    "sessionId": "oc-sess-42",
                    "title": "Home lab alerts",
                    "updatedAt": "2026-12-06T08:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )
    (sess_dir / "oc-sess-42.jsonl").write_text(
        json.dumps(
            {
                "id": "e1",
                "parentId": None,
                "timestamp": "2026-12-06T08:05:00Z",
                "message": {"role": "user", "content": "Silence Prometheus alertmanager flap"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    provider = OpenClawProvider(base_dir=tmp_path)
    hits = provider.search(SearchOptions(query="alertmanager"))
    assert len(hits) == 1
    assert hits[0].session_id == "oc-sess-42"
    assert hits[0].title == "Home lab alerts"
    assert provider.resume_command(hits[0]) == ["openclaw", "resume", "agent:main:discord:dm:42"]

    transcript = provider.load_session(hits[0])
    assert len(transcript.events) == 1
    assert transcript.events[0].kind == "user"
    assert "alertmanager" in transcript.events[0].content


def test_load_session_across_other_providers(tmp_path: Path) -> None:
    # Claude Code with thinking + tool_use + tool_result
    claude_dir = tmp_path / "claude"
    proj = claude_dir / "projects" / "p1"
    proj.mkdir(parents=True)
    (proj / "cl-1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "cl-1",
                        "timestamp": "2026-12-03T12:00:00Z",
                        "message": {"role": "user", "content": "Inspect config"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "cl-1",
                        "timestamp": "2026-12-03T12:00:05Z",
                        "message": {
                            "role": "assistant",
                            "model": "claude-opus-4",
                            "content": [
                                {"type": "thinking", "thinking": "Reading settings."},
                                {
                                    "type": "tool_use",
                                    "id": "tu-1",
                                    "name": "Read",
                                    "input": {"path": "a.py"},
                                },
                                {"type": "text", "text": "Config looks valid."},
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "cl-1",
                        "timestamp": "2026-12-03T12:00:06Z",
                        "message": {
                            "role": "user",
                            "content": [
                                {"type": "tool_result", "tool_use_id": "tu-1", "content": "ok=true"}
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    claude_prov = ClaudeCodeProvider(base_dir=claude_dir)
    cl_match = claude_prov.search(SearchOptions(query="Inspect config"))[0]
    cl_tr = claude_prov.load_session(cl_match)
    assert cl_tr.model == "claude-opus-4"
    assert [e.kind for e in cl_tr.events] == [
        "user",
        "reasoning",
        "tool_call",
        "assistant",
        "tool_result",
    ]

    # Codex rollout with function_call + function_call_output
    codex_dir = tmp_path / "codex"
    rollout = codex_dir / "sessions" / "cdx-99.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-12-04T10:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "cdx-99", "cwd": "/work", "model": "o3"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-04T10:00:01Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Run tests"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-04T10:00:02Z",
                        "type": "response_item",
                        "payload": {
                            "type": "function_call",
                            "name": "shell",
                            "call_id": "c1",
                            "arguments": '{"cmd": "pytest"}',
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-12-04T10:00:03Z",
                        "type": "response_item",
                        "payload": {
                            "type": "function_call_output",
                            "call_id": "c1",
                            "output": "All passed",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    codex_prov = CodexProvider(base_dir=codex_dir)
    cdx_match = codex_prov.search(SearchOptions(query="Run tests"))[0]
    cdx_tr = codex_prov.load_session(cdx_match)
    assert cdx_tr.model == "o3"
    assert [e.kind for e in cdx_tr.events] == ["user", "tool_call", "tool_result"]
