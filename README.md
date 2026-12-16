# sessionsearch

Search local AI coding agent sessions for a string and resume the matching conversation directly with the right agent CLI.

- **Default**: prints a numbered list of matching sessions with timestamps, working directories, and highlighted match snippets.
- **`-r [N]` / `--resume [N]`**: resumes session `#N` with its agent (defaults to `1`, the most recent match).
- **`-v [N]` / `--view [N]`**: renders session `#N` as a formatted static HTML page and opens it in your default browser, scrolled to the bottom (defaults to `1`).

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

## Agent skill and shell completions

`sessionsearch --skill` prints a standalone `SKILL.md`. Save it in your agent's
skills directory, for example:

```sh
mkdir -p ~/.agents/skills/sessionsearch
sessionsearch --skill > ~/.agents/skills/sessionsearch/SKILL.md
```

To enable tab completion for both `sessionsearch` and `ssearch`, run the line
for your shell or add it to the indicated startup file:

```sh
# Bash (~/.bashrc)
source <(sessionsearch --completion bash)

# Zsh (~/.zshrc, after compinit)
source <(sessionsearch --completion zsh)

# Fish (~/.config/fish/config.fish)
sessionsearch --completion fish | source
```

Completions suggest flags, agent names and aliases, working directories, and
shell names. Neither output mode reads session history.

## Usage

```bash
# List the 10 most recent sessions across all detected agents
sessionsearch

# Search across all detected agents (prints results by default)
sessionsearch "search term"

# Resume the top (most recent) matching session directly
sessionsearch -r "search term"

# Resume the 3rd matching session (or 3rd most recent when no query is given)
sessionsearch -r 3 "search term"
sessionsearch -r 3

# Open the top matching session in the default browser
sessionsearch -v "search term"

# View the 2nd most recent session in the browser
sessionsearch -v 2

# Generate the static HTML file and print its path without opening a browser
sessionsearch -v -d "search term"

# Search only Copilot CLI sessions
sessionsearch -a copilot "search term"

# Search multiple specific agents
sessionsearch -a copilot,codex "search term"

# Filter to sessions from the current directory (or any directory)
sessionsearch -w . "search term"
sessionsearch -w ~/dev/myrepo "search term"

# List recent sessions with a custom limit
sessionsearch -l 25

# Preview the resume command without launching the agent
sessionsearch -r -d "search term"

# Output matches as JSON
sessionsearch -j "search term"

# Show supported agents, binary availability, and session store paths
sessionsearch -s
```

## Development

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src tests
uv run bandit -c pyproject.toml -r src
```
