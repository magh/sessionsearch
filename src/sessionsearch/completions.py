"""Generate standalone shell completions from the CLI and provider registry."""

from __future__ import annotations

import argparse
import shlex

from sessionsearch.providers import PROVIDER_CLASSES

SHELLS = ("bash", "zsh", "fish")


def completion_script(shell: str, parser: argparse.ArgumentParser) -> str:
    """Return a script that can be sourced without running a search on each tab."""
    options = [action for action in parser._actions if action.option_strings]
    agents = " ".join(
        name for provider in PROVIDER_CLASSES for name in (provider.name, *provider.aliases)
    )
    if shell == "bash":
        flags = " ".join(flag for action in options for flag in action.option_strings)
        return _bash(flags, agents)
    if shell == "zsh":
        return _zsh(options, agents)
    if shell == "fish":
        return _fish(options, agents)
    raise ValueError(f"Unsupported shell: {shell}")


def _bash(flags: str, agents: str) -> str:
    return f"""_sessionsearch() {{
    local cur=${{COMP_WORDS[COMP_CWORD]}} prev=${{COMP_WORDS[COMP_CWORD-1]}}
    local prefix='' word
    local -a choices=({flags})
    COMPREPLY=()
    [[ " ${{COMP_WORDS[*]:1:COMP_CWORD-1}} " == *" -- "* ]] && return 0
    if [[ $prev == = ]]; then prev=${{COMP_WORDS[COMP_CWORD-2]}}; fi
    case "$prev" in
        -a|--agent)
            choices=({agents})
            if [[ $cur == *,* ]]; then
                prefix=${{cur%,*}},
                cur=${{cur##*,}}
            fi ;;
        -w|--workdir)
            while IFS= read -r word; do COMPREPLY+=("$word"); done < <(compgen -d -- "$cur")
            return 0 ;;
        --completion) choices=({" ".join(SHELLS)}) ;;
        -l|--limit) return 0 ;;
    esac
    for word in "${{choices[@]}}"; do
        if [[ $word == "$cur"* ]]; then COMPREPLY+=("$prefix$word"); fi
    done
}}
complete -o filenames -F _sessionsearch sessionsearch ssearch
"""


def _zsh(options: list[argparse.Action], agents: str) -> str:
    values = {
        "agent": f":agent:_values -s , agent {agents}",
        "workdir": ":directory:_directories",
        "completion": f":shell:({' '.join(SHELLS)})",
        "limit": ":limit:",
        "resume": "::index:",
        "view": "::index:",
    }
    specs = []
    for action in options:
        value = values.get(action.dest, "")
        repeat = "*" if action.dest == "agent" else ""
        for flag in action.option_strings:
            suffix = ("=" if flag.startswith("--") else "+") if value else ""
            specs.append(shlex.quote(f"{repeat}{flag}{suffix}[{action.help}]{value}"))
    arguments = " \\\n        ".join(specs)
    return f"""_sessionsearch() {{
    _arguments -s \\
        {arguments}
}}
compdef _sessionsearch sessionsearch ssearch
"""


def _fish(options: list[argparse.Action], agents: str) -> str:
    agent_list = rf'__fish_complete_list , "string join \\n {agents}"'
    values = {
        # Fish adds the option prefix back for attached values such as --agent=pi,co.
        "agent": f""" -x -a '({agent_list} | string replace -r "^(--agent=|-a)" "")'""",
        "workdir": " -x -a '(__fish_complete_directories)'",
        "completion": f" -x -a '{' '.join(SHELLS)}'",
        "limit": " -x",
    }
    lines = ["complete -c sessionsearch -f"]
    for action in options:
        flags = " ".join(
            f"-l {flag[2:]}" if flag.startswith("--") else f"-s {flag[1:]}"
            for flag in action.option_strings
        )
        description = shlex.quote(action.help or "")
        value = values.get(action.dest, "")
        lines.append(f"complete -c sessionsearch {flags} -d {description}{value}")
    lines.append("complete -c ssearch -w sessionsearch")
    return "\n".join(lines) + "\n"
