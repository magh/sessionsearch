# sessionsearch

Search local AI coding agent sessions for a string and resume the matching conversation directly with the right agent CLI.

- **Default**: prints a numbered list of matching sessions with timestamps, working directories, and highlighted match snippets.
- **`-r` / `--resume`**: automatically resumes the first (most recent) matching session with its agent.
- **`-p` / `--pick`**: prints the numbered list and prompts you to pick one session to resume (or view when combined with `--view`).
- **`-v` / `--view`**: renders a matching session as a formatted static HTML page and opens it in your default browser, scrolled to the bottom.

## Supported Agents

| Agent | Aliases | Local Session Store | Resume Command |
|---|---|---|---|
| `copilot` | `copilot-cli`, `gh-copilot` | `~/.copilot/session-store.db` + `~/.copilot/session-state/` | `copilot --resume=<id>` |
| `codex` | `codex-cli` | `~/.codex/state_*.sqlite`, `thread_history_*.sqlite`, `sessions/` | `codex resume <id>` |
| `pi` | `pi-agent` | `~/.pi/agent/sessions/*/*.jsonl` | `pi --session <path>` |
| `claude-code` | `claude`, `claudecode` | `~/.claude/projects/*/*.jsonl` | `claude --resume <id>` |
| `opencode` | — | `~/.local/share/opencode/opencode.db` | `opencode --session <id>` |
| `hermes` | `hermes-agent` | `~/.hermes/state.db` + `~/.hermes/sessions/*.jsonl` | `hermes --resume <id>` |
| `openclaw` | — | `~/.openclaw/agents/*/sessions/*.jsonl` | `openclaw resume <key>` |

## Installation

Using `uv`:

```bash
uv tool install .
# or run directly from the repository
uv run sessionsearch --help
```

## Usage

```bash
# List the 10 most recent sessions across all detected agents
sessionsearch

# Search across all detected agents (prints results by default)
sessionsearch "search term"

# Resume the first (most recent) matching session directly
sessionsearch -r "search term"

# Show matches and prompt to pick one by number
sessionsearch -p "search term"

# Open the most recent matching session in the default browser
sessionsearch --view "search term"

# Pick from recent sessions and view the chosen one in the browser
sessionsearch -p -v

# Generate the static HTML file and print its path without opening a browser
sessionsearch --view --dry-run "search term"

# Search only Copilot CLI sessions
sessionsearch -a copilot "search term"

# Search multiple specific agents
sessionsearch -a copilot,codex "search term"

# Filter to sessions from the current directory
sessionsearch --here "search term"

# List recent sessions with custom limit, or combine with -p / -r
sessionsearch -n 25
sessionsearch -p

# Preview the resume command without launching the agent
sessionsearch -r --dry-run "search term"

# Output matches as JSON
sessionsearch --json "search term"

# Show supported agents, binary availability, and session store paths
sessionsearch --agents
```

## Development

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src tests
uv run bandit -c pyproject.toml -r src
```
