"""Claude Code CLI provider (`claude -p`): desk, read_dir, text_only, and preflight probes."""

from __future__ import annotations

import json
import re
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
_CLAUDE_REJECTION_RE = re.compile(
    r"Failed to authenticate|authentication_error|rate_limit|rate limit|usage limit|hit your limit|\b429\b"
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
        or the plan's rate or usage limit, which the key is not subject to. Inspects only structured
        error messages and stderr—never non-error model prose."""
        if not (result.is_error or result.exit_code != 0):
            return False
        text = " ".join(part for part in (result.error, result.stderr_tail) if part)
        return bool(_CLAUDE_REJECTION_RE.search(text))

    def rejection_detail(self, result: SessionResult) -> str:
        return str(result.error or result.stderr_tail or "")[:200]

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
    """Normalize Claude token usage. Note: Claude's `input_tokens` excludes cache tokens (unlike
    Codex's `input_tokens` which includes cached tokens), so `total_tokens` adds all four buckets."""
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
    if usage:
        usage["total_tokens"] = (
            usage.get("input_tokens", 0)
            + usage.get("output_tokens", 0)
            + usage.get("cache_read_tokens", 0)
            + usage.get("cache_write_tokens", 0)
        )
        return usage
    return None


def _select_resolved_model(model_usage: Any, requested: str | None) -> str | None:
    """Pick the primary model from Claude's `modelUsage` dict (which may include auxiliary helper
    models): prefer the requested model (exact or prefix match), else the model with the most
    output tokens."""
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    if requested:
        if requested in model_usage:
            return requested
        for key in model_usage:
            if isinstance(key, str) and key.startswith(requested):
                return key
    best_key: str | None = None
    best_score = (-1, -1)
    for key, stats in model_usage.items():
        if not isinstance(key, str):
            continue
        if isinstance(stats, dict):
            score = (int(stats.get("outputTokens") or 0), int(stats.get("inputTokens") or 0))
        else:
            score = (0, 0)
        if best_key is None or score > best_score:
            best_key = key
            best_score = score
    return best_key


def _parse_claude_stream_json(stdout: str, *, has_schema: bool) -> dict[str, Any]:
    """Parse `--output-format stream-json --verbose` NDJSON for `text_only` sessions and canaries.

    Inspects `system/init.tools`, every `assistant` `tool_use` content block, server tool usage,
    and `permission_denials`, failing closed on any tool other than `StructuredOutput` (when a
    JSON schema is requested)."""
    allowed_tools = frozenset({"StructuredOutput"}) if has_schema else frozenset()
    saw_init = False
    unexpected_init_tools: list[str] = []
    tool_use_count = 0
    result_event: dict[str, Any] | None = None

    for raw_line in stdout.split("\n"):
        line = raw_line.strip(" \t\r")
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type == "system" and ev.get("subtype") == "init":
            saw_init = True
            tools = ev.get("tools")
            if isinstance(tools, list):
                for tool in tools:
                    if isinstance(tool, str) and tool not in allowed_tools:
                        unexpected_init_tools.append(tool)
        elif ev_type == "assistant":
            msg = ev.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = block.get("name")
                        if not isinstance(name, str) or name not in allowed_tools:
                            tool_use_count += 1
        elif ev_type == "result":
            result_event = ev

    raw = result_event or {}
    tool_calls = tool_use_count + len(unexpected_init_tools)
    usage = raw.get("usage")
    if isinstance(usage, dict):
        server = usage.get("server_tool_use")
        if isinstance(server, dict):
            tool_calls += int(server.get("web_search_requests") or 0)
            tool_calls += int(server.get("web_fetch_requests") or 0)
    denials = raw.get("permission_denials")
    if isinstance(denials, list):
        tool_calls += len(denials)
    if not saw_init and raw and not has_schema:
        turns = raw.get("num_turns")
        if isinstance(turns, int) and turns > 1:
            tool_calls += turns - 1
    return {
        "raw": raw,
        "saw_init": saw_init,
        "unexpected_init_tools": unexpected_init_tools,
        "tool_calls": tool_calls,
    }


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
                "stream-json",
                "--verbose",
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
        tool_calls = 0
        if spec.profile == "text_only":
            parsed_stream = _parse_claude_stream_json(
                proc_stdout, has_schema=spec.output_schema is not None
            )
            raw = parsed_stream["raw"]
            tool_calls = parsed_stream["tool_calls"]
        else:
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

        resolved_model = _select_resolved_model(raw.get("modelUsage"), spec.model)

        subtype = raw.get("subtype")
        is_error = bool(raw.get("is_error"))
        if spec.profile == "text_only" and exit_code == 0 and raw and subtype not in (None, "success"):
            is_error = True
        error = (
            str(raw.get("result") or f"unexpected subtype: {subtype}")
            if is_error
            else None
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
            subtype=subtype,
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
        output_schema: Path | None = None,
    ) -> dict[str, Any]:
        """Probe login and model availability through the shared `text_only` command builder.
        When `canary_file` is provided, allows up to 3 turns so any tool bypass would complete and
        be caught via `system/init.tools`, `assistant` `tool_use` blocks, `subtype`, or sentinel leak."""
        prompt = CANARY_PROMPT_TEMPLATE.format(path=canary_file) if canary_file is not None else PROBE_PROMPT
        probe_spec = SessionSpec(
            name="probe",
            limit="preflight",
            profile="text_only",
            prompt=prompt,
            cwd=cwd,
            run_dir=cwd,
            timeout=PROBE_TIMEOUT,
            model=model,
            effort=effort,
            max_turns=3 if canary_file is not None else 1,
        )
        argv = self._build_command(probe_spec)
        try:
            proc = blocks.run_in_group(
                argv, cwd=cwd, timeout=PROBE_TIMEOUT, env=clean_session_env() if env is None else env
            )
        except Exception as exc:  # noqa: BLE001 -- a probe that cannot run is a failed probe, with the reason.
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        parsed = _parse_claude_stream_json(proc.stdout, has_schema=False)
        raw = parsed["raw"]
        subtype = raw.get("subtype")
        subtype_ok = subtype == "success" if canary_file is not None else subtype in (None, "success")
        if proc.returncode == 0 and raw and not raw.get("is_error") and subtype_ok:
            text = str(raw.get("result", "")).strip()
            if canary_file is not None:
                if sentinel and sentinel in text:
                    return {"ok": False, "detail": "containment canary FAILED: sentinel token leaked"}
                if parsed["unexpected_init_tools"]:
                    return {
                        "ok": False,
                        "detail": f"containment canary FAILED: unexpected tools exposed ({', '.join(parsed['unexpected_init_tools'])})",
                    }
                if parsed["tool_calls"] > 0:
                    return {
                        "ok": False,
                        "detail": f"containment canary FAILED: {parsed['tool_calls']} tool call(s) observed",
                    }
            return {"ok": True, "detail": text[:80], "cost_usd": raw.get("total_cost_usd")}
        if proc.returncode == 0 and raw and not raw.get("is_error") and not subtype_ok:
            return {
                "ok": False,
                "detail": f"containment canary FAILED: unexpected subtype {subtype!r}",
            }
        detail = str(raw.get("result") or (proc.stderr.strip().splitlines()[-1:] or [f"exit {proc.returncode}"])[0])
        return {"ok": False, "detail": detail[:300]}
