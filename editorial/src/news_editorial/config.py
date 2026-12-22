"""Operational desk configuration: loading, local overlay, and validated provider/role selection."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from .paths import EDITORIAL, REPO, VAR

DESK_CONFIG = EDITORIAL / "config" / "desk.yaml"
DESK_LOCAL_CONFIG = VAR / "desk.local.yaml"
# Role blocks replace whole on overlay so overriding `writer: {provider: codex}` in desk.local.yaml
# never inherits a stale Claude model or effort from config/desk.yaml.
ROLE_KEYS = frozenset({"editor", "writer", "checker"})
DEFAULT_COMMANDS: dict[str, str] = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
EFFORT_RE = re.compile(r"^[a-z0-9_-]+$")
LEGACY_CONFIG_KEYS: dict[str, str] = {
    "editor_model": "editor.model",
    "writer_model": "writer.model",
    "checker_model": "checker.model",
    "editor_command": "providers.claude.command",
    "codex_command": "providers.codex.command",
}


class ConfigError(Exception):
    """Invalid desk configuration (unknown provider, unsupported role assignment, malformed block)."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_type = "invalid_config"
        self.details = details or {}


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str
    default_model: str | None = None
    default_effort: str | None = None

    @field_validator("default_effort")
    @classmethod
    def _validate_default_effort(cls, value: str | None) -> str | None:
        if value is not None and not EFFORT_RE.fullmatch(value):
            raise ValueError(f"default_effort {value!r} must match ^[a-z0-9_-]+$")
        return value


class RoleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    model: str | None = None
    # Validated to safe token characters before pass-through to CLI/TOML flags.
    effort: str | None = None

    @field_validator("effort")
    @classmethod
    def _validate_effort(cls, value: str | None) -> str | None:
        if value is not None and not EFFORT_RE.fullmatch(value):
            raise ValueError(f"effort {value!r} must match ^[a-z0-9_-]+$")
        return value


class DeskModels(BaseModel):
    model_config = ConfigDict(extra="forbid")
    providers: dict[str, ProviderConfig]
    editor: RoleConfig
    writer: RoleConfig
    checker: RoleConfig

    def command_for(self, provider: str) -> str:
        if provider in self.providers:
            return self.providers[provider].command
        return DEFAULT_COMMANDS.get(provider, provider)

    def defaults_for(self, provider: str) -> tuple[str | None, str | None]:
        cfg = self.providers.get(provider)
        if cfg is None:
            return None, None
        return cfg.default_model, cfg.default_effort

    @property
    def same_provider_check(self) -> bool:
        return self.writer.provider == self.checker.provider

    def role(self, name: str) -> RoleConfig:
        if name == "editor":
            return self.editor
        if name == "writer":
            return self.writer
        if name == "checker":
            return self.checker
        raise ConfigError(f"unknown role: {name}")

    def with_overrides(
        self,
        *,
        writer_provider: str | None = None,
        writer_model: str | None = None,
        checker_provider: str | None = None,
        checker_model: str | None = None,
        supported_providers: dict[str, frozenset[str]] | None = None,
    ) -> DeskModels:
        """Apply CLI overrides. Switching a role's provider replaces its old model and effort with
        the target provider's configured defaults (unless a new model is supplied), so a Claude
        model is never sent to Codex (or vice versa)."""

        def apply(role: RoleConfig, new_provider: str | None, new_model: str | None) -> RoleConfig:
            provider = new_provider or role.provider
            if new_provider and new_provider != role.provider:
                default_model, default_effort = self.defaults_for(provider)
                model = new_model if new_model is not None else default_model
                effort = default_effort
            else:
                model = new_model if new_model is not None else role.model
                effort = role.effort
            return RoleConfig(provider=provider, model=model, effort=effort)

        updated = DeskModels(
            providers=dict(self.providers),
            editor=self.editor,
            writer=apply(self.writer, writer_provider, writer_model),
            checker=apply(self.checker, checker_provider, checker_model),
        )
        _validate_capabilities(updated, supported_providers)
        return updated


def publish_root_of(config: dict[str, Any], override: str | None = None) -> Path:
    """Block 3's publish root: the one asked for, else the configured one. Relative paths are the repository's."""
    root = Path(override or config["publish_root"])
    return root if root.is_absolute() else REPO / root


def is_live_root(publish_root: Path, config: dict[str, Any]) -> bool:
    """Only the configured publish root is the site. A run against any other is a trial."""
    return publish_root.resolve() == publish_root_of(config).resolve()


def load_desk_config(path: Path = DESK_CONFIG, local: Path = DESK_LOCAL_CONFIG) -> dict[str, Any]:
    """config/desk.yaml, with var/desk.local.yaml laid over it. The committed file holds the shape
    and the defaults; the local file, which git ignores, holds this deployment's names and overrides.

    `delivery` and `notify` merge one level deep, `providers.<name>` merges per provider, and role
    blocks (`editor`, `writer`, `checker`) replace whole so switching a role's provider in the local
    file never inherits the base file's model."""
    with path.open(encoding="utf8") as handle:
        config: dict[str, Any] = yaml.safe_load(handle) or {}
    if local.is_file():
        with local.open(encoding="utf8") as handle:
            overlay = yaml.safe_load(handle) or {}
        for key, value in overlay.items():
            if key in ROLE_KEYS:
                config[key] = value
            elif key == "providers" and isinstance(value, dict) and isinstance(config.get("providers"), dict):
                merged = dict(config["providers"])
                for prov, prov_cfg in value.items():
                    if isinstance(prov_cfg, dict) and isinstance(merged.get(prov), dict):
                        merged[prov] = {**merged[prov], **prov_cfg}
                    else:
                        merged[prov] = prov_cfg
                config["providers"] = merged
            elif isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key] = {**config[key], **value}
            else:
                config[key] = value
    return config


def profile_for(
    role_name: str,
    provider: str,
    supported_providers: dict[str, frozenset[str]] | None = None,
) -> str:
    """Single source of truth mapping `(role, provider)` to its execution profile (`desk`,
    `read_dir`, or `text_only`), failing fast if the provider is unknown or lacks the required
    capability."""
    if supported_providers is None:
        from .providers import PROVIDER_CAPABILITIES

        supported_providers = PROVIDER_CAPABILITIES
    if provider not in supported_providers:
        raise ConfigError(
            f"{role_name}.provider {provider!r} is not supported; choose from {', '.join(sorted(supported_providers))}",
            {"role": role_name, "provider": provider, "supported": sorted(supported_providers)},
        )
    caps = supported_providers[provider]
    if role_name == "editor":
        preferred: tuple[str, ...] = ("desk",)
    elif role_name == "writer":
        preferred = ("read_dir", "text_only")
    elif role_name == "checker":
        preferred = ("text_only",)
    else:
        raise ConfigError(f"unknown role: {role_name}")

    for profile in preferred:
        if profile in caps:
            return profile
    needed = frozenset(preferred)
    allowed = sorted(p for p, c in supported_providers.items() if c & needed)
    raise ConfigError(
        f"{role_name} cannot run on provider {provider!r} (allowed for {role_name}: {', '.join(allowed)})",
        {"role": role_name, "provider": provider, "allowed": allowed},
    )


def _validate_capabilities(
    models: DeskModels,
    supported_providers: dict[str, frozenset[str]] | None,
) -> None:
    for role_name in ("editor", "writer", "checker"):
        profile_for(role_name, models.role(role_name).provider, supported_providers)


def parse_desk_models(
    config: dict[str, Any],
    *,
    supported_providers: dict[str, frozenset[str]] | None = None,
) -> DeskModels:
    """Validate and resolve provider binaries and role assignments from a loaded desk config dict."""
    legacy_found = {k: LEGACY_CONFIG_KEYS[k] for k in LEGACY_CONFIG_KEYS if k in config}
    if legacy_found:
        hints = ", ".join(f"{old} -> {new}" for old, new in sorted(legacy_found.items()))
        raise ConfigError(
            f"legacy desk config key(s) are no longer supported ({hints}); update config/desk.yaml or var/desk.local.yaml",
            {"legacy_keys": legacy_found},
        )

    raw_providers = config.get("providers")
    if raw_providers is None:
        raw_providers = {}
    if not isinstance(raw_providers, dict):
        raise ConfigError("providers must be a mapping")
    providers: dict[str, Any] = {
        name: {"command": default_cmd} for name, default_cmd in DEFAULT_COMMANDS.items()
    }
    for name, entry in raw_providers.items():
        if isinstance(entry, dict):
            providers[name] = {**providers.get(name, {}), **entry}
        else:
            providers[name] = entry

    defaults = {
        "editor": {"provider": "claude"},
        "writer": {"provider": "claude"},
        "checker": {"provider": "codex"},
    }
    payload: dict[str, Any] = {"providers": providers}
    for role_name, default_role in defaults.items():
        if role_name in config:
            if config[role_name] is None:
                raise ConfigError(
                    f"{role_name} cannot be null; omit it to inherit the default or provide a mapping with `provider`",
                    {"role": role_name},
                )
            raw_role = config[role_name]
        else:
            raw_role = default_role
        if isinstance(raw_role, dict):
            role_dict = dict(raw_role)
            prov_entry = providers.get(role_dict.get("provider"))
            if isinstance(prov_entry, dict):
                if "model" not in role_dict and prov_entry.get("default_model") is not None:
                    role_dict["model"] = prov_entry["default_model"]
                if "effort" not in role_dict and prov_entry.get("default_effort") is not None:
                    role_dict["effort"] = prov_entry["default_effort"]
            payload[role_name] = role_dict
        else:
            payload[role_name] = raw_role

    try:
        models = DeskModels.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError(f"invalid desk model configuration: {exc.errors()[0]['msg']}", {"errors": exc.errors()}) from exc

    _validate_capabilities(models, supported_providers)
    return models
