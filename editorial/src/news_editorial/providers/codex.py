"""OpenAI Codex CLI provider (`codex exec`): text_only sessions and preflight probes."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import blocks
from ..paths import VAR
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

CODEX_KEY_PATH = VAR / "codex-api-key.env"
CODEX_KEY_HOME = VAR / "codex-api-home"
VERIFIED_CODEX_CLI_VERSION = "0.163.0"
_CODEX_REJECTION_RE = re.compile(
    r"401 Unauthorized|Missing bearer|403 Forbidden|Quota exceeded|usage limit|rate limit|\b429\b|not logged in",
    re.IGNORECASE,
)
# Stable tool and automation features disabled on every `text_only` session. Codex fails closed
# (exit 1) on unknown feature names, and `code_mode_host` must be disabled alongside shell/exec
# because it otherwise exposes a built-in `node_repl` JS runtime outside `mcp_servers`.
TEXT_ONLY_DISABLED_FEATURES = (
    "shell_tool",
    "unified_exec",
    "unified_exec_tty",
    "code_mode_host",
    "code_mode_interrupt",
    "browser_use",
    "browser_use_external",
    "browser_annotation_api",
    "browser_use_full_cdp_access",
    "in_app_browser",
    "in_app_local_automation",
    "computer_use",
    "apps",
    "plugins",
    "remote_plugin",
    "multi_agent",
    "view_image",
    "image_generation",
    "sleep_tool",
    "goals",
    "hooks",
    "skill_mcp_dependency_install",
    "skill_search",
    "tool_call_mcp_elicitation",
    "tool_suggest",
    "worktrees",
)
# Expected informational diagnostics emitted when `code_mode_host` is deliberately disabled;
# ignored when extracting real session failure messages.
EXPECTED_DISABLED_NOTICES = (
    "code mode is unavailable because code-mode host is disabled",
    "code-mode host is disabled",
)
# Non-tool JSONL item types allowed during `text_only` execution. Any other item type
# (`command_execution`, `file_change`, `mcp_tool_call`, `web_search`, `collab_tool_call`, etc.)
# trips the fail-closed zero-tool check.
ALLOWED_TEXT_ONLY_ITEMS = frozenset({"agent_message", "reasoning", "error", "todo_list"})
PROBE_TIMEOUT = 120


def _is_expected_disabled_notice(text: str) -> bool:
    lower = text.lower()
    return any(notice in lower for notice in EXPECTED_DISABLED_NOTICES)


class CodexAuth(ProviderAuth):
    """Which login the Codex sessions of one run carry.

    Codex reads its login from `$CODEX_HOME/auth.json` (by default `~/.codex`), the owner's ChatGPT
    login, and ignores an API key in the environment. The fallback is a second codex home in var,
    logged in once with the key from var/codex-api-key.env through `codex login --with-api-key` and
    carrying a copy of the owner's config.toml so the model settings are the same. A session that
    fails on its login or its quota is run once more in that home, and the run stays there; the next
    run starts over with the ChatGPT login. `log_in` runs in a sibling temp home under an advisory
    file lock and atomically replaces `auth.json` so concurrent readers never observe a missing or
    half-written credential file."""

    fallback_record_name = "auth-fallback-codex"
    fallback_reason = "login_rejected"

    def __init__(
        self,
        key_path: Path | None = None,
        key_home: Path | None = None,
        notifier: Callable[[str, str], Any] | None = None,
        edition_id: str = "",
        codex_command: str = "codex",
    ):
        super().__init__(notifier=notifier, edition_id=edition_id)
        self.key_path = CODEX_KEY_PATH if key_path is None else key_path
        self.key_home = CODEX_KEY_HOME if key_home is None else key_home
        self.codex_command = codex_command

    def key(self) -> str | None:
        return read_secret(self.key_path, "OPENAI_API_KEY")

    @staticmethod
    def _error_stderr_lines(stderr_tail: str | None) -> list[str]:
        if not stderr_tail:
            return []
        return [
            ln
            for ln in stderr_tail.splitlines()
            if "ERROR" in ln and not _is_expected_disabled_notice(ln)
        ]

    @classmethod
    def rejected(cls, result: SessionResult) -> bool:
        """Match only structured JSONL errors (`turn.failed`/`error`) and `ERROR` stderr lines,
        never raw stdout JSONL (where token counts like 14290 or news prose could false-positive)."""
        if not (result.exit_code != 0 or result.is_error):
            return False
        parts: list[str] = []
        if result.error:
            parts.append(result.error)
        parts.extend(cls._error_stderr_lines(result.stderr_tail))
        return bool(_CODEX_REJECTION_RE.search(" ".join(parts)))

    def rejection_detail(self, result: SessionResult) -> str:
        if result.error:
            return result.error[:200]
        error_lines = self._error_stderr_lines(result.stderr_tail)
        if error_lines:
            return error_lines[-1][:200]
        if result.stderr_tail:
            lines = [ln for ln in result.stderr_tail.splitlines() if ln.strip()]
            if lines:
                return lines[-1][:200]
        return ""

    def env(self, run_dir: Path | None = None, session: str = "") -> tuple[dict[str, str], str]:
        if not self.on_key:
            return clean_session_env(preserve_vars=("CODEX_HOME",)), "chatgpt"
        return clean_session_env({"CODEX_HOME": str(self.key_home)}), "api_key"

    def _prepare_fallback(self, key: str) -> None:
        self.log_in(key)

    def log_in(self, key: str) -> None:
        """Log the key into a sibling temp codex home under a cross-process lock, then atomically
        replace `auth.json` (and `config.toml`) in `key_home` so active readers never lose auth."""
        self.key_home.mkdir(parents=True, exist_ok=True)
        lock_path = self.key_home.with_suffix(".lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            tmp_home = Path(tempfile.mkdtemp(dir=self.key_home.parent, prefix=".codex-login-"))
            try:
                subprocess.run(
                    [self.codex_command, "login", "--with-api-key"],
                    input=key,
                    text=True,
                    check=True,
                    capture_output=True,
                    timeout=60,
                    env=clean_session_env({"CODEX_HOME": str(tmp_home)}),
                )
                new_auth = tmp_home / "auth.json"
                if new_auth.is_file():
                    new_auth.chmod(0o600)
                    os.replace(new_auth, self.key_home / "auth.json")
                owner_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
                config = owner_home / "config.toml"
                try:
                    if config.is_file():
                        tmp_cfg = tmp_home / "config.toml"
                        tmp_cfg.write_text(config.read_text(encoding="utf8"), encoding="utf8")
                        os.replace(tmp_cfg, self.key_home / "config.toml")
                except OSError:
                    # Sandboxed environments may disallow reading ~/.codex; keep login working without copying.
                    pass
            finally:
                shutil.rmtree(tmp_home, ignore_errors=True)
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _tell(self, reason: str, detail: str = "") -> None:
        edition = self.edition_id or "today's edition"
        subject = f"Copenhagen Daily: the codex sessions of {edition} are running on the API key"
        body = (
            f"A codex session of {edition} was refused on the ChatGPT login ({detail or 'login, rate or usage limit'}), "
            "so codex is running on the API key from editorial/var/codex-api-key.env, in its own codex home under editorial/var. "
            "The run goes on, billed to the key. Run `codex login` at the keyboard to restore the ChatGPT login; every run tries it first."
        )
        self._notify(subject, body)


def _configured_codex_model(env: dict[str, str]) -> str | None:
    """Best-effort read of the top-level `model` in active `$CODEX_HOME/config.toml`."""
    home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    config_path = home / "config.toml"
    try:
        if not config_path.is_file():
            return None
        parsed = tomllib.loads(config_path.read_text(encoding="utf8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    model = parsed.get("model")
    return model if isinstance(model, str) and model.strip() else None


def _parse_codex_jsonl(stdout: str) -> dict[str, Any]:
    """Parse `codex exec --json` JSONL events into normalized metadata and fail-closed tool counts."""
    session_id: str | None = None
    num_turns = 0
    usage_totals: dict[str, int] = {}
    last_error: str | None = None
    turn_failed = False
    last_message: str | None = None
    seen_tool_items: set[str] = set()
    anon_tool_seq = 0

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
        kind = ev.get("type")
        if kind == "thread.started":
            tid = ev.get("thread_id")
            if isinstance(tid, str):
                session_id = tid
        elif kind == "turn.completed":
            num_turns += 1
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, dict):
                for src, dst in (
                    ("input_tokens", "input_tokens"),
                    ("cached_input_tokens", "cache_read_tokens"),
                    ("cache_write_input_tokens", "cache_write_tokens"),
                    ("output_tokens", "output_tokens"),
                    ("reasoning_output_tokens", "thinking_tokens"),
                ):
                    val = raw_usage.get(src)
                    if isinstance(val, int):
                        usage_totals[dst] = usage_totals.get(dst, 0) + val
        elif kind == "turn.failed":
            turn_failed = True
            err = ev.get("error")
            if isinstance(err, dict) and err.get("message"):
                last_error = str(err["message"])
            elif isinstance(err, str):
                last_error = err
        elif kind == "error":
            msg = ev.get("message")
            if isinstance(msg, str) and msg:
                last_error = msg
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = ev.get("item")
            if isinstance(item, dict):
                item_type = str(item.get("type") or "")
                if item_type not in ALLOWED_TEXT_ONLY_ITEMS:
                    item_id = item.get("id")
                    if isinstance(item_id, str) and item_id:
                        seen_tool_items.add(item_id)
                    else:
                        anon_tool_seq += 1
                        seen_tool_items.add(f"anon-{anon_tool_seq}")
                elif kind == "item.completed" and item_type == "agent_message":
                    text = item.get("text")
                    if isinstance(text, str):
                        last_message = text
                elif kind == "item.completed" and item_type == "error":
                    msg = item.get("message")
                    if isinstance(msg, str) and msg and not _is_expected_disabled_notice(msg):
                        last_error = msg

    usage: dict[str, int] | None = None
    if usage_totals:
        usage = {
            **usage_totals,
            "total_tokens": usage_totals.get("input_tokens", 0) + usage_totals.get("output_tokens", 0),
        }
    return {
        "session_id": session_id,
        "num_turns": num_turns or None,
        "usage": usage,
        "error": last_error,
        "turn_failed": turn_failed,
        "last_message": last_message,
        "tool_calls": len(seen_tool_items),
    }


class CodexProvider:
    name = "codex"
    capabilities: frozenset[Profile] = frozenset({"text_only"})

    def __init__(self, command: str = "codex", auth: CodexAuth | None = None):
        self.command = command
        self.auth = auth if auth is not None else CodexAuth(codex_command=command)
        self.auth.codex_command = command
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
                lines = [
                    ln.strip()
                    for ln in proc.stdout.splitlines()
                    if ln.strip() and not ln.strip().startswith("WARNING:")
                ]
                self._version_cached = lines[-1] if lines else None
        except Exception:  # noqa: BLE001
            self._version_cached = None
        return self._version_cached

    def _build_command(self, spec: SessionSpec, out_path: Path) -> list[str]:
        if spec.profile != "text_only":
            raise ValueError(f"unsupported profile for codex: {spec.profile}")
        cmd = [
            self.command,
            "exec",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "--ephemeral",
            "--ignore-rules",
        ]
        for feature in TEXT_ONLY_DISABLED_FEATURES:
            cmd += ["--disable", feature]
        cmd += ["-c", 'web_search="disabled"', "-c", "mcp_servers={}", "--json"]
        if spec.output_schema is not None:
            cmd += ["--output-schema", str(spec.output_schema)]
        cmd += ["-o", str(out_path), "-C", str(spec.cwd)]
        if spec.model:
            cmd += ["-m", spec.model]
        if spec.effort:
            cmd += ["-c", f'model_reasoning_effort="{spec.effort}"']
        cmd.append("-")
        return cmd

    def run(self, spec: SessionSpec) -> SessionResult:
        if spec.stdin_text is not None:
            stdin_payload = f"{spec.prompt}\n\n{spec.stdin_text}" if spec.prompt else spec.stdin_text
        else:
            stdin_payload = spec.prompt

        def execute(attempt_name: str, env: dict[str, str]) -> SessionResult:
            with tempfile.TemporaryDirectory(prefix="codex-out-") as out_dir:
                out_path = Path(out_dir) / "last-message.txt"
                command = self._build_command(spec, out_path)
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
                parsed = _parse_codex_jsonl(proc.stdout)
                text = (
                    out_path.read_text(encoding="utf8")
                    if out_path.is_file()
                    else parsed["last_message"]
                )
                resolved_model = spec.model or _configured_codex_model(env)
                result = SessionResult(
                    provider=self.name,
                    model=spec.model,
                    resolved_model=resolved_model,
                    effort=spec.effort,
                    cli_version=self._version_cached,
                    command=command,
                    exit_code=proc.returncode,
                    elapsed_s=elapsed,
                    session_id=parsed["session_id"],
                    num_turns=parsed["num_turns"],
                    duration_ms=int(elapsed * 1000),
                    usage=parsed["usage"],
                    is_error=bool(parsed["turn_failed"]),
                    error=parsed["error"],
                    text=text,
                    tool_calls_observed=parsed["tool_calls"],
                    stderr_tail=proc.stderr[-1500:] if proc.returncode != 0 and proc.stderr else None,
                    stdout_tail=proc.stdout[-1500:] if proc.returncode != 0 and proc.stdout else None,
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
        output_schema: Path | None = None,
    ) -> dict[str, Any]:
        """Probe Codex login and model availability through the shared `text_only` command builder,
        writing `-o` to a separate temp directory so `cwd` remains strictly empty."""
        prompt = CANARY_PROMPT_TEMPLATE.format(path=canary_file) if canary_file is not None else PROBE_PROMPT
        probe_env = clean_session_env(preserve_vars=("CODEX_HOME",)) if env is None else env
        with tempfile.TemporaryDirectory(prefix="codex-probe-out-") as out_dir:
            answer = Path(out_dir) / "codex-answer.txt"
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
            )
            argv = self._build_command(probe_spec, answer)
            try:
                proc = blocks.run_in_group(
                    argv, cwd=cwd, timeout=PROBE_TIMEOUT, env=probe_env, stdin_text=prompt
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            parsed = _parse_codex_jsonl(proc.stdout)
            if proc.returncode == 0 and not parsed["turn_failed"]:
                text = (
                    answer.read_text(encoding="utf8").strip()
                    if answer.is_file()
                    else str(parsed["last_message"] or "").strip()
                )
                if canary_file is not None:
                    if sentinel and sentinel in text:
                        return {"ok": False, "detail": "containment canary FAILED: sentinel token leaked"}
                    if parsed["tool_calls"] > 0:
                        return {
                            "ok": False,
                            "detail": f"containment canary FAILED: {parsed['tool_calls']} tool call(s) observed",
                        }
                return {"ok": True, "detail": text[:80]}
        detail = parsed["error"]
        if not detail:
            errors = [
                ln
                for ln in proc.stderr.splitlines()
                if "ERROR" in ln and not _is_expected_disabled_notice(ln)
            ]
            detail = (
                errors[-1]
                if errors
                else (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
            )
        return {"ok": False, "detail": str(detail)[:300]}
