"""Model provider registry and per-run provider pool construction."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ..config import DeskModels, profile_for
from .antigravity import VERIFIED_AGY_CLI_VERSION, AntigravityAuth, AntigravityProvider
from .base import Profile, Provider, ProviderPool
from .claude import ClaudeAuth, ClaudeProvider
from .codex import VERIFIED_CODEX_CLI_VERSION, CodexAuth, CodexProvider

PROVIDER_CAPABILITIES: dict[str, frozenset[Profile]] = {
    "claude": ClaudeProvider.capabilities,
    "codex": CodexProvider.capabilities,
    "antigravity": AntigravityProvider.capabilities,
}

PROVIDER_ORDER: tuple[str, ...] = ("claude", "codex", "antigravity")

VERIFIED_CLI_VERSIONS: dict[str, str] = {
    "codex": VERIFIED_CODEX_CLI_VERSION,
    "antigravity": VERIFIED_AGY_CLI_VERSION,
}


def version_matches(actual: str | None, expected: str) -> bool:
    """Exact version-token boundary match (rejects `None` and `1.5.180` against `1.5.18`)."""
    if not actual:
        return False
    return bool(re.search(rf"(?<![\d.]){re.escape(expected)}(?![\d.])", actual))


def cli_version_warnings(cli_versions: dict[str, str | None]) -> list[str]:
    """Return warning codes for active providers whose CLI version is missing or differs from the
    release whose `text_only` containment controls were audited."""
    warnings: list[str] = []
    for provider_name, expected in VERIFIED_CLI_VERSIONS.items():
        if provider_name in cli_versions and not version_matches(cli_versions[provider_name], expected):
            warnings.append(f"{provider_name}_version_unverified")
    return warnings


def build_provider_pool(
    models: DeskModels,
    *,
    notifier: Callable[[str, str], Any] | None = None,
    edition_id: str = "",
    claude_auth: ClaudeAuth | None = None,
    codex_auth: CodexAuth | None = None,
    antigravity_auth: AntigravityAuth | None = None,
) -> ProviderPool:
    """Create one Provider (with shared auth fallback state) per active provider for this run."""
    active = {models.editor.provider, models.writer.provider, models.checker.provider}
    providers: dict[str, Provider] = {}
    if "claude" in active:
        auth = claude_auth if claude_auth is not None else ClaudeAuth(notifier=notifier, edition_id=edition_id)
        providers["claude"] = ClaudeProvider(command=models.command_for("claude"), auth=auth)
    if "codex" in active:
        cmd = models.command_for("codex")
        auth = codex_auth if codex_auth is not None else CodexAuth(notifier=notifier, edition_id=edition_id, codex_command=cmd)
        auth.codex_command = cmd
        providers["codex"] = CodexProvider(command=cmd, auth=auth)
    if "antigravity" in active:
        auth = (
            antigravity_auth
            if antigravity_auth is not None
            else AntigravityAuth(notifier=notifier, edition_id=edition_id)
        )
        providers["antigravity"] = AntigravityProvider(
            command=models.command_for("antigravity"), auth=auth
        )
    return ProviderPool(providers=providers)


def active_models_by_provider(models: DeskModels) -> dict[str, list[tuple[str | None, str | None]]]:
    """Distinct `(model, effort)` pairs each active provider will be asked for, in role order.

    Providers not assigned to any role are omitted and not probed. `None` is preserved so preflight
    probes the actual CLI default when no model is explicitly configured."""
    by_provider: dict[str, list[tuple[str | None, str | None]]] = {}
    for role in (models.editor, models.writer, models.checker):
        pair = (role.model, role.effort)
        entries = by_provider.setdefault(role.provider, [])
        if pair not in entries:
            entries.append(pair)
    return by_provider


def text_only_providers(models: DeskModels) -> set[str]:
    """Providers running at least one `text_only` role (candidates for the containment canary)."""
    return {
        models.role(role_name).provider
        for role_name in ("editor", "writer", "checker")
        if profile_for(role_name, models.role(role_name).provider, PROVIDER_CAPABILITIES) == "text_only"
    }
