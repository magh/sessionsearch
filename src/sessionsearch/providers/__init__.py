"""Provider registry for supported coding agents and bots."""

from __future__ import annotations

from collections.abc import Iterable

from sessionsearch.providers.base import SessionProvider
from sessionsearch.providers.claude_code import ClaudeCodeProvider
from sessionsearch.providers.codex import CodexProvider
from sessionsearch.providers.copilot import CopilotProvider
from sessionsearch.providers.hermes import HermesProvider
from sessionsearch.providers.openclaw import OpenClawProvider
from sessionsearch.providers.opencode import OpenCodeProvider
from sessionsearch.providers.pi import PiProvider

PROVIDER_CLASSES: tuple[type[SessionProvider], ...] = (
    CopilotProvider,
    CodexProvider,
    PiProvider,
    ClaudeCodeProvider,
    OpenCodeProvider,
    HermesProvider,
    OpenClawProvider,
)


def default_providers() -> list[SessionProvider]:
    """Instantiate all built-in agent providers in priority order."""
    return [cls() for cls in PROVIDER_CLASSES]


def resolve_providers(
    requested: Iterable[str] | None,
    available: list[SessionProvider] | None = None,
) -> list[SessionProvider]:
    """Resolve user-specified agent names/aliases into provider instances.

    Raises ValueError if any requested agent name is unrecognized.
    """
    providers = available if available is not None else default_providers()
    if not requested:
        return providers

    lookup: dict[str, SessionProvider] = {}
    for provider in providers:
        lookup[provider.name.lower()] = provider
        for alias in provider.aliases:
            lookup[alias.lower()] = provider

    selected: list[SessionProvider] = []
    seen: set[str] = set()
    unknown: list[str] = []

    for raw in requested:
        for token in raw.split(","):
            key = token.strip().lower()
            if not key:
                continue
            found = lookup.get(key)
            if found is None:
                unknown.append(token.strip())
            elif found.name not in seen:
                seen.add(found.name)
                selected.append(found)

    if unknown:
        valid = ", ".join(p.name for p in providers)
        bad = ", ".join(unknown)
        raise ValueError(f"Unknown agent(s): {bad}. Supported agents: {valid}")

    return selected


__all__ = [
    "PROVIDER_CLASSES",
    "ClaudeCodeProvider",
    "CodexProvider",
    "CopilotProvider",
    "HermesProvider",
    "OpenClawProvider",
    "OpenCodeProvider",
    "PiProvider",
    "SessionProvider",
    "default_providers",
    "resolve_providers",
]
