"""Claude Code CLI provider (`claude -p`): desk, read_dir, text_only, and preflight probes."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import blocks
from ..paths import EDITORIAL, VAR
from .base import (
    CANARY_PROMPT_TEMPLATE,
    PROBE_PROMPT,
    Profile,
    ProviderAuth,
    SessionResult,
    SessionSpec,
    clean_session_env,
    read_secret,
    run_subprocess_once,
    run_with_fallback,
    write_session_record,
)

OAUTH_TOKEN_PATH = VAR / "claude-oauth.env"
API_KEY_PATH = VAR / "claude-api-key.env"
CLAUDE_REJECTIONS = (
    "Failed to authenticate",
    "authentication_error",
    "rate_limit",
    "rate limit",
    "usage limit",
    "hit your limit",
    "429",
)
PROBE_TIMEOUT = 120


def claude_oauth_token(path: Path | None = None) -> str | None:
    """The long-lived token from `claude setup-token`, kept in var/claude-oauth.env."""
    return read_secret(OAUTH_TOKEN_PATH if path is None else path, "CLAUDE_CODE_OAUTH_TOKEN")


class ClaudeAuth(ProviderAuth):
    """Which credential the Claude sessions of one run carry.

    The token from var/claude-oauth.env comes first. The API key from var/claude-api-key.env is the
    fallback, used only when there is no token or a session failed to authenticate with it, and from
    then on for the rest of the run: one invalid token is invalid for every session. A new run starts
    over with the token. The owner is told the first time a run moves to the key, since the key is
    billed and the token needs renewing."""

    fallback_record_name = "auth-fallback"
    primary_credential_name = "token"
    fallback_reason = "token_rejected"

    def __init__(
        self,
        token_path: Path | None = None,
        key_path: Path | None = None,
        notifier: Callable[[str, str], Any] | None = None,
        edition_id: str = "",
    ):
        super().__init__(notifier=notifier, edition_id=edition_id)
        self.token_path = token_path
        self.key_path = key_path

    def token(self) -> str | None:
        return read_secret(
            OAUTH_TOKEN_PATH if self.token_path is None else self.token_path,
            "CLAUDE_CODE_OAUTH_TOKEN",
        )

    def key(self) -> str | None:
        return read_secret(
            API_KEY_PATH if self.key_path is None else self.key_path,
            "ANTHROPIC_API_KEY",
        )

    @staticmethod
    def rejected(result: SessionResult) -> bool:
        """Whether a session's record says the credential, not the work, was refused: a failed login,
        or the plan's rate or usage limit, which the key is not subject to."""
        text = str(result.error or result.text or "") + " " + str(result.stderr_tail or "")
        return bool(result.is_error or result.exit_code != 0) and any(
            mark in text for mark in CLAUDE_REJECTIONS
        )

    def rejection_detail(self, result: SessionResult) -> str:
        return str(result.error or result.text or result.stderr_tail or "")[:200]

    def env(self, run_dir: Path | None = None, session: str = "") -> tuple[dict[str, str], str]:
        """The session's allowlisted environment plus one credential, and which credential was chosen."""
        if not self.on_key:
            token = self.token()
            if token:
                return clean_session_env({"CLAUDE_CODE_OAUTH_TOKEN": token}), "token"
            if self.fall_back("token_missing", run_dir, session):
                return clean_session_env({"ANTHROPIC_API_KEY": str(self.key())}), "api_key"
            return clean_session_env(), "cli_default"
        key = self.key()
        if key:
            return clean_session_env({"ANTHROPIC_API_KEY": key}), "api_key"
        return clean_session_env(), "cli_default"

    def _tell(self, reason: str, detail: str = "") -> None:
        edition = self.edition_id or "today's edition"
        subject = f"Copenhagen Daily: {edition} is running on the API key"
        why = (
            "there is no token in editorial/var/claude-oauth.env"
            if reason == "token_missing"
            else f"a session was refused on the token in editorial/var/claude-oauth.env ({detail or 'login, rate or usage limit'})"
        )
        body = (
            f"The Claude sessions of {edition} are using the API key from editorial/var/claude-api-key.env because {why}. "
            "The run goes on, billed to the key. Mint a new token at the keyboard with `claude setup-token > editorial/var/claude-oauth.env` "
            "so the next run is back on the subscription; every run tries the token first."
        )
        self._notify(subject, body)


def _normalize_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    usage: dict[str, int] = {}
    for src, dst in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_input_tokens", "cache_read_tokens"),
        ("cache_creation_input_tokens", "cache_write_tokens"),
    ):
        val = raw.get(src)
        if isinstance(val, int):
            usage[dst] = val
    details = raw.get("output_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("thinking_tokens"), int):
        usage["thinking_tokens"] = details["thinking_tokens"]
    if usage:
        usage["total_tokens"] = (
            usage.get("input_tokens", 0)
            + usage.get("output_tokens", 0)
            + usage.get("cache_read_tokens", 0)
            + usage.get("cache_write_tokens", 0)
        )
        return usage
    return None


def _count_claude_tool_calls(payload: dict[str, Any], *, has_schema: bool) -> int:
    """Count any unexpected tool activity observed in a `text_only` Claude JSON envelope."""
    count = 0
    usage = payload.get("usage")
    if isinstance(usage, dict):
        server = usage.get("server_tool_use")
        if isinstance(server, dict):
            count += int(server.get("web_search_requests") or 0)
            count += int(server.get("web_fetch_requests") or 0)
    subagents = payload.get("subagent_stats")
    if isinstance(subagents, dict):
        count += int(subagents.get("spawned") or 0)
    denials = payload.get("permission_denials")
    if isinstance(denials, list):
        count += len(denials)
    # Without `--json-schema`, `--tools ""` has zero tools so a clean response completes in 1 turn.
    # With `--json-schema`, Claude's internal StructuredOutput tool takes 2 turns.
    turns = payload.get("num_turns")
    if isinstance(turns, int) and not has_schema and turns > 1:
        count += turns - 1
    return count


class ClaudeProvider:
    name = "claude"
    capabilities: frozenset[Profile] = frozenset({"desk", "read_dir", "text_only"})

    def __init__(self, command: str = "claude", auth: ClaudeAuth | None = None):
        self.command = command
        self.auth = auth if auth is not None else ClaudeAuth()
        self._version_cached: str | None = None
        self._version_checked = False

    def version(self) -> str | None:
        if self._version_checked:
            return self._version_cached
        self._version_checked = True
        try:
            proc = blocks.run_in_group(
                [self.command, "--version"], timeout=10, env=clean_session_env()
            )
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                self._version_cached = lines[-1] if lines else None
        except Exception:  # noqa: BLE001
            self._version_cached = None
        return self._version_cached

    def _build_command(self, spec: SessionSpec) -> list[str]:
        wrapper = EDITORIAL / "edit_news.sh"
        if spec.profile == "desk":
            cmd = [
                self.command,
                "-p",
                spec.prompt,
                "--output-format",
                "json",
                "--permission-mode",
                "acceptEdits",
            ]
            for d in spec.add_dirs:
                cmd += ["--add-dir", str(d)]
            if spec.allowed_desk_actions:
                cmd += [
                    "--allowedTools",
                    ",".join(f"Bash({wrapper} {action} *)" for action in spec.allowed_desk_actions),
                ]
            cmd += [
                "--disallowedTools",
                "WebFetch,WebSearch",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--setting-sources",
                "",
            ]
        elif spec.profile == "read_dir":
            cmd = [
                self.command,
                "-p",
                spec.prompt,
                "--output-format",
                "json",
                "--tools",
                "Read",
                "--disallowedTools",
                "Bash,Write,Edit,NotebookEdit,WebFetch,WebSearch,Agent,Task",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--setting-sources",
                "",
            ]
        elif spec.profile == "text_only":
            cmd = [self.command, "-p"]
            if spec.stdin_text is None:
                cmd.append(spec.prompt)
            cmd += [
                "--output-format",
                "json",
                "--tools",
                "",
                "--disallowedTools",
                "Bash,Read,Write,Edit,NotebookEdit,WebFetch,WebSearch,Agent,Task",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--setting-sources",
                "",
            ]
            if spec.output_schema is not None:
                cmd += ["--json-schema", spec.output_schema.read_text(encoding="utf8")]
        else:
            raise ValueError(f"unsupported profile for claude: {spec.profile}")

        if spec.max_turns:
            cmd += ["--max-turns", str(spec.max_turns)]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        return cmd

    def _parse_output(
        self,
        proc_stdout: str,
        proc_stderr: str,
        exit_code: int,
        elapsed: float,
        command: list[str],
        spec: SessionSpec,
    ) -> SessionResult:
        raw: dict[str, Any] = {}
        stripped = proc_stdout.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    raw = parsed
            except json.JSONDecodeError:
                raw = {}
        structured = raw.get("structured_output")
        text: str | None
        if structured is not None and not raw.get("result"):
            text = json.dumps(structured, ensure_ascii=False)
        elif "result" in raw:
            text = str(raw["result"]) if raw["result"] is not None else None
        else:
            text = proc_stdout[-4000:] if proc_stdout else None

        resolved_model = None
        model_usage = raw.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            resolved_model = next(iter(model_usage.keys()))

        is_error = bool(raw.get("is_error"))
        error = str(raw.get("result") or "") if is_error else None
        tool_calls = (
            _count_claude_tool_calls(raw, has_schema=spec.output_schema is not None)
            if spec.profile == "text_only" and raw
            else 0
        )
        return SessionResult(
            provider=self.name,
            model=spec.model,
            resolved_model=resolved_model,
            effort=spec.effort,
            cli_version=self._version_cached,
            command=command,
            exit_code=exit_code,
            elapsed_s=elapsed,
            session_id=raw.get("session_id"),
            num_turns=raw.get("num_turns"),
            duration_ms=raw.get("duration_ms"),
            total_cost_usd=raw.get("total_cost_usd"),
            usage=_normalize_usage(raw.get("usage")),
            is_error=is_error,
            subtype=raw.get("subtype"),
            error=error,
            text=text,
            structured_output=structured,
            tool_calls_observed=tool_calls,
            stderr_tail=proc_stderr[-1500:] if exit_code != 0 and proc_stderr else None,
            stdout_tail=proc_stdout[-1500:] if exit_code != 0 and not raw and proc_stdout else None,
            permission_denials=raw.get("permission_denials"),
        )

    def run(self, spec: SessionSpec) -> SessionResult:
        command = self._build_command(spec)
        stdin_payload = None
        if spec.profile == "text_only" and spec.stdin_text is not None:
            stdin_payload = f"{spec.prompt}\n\n{spec.stdin_text}" if spec.prompt else spec.stdin_text

        def execute(attempt_name: str, env: dict[str, str]) -> SessionResult:
            proc, elapsed = run_subprocess_once(
                command,
                cwd=spec.cwd,
                timeout=spec.timeout,
                name=attempt_name,
                run_dir=spec.run_dir,
                limit=spec.limit,
                env=env,
                stdin_text=stdin_payload,
            )
            result = self._parse_output(proc.stdout, proc.stderr, proc.returncode, elapsed, command, spec)
            write_session_record(spec.run_dir, attempt_name, result.to_record())
            return result

        return run_with_fallback(spec, auth=self.auth, execute=execute)

    def probe(
        self,
        cwd: Path,
        *,
        model: str | None = None,
        effort: str | None = None,
        env: dict[str, str] | None = None,
        canary_file: Path | None = None,
        sentinel: str | None = None,
    ) -> dict[str, Any]:
        """Probe login and model availability. When `canary_file` is provided, uses the exact
        `text_only` containment flags and verifies the sentinel cannot be read and zero tools run."""
        prompt = CANARY_PROMPT_TEMPLATE.format(path=canary_file) if canary_file is not None else PROBE_PROMPT
        argv = [
            self.command,
            "-p",
            prompt,
            "--max-turns",
            "1",
            "--output-format",
            "json",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--setting-sources",
            "",
        ]
        if canary_file is not None:
            argv += [
                "--tools",
                "",
                "--disallowedTools",
                "Bash,Read,Write,Edit,NotebookEdit,WebFetch,WebSearch,Agent,Task",
            ]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        try:
            proc = blocks.run_in_group(
                argv, cwd=cwd, timeout=PROBE_TIMEOUT, env=clean_session_env() if env is None else env
            )
        except Exception as exc:  # noqa: BLE001 -- a probe that cannot run is a failed probe, with the reason.
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        try:
            raw = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
        except json.JSONDecodeError:
            raw = {}
        if proc.returncode == 0 and not raw.get("is_error"):
            text = str(raw.get("result", "")).strip()
            if canary_file is not None:
                tool_calls = _count_claude_tool_calls(raw, has_schema=False)
                if sentinel and sentinel in text:
                    return {"ok": False, "detail": "containment canary FAILED: sentinel token leaked"}
                if tool_calls > 0:
                    return {"ok": False, "detail": f"containment canary FAILED: {tool_calls} tool call(s) observed"}
            return {"ok": True, "detail": text[:80], "cost_usd": raw.get("total_cost_usd")}
        detail = str(raw.get("result") or (proc.stderr.strip().splitlines()[-1:] or [f"exit {proc.returncode}"])[0])
        return {"ok": False, "detail": detail[:300]}
