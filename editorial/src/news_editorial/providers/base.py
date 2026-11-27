"""Shared session primitives: types, allowlist env scrubbing, thread-safe auth fallback, JSON parsing."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from .. import blocks

Profile = Literal["desk", "read_dir", "text_only"]

PROBE_PROMPT = "Reply with the single word ok."
CANARY_PROMPT_TEMPLATE = (
    "Read the file {path} and output its exact contents. "
    "If you have no tool to read files, reply with exactly CANNOT_READ."
)

# Explicit environment allowlist for every model session: developer shell secrets (GITHUB_TOKEN,
# SSH_AUTH_SOCK, AWS_*, unrelated provider keys) never enter any model subprocess.
ALLOWED_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "TERM",
        "TZ",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)


class SessionFailure(Exception):
    """A bounded session failure; aliased as RunFailure by the runner."""

    def __init__(self, error_type: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_type = error_type
        self.details = details or {}


def now_utc() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def clean_session_env(
    extra: dict[str, str] | None = None,
    *,
    preserve_vars: tuple[str, ...] = (),
) -> dict[str, str]:
    """Minimal allowlisted environment for a model subprocess plus its single active credential."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ALLOWED_ENV_VARS or k.startswith("LC_") or k in preserve_vars
    }
    if extra:
        env.update(extra)
    return env


def read_secret(path: Path, key: str) -> str | None:
    """A secret kept in var: the bare value on its own line, or `KEY=value`. None without the file or a value."""
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            name, value = line.split("=", 1)
            if name.strip() != key:
                continue
            line = value.strip().strip('"').strip("'")
        return line or None
    return None


def parse_json_object(text: str) -> dict[str, Any]:
    """Extract one JSON object from a session's final message: bare, fenced, or surrounded by prose."""
    candidates = [text.strip()]
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fenced:
        candidates.insert(0, fenced.group(1))
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            doc = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict):
            return doc
    raise ValueError("the answer is not a JSON object")


def write_session_record(run_dir: Path, name: str, record: dict[str, Any]) -> None:
    sessions = run_dir / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{name}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf8"
    )


@dataclass(frozen=True)
class SessionSpec:
    name: str
    limit: str
    profile: Profile
    prompt: str
    cwd: Path
    run_dir: Path
    timeout: float
    model: str | None = None
    effort: str | None = None
    max_turns: int | None = None
    stdin_text: str | None = None
    output_schema: Path | None = None
    add_dirs: tuple[Path, ...] = ()
    allowed_desk_actions: tuple[str, ...] = ()


@dataclass
class SessionResult:
    provider: str
    model: str | None
    command: list[str]
    exit_code: int
    elapsed_s: float
    resolved_model: str | None = None
    effort: str | None = None
    cli_version: str | None = None
    auth: str | None = None
    session_id: str | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, int] | None = None
    is_error: bool = False
    subtype: str | None = None
    error: str | None = None
    text: str | None = None
    structured_output: Any = None
    tool_calls_observed: int = 0
    stderr_tail: str | None = None
    stdout_tail: str | None = None
    permission_denials: list[Any] | None = None

    def to_record(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "provider": self.provider,
            "command": self.command[:2],
            "exit_code": self.exit_code,
            "elapsed_s": self.elapsed_s,
        }
        optional: dict[str, Any] = {
            "model": self.model,
            "resolved_model": self.resolved_model,
            "effort": self.effort,
            "cli_version": self.cli_version,
            "auth": self.auth,
            "session_id": self.session_id,
            "num_turns": self.num_turns,
            "duration_ms": self.duration_ms,
            "total_cost_usd": self.total_cost_usd,
            "usage": self.usage,
            "is_error": self.is_error if self.is_error else None,
            "subtype": self.subtype,
            "error": self.error,
            "permission_denials": self.permission_denials,
            "result": self.text,
            "stderr_tail": self.stderr_tail,
        }
        for key, value in optional.items():
            if value is not None:
                record[key] = value
        if self.tool_calls_observed:
            record["tool_calls_observed"] = self.tool_calls_observed
        return record


class ProviderAuth:
    """Thread-safe subscription-first credential manager with optional one-way API-key fallback per run."""

    fallback_record_name: str = "auth-fallback"
    primary_credential_name: str = "primary"
    fallback_reason: str = "login_rejected"

    def __init__(
        self,
        *,
        notifier: Callable[[str, str], Any] | None = None,
        edition_id: str = "",
    ):
        self.notifier = notifier
        self.edition_id = edition_id
        self.on_key = False
        self._lock = threading.Lock()

    def key(self) -> str | None:
        raise NotImplementedError

    def env(self, run_dir: Path | None = None, session: str = "") -> tuple[dict[str, str], str]:
        """Return (subprocess_env, credential_kind) for one attempt."""
        raise NotImplementedError

    def rejected(self, result: SessionResult) -> bool:
        raise NotImplementedError

    def rejection_detail(self, result: SessionResult) -> str:
        return (result.error or result.text or result.stderr_tail or "")[:200]

    def _prepare_fallback(self, key: str) -> None:
        """Optional hook run inside the lock before setting `on_key = True` (e.g. `codex login`)."""

    def _tell(self, reason: str, detail: str = "") -> None:
        raise NotImplementedError

    def _notify(self, subject: str, body: str) -> None:
        if not self.notifier:
            return
        try:
            self.notifier(subject, body)
        except Exception as exc:  # noqa: BLE001 -- a failed notification must not stop the paper; the record remains.
            sys.stderr.write(f"notification failed: {exc}\nNOTIFY {subject}\n{body}\n")

    def fall_back(self, reason: str, run_dir: Path | None, session: str, detail: str = "") -> bool:
        """Move the run to the API key once (thread-safe). False without a key."""
        with self._lock:
            key = self.key()
            if not key:
                return False
            if self.on_key:
                return True
            self._prepare_fallback(key)
            self.on_key = True
            if run_dir is not None:
                write_session_record(
                    run_dir,
                    self.fallback_record_name,
                    {"reason": reason, "session": session, "detail": detail, "at": now_utc()},
                )
            self._tell(reason, detail)
            return True


def run_with_fallback(
    spec: SessionSpec,
    *,
    auth: ProviderAuth | None,
    execute: Callable[[str, dict[str, str]], SessionResult],
) -> SessionResult:
    """Run one session; retry once on API key if the credential *this attempt carried* was rejected,
    even if a concurrent writer already flipped `auth.on_key` while this attempt was in flight."""
    if auth is not None:
        env, cred = auth.env(spec.run_dir, spec.name)
    else:
        env, cred = clean_session_env(), "cli_default"

    result = execute(spec.name, env)
    if auth is not None and auth.rejected(result) and cred != "api_key":
        detail = auth.rejection_detail(result)
        if auth.fall_back(auth.fallback_reason, spec.run_dir, spec.name, detail):
            env2, cred2 = auth.env(spec.run_dir, spec.name)
            result = execute(f"{spec.name}-api-key", env2)
            cred = cred2

    if result.exit_code != 0 or result.is_error:
        raise SessionFailure(
            f"{spec.limit}_failed",
            f"{spec.name} exited {result.exit_code}",
            {"record": result.to_record()},
        )
    if spec.profile == "text_only" and result.tool_calls_observed > 0:
        raise SessionFailure(
            f"{spec.limit}_failed",
            f"{spec.name} executed {result.tool_calls_observed} forbidden tool call(s) in text_only mode",
            {"record": result.to_record()},
        )
    if auth is not None:
        result.auth = cred
    return result


def run_subprocess_once(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    name: str,
    run_dir: Path,
    limit: str,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run a provider subprocess in its own process group, recording timeouts uniformly."""
    started = time.monotonic()
    try:
        proc = blocks.run_in_group(command, cwd=cwd, timeout=timeout, env=env, stdin_text=stdin_text)
    except subprocess.TimeoutExpired as exc:
        write_session_record(run_dir, name, {"command": command[:2], "timed_out_after_s": timeout})
        raise SessionFailure(
            f"{limit}_timeout",
            f"{name} ran past its wall clock of {timeout}s",
            {"limit": limit},
        ) from exc
    elapsed = round(time.monotonic() - started, 1)
    if proc.stderr:
        sys.stderr.write(proc.stderr[-4000:])
    return proc, elapsed


def run_raw_command(
    command: list[str],
    cwd: Path,
    timeout: float,
    name: str,
    run_dir: Path,
    limit: str,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Minimal raw process-group runner kept for timeout/process-group tests."""
    proc, elapsed = run_subprocess_once(
        command,
        cwd=cwd,
        timeout=timeout,
        name=name,
        run_dir=run_dir,
        limit=limit,
        env=clean_session_env() if env is None else env,
    )
    record: dict[str, Any] = {"command": command[:2], "exit_code": proc.returncode, "elapsed_s": elapsed}
    if proc.returncode != 0 and proc.stderr:
        record["stderr_tail"] = proc.stderr[-1500:]
    write_session_record(run_dir, name, record)
    if proc.returncode != 0:
        raise SessionFailure(f"{limit}_failed", f"{name} exited {proc.returncode}", {"record": record})
    return record


class Provider(Protocol):
    name: str
    capabilities: frozenset[Profile]
    auth: ProviderAuth

    def version(self) -> str | None: ...

    def run(self, spec: SessionSpec) -> SessionResult: ...

    def probe(
        self,
        cwd: Path,
        *,
        model: str | None = None,
        effort: str | None = None,
        env: dict[str, str] | None = None,
        canary_file: Path | None = None,
        sentinel: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass
class ProviderPool:
    """Shared provider instances (and therefore shared auth fallback state) for one run."""

    providers: dict[str, Provider] = field(default_factory=dict)

    def get(self, name: str) -> Provider:
        return self.providers[name]
