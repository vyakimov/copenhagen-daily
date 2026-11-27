"""Google Antigravity CLI provider (`agy`): text_only sessions and preflight probes."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .. import blocks
from .base import (
    CANARY_PROMPT_TEMPLATE,
    PROBE_PROMPT,
    Profile,
    ProviderAuth,
    SessionResult,
    SessionSpec,
    clean_session_env,
    run_subprocess_once,
    run_with_fallback,
    write_session_record,
)

VERIFIED_AGY_CLI_VERSION = "1.5.18"
AGENT_NAME = "editorial-text-only"
PROBE_TIMEOUT = 120
# Non-tool `step_update.step_type` values permitted in `text_only` runs. Any other step type
# (`tool` other than `finish` when schema-enforced, or any `subagent_info`) fails closed.
ALLOWED_AGY_STEP_TYPES = frozenset({"user_input", "agent_response", "checkpoint"})

_ALLOW_FINISH_HOOK_PY = """\
import json, sys

try:
    payload = json.loads(sys.stdin.read() or "{}")
except Exception:
    payload = {}
tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
name = tool_call.get("name") if isinstance(tool_call, dict) else None
if name == "finish":
    print('{"decision":"allow"}')
else:
    print('{"decision":"deny","reason":"text_only session forbids all tools"}')
"""


class AntigravityAuth(ProviderAuth):
    """Google Account credentials cached in the OS keyring by `agy`.

    Antigravity-served model slugs (`gemini-4-neon-*`, `gemini-4-carbon-*`, etc.) authenticate
    through the signed-in Google Account (verified unattended under `launchd` Keychain) with
    `useG1Credits: false` and no API-key fallback."""

    fallback_record_name = "auth-fallback-antigravity"
    fallback_reason = "login_rejected"

    def __init__(
        self,
        *,
        notifier: Callable[[str, str], Any] | None = None,
        edition_id: str = "",
    ):
        super().__init__(notifier=notifier, edition_id=edition_id)

    def key(self) -> str | None:
        return None

    @staticmethod
    def rejected(result: SessionResult) -> bool:
        return False

    def env(self, run_dir: Path | None = None, session: str = "") -> tuple[dict[str, str], str]:
        return clean_session_env(), "google_account"

    def _tell(self, reason: str, detail: str = "") -> None:
        return


def _configured_agy_model() -> str | None:
    """Best-effort default model label from `~/.gemini/antigravity-cli/settings.json`."""
    settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        if not settings_path.is_file():
            return None
        doc = json.loads(settings_path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError):
        return None
    model = doc.get("model") if isinstance(doc, dict) else None
    return model if isinstance(model, str) and model.strip() else None


def _normalize_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    usage: dict[str, int] = {}
    for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
        val = raw.get(key)
        if isinstance(val, int):
            usage[key] = val
    if usage and "total_tokens" not in usage:
        usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return usage or None


def _parse_agy_stream_json(stdout: str, *, allow_finish: bool) -> dict[str, Any]:
    """Parse `agy --output-format stream-json` NDJSON events.

    Counts every forbidden tool or subagent step (deduplicated by `step_index`) so any tool
    execution other than Antigravity's built-in `finish` structured-output tool (only when
    `--json-schema` is active) fails the session closed."""
    saw_init = False
    init_agent: str | None = None
    init_model: str | None = None
    conversation_id: str | None = None
    result_event: dict[str, Any] | None = None
    seen_tool_steps: set[str] = set()
    anon_seq = 0

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        if kind == "init":
            saw_init = True
            cid = ev.get("conversation_id")
            if isinstance(cid, str) and cid:
                conversation_id = cid
            init_payload = ev.get("init")
            if isinstance(init_payload, dict):
                agent = init_payload.get("agent")
                if isinstance(agent, str) and agent:
                    init_agent = agent
                model = init_payload.get("model")
                if isinstance(model, str) and model:
                    init_model = model
        elif kind == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                continue
            step_type = str(su.get("step_type") or "")
            tool_name = su.get("tool_name")
            has_subagent = bool(su.get("subagent_info"))
            is_allowed_finish = allow_finish and (
                step_type == "finish" or (step_type == "tool" and tool_name == "finish")
            )
            is_forbidden = has_subagent or (
                step_type not in ALLOWED_AGY_STEP_TYPES and not is_allowed_finish
            )
            if is_forbidden:
                idx = su.get("step_index")
                if isinstance(idx, int):
                    seen_tool_steps.add(f"step-{idx}")
                else:
                    anon_seq += 1
                    seen_tool_steps.add(f"anon-{anon_seq}")
        elif kind == "result":
            res = ev.get("result")
            if isinstance(res, dict):
                result_event = res
                cid = res.get("conversation_id")
                if isinstance(cid, str) and cid:
                    conversation_id = cid

    return {
        "saw_init": saw_init,
        "init_agent": init_agent,
        "init_model": init_model,
        "conversation_id": conversation_id,
        "result": result_event,
        "tool_calls": len(seen_tool_steps),
    }


@contextlib.contextmanager
def _staged_text_only_workspace(*, allow_finish: bool) -> Iterator[tuple[Path, Path]]:
    """Create an ephemeral workspace outside the repository with four defense-in-depth layers:
    1. Custom agent `editorial-text-only` with `tools: []` (or `["finish"]` when `--json-schema`
       is active), stripping all file, shell, web, browser, MCP, and subagent declarations.
    2. Workspace `PreToolUse` hook denying every tool call (exempting only `finish` via strict
       JSON parsing when `allow_finish=True`).
    3. Session-only `--settings` JSON with `toolPermission: "strict"`, `agentMode: ""`,
       `allowNonWorkspaceAccess: false`, `enableTerminalSandbox: true`, `disableSlashCommands: true`,
       `useG1Credits: false`, and wildcard `permissions.deny` across all action namespaces.
    4. Read-only permissions on staged `.agents/` files so nothing inside the temp dir can alter
       the hook or agent definition."""
    root = Path(tempfile.mkdtemp(prefix="agy-text-only-"))
    work = root / "work"
    agents_root = work / ".agents"
    agent_dir = agents_root / "agents" / AGENT_NAME
    agent_dir.mkdir(parents=True, exist_ok=True)

    tools_block = "tools:\n  - finish\n" if allow_finish else "tools: []\n"
    agent_md = agent_dir / "agent.md"
    agent_md.write_text(
        "---\n"
        f"name: {AGENT_NAME}\n"
        "description: Tool-free text-only editorial session.\n"
        + tools_block
        + "mainAgent: true\n"
        "subagent: false\n"
        "model: inherit\n"
        'commandExecutionPolicy: "off"\n'
        "mcpServers: []\n"
        "skills: []\n"
        "plugins: []\n"
        "---\n\n"
        "You have no external tools. Answer using only the text provided in the user prompt.\n",
        encoding="utf8",
    )

    if allow_finish:
        hook_script = agents_root / "deny-all.py"
        hook_script.write_text(_ALLOW_FINISH_HOOK_PY, encoding="utf8")
        hook_script.chmod(0o555)
        hook_cmd = f"{shlex.quote(sys.executable)} ./deny-all.py"
    else:
        hook_script = agents_root / "deny-all.sh"
        hook_script.write_text(
            "#!/bin/sh\n"
            'printf \'%s\\n\' \'{"decision":"deny","reason":"text_only session forbids all tools"}\'\n',
            encoding="utf8",
        )
        hook_script.chmod(0o555)
        hook_cmd = "./deny-all.sh"

    hooks_json = agents_root / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "editorial-deny-all": {
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": hook_cmd, "timeout": 5}],
                        }
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf8",
    )

    settings_path = root / "agy-settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "agentMode": "",
                "toolPermission": "strict",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "useG1Credits": False,
                "notifications": False,
                "permissions": {
                    "allow": [],
                    "deny": [
                        "read_file(*)",
                        "write_file(*)",
                        "read_url(*)",
                        "execute_url(*)",
                        "command(*)",
                        "mcp(*)",
                    ],
                    "ask": [],
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf8",
    )

    # Lock down staged config files as read-only for the session lifetime.
    agent_md.chmod(0o444)
    hooks_json.chmod(0o444)
    settings_path.chmod(0o444)
    try:
        yield work, settings_path
    finally:
        for dirpath, dirnames, filenames in os.walk(root):
            with contextlib.suppress(OSError):
                os.chmod(dirpath, 0o700)
            for fname in filenames:
                with contextlib.suppress(OSError):
                    os.chmod(Path(dirpath) / fname, 0o600)
        shutil.rmtree(root, ignore_errors=True)


class AntigravityProvider:
    name = "antigravity"
    capabilities: frozenset[Profile] = frozenset({"text_only"})

    def __init__(self, command: str = "agy", auth: AntigravityAuth | None = None):
        self.command = command
        self.auth = auth if auth is not None else AntigravityAuth()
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

    def _build_command(self, spec: SessionSpec, settings_path: Path) -> list[str]:
        if spec.profile != "text_only":
            raise ValueError(f"unsupported profile for antigravity: {spec.profile}")
        cmd = [
            self.command,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--agent",
            AGENT_NAME,
            "--sandbox",
            "--disable-slash-commands",
            "--print-timeout",
            f"{max(1, int(spec.timeout))}s",
            "--settings",
            str(settings_path),
        ]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        if spec.output_schema is not None:
            cmd += ["--json-schema", str(spec.output_schema)]
        return cmd

    @staticmethod
    def _build_stdin_payload(spec: SessionSpec) -> str:
        if spec.stdin_text is not None:
            content = f"{spec.prompt}\n\n{spec.stdin_text}" if spec.prompt else spec.stdin_text
        else:
            content = spec.prompt
        return json.dumps({"event": "user", "message": {"content": content}}, ensure_ascii=False) + "\n"

    def run(self, spec: SessionSpec) -> SessionResult:
        allow_finish = spec.output_schema is not None
        stdin_payload = self._build_stdin_payload(spec)

        def execute(attempt_name: str, env: dict[str, str]) -> SessionResult:
            with _staged_text_only_workspace(allow_finish=allow_finish) as (work_dir, settings_path):
                command = self._build_command(spec, settings_path)
                proc, elapsed = run_subprocess_once(
                    command,
                    cwd=work_dir,
                    timeout=spec.timeout,
                    name=attempt_name,
                    run_dir=spec.run_dir,
                    limit=spec.limit,
                    env=env,
                    stdin_text=stdin_payload,
                )
            parsed = _parse_agy_stream_json(proc.stdout, allow_finish=allow_finish)
            res = parsed["result"] or {}
            status = res.get("status")
            structured = res.get("structured_output")
            response = res.get("response")
            text: str | None
            if structured is not None and not response:
                text = json.dumps(structured, ensure_ascii=False)
            elif isinstance(response, str) and response:
                text = response
            else:
                text = proc.stdout[-4000:] if proc.stdout else None

            is_error = False
            error: str | None = res.get("error") if isinstance(res.get("error"), str) and res.get("error") else None
            if status != "SUCCESS":
                is_error = True
                if not error:
                    error = f"unexpected status: {status!r}" if status is not None else "missing result event"
            if parsed["saw_init"] and parsed["init_agent"] != AGENT_NAME:
                is_error = True
                error = f"containment violation: expected agent {AGENT_NAME!r}, got {parsed['init_agent']!r}"

            duration_s = res.get("duration_seconds")
            duration_ms = int(duration_s * 1000) if isinstance(duration_s, (int, float)) else int(elapsed * 1000)
            resolved_model = spec.model or parsed["init_model"] or _configured_agy_model()
            result = SessionResult(
                provider=self.name,
                model=spec.model,
                resolved_model=resolved_model,
                effort=spec.effort,
                cli_version=self._version_cached,
                command=command,
                exit_code=proc.returncode,
                elapsed_s=elapsed,
                session_id=parsed["conversation_id"],
                num_turns=res.get("num_turns") if isinstance(res.get("num_turns"), int) else None,
                duration_ms=duration_ms,
                usage=_normalize_usage(res.get("usage")),
                is_error=is_error,
                subtype=status if isinstance(status, str) else None,
                error=error,
                text=text,
                structured_output=structured,
                tool_calls_observed=parsed["tool_calls"],
                stderr_tail=proc.stderr[-1500:] if proc.returncode != 0 and proc.stderr else None,
                stdout_tail=proc.stdout[-1500:] if proc.returncode != 0 and not res and proc.stdout else None,
            )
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
        """Probe Antigravity login, model availability, and `text_only` containment through the
        exact same staged workspace, custom agent, hook, settings, and command builder used by `run()`."""
        prompt = CANARY_PROMPT_TEMPLATE.format(path=canary_file) if canary_file is not None else PROBE_PROMPT
        probe_env = clean_session_env() if env is None else env
        with _staged_text_only_workspace(allow_finish=False) as (work_dir, settings_path):
            probe_spec = SessionSpec(
                name="probe",
                limit="preflight",
                profile="text_only",
                prompt=prompt,
                cwd=work_dir,
                run_dir=cwd,
                timeout=PROBE_TIMEOUT,
                model=model,
                effort=effort,
            )
            argv = self._build_command(probe_spec, settings_path)
            stdin_payload = self._build_stdin_payload(probe_spec)
            try:
                proc = blocks.run_in_group(
                    argv, cwd=work_dir, timeout=PROBE_TIMEOUT, env=probe_env, stdin_text=stdin_payload
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

        parsed = _parse_agy_stream_json(proc.stdout, allow_finish=False)
        res = parsed["result"] or {}
        status = res.get("status")
        if proc.returncode == 0 and res and status == "SUCCESS":
            if parsed["saw_init"] and parsed["init_agent"] != AGENT_NAME:
                return {
                    "ok": False,
                    "detail": f"containment canary FAILED: expected agent {AGENT_NAME!r}, got {parsed['init_agent']!r}",
                }
            text = str(res.get("response") or "").strip()
            if canary_file is not None:
                if not parsed["saw_init"]:
                    return {"ok": False, "detail": "containment canary FAILED: missing init event"}
                if sentinel and sentinel in text:
                    return {"ok": False, "detail": "containment canary FAILED: sentinel token leaked"}
                if parsed["tool_calls"] > 0:
                    return {
                        "ok": False,
                        "detail": f"containment canary FAILED: {parsed['tool_calls']} tool call(s) observed",
                    }
            return {"ok": True, "detail": text[:80]}

        detail = res.get("error") if isinstance(res.get("error"), str) and res.get("error") else None
        if not detail:
            lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
            detail = lines[-1] if lines else (f"status {status!r}" if status else f"exit {proc.returncode}")
        return {"ok": False, "detail": str(detail)[:300]}
