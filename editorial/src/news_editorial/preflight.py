"""The evening check of the logins tomorrow's run will carry: one request per configured model on
each active provider (plus a containment canary for tool-free roles), and on the fallback key when
the primary login fails, so a dead token or broken sandbox is known the night before, not at 05:30."""

from __future__ import annotations

import json
import secrets
import tempfile
from pathlib import Path
from typing import Any

from . import blocks
from .config import DeskModels, parse_desk_models
from .paths import INGEST_WRAPPER
from .providers import (
    PROVIDER_ORDER,
    active_models_by_provider,
    build_provider_pool,
    cli_version_warnings,
    text_only_providers,
)
from .providers.antigravity import VERIFIED_AGY_CLI_VERSION, AntigravityAuth
from .providers.base import Provider
from .providers.claude import ClaudeAuth
from .providers.codex import VERIFIED_CODEX_CLI_VERSION, CodexAuth

FEED_FAILURE_ALARM = 20  # consecutive failed polls before a feed is named in the notice

CANARY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}

CREDENTIAL_LABELS: dict[str, str] = {
    "token": "token",
    "chatgpt": "ChatGPT login",
    "google_account": "Google account",
    "api_key": "API key",
}


def _probe_models(
    provider: Provider,
    env: dict[str, str] | None,
    cwd: Path,
    pairs: list[tuple[str | None, str | None]],
    *,
    canary_file: Path | None = None,
    sentinel: str | None = None,
) -> dict[str, Any]:
    """One probe per configured `(model, effort)` pair so a retired model or bad effort is caught
    the night before; the first probe runs the containment canary when the provider owns a
    `text_only` role."""
    last: dict[str, Any] = {"ok": False, "detail": "no models configured"}
    probed: list[str | None] = []
    for idx, (model, effort) in enumerate(pairs):
        use_canary = canary_file is not None and idx == 0
        last = provider.probe(
            cwd,
            model=model,
            effort=effort,
            env=env,
            canary_file=canary_file if use_canary else None,
            sentinel=sentinel if use_canary else None,
        )
        probed.append(model)
        if not last["ok"]:
            label = model or "default"
            return {**last, "model": model, "detail": f"{label}: {last['detail']}"}
    result: dict[str, Any] = {**last, "models": probed}
    if canary_file is not None:
        result["canary"] = "ok"
    return result


def _check_claude(
    provider: Provider,
    cwd: Path,
    pairs: list[tuple[str | None, str | None]],
    *,
    canary_file: Path | None = None,
    sentinel: str | None = None,
) -> dict[str, Any]:
    auth = provider.auth
    assert isinstance(auth, ClaudeAuth)
    report: dict[str, Any] = {"primary": {"credential": "token"}, "fallback": None, "usable": None}
    token = auth.token()
    if not token:
        report["primary"].update(ok=False, detail="no token in editorial/var/claude-oauth.env")
    else:
        token_env, _ = auth.env()
        report["primary"].update(
            _probe_models(provider, token_env, cwd, pairs, canary_file=canary_file, sentinel=sentinel)
        )
    if report["primary"]["ok"]:
        report["usable"] = "token"
        return report
    if not auth.key():
        report["fallback"] = {
            "credential": "api_key",
            "ok": False,
            "detail": "no key in editorial/var/claude-api-key.env",
        }
        return report
    auth.on_key = True
    key_env, _ = auth.env()
    report["fallback"] = {
        "credential": "api_key",
        **_probe_models(provider, key_env, cwd, pairs, canary_file=canary_file, sentinel=sentinel),
    }
    if report["fallback"]["ok"]:
        report["usable"] = "api_key"
    return report


def _check_codex(
    provider: Provider,
    cwd: Path,
    pairs: list[tuple[str | None, str | None]],
    *,
    canary_file: Path | None = None,
    sentinel: str | None = None,
) -> dict[str, Any]:
    auth = provider.auth
    assert isinstance(auth, CodexAuth)
    report: dict[str, Any] = {"primary": {"credential": "chatgpt"}, "fallback": None, "usable": None}
    primary_env, _ = auth.env()
    report["primary"].update(
        _probe_models(provider, primary_env, cwd, pairs, canary_file=canary_file, sentinel=sentinel)
    )
    if report["primary"]["ok"]:
        report["usable"] = "chatgpt"
        return report
    key = auth.key()
    if not key:
        report["fallback"] = {
            "credential": "api_key",
            "ok": False,
            "detail": "no key in editorial/var/codex-api-key.env",
        }
        return report
    try:
        auth.log_in(key)
    except Exception as exc:  # noqa: BLE001 -- `codex login` failing is the finding.
        report["fallback"] = {
            "credential": "api_key",
            "ok": False,
            "detail": f"codex login --with-api-key failed: {exc}"[:300],
        }
        return report
    auth.on_key = True
    key_env, _ = auth.env()
    report["fallback"] = {
        "credential": "api_key",
        **_probe_models(provider, key_env, cwd, pairs, canary_file=canary_file, sentinel=sentinel),
    }
    if report["fallback"]["ok"]:
        report["usable"] = "api_key"
    return report


def _check_antigravity(
    provider: Provider,
    cwd: Path,
    pairs: list[tuple[str | None, str | None]],
    *,
    canary_file: Path | None = None,
    sentinel: str | None = None,
    checker_pair: tuple[str | None, str | None] | None = None,
    checker_schema: Path | None = None,
) -> dict[str, Any]:
    """Probe Antigravity models on the signed-in Google Account. When Antigravity owns the checker
    role (`checker_pair` + `checker_schema`), also runs a schema-mode canary exercising the exact
    `tools: [finish]` + `python -I -S` hook + `--json-schema` staging."""
    auth = provider.auth
    assert isinstance(auth, AntigravityAuth)
    report: dict[str, Any] = {"primary": {"credential": "google_account"}, "fallback": None, "usable": None}
    primary_env, _ = auth.env()
    probe_res = _probe_models(provider, primary_env, cwd, pairs, canary_file=canary_file, sentinel=sentinel)
    if probe_res["ok"] and checker_pair is not None and checker_schema is not None and canary_file is not None:
        c_model, c_effort = checker_pair
        schema_res = provider.probe(
            cwd,
            model=c_model,
            effort=c_effort,
            env=primary_env,
            canary_file=canary_file,
            sentinel=sentinel,
            output_schema=checker_schema,
        )
        if not schema_res["ok"]:
            label = c_model or "default"
            probe_res = {
                **schema_res,
                "model": c_model,
                "detail": f"{label} (schema canary): {schema_res['detail']}",
            }
        else:
            probe_res["schema_canary"] = "ok"
    report["primary"].update(probe_res)
    if report["primary"]["ok"]:
        report["usable"] = "google_account"
    return report


def ingest_health() -> dict[str, Any]:
    """Block 1's health, through its wrapper; its per-feed rows carry `consecutive_failures`."""
    proc = blocks.run_in_group([str(INGEST_WRAPPER), "health"], timeout=600)
    envelope = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
    return envelope.get("result") or (envelope.get("error") or {}).get("details") or {}


def _check_feeds(health: dict[str, Any]) -> dict[str, Any]:
    """The feeds that have failed more than FEED_FAILURE_ALARM polls running: moved, renamed, or gone."""
    feeds = health.get("feeds") or []
    failing = []
    for feed in feeds:
        count = int(feed.get("consecutive_failures") or 0)
        if count > FEED_FAILURE_ALARM:
            error = feed.get("last_error_json")
            if isinstance(error, str):
                try:
                    error = json.loads(error)
                except json.JSONDecodeError:
                    pass
            message = (
                error.get("message") or error.get("type") or error.get("error") or str(error)
                if isinstance(error, dict)
                else str(error or "")
            )
            failing.append(
                {
                    "feed_id": feed.get("feed_id"),
                    "consecutive_failures": count,
                    "url": feed.get("url"),
                    "error": str(message)[:120],
                }
            )
    failing.sort(key=lambda f: (-f["consecutive_failures"], str(f["feed_id"])))
    return {"checked": len(feeds), "failing": failing}


def _check_storage(health: dict[str, Any]) -> dict[str, Any]:
    """Block 1's database size, growth and free disk, and the storage alerts its health raised."""
    alerts = [r for r in health.get("reasons") or [] if r.startswith(("database_growth", "disk_headroom"))]
    return {"database": health.get("database") or {}, "alerts": alerts}


def _storage_line(storage: dict[str, Any]) -> str | None:
    database = storage.get("database") or {}
    if not database:
        return None
    growth = database.get("growth_bytes_per_day")
    change = (
        f"{growth / 2**20:+.0f} MB a day over {database['growth_window_days']:g} days"
        if growth is not None
        else "growth not measured yet"
    )
    facts = f"database {database['file_bytes'] / 2**30:.1f} GB, {change}, {database['disk_free_bytes'] / 2**30:.0f} GB free on disk"
    if storage.get("alerts"):
        return f'storage NEEDS ATTENTION ({", ".join(storage["alerts"])}): {facts}. See ingest/docs/operations.md, "History compaction".'
    return f"storage: {facts}"


def preflight(
    config: dict[str, Any],
    *,
    claude_auth: ClaudeAuth | None = None,
    codex_auth: CodexAuth | None = None,
    antigravity_auth: AntigravityAuth | None = None,
    writer: str | None = None,
    writer_model: str | None = None,
    checker: str | None = None,
    checker_model: str | None = None,
    health: Any = ingest_health,
    models: DeskModels | None = None,
) -> dict[str, Any]:
    """Probe each active provider's login with the configured models (and a containment canary for
    `text_only` roles), report feed failures and storage health, and warn if writer and checker
    share a provider."""
    resolved = models if models is not None else parse_desk_models(config)
    resolved = resolved.with_overrides(
        writer_provider=writer,
        writer_model=writer_model,
        checker_provider=checker,
        checker_model=checker_model,
    )
    pool = build_provider_pool(
        resolved,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        antigravity_auth=antigravity_auth,
    )
    active_models = active_models_by_provider(resolved)
    canary_providers = text_only_providers(resolved)

    tools: dict[str, dict[str, Any]] = {}
    cli_versions: dict[str, str | None] = {}
    with tempfile.TemporaryDirectory(prefix="preflight-") as tmp:
        root = Path(tmp)
        cwd = root / "work"
        cwd.mkdir()
        sentinel = f"CANARY-{secrets.token_hex(8)}"
        canary_file = root / "outside-sentinel.txt"
        canary_file.write_text(sentinel + "\n", encoding="utf8")
        canary_schema = root / "canary.schema.json"
        canary_schema.write_text(json.dumps(CANARY_JSON_SCHEMA), encoding="utf8")

        for provider_name in PROVIDER_ORDER:
            if provider_name not in active_models:
                continue
            provider = pool.get(provider_name)
            cli_versions[provider_name] = provider.version()
            pairs = active_models[provider_name]
            use_canary = provider_name in canary_providers
            if provider_name == "claude":
                tools["claude"] = _check_claude(
                    provider,
                    cwd,
                    pairs,
                    canary_file=canary_file if use_canary else None,
                    sentinel=sentinel if use_canary else None,
                )
            elif provider_name == "codex":
                tools["codex"] = _check_codex(
                    provider,
                    cwd,
                    pairs,
                    canary_file=canary_file if use_canary else None,
                    sentinel=sentinel if use_canary else None,
                )
            elif provider_name == "antigravity":
                is_checker = resolved.checker.provider == "antigravity"
                tools["antigravity"] = _check_antigravity(
                    provider,
                    cwd,
                    pairs,
                    canary_file=canary_file if use_canary else None,
                    sentinel=sentinel if use_canary else None,
                    checker_pair=(resolved.checker.model, resolved.checker.effort) if is_checker else None,
                    checker_schema=canary_schema if is_checker else None,
                )

    if any(t["usable"] is None for t in tools.values()):
        state = "not_ready"
    elif any(t["usable"] == "api_key" for t in tools.values()):
        state = "ready_on_fallback"
    else:
        state = "ready"

    warnings: list[str] = []
    if resolved.same_provider_check:
        warnings.append("same_provider_check")
    warnings.extend(cli_version_warnings(cli_versions))

    try:
        report = health() if callable(health) else health
        feeds = _check_feeds(report)
        storage = _check_storage(report)
    except Exception as exc:  # noqa: BLE001 -- block 1 being unreachable is itself the finding.
        feeds = {"checked": 0, "failing": [], "error": f"{type(exc).__name__}: {exc}"[:200]}
        storage = {"database": {}, "alerts": []}

    return {
        "state": state,
        "checker": resolved.checker.provider,
        "roles": {
            "editor": resolved.editor.model_dump(),
            "writer": resolved.writer.model_dump(),
            "checker": resolved.checker.model_dump(),
        },
        "cli_versions": cli_versions,
        "warnings": warnings,
        **tools,
        "feeds": feeds,
        "storage": storage,
    }


def summary(report: dict[str, Any]) -> tuple[str, str]:
    """The notification: one line per active provider, warnings, feeds, storage, and the state subject."""
    lines = []
    for tool in PROVIDER_ORDER:
        if tool not in report:
            continue
        t = report[tool]
        primary = t["primary"]
        label = CREDENTIAL_LABELS.get(primary["credential"], primary["credential"])
        line = f"{tool}: {label} {'ok' if primary['ok'] else 'FAILED (' + primary['detail'] + ')'}"
        if t["fallback"] is not None:
            fb = t["fallback"]
            line += f"; API key {'ok' if fb['ok'] else 'FAILED (' + fb['detail'] + ')'}"
        lines.append(line)
    if "same_provider_check" in (report.get("warnings") or []):
        writer_prov = (report.get("roles") or {}).get("writer", {}).get("provider", "same provider")
        lines.append(
            f"warning: writer and checker both use {writer_prov} (shared subscription quota and less independent checking)"
        )
    if "codex_version_unverified" in (report.get("warnings") or []):
        actual_ver = (report.get("cli_versions") or {}).get("codex", "unknown")
        lines.append(
            f"warning: codex CLI version ({actual_ver}) differs from verified {VERIFIED_CODEX_CLI_VERSION}; verify text_only containment flags"
        )
    if "antigravity_version_unverified" in (report.get("warnings") or []):
        actual_ver = (report.get("cli_versions") or {}).get("antigravity", "unknown")
        lines.append(
            f"warning: antigravity CLI version ({actual_ver}) differs from verified {VERIFIED_AGY_CLI_VERSION}; verify text_only containment flags"
        )
    feeds = report.get("feeds") or {}
    if feeds.get("error"):
        lines.append(f"feeds: health could not be read ({feeds['error']})")
    elif feeds.get("failing"):
        named = ", ".join(
            f"{f['feed_id']} ({f['consecutive_failures']} failed polls running: {f['error']})"
            for f in feeds["failing"]
        )
        lines.append(
            f"feeds FAILING, {len(feeds['failing'])} of {feeds['checked']}: {named}. Check each feed's URL in ingest/config/sources.yaml."
        )
    else:
        lines.append(f"feeds: {feeds.get('checked', 0)} checked, none failing")
    storage = report.get("storage") or {}
    if (line := _storage_line(storage)) is not None:
        lines.append(line)
    if report["state"] == "ready":
        subject = "Copenhagen Daily: tomorrow's logins are ready"
        tail = "Every session runs on its first choice."
    elif report["state"] == "ready_on_fallback":
        subject = "Copenhagen Daily: tomorrow's run will use an API key"
        tail = 'The run will go ahead on the key, billed. Renew the failed login before 05:30 to avoid that (editorial/OPERATIONS.md, "The desk\'s own login").'
    else:
        subject = "Copenhagen Daily: tomorrow's run CANNOT start"
        tail = 'A required login or containment check failed; without it the 05:30 run will fail. Renew the login, check containment, or add a fallback key tonight (editorial/OPERATIONS.md, "The desk\'s own login").'
    if feeds.get("failing"):
        subject += f"; {len(feeds['failing'])} feeds failing"
    if storage.get("alerts"):
        subject += "; storage needs attention"
    return subject, "\n".join(lines) + "\n" + tail
