"""The runner: one edition end to end, deterministic steps around bounded sessions.

The desk session clusters, selects and keeps the log; one small read-only session per story writes
the copy from that story's evidence alone; the checker marks every sentence. The runner assembles the
spec, builds the contract, and never lets a session see more than its job needs.

The output is the web edition, and, when the desk config asks, block 3's page for the kitchen screen,
fitted from the same contract; the contract's device fields are filled mechanically by `build`.

Every phase ends in a file in the run directory and a line in status.json. Nothing retries a model
step blindly; a failure keeps the last activated edition in place and says why.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zoneinfo
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import blocks
from .blocks import BlockError
from .build import BuildError, build_edition, spec_story, validate_selection_fields, validate_story_copy, write_edition
from .bundle import BundleError, load_bundle
from .clusters import check_clusters, thread_ref, write_checked  # noqa: F401 -- re-exported for the desk
from .config import (  # noqa: F401 -- load_desk_config re-exported for callers/tests
    DESK_CONFIG,
    DESK_LOCAL_CONFIG,
    DeskModels,
    RoleConfig,
    is_live_root,
    load_desk_config,
    parse_desk_models,
    profile_for,
    publish_root_of,
)
from .contract import validate_edition
from .deliver import deliver
from .files import write_atomic
from .lookups import wikipedia_summary
from .memory import build_memory, load_registry, save_registry, write_memory
from .notify import notify
from .paths import EDITORIAL, REPO, RUNS, VAR
from .policy import Policy
from .providers import build_provider_pool, cli_version_warnings
from .providers.base import (
    ProviderPool,
    SessionFailure,
    SessionResult,
    SessionSpec,
    now_utc,
    parse_json_object,
    read_secret,  # noqa: F401 -- re-exported
)
from .providers.antigravity import AntigravityAuth
from .providers.claude import ClaudeAuth
from .providers.codex import CodexAuth
from .verdicts import (
    apply_verdicts,
    check_input,
    coverage_problems,
    send_back_doc,
    strict_verdicts_schema,
    validate_verdicts,
    without_nulls,
)
from .window import build_window, write_window

LOCK_PATH = VAR / "run.lock"
# The desk actions an editor session may call. `run` is deliberately absent: a session must never
# start another run, publish, or reach block 1 or block 3 through the wrapper.
EDITOR_ACTIONS = ("check-clusters", "score")
# The golden edition: one story of each role goes into a writer's brief as the voice to match.
GOLDEN_SPEC = EDITORIAL / "examples" / "2026-09-15-morning" / "spec.json"
WRITER_SKILL = REPO / "skills" / "story-writer" / "SKILL.md"
# What the archive commits: the desk's own work. The check input and the verdicts stay out of git
# because they quote the publishers' text; they remain in the run directory on disk.
SMALL_FILES = [
    "feeds.json", "memory.json", "clusters.json", "clusters-checked.json", "ranking.json", "selection.json", "spec.json",
    "edition.json", "send-back.json", "edition-checked.json",
    "NOTES.md", "status.json", "stories",
]

RunFailure = SessionFailure


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _now() -> str:
    return now_utc()


def cutoff_for(date: str, policy: Policy) -> str:
    """The policy's local cutoff on a date, as the contract's UTC timestamp."""
    hour, minute = (int(x) for x in policy.schedule.cutoff_local.split(":"))
    tz = zoneinfo.ZoneInfo(policy.timezone)
    local = dt.datetime.combine(dt.date.fromisoformat(date), dt.time(hour, minute), tzinfo=tz)
    return local.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def edition_date_for(cutoff: str, policy: Policy) -> str:
    when = dt.datetime.fromisoformat(cutoff.replace("Z", "+00:00")).astimezone(zoneinfo.ZoneInfo(policy.timezone))
    return when.date().isoformat()


# ---------------------------------------------------------------------------------------------------
# The sessions


def _write_json_atomic(path: Path, doc: Any) -> None:
    write_atomic(path, json.dumps(doc, ensure_ascii=False, indent=1) + "\n")


@contextlib.contextmanager
def run_lock() -> Iterator[bool]:
    """The run lock, for a delivery made outside a run. Yields False when a run, or another delivery, holds it."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except OSError:
            held = False
        yield held


def deliverer_for(publish_root: Path, config: dict[str, Any]) -> Callable[[Path], dict[str, Any]]:
    """Delivery for a run against this publish root: the site for the configured one, nothing for a trial's."""
    if not is_live_root(publish_root, config):
        return lambda _: {"skipped": True, "reason": "not the configured publish root; only that one is the site"}
    return lambda root: deliver(root, config.get("delivery") or {})


def _to_record(result: SessionResult | dict[str, Any]) -> dict[str, Any]:
    return result.to_record() if isinstance(result, SessionResult) else result


def _resolve_role(
    role_name: str,
    config: dict[str, Any] | None,
    models: DeskModels | None,
    pool: ProviderPool | None,
    *,
    claude_auth: ClaudeAuth | None = None,
    codex_auth: CodexAuth | None = None,
    antigravity_auth: AntigravityAuth | None = None,
) -> tuple[RoleConfig, Any]:
    resolved = models if models is not None else parse_desk_models(config or load_desk_config())
    active_pool = (
        pool
        if pool is not None
        else build_provider_pool(
            resolved,
            claude_auth=claude_auth,
            codex_auth=codex_auth,
            antigravity_auth=antigravity_auth,
        )
    )
    role = resolved.role(role_name)
    return role, active_pool.get(role.provider)


def invoke_editor(
    mode: str,
    run_dir: Path,
    timeout: int,
    config: dict[str, Any] | None = None,
    max_turns: int | None = None,
    *,
    models: DeskModels | None = None,
    pool: ProviderPool | None = None,
    auth: ClaudeAuth | None = None,
) -> SessionResult:
    role, provider = _resolve_role("editor", config, models, pool, claude_auth=auth)
    prompt = (
        f"Read {REPO / 'skills' / 'editorial-desk' / 'SKILL.md'} and follow it exactly. "
        f"Run directory: {run_dir}. Edition id: {run_dir.name}. Mode: {mode}."
    )
    spec = SessionSpec(
        name=f"editor-{mode}-{_now()[:19]}",
        limit="editor",
        profile="desk",
        prompt=prompt,
        cwd=run_dir,
        run_dir=run_dir,
        timeout=timeout,
        model=role.model,
        effort=role.effort,
        max_turns=max_turns,
        add_dirs=(REPO,),
        allowed_desk_actions=EDITOR_ACTIONS,
    )
    return provider.run(spec)


def invoke_writer(
    brief: Path,
    timeout: int,
    config: dict[str, Any] | None = None,
    max_turns: int | None = None,
    *,
    models: DeskModels | None = None,
    pool: ProviderPool | None = None,
    auth: ClaudeAuth | None = None,
    codex_auth: CodexAuth | None = None,
    antigravity_auth: AntigravityAuth | None = None,
) -> SessionResult:
    """One story's writing session: isolated to that story's brief alone, answering with JSON copy.

    On Claude, the default uses `--tools Read` inside `stories/<id>/` with no other directory added.
    On non-Claude providers (Codex, Antigravity), the brief travels inline on stdin into an empty
    temp directory outside the repository with all tools disabled (`text_only`), so the writer has
    zero filesystem or shell access."""
    role, provider = _resolve_role(
        "writer",
        config,
        models,
        pool,
        claude_auth=auth,
        codex_auth=codex_auth,
        antigravity_auth=antigravity_auth,
    )
    run_dir = brief.parents[2]
    name = f"writer-{brief.parent.name}-{_now()[:19]}"
    writer_profile = profile_for("writer", provider.name)
    if writer_profile == "read_dir":
        prompt = (
            f"Read {brief.name} in your working directory and follow its `skill` text exactly. "
            "Your final message is the story JSON and nothing else."
        )
        spec = SessionSpec(
            name=name,
            limit="writer",
            profile="read_dir",
            prompt=prompt,
            cwd=brief.parent,
            run_dir=run_dir,
            timeout=timeout,
            model=role.model,
            effort=role.effort,
            max_turns=max_turns,
        )
        return provider.run(spec)

    brief_text = brief.read_text(encoding="utf8")
    nonce = secrets.token_hex(8)
    prompt = (
        f"Follow the `skill` text inside the JSON brief enclosed between <<<STORY-BRIEF-{nonce}>>> "
        f"and <<<END-STORY-BRIEF-{nonce}>>> exactly. "
        "Your final message must be the story copy as one JSON object and nothing else."
    )
    payload = f"<<<STORY-BRIEF-{nonce}>>>\n{brief_text}\n<<<END-STORY-BRIEF-{nonce}>>>"
    with tempfile.TemporaryDirectory(prefix="writer-") as empty_dir:
        spec = SessionSpec(
            name=name,
            limit="writer",
            profile="text_only",
            prompt=prompt,
            stdin_text=payload,
            cwd=Path(empty_dir),
            run_dir=run_dir,
            timeout=timeout,
            model=role.model,
            effort=role.effort,
            max_turns=max_turns,
        )
        return provider.run(spec)


def invoke_checker(
    run_dir: Path,
    timeout: int,
    config: dict[str, Any] | None = None,
    max_turns: int | None = None,
    *,
    models: DeskModels | None = None,
    pool: ProviderPool | None = None,
    auth: ClaudeAuth | None = None,
    codex_auth: CodexAuth | None = None,
    antigravity_auth: AntigravityAuth | None = None,
) -> SessionResult:
    """Verify every sentence in `check-input.json` against its evidence in a `text_only` session
    started in an empty directory outside the repository. Validates the parsed verdicts against the
    schema, strips any model-emitted `checker` block, stamps authoritative provenance from the
    session record, and writes `verdicts.json` atomically once."""
    role, provider = _resolve_role(
        "checker",
        config,
        models,
        pool,
        claude_auth=auth,
        codex_auth=codex_auth,
        antigravity_auth=antigravity_auth,
    )
    schema_path = run_dir / "sessions" / "verdicts.strict.schema.json"
    schema_path.parent.mkdir(exist_ok=True)
    schema_path.write_text(json.dumps(strict_verdicts_schema(), indent=1) + "\n", encoding="utf8")
    name = f"checker-{_now()[:19]}"

    verifier_text = (EDITORIAL / "VERIFIER.md").read_text(encoding="utf8")
    check_input_text = (run_dir / "check-input.json").read_text(encoding="utf8")
    nonce = secrets.token_hex(8)
    prompt = (
        "Follow the verifier brief below exactly against the `check-input.json` payload enclosed "
        f"between <<<CHECK-INPUT-{nonce}>>> and <<<END-CHECK-INPUT-{nonce}>>>. "
        "Your final message is the verdicts JSON object and nothing else."
    )
    payload = (
        f"{verifier_text}\n\n---\n\n# check-input.json\n\n"
        f"<<<CHECK-INPUT-{nonce}>>>\n{check_input_text}\n<<<END-CHECK-INPUT-{nonce}>>>"
    )
    started_at = _now()
    with tempfile.TemporaryDirectory(prefix="checker-") as empty_dir:
        spec = SessionSpec(
            name=name,
            limit="checker",
            profile="text_only",
            prompt=prompt,
            stdin_text=payload,
            cwd=Path(empty_dir),
            run_dir=run_dir,
            timeout=timeout,
            model=role.model,
            effort=role.effort,
            max_turns=max_turns,
            output_schema=schema_path,
        )
        result = provider.run(spec)

    if isinstance(result.structured_output, dict):
        verdicts_doc: dict[str, Any] = dict(result.structured_output)
    else:
        try:
            verdicts_doc = parse_json_object(str(result.text or ""))
        except ValueError as exc:
            raise RunFailure(
                "verdicts_invalid",
                "the checker's answer is not a JSON object",
                {"record": result.to_record()},
            ) from exc
    verdicts_doc = without_nulls(verdicts_doc)
    verdicts_doc.pop("checker", None)
    errors = validate_verdicts(verdicts_doc)
    if errors:
        raise RunFailure(
            "verdicts_invalid",
            "the checker's verdicts do not match the schema",
            {"errors": errors[:20], "record": result.to_record()},
        )
    checker_meta: dict[str, Any] = {"tool": result.provider, "started_at": started_at}
    resolved_model = result.resolved_model or result.model
    if resolved_model:
        checker_meta["model"] = resolved_model
    verdicts_doc["checker"] = checker_meta
    _write_json_atomic(run_dir / "verdicts.json", verdicts_doc)
    return result


def _git(*args: str) -> None:
    subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True)


def _stray_changes(repo: Path = REPO) -> list[str]:
    """Paths the working tree has changed, relative to the repository root, as git reports them."""
    proc = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo, check=True, capture_output=True, text=True)
    return [line[3:].split(" -> ")[-1] for line in proc.stdout.splitlines() if line.strip()]


# ---------------------------------------------------------------------------------------------------
# The runner


class Runner:
    def __init__(
        self,
        policy: Policy,
        run_dir: Path,
        edition_id: str,
        cutoff: str,
        publish_root: Path,
        registry: Path,
        *,
        ingest: Callable[..., dict[str, Any]] = blocks.ingest,
        publisher: Callable[..., dict[str, Any]] = blocks.publisher,
        editor: Callable[[str, Path, int], SessionResult | dict[str, Any]] = invoke_editor,
        writer: Callable[[Path, int], SessionResult | dict[str, Any]] = invoke_writer,
        checker: Callable[[Path, int], SessionResult | dict[str, Any]] = invoke_checker,
        lookup: Callable[[str], dict[str, Any]] = wikipedia_summary,
        git: Callable[..., None] = _git,
        stray_changes: Callable[[], list[str]] = _stray_changes,
        lock_path: Path = LOCK_PATH,
        collect: bool = True,
        dry_run: bool = False,
        commit: bool = True,
        trial: bool = False,
        repo: Path = REPO,
        notifier: Callable[[str, str], Any] | None = None,
        deliverer: Callable[[Path], dict[str, Any]] | None = None,
        device: bool = False,
        retry: bool = False,
        collect_wait_seconds: int = 30,
        collect_max_attempts: int = 20,
        collect_max_age_minutes: int = 20,
        now: Callable[[], str] = _now,
        models: DeskModels | None = None,
        cli_versions: dict[str, str | None] | None = None,
    ):
        self.collect_wait_seconds = collect_wait_seconds
        self.collect_max_attempts = collect_max_attempts
        self.collect_max_age_minutes = collect_max_age_minutes
        self.now = now
        self.models = models
        self.cli_versions = cli_versions
        self.repo = repo
        self.notifier = notifier
        self.deliverer = deliverer
        self.device = device
        self.retry = retry
        # A run against a publish root that is not the site: it publishes there, and changes none of the
        # paper's own records (the thread registry, the committed archive).
        self.trial = trial
        self.activated_before = False
        self.stray_changes = stray_changes
        self.lock_path = lock_path
        self.policy = policy
        self.run_dir = run_dir
        self.edition_id = edition_id
        self.cutoff = cutoff
        self.publish_root = publish_root
        self.registry = registry
        self.ingest = ingest
        self.publisher = publisher
        self.editor = editor
        self.writer = writer
        self.lookup = lookup
        self._inputs_lock = threading.Lock()
        self.checker = checker
        self.git = git
        self.collect = collect
        self.dry_run = dry_run
        self.commit = commit
        self.started = time.monotonic()
        self.status: dict[str, Any] = {
            "schema_version": 1,
            "edition_id": edition_id,
            "cutoff_at": cutoff,
            "started_at": _now(),
            "dry_run": dry_run,
            "outcome": "running",
            "phases": [],
            "failure": None,
            "published": None,
        }
        if models is not None:
            self.status["roles"] = {
                name: models.role(name).model_dump() for name in ("editor", "writer", "checker")
            }
            if models.same_provider_check:
                self.status["same_provider_check"] = True
        if cli_versions is not None:
            self.status["cli_versions"] = cli_versions
            version_warnings = cli_version_warnings(cli_versions)
            if version_warnings:
                self.status["warnings"] = version_warnings

    # -- bookkeeping ---------------------------------------------------------------------------------

    def _write_status(self) -> None:
        self.status["updated_at"] = _now()
        self.status["elapsed_s"] = round(time.monotonic() - self.started, 1)
        _write_json_atomic(self.run_dir / "status.json", self.status)

    def _phase(self, name: str, **fields: Any) -> dict[str, Any]:
        record = {"name": name, "finished_at": _now(), **fields}
        self.status["phases"].append(record)
        self._write_status()
        return record

    def _remaining(self) -> int:
        return int(self.policy.limits.run_minutes * 60 - (time.monotonic() - self.started))

    def _budget(self, minutes: int) -> int:
        seconds = min(minutes * 60, self._remaining())
        if seconds <= 0:
            raise RunFailure("run_timeout", "the run has used its wall clock", {"limit": "run_minutes"})
        return seconds

    def _read(self, name: str) -> Any:
        path = self.run_dir / name
        if not path.is_file():
            raise RunFailure("phase_output_missing", f"{name} was not written", {"path": str(path)})
        return json.loads(path.read_text(encoding="utf8"))

    def _write(self, name: str, doc: Any) -> Path:
        return write_atomic(self.run_dir / name, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

    def _set_aside(self, name: str) -> None:
        """Move a file no run can use out of the way, keeping it for inspection."""
        path = self.run_dir / name
        path.rename(path.with_name(f"{path.stem}.invalid-{_now().replace(':', '').replace('.', '')}{path.suffix}"))

    def _previous_status(self) -> dict[str, Any]:
        """What an earlier attempt recorded. An unreadable record is set aside and counts as none: block 3
        is asked whether the edition is already published, so nothing is published twice."""
        path = self.run_dir / "status.json"
        if not path.is_file():
            return {}
        try:
            previous = json.loads(path.read_text(encoding="utf8"))
        except ValueError:
            previous = None
        if isinstance(previous, dict):
            return previous
        self._set_aside("status.json")
        self.status.setdefault("warnings", []).append("the previous attempt's status.json was unreadable and is set aside")
        return {}

    # -- phases --------------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        previous = self._previous_status()
        if self.retry and previous.get("outcome") in {"published", "dry_run", "skipped"}:
            self.status = previous
            self.status["outcome"] = "skipped"
            self.status["skipped_reason"] = f"the edition already ended as {previous.get('outcome')}"
            return self.status
        if previous.get("outcome") == "published":
            raise RunFailure("conflict", f"{self.edition_id} is already published; an edition id is used once", {"run": str(self.run_dir)})
        # The history of what went wrong before is kept with the run, not overwritten by the retry.
        if previous.get("failure"):
            self.status["previous_failures"] = [*previous.get("previous_failures", []), {**previous["failure"], "at": previous.get("updated_at")}]
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.status["outcome"] = "failed"
                self.status["failure"] = {"phase": "start", "type": "lock_busy", "message": f"another run holds {self.lock_path}", "details": {"lock": str(self.lock_path)}}
                return self.status
            lock.seek(0)
            lock.truncate()
            lock.write(f"{self.edition_id} {_now()}\n")
            lock.flush()
            return self._run_locked()

    def _run_locked(self) -> dict[str, Any]:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._write_status()
        phase = "start"
        try:
            for phase, step in (
                ("reconcile", self._reconcile),
                ("inputs", self._verify_inputs),
                ("collect", self._collect),
                ("window", self._window),
                ("memory", self._memory),
                ("editor", self._editor),
                ("write", self._write_copy),
                ("check", self._check),
                ("preflight", self._preflight),
                ("publish", self._publish),
                ("receipt", self._receipt),
                ("threads", self._threads),
                ("deliver", self._deliver),
                ("archive", self._archive),
            ):
                if self.activated_before and phase in self.BEFORE_ACTIVATION:
                    self._phase(phase, skipped=True, reason="already_activated")
                    continue
                step()
        except (RunFailure, BlockError) as exc:
            self.status["outcome"] = "failed"
            self.status["failure"] = {"phase": phase, "type": exc.error_type, "message": str(exc), "details": exc.details}
            self._write_status()
            self._notify_failure()
            return self.status
        except Exception as exc:  # noqa: BLE001 -- a run that dies must not leave status.json at "running".
            self.status["outcome"] = "failed"
            self.status["failure"] = {"phase": phase, "type": "internal_error", "message": f"{type(exc).__name__}: {exc}", "details": {"traceback": traceback.format_exc()[-4000:]}}
            self._write_status()
            self._notify_failure()
            return self.status
        if self.status["outcome"] == "running":
            self.status["outcome"] = "dry_run" if self.dry_run else "published"
            self._write_status()
        return self.status

    BEFORE_ACTIVATION = ("inputs", "collect", "window", "memory", "editor", "write", "check", "preflight", "publish")

    def _reconcile(self) -> None:
        """Ask block 3 whether this edition is already activated. If it is, a previous run got as far
        as publishing and failed after; the phases up to the publish are settled and only the ones
        after it run again, each of them idempotent. Publishing twice is impossible anyway: block 3
        refuses a stored edition, so without this step a retry could never finish the delivery."""
        self.activated_before = False
        if self.dry_run:
            self._phase("reconcile", skipped=True)
            return
        try:
            result = self.publisher("receipt", "--publish-root", str(self.publish_root), "--edition", self.edition_id, timeout=self._budget(2))
        except BlockError as exc:
            if exc.error_type in {"resource_not_found", "edition_not_activated"}:
                self._phase("reconcile", activated=False)
                return
            if exc.error_type == "recovery_required":
                raise RunFailure("recovery_required", "block 3 holds a pending publication; run publish_news.sh recover, then retry", {"upstream": exc.details}) from exc
            raise
        if not result.get("activated"):
            self._phase("reconcile", activated=False)
            return
        self.activated_before = True
        self.status["published"] = {
            "edition": str(self.run_dir / "edition-checked.json"),
            "status": "published",
            "device_status": (result.get("receipt") or {}).get("device", {}).get("status"),
            "bundle": {"path": f"n/{self.edition_id}/", "manifest_sha256": result.get("manifest_sha256")},
            "resumed": True,
        }
        self._phase("reconcile", activated=True, sequence=result.get("activation", {}).get("sequence"))

    def _collect(self) -> None:
        """Poll once more so the window is current. The scheduled collector may hold block 1's lock;
        wait for it, and if it never frees, go on with its poll, which is at most an interval old."""
        if not self.collect:
            self._phase("collect", skipped=True)
            return
        # The scheduled collector polls every few minutes; when its last poll is recent enough, a
        # second poll buys nothing and only competes for the lock.
        health = self.ingest("health", timeout=self._budget(2))
        # Every feed that is not known to be failing must have polled recently; one fresh feed says
        # nothing about the rest after an interrupted or partial collection.
        healthy = [f for f in health.get("feeds", []) if not f.get("consecutive_failures")]
        polls = [f.get("last_successful_poll_at") or "" for f in healthy]
        last = min(polls, default="") if polls and all(polls) else ""
        if last:
            age = dt.datetime.fromisoformat(self.now().replace("Z", "+00:00")) - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
            if age <= dt.timedelta(minutes=self.collect_max_age_minutes):
                self._phase("collect", skipped=True, reason="recent_poll", last_poll_at=last, age_minutes=round(age.total_seconds() / 60, 1))
                return
        waited = 0
        while True:
            try:
                result = self.ingest("collect", "--once", timeout=self._budget(15))
                self._phase("collect", status=result.get("status"), waited_attempts=waited)
                return
            except BlockError as exc:
                if exc.error_type != "lock_busy":
                    raise
                waited += 1
                if waited >= self.collect_max_attempts:
                    self._phase("collect", skipped=True, reason="lock_busy", waited_attempts=waited)
                    return
                time.sleep(self.collect_wait_seconds)

    def _window(self) -> None:
        if (self.run_dir / "window.json").is_file():
            self._phase("window", resumed=True)
            return
        cutoff = dt.datetime.fromisoformat(self.cutoff.replace("Z", "+00:00"))
        since = cutoff - dt.timedelta(hours=self.policy.schedule.candidate_window_hours)
        bundle_path = self.run_dir / "bundle"
        if not bundle_path.exists():
            self.ingest("export", "--since", since.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "--until", self.cutoff, "--output", str(bundle_path), timeout=self._budget(10))
        try:
            bundle = load_bundle(bundle_path)
        except BundleError as exc:
            raise RunFailure("bundle_invalid", str(exc)) from exc
        health = self.ingest("health", timeout=self._budget(2))
        feeds = []
        for feed in health["feeds"]:
            outcome = "not_checked" if feed["last_checked_at"] is None else ("failed" if feed.get("consecutive_failures") else "checked")
            feeds.append({"feed_id": feed["feed_id"], "source": feed["source"], "outcome": outcome, "last_checked_at": feed["last_checked_at"]})
        feeds.sort(key=lambda f: f["feed_id"])
        self._write("feeds.json", feeds)
        previous = self._previous_cutoff()
        window = build_window(bundle, self.policy, cutoff=self.cutoff, previous_cutoff=previous)
        write_window(window, self.run_dir)
        self._record_inputs()
        self._phase("window", articles=len(window["articles"]), feeds=len(feeds), failed_feeds=sum(1 for f in feeds if f["outcome"] != "checked"))

    def _previous_cutoff(self) -> str | None:
        memory = build_memory(self.publish_root, self.registry, self.policy, cutoff=self.cutoff)
        return memory["previous_cutoff_at"]

    def _memory(self) -> None:
        memory = build_memory(self.publish_root, self.registry, self.policy, cutoff=self.cutoff)
        write_memory(memory, self.run_dir)
        self._record_inputs()
        self._phase("memory", editions=[e["id"] for e in memory["editions"]], threads=len(memory["threads"]), next_edition_number=memory["next_edition_number"])

    def _edition_on_disk_is_usable(self) -> bool:
        """A resumed run reuses edition.json only when it is a valid contract for this run; anything
        else is set aside so the stories are written again rather than the same failure repeating."""
        path = self.run_dir / "edition.json"
        if not path.is_file():
            return False
        try:
            edition = json.loads(path.read_text(encoding="utf8"))
            usable = not validate_edition(edition) and edition["edition"]["id"] == self.edition_id
        except (json.JSONDecodeError, KeyError, TypeError):
            usable = False
        if not usable:
            self._set_aside("edition.json")
            (self.run_dir / "edition-checked.json").unlink(missing_ok=True)
        return usable

    # -- the desk ----------------------------------------------------------------------------------

    _SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")

    def _selection_problems(self, selection: Any, window: dict[str, Any], memory: dict[str, Any]) -> list[str]:
        """The desk's decision must be complete before a word is written: one lead first, every story
        with a new id, a role, a kicker and sources the window holds, the first of them a scoring
        publisher's, and the edition's presentation and note. The build refuses the same things, but by
        then the copy is written and every retry would meet the same selection."""
        problems: list[str] = []
        if not isinstance(selection, dict) or not isinstance(selection.get("stories"), list) or not selection["stories"]:
            return ["stories: a selection names at least one story"]
        edition = selection.get("edition")
        if not isinstance(edition, dict) or not isinstance(edition.get("presentation"), dict) or not str(edition.get("note") or "").strip():
            problems.append("edition: presentation and note are required")
        by_number = {a["n"]: (a["source"], a["source_id"]) for a in window["articles"]}
        published = {s["id"]: e["id"] for e in memory["editions"] for s in e["stories"]}
        seen: set[str] = set()
        for i, row in enumerate(selection["stories"]):
            where = f"stories[{i}]"
            if not isinstance(row, dict):
                problems.append(f"{where}: not an object")
                continue
            sid = row.get("id")
            if not isinstance(sid, str) or not self._SLUG.match(sid):
                problems.append(f"{where}.id: not a slug")
            elif sid in seen:
                problems.append(f"{where}.id: {sid} is listed twice")
            elif sid in published:
                problems.append(f"{where}.id: {sid} was already published in {published[sid]}; a story id is used once")
            seen.add(str(sid))
            if row.get("role") not in ("lead", "secondary", "brief"):
                problems.append(f"{where}.role: not lead, secondary or brief")
            if not str(row.get("kicker") or "").strip():
                problems.append(f"{where}.kicker: missing")
            for key in ("device", "fallback"):
                if key in row:
                    problems.append(f"{where}.{key}: the kitchen screen is fitted from the copy; the desk leaves this out")
            sources = row.get("sources")
            if not isinstance(sources, list) or not sources:
                problems.append(f"{where}.sources: at least one source")
            else:
                found: list[tuple[str, str]] = []
                for i_ref, ref in enumerate(sources):
                    if isinstance(ref, int):
                        hits = [by_number[ref]] if ref in by_number else []
                        if not hits:
                            problems.append(f"{where}.sources: [{ref}] is not in the window")
                    elif isinstance(ref, str) and ":" in ref:
                        publisher, suffix = ref.split(":", 1)
                        hits = [key for key in by_number.values() if key[0] == publisher and suffix and key[1].endswith(suffix)]
                        if len(hits) != 1:
                            problems.append(f"{where}.sources: {ref!r} names {len(hits)} articles in the window, not one")
                    else:
                        hits = []
                        problems.append(f"{where}.sources: {ref!r} is neither a window number nor publisher:suffix")
                    if len(hits) != 1:
                        continue
                    if hits[0] in found:
                        problems.append(f"{where}.sources: {ref!r} is listed twice")
                    found.append(hits[0])
                    if i_ref == 0 and hits[0][0] not in self.policy.scoring_publishers:
                        problems.append(f"{where}.sources: the first source is the primary and must be a scoring publisher's, not {hits[0][0]}'s")
        roles = [r.get("role") for r in selection["stories"] if isinstance(r, dict)]
        if roles.count("lead") != 1 or roles[0] != "lead":
            problems.append("stories: exactly one lead, first")
        return [*problems, *validate_selection_fields(selection)]

    def _selection(self) -> dict[str, Any]:
        try:
            selection = self._read("selection.json")
        except ValueError as exc:
            raise RunFailure("selection_invalid", "the desk's selection is not JSON", {"problems": [f"selection.json: {exc}"]}) from exc
        problems = self._selection_problems(selection, self._read("window.json"), self._read("memory.json"))
        if problems:
            raise RunFailure("selection_invalid", "the desk's selection is incomplete", {"problems": problems[:10]})
        return selection

    def _desk_on_disk_is_usable(self) -> bool:
        if not all((self.run_dir / name).is_file() for name in ("selection.json", "NOTES.md")):
            return False
        try:
            self._selection()
        except RunFailure:
            return False
        return True

    def _set_aside_refused_selection(self) -> None:
        """The desk continues from the files it finds, so a refused selection must not be among them. The
        reasons take its place, for the next session to read."""
        if not (self.run_dir / "selection.json").is_file():
            return
        try:
            self._selection()
        except RunFailure as exc:
            if exc.error_type != "selection_invalid":
                raise
            self._write(self.SELECTION_PROBLEMS, {"schema_version": 1, "problems": exc.details["problems"]})
            self._set_aside("selection.json")

    def _editor(self) -> None:
        """The desk session: it reads, clusters, selects and keeps the log. It writes no copy. A selection
        the runner refuses goes back once, with the reasons; the second session keeps the clusters and
        the ranking and only selects again."""
        if self._desk_on_disk_is_usable():
            self._phase("editor", resumed=True)
            return
        extra: dict[str, Any] = {}
        for attempt in (1, 2):
            self._set_aside_refused_selection()
            raw = self._session(lambda: self.editor("desk", self.run_dir, self._budget(self.policy.limits.editor_minutes)))
            record = _to_record(raw)
            try:
                selection = self._selection()
                break
            except RunFailure as exc:
                if exc.error_type != "selection_invalid" or attempt == 2:
                    raise
                extra["refused"] = exc.details["problems"]
        (self.run_dir / self.SELECTION_PROBLEMS).unlink(missing_ok=True)
        if record.get("provider"):
            extra["provider"] = record["provider"]
        if record.get("resolved_model") or record.get("model"):
            extra["model"] = record.get("resolved_model") or record.get("model")
        self._phase("editor", session=record, stories=len(selection["stories"]), **extra)

    # -- the writers ---------------------------------------------------------------------------------

    @staticmethod
    def _guidelines_text() -> str:
        """The two writing sections of the architecture document, as text for the brief."""
        text = (REPO / "docs" / "editorial-architecture.md").read_text(encoding="utf8")
        start = text.index("## Writing must remain attached to source evidence")
        end = text.index("## The check", start)
        return text[start:end].strip()

    @staticmethod
    def _golden_story(role: str) -> dict[str, Any]:
        spec = json.loads(GOLDEN_SPEC.read_text(encoding="utf8"))
        story = next(s for s in spec["stories"] if s["role"] == role)
        return {k: v for k, v in story.items() if k not in ("id", "sources")}

    def _budget_for(self, role: str) -> dict[str, Any]:
        budgets = self.policy.budgets
        if role == "lead":
            return {"words": budgets.lead_words, "variants": ["extended", "standard", "short"], "callouts_max": 3}
        if role == "secondary":
            return {"words": budgets.secondary_words, "variants": ["standard", "short"], "callouts_max": 1}
        return {"words": [1, budgets.brief_words], "variants": ["lede"], "callouts_max": 0}

    def _brief(self, row: dict[str, Any], window: dict[str, Any], mode: str, extra: dict[str, Any]) -> dict[str, Any]:
        """Everything a writer gets: this story's evidence, its role and budget, the voice to match,
        and where the guidelines are. Nothing from any other story."""
        by_number = {a["n"]: a for a in window["articles"]}
        articles = []
        for i, ref in enumerate(row["sources"]):
            a = by_number.get(ref) if isinstance(ref, int) else next((x for x in window["articles"] if x["source"] == ref.split(":", 1)[0] and x["source_id"].endswith(ref.split(":", 1)[1])), None)
            if a is None:
                raise RunFailure("selection_invalid", f"{row['id']}: source {ref!r} is not in the window")
            articles.append({
                "ref": ref, "source": a["source"], "status": a["status"], "primary": i == 0, "title": a["title"],
                "description": a.get("description"), "authors": a.get("authors") or [], "categories": a.get("categories") or [],
                "language": a.get("language"), "published_at": a["published_at"], "url": a["url"], "wire": a.get("wire"),
            })
        date = edition_date_for(self.cutoff, self.policy)
        return {
            "schema_version": 1,
            "mode": mode,
            "edition": {"id": self.edition_id, "date": date, "cutoff_at": self.cutoff, "timezone": self.policy.timezone},
            "story": {k: row[k] for k in ("id", "role", "kicker", "kicker_secondary") if k in row},
            "budget": self._budget_for(row["role"]),
            "articles": articles,
            "example": self._golden_story(row["role"]),
            "skill": WRITER_SKILL.read_text(encoding="utf8"),
            "style": (EDITORIAL / "STYLE.md").read_text(encoding="utf8"),
            "guidelines": self._guidelines_text(),
            **extra,
        }

    @staticmethod
    def _write_json_atomic(path: Path, doc: Any) -> None:
        _write_json_atomic(path, doc)

    @staticmethod
    def _parse_copy(text: str) -> dict[str, Any]:
        """The writer's final message, as JSON: bare, or fenced, or with words around it."""
        return parse_json_object(text)

    def _record_one_input(self, path: Path) -> None:
        """Add one runner-written file to the record without re-reading the rest: the baseline the
        session guard compares against must not move while sessions are running."""
        with self._inputs_lock:
            record_path = self.run_dir / self.INPUTS_RECORD
            recorded = json.loads(record_path.read_text(encoding="utf8")) if record_path.is_file() else {}
            recorded[path.relative_to(self.run_dir).as_posix()] = _digest(path)
            self._write(self.INPUTS_RECORD, recorded)

    def _write_one(self, row: dict[str, Any], brief_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Run one story's session, twice at most: a second attempt carries the first one's problem.
        Each attempt takes its wall clock from what the run has left at that moment."""
        records: list[dict[str, Any]] = []
        problems: list[str] = []
        path = brief_path
        for attempt in (1, 2):
            if problems:
                # The first brief stays as recorded; the second attempt reads a sibling that carries the
                # problem, recorded as one more input before the session starts.
                brief = json.loads(brief_path.read_text(encoding="utf8"))
                brief["previous_answer_problems"] = problems
                path = brief_path.with_name("brief-retry.json")
                self._write_json_atomic(path, brief)
                self._record_one_input(path)
            raw = self.writer(path, self._budget(self.policy.limits.writer_minutes))
            record = _to_record(raw)
            records.append(record)
            try:
                copy = self._parse_copy(str(record.get("result") or ""))
            except ValueError as exc:
                problems = [str(exc)]
                continue
            problems = validate_story_copy(copy, row["role"])
            if not problems:
                return copy, records
        raise RunFailure("writer_failed", f"{row['id']}: the writer's answer is not usable copy", {"problems": problems[:10], "attempts": len(records)})

    def _write_stories(self, rows: list[dict[str, Any]], mode: str, extra: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Write briefs, then run the sessions a few at a time. The briefs are runner inputs: they are
        recorded before any session starts and checked after all of them end."""
        window = self._read("window.json")
        briefs: dict[str, Path] = {}
        for row in rows:
            story_dir = self.run_dir / "stories" / row["id"]
            story_dir.mkdir(parents=True, exist_ok=True)
            brief_path = story_dir / "brief.json"
            self._write_json_atomic(brief_path, self._brief(row, window, mode, extra.get(row["id"], {})))
            briefs[row["id"]] = brief_path
        self._record_inputs()
        sessions: dict[str, list[dict[str, Any]]] = {}

        def run_all() -> None:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, self.policy.limits.writer_concurrency)) as pool:
                futures = {pool.submit(self._write_one, row, briefs[row["id"]]): row for row in rows}
                failure: BaseException | None = None
                for future in concurrent.futures.as_completed(futures):
                    row = futures[future]
                    try:
                        copy, records = future.result()
                    except BaseException as exc:  # noqa: BLE001 -- the first failure stops the phase; the rest finish.
                        failure = failure or exc
                        continue
                    sessions[row["id"]] = records
                    self._write_json_atomic(self.run_dir / "stories" / row["id"] / "story.json", copy)
                if failure:
                    raise failure

        self._session(run_all)
        flat = [r for v in sessions.values() for r in v]
        costs = [r["total_cost_usd"] for r in flat if r.get("total_cost_usd") is not None]
        usage_totals: dict[str, int] = {}
        for r in flat:
            for k, val in (r.get("usage") or {}).items():
                if isinstance(val, int):
                    usage_totals[k] = usage_totals.get(k, 0) + val
        summary: dict[str, Any] = {
            "stories": len(rows),
            "sessions": len(flat),
            "cost_usd": round(sum(costs), 4) if costs else None,
        }
        if usage_totals:
            summary["usage"] = usage_totals
        if self.models is not None:
            summary["provider"] = self.models.writer.provider
            resolved_model = next(
                (r.get("resolved_model") or r.get("model") for r in flat if r.get("resolved_model") or r.get("model")),
                self.models.writer.model,
            )
            if resolved_model:
                summary["model"] = resolved_model
        elif flat and flat[0].get("provider"):
            summary["provider"] = flat[0]["provider"]
            if flat[0].get("resolved_model") or flat[0].get("model"):
                summary["model"] = flat[0].get("resolved_model") or flat[0].get("model")
        return summary

    def _assemble_and_build(self) -> dict[str, Any]:
        """spec.json from the selection and the stories on disk, then the contract, in the runner's hands."""
        selection = self._selection()
        window = self._read("window.json")
        memory = self._read("memory.json")
        feeds = self._read("feeds.json")
        date = edition_date_for(self.cutoff, self.policy)
        stories = []
        for row in selection["stories"]:
            copy = json.loads((self.run_dir / "stories" / row["id"] / "story.json").read_text(encoding="utf8"))
            stories.append(spec_story(row, copy))
        spec = {
            "edition": {
                "id": self.edition_id,
                "number": memory["next_edition_number"],
                "name": f"{dt.date.fromisoformat(date):%A} edition",
                "date": date,
                "cutoff_at": self.cutoff,
                "checked_from": window["window"]["since"],
                "input_id": window["bundle"]["input_id"],
                "presentation": selection["edition"]["presentation"],
                "note": selection["edition"]["note"],
            },
            "stories": stories,
        }
        self._write("spec.json", spec)
        try:
            bundle = load_bundle(self.run_dir / "bundle")
        except BundleError as exc:
            raise RunFailure("bundle_invalid", str(exc)) from exc
        edition = build_edition(
            spec, bundle, feeds, window=window, memory=memory,
            scoring=set(self.policy.scoring_publishers), corroborating=set(self.policy.corroborating_publishers),
            wire_agencies=self.policy.wire_agencies,
        )
        write_edition(edition, self.run_dir / "edition.json")
        return edition

    def _build_with_repair(self, mode: str, extra: dict[str, dict[str, Any]], rewritten: set[str]) -> dict[str, Any]:
        """Build; when the build names a story's copy as the problem, that story is written once more
        with the problem in its brief, then the build runs again. Anything else fails the run."""
        selection = self._selection()
        rows = {r["id"]: r for r in selection["stories"]}
        for _ in range(len(rows) + 1):
            try:
                return self._assemble_and_build()
            except BuildError as exc:
                message = str(exc)
                story_id = message.split(":", 1)[0]
                if story_id in rows and story_id not in rewritten:
                    rewritten.add(story_id)
                    self._write_stories([rows[story_id]], mode, {story_id: {**extra.get(story_id, {}), "build_problem": message}})
                    continue
                raise RunFailure("contract_invalid", "the stories do not build into a valid edition", {"problem": message}) from exc
        raise RunFailure("contract_invalid", "the stories do not build into a valid edition", {})

    def _write_copy(self) -> None:
        """One session per story, each with that story's evidence alone, then the spec and the contract."""
        if self._edition_on_disk_is_usable():
            self._phase("write", resumed=True)
            return
        selection = self._selection()
        window = self._read("window.json")
        todo = [row for row in selection["stories"] if not self._story_on_disk_is_usable(row, window)]
        summary = self._write_stories(todo, "write", {}) if todo else {"stories": 0, "sessions": 0, "cost_usd": None}
        self._build_with_repair("write", {}, set())
        self._phase("write", **summary, resumed_stories=len(selection["stories"]) - len(todo))

    def _story_on_disk_is_usable(self, row: dict[str, Any], window: dict[str, Any]) -> bool:
        """A story written by an earlier attempt is reused only when it is valid copy for its role and
        was written from the brief this run would write now; anything else is set aside and the story
        is written again."""
        story_dir = self.run_dir / "stories" / row["id"]
        story_path, brief_path = story_dir / "story.json", story_dir / "brief.json"
        if not (story_path.is_file() and brief_path.is_file()):
            return False
        usable = False
        try:
            same_brief = json.loads(brief_path.read_text(encoding="utf8")) == self._brief(row, window, "write", {})
            copy = json.loads(story_path.read_text(encoding="utf8"))
            usable = same_brief and not validate_story_copy(copy, row["role"])
        except (json.JSONDecodeError, RunFailure, TypeError):
            usable = False
        if not usable:
            story_path.rename(story_dir / f"story.invalid-{_now().replace(':', '').replace('.', '')}.json")
        return usable

    def _rewrite(self, story_ids: list[str]) -> None:
        """A send-back: only the named stories are written again, with their strikes in the brief."""
        selection = self._selection()
        send_back = self._read("send-back.json")
        check_input_doc = self._read("check-input.json")
        text_by = {(s["id"], v["location"], v["sentence"]): v["text"] for s in check_input_doc["stories"] for v in s["sentences"]}
        extra: dict[str, dict[str, Any]] = {}
        for sid in story_ids:
            strikes = [
                {"location": v["location"], "sentence": v["sentence"], "text": text_by.get((sid, v["location"], v["sentence"])), "reason": v.get("reason")}
                for v in [*send_back["strikes"], *send_back.get("glosses_removed", [])] if v["story"] == sid
            ]
            previous = json.loads((self.run_dir / "stories" / sid / "story.json").read_text(encoding="utf8"))
            extra[sid] = {"strikes": strikes, "previous": previous}
            lookups_path = self.run_dir / "stories" / sid / "lookups.json"
            if lookups_path.is_file():
                extra[sid]["lookups"] = [{k: v for k, v in row.items() if k in ("term", "definition", "requested", "status", "title")} for row in json.loads(lookups_path.read_text(encoding="utf8"))]
        rows = [r for r in selection["stories"] if r["id"] in story_ids]
        self._write_stories(rows, "revise", extra)
        self._build_with_repair("revise", extra, set())

    def _verdicts_on_disk_for(self, check_input_doc: dict[str, Any]) -> bool:
        """True when a previous, interrupted run already had this exact check input checked, and the
        verdicts it left are complete and valid; invalid verdicts are never reused, so a retry asks
        the checker again instead of failing the same way."""
        previous = self.run_dir / "check-input.json"
        verdicts = self.run_dir / "verdicts.json"
        if not (previous.is_file() and verdicts.is_file()):
            return False
        try:
            if json.loads(previous.read_text(encoding="utf8")) != check_input_doc:
                return False
            doc = without_nulls(json.loads(verdicts.read_text(encoding="utf8")))
            if validate_verdicts(doc) or doc.get("edition_id") != check_input_doc["edition_id"]:
                return False
            return not any(coverage_problems(check_input_doc, doc).values())
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return False

    def _references(self, edition: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """For every explanation a writer declared, the Wikipedia summary that should confirm it, fetched
        by the runner and kept beside the story as lookups.json. A lookup that fails leaves no reference
        row, and the checker then treats the explanation as the unsupported fact it is."""
        references: dict[str, list[dict[str, Any]]] = {}
        for story in edition["stories"]:
            story_dir = self.run_dir / "stories" / story["id"]
            story_path = story_dir / "story.json"
            if not story_path.is_file():
                continue
            definitions = json.loads(story_path.read_text(encoding="utf8")).get("definitions") or []
            if not definitions:
                continue
            lookups_path = story_dir / "lookups.json"
            existing = {}
            if lookups_path.is_file():
                try:
                    existing = {row["requested"]: row for row in json.loads(lookups_path.read_text(encoding="utf8"))}
                except (json.JSONDecodeError, KeyError, TypeError):
                    existing = {}
            rows = []
            for definition in definitions:
                title = definition["wikipedia"]
                row = existing.get(title)
                if row is None or row.get("status") != "found":
                    row = self.lookup(title)
                    row["fetched_at"] = _now()
                rows.append({**row, "term": definition["term"], "definition": definition["definition"]})
            self._write_json_atomic(lookups_path, rows)
            references[story["id"]] = rows
        return references

    def _check_once(self, edition: dict[str, Any], final: bool, resume: bool = False, carried: dict[str, Any] | None = None, only: list[str] | None = None) -> dict[str, Any]:
        """One round of the check. The first round reads the whole edition. A round after a send-back
        reads only the stories that were written again (`only`); every other story keeps the verdicts
        it already has (`carried`), so a story that stood cannot fall to a second reading of copy
        nobody changed."""
        window = self._read("window.json")
        references = self._references(edition)
        whole = check_input(edition, window, references)
        check_input_doc = whole if only is None else {**whole, "stories": [s for s in whole["stories"] if s["id"] in only]}
        check_record: dict[str, Any] | None = None
        check_started_at: str | None = None
        if resume and self._verdicts_on_disk_for(check_input_doc):
            self.resumed_checks += 1
            self._record_inputs()
        else:
            self._write("check-input.json", check_input_doc)
            self._record_inputs()
            (self.run_dir / "verdicts.json").unlink(missing_ok=True)
            check_started_at = _now()
            raw = self._session(lambda: self.checker(self.run_dir, self._budget(self.policy.limits.checker_minutes)))
            check_record = _to_record(raw)
        verdicts = without_nulls(self._read("verdicts.json"))
        if check_record and check_record.get("provider"):
            existing_started = (
                verdicts.get("checker", {}).get("started_at")
                if isinstance(verdicts.get("checker"), dict)
                and verdicts.get("checker", {}).get("tool") == check_record["provider"]
                else None
            )
            checker_meta: dict[str, Any] = {"tool": check_record["provider"]}
            resolved_model = check_record.get("resolved_model") or check_record.get("model")
            if resolved_model:
                checker_meta["model"] = resolved_model
            if existing_started or check_started_at:
                checker_meta["started_at"] = existing_started or check_started_at
            verdicts["checker"] = checker_meta
            self._write("verdicts.json", verdicts)
        if verdicts.get("edition_id") != edition["edition"]["id"]:
            raise RunFailure("verdicts_invalid", "the verdicts name a different edition")
        try:
            coverage = coverage_problems(check_input_doc, verdicts)
        except (KeyError, TypeError) as exc:
            raise RunFailure("verdicts_invalid", f"the verdicts are malformed: {exc}") from exc
        if any(coverage.values()):
            raise RunFailure("verdicts_invalid", "the verdicts do not cover the check input sentence for sentence, once each", {k: v[:20] for k, v in coverage.items()})
        if only is not None and carried is not None:
            # The record left on disk is the whole edition's: its check input, and one verdict per
            # sentence, the carried ones for the stories that were not read again.
            by_id = {s["id"]: s for s in carried["stories"] if s["id"] not in only} | {s["id"]: s for s in verdicts["stories"]}
            verdicts = {**verdicts, "stories": [by_id[s["id"]] for s in whole["stories"] if s["id"] in by_id]}
            if any(coverage_problems(whole, verdicts).values()):
                raise RunFailure("verdicts_invalid", "the carried verdicts no longer cover the edition sentence for sentence")
            self._write("check-input.json", whole)
            self._record_inputs()
            self._write("verdicts.json", verdicts)
        try:
            result = apply_verdicts(edition, verdicts, min_words=self.policy.limits.story_stands_min_words, final=final, references=references)
        except ValueError as exc:
            raise RunFailure("verdicts_invalid", str(exc)) from exc
        self._write("send-back.json", send_back_doc(edition["edition"]["id"], result))
        return {**result, "verdicts": verdicts, "references": references}

    def _check(self) -> None:
        edition = self._read("edition.json")
        self.resumed_checks = 0
        rounds = 0
        # Only the first round may pick up an interrupted run's verdicts; a send-back is always re-checked.
        result = self._check_once(edition, final=False, resume=True)
        rounds += 1
        sent_back = list(result["send_back"])
        for _ in range(self.policy.limits.check_send_backs):
            if not result["send_back"]:
                break
            before = edition
            rewritten = list(result["send_back"])
            # Kept for the record. A resumed run may be reading verdicts a second round already
            # merged, and those must not replace the first round's.
            if rounds == 1 and not (self.resumed_checks and (self.run_dir / "verdicts-round1.json").is_file()):
                self._write("verdicts-round1.json", result["verdicts"])
            self._rewrite(rewritten)
            edition = self._read("edition.json")
            problems = validate_edition(edition)
            if problems:
                raise RunFailure("contract_invalid", "the revised edition fails the contract", {"problems": problems[:10]})
            if edition["edition"]["id"] != self.edition_id:
                raise RunFailure("conflict", "the send-back changed the edition id", {"edition": edition["edition"]["id"]})
            # A send-back may change only the stories that were sent back.
            untouched = {s["id"]: s for s in before["stories"] if s["id"] not in result["send_back"]}
            after = {s["id"]: s for s in edition["stories"]}
            changed = sorted(sid for sid, story in untouched.items() if after.get(sid) != story)
            missing = sorted(sid for sid in untouched if sid not in after)
            if changed or missing:
                raise RunFailure("send_back_overreach", "the send-back changed stories that were not sent back", {"changed": changed[:20], "missing": missing[:20]})
            result = self._check_once(edition, final=True, carried=result["verdicts"], only=rewritten)
            rounds += 1
        if result["send_back"]:
            # The send-back budget is spent: the stories that still do not stand fall to a headline.
            result = apply_verdicts(edition, result["verdicts"], min_words=self.policy.limits.story_stands_min_words, final=True, references=result["references"])
        problems = validate_edition(result["edition"])
        if problems:
            raise RunFailure("contract_invalid", "the struck edition fails the contract", {"problems": problems[:10]})
        self._write("edition-checked.json", result["edition"])
        check_extra: dict[str, Any] = {}
        checker_meta = (result.get("verdicts") or {}).get("checker") or {}
        if checker_meta.get("tool"):
            check_extra["provider"] = checker_meta["tool"]
        if checker_meta.get("model"):
            check_extra["model"] = checker_meta["model"]
        self._phase("check", rounds=rounds, struck=result["struck"], send_back=sent_back, fallen=result["fallen"], resumed=self.resumed_checks > 0, **check_extra)

    def _preflight(self) -> None:
        self.publisher("validate", "--edition", str(self.run_dir / "edition-checked.json"), timeout=self._budget(2))
        self._phase("preflight", valid=True)

    def _publish(self) -> None:
        """The web edition, and the device page when the desk config asks for it. The desk makes no
        device decisions either way: block 3 fits the page from the same contract, and a device failure
        degrades the publish to web-only rather than stopping it."""
        args = ["--edition", str(self.run_dir / "edition-checked.json"), "--publish-root", str(self.publish_root)]
        if not self.device:
            args.append("--skip-device")
        if self.dry_run:
            args.append("--dry-run")
        result = self.publisher("publish", *args, timeout=self._budget(15))
        self.status["published"] = {
            "edition": str(self.run_dir / "edition-checked.json"),
            "status": result.get("status"),
            "device_status": result.get("device_status"),
            "bundle": result.get("bundle"),
        }
        self._phase("publish", status=result.get("status"), device_status=result.get("device_status"))

    # Files the runner writes and the sessions only read: the evidence the checker is judged against.
    INPUT_FILES = ("window.json", "window.md", "window-linked.md", "memory.json", "feeds.json", "check-input.json")
    INPUTS_RECORD = "inputs.json"
    # Why the runner refused the desk's last selection, for the session that selects again.
    SELECTION_PROBLEMS = "selection-problems.json"
    # What the sessions produce. When the evidence is found changed, these go with it: they were
    # made beside evidence that can no longer be trusted.
    MODEL_OUTPUTS = (
        "clusters.json", "clusters-checked.json", "ranking.json", "selection.json", SELECTION_PROBLEMS, "spec.json",
        "edition.json", "edition-checked.json", "NOTES.md", "verdicts.json", "verdicts-round1.json", "send-back.json", "stories",
    )

    def _input_digests(self) -> dict[str, str | None]:
        digests: dict[str, str | None] = {name: _digest(self.run_dir / name) for name in self.INPUT_FILES}
        bundle = self.run_dir / "bundle"
        if bundle.is_dir():
            for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
                digests[path.relative_to(self.run_dir).as_posix()] = _digest(path)
        for pattern in ("*/brief*.json", "*/lookups.json"):
            for path in sorted((self.run_dir / "stories").glob(pattern)):
                digests[path.relative_to(self.run_dir).as_posix()] = _digest(path)
        return digests

    def _record_inputs(self) -> None:
        """The runner's record of what it wrote. A session and a later run are both judged against it."""
        present = {k: v for k, v in self._input_digests().items() if v is not None}
        self._write(self.INPUTS_RECORD, present)

    def _verify_inputs(self) -> None:
        """At the start of a run: the inputs on disk must be the ones the runner recorded. Anything
        else, however it got there, is quarantined with the artifacts made beside it, so the run
        rebuilds from the verified source rather than adopting changed bytes as its baseline."""
        record_path = self.run_dir / self.INPUTS_RECORD
        if not record_path.is_file():
            self._phase("inputs", recorded=False)
            return
        recorded = json.loads(record_path.read_text(encoding="utf8"))
        current = self._input_digests()
        modified = sorted(p for p, digest in recorded.items() if current.get(p) is not None and current.get(p) != digest)
        if modified:
            quarantine = self._quarantine()
            raise RunFailure("input_modified", "the run's inputs changed since the runner wrote them; they are quarantined and the run starts again", {"paths": modified[:20], "quarantine": str(quarantine)})
        self._phase("inputs", recorded=True, files=len(recorded))

    def _quarantine(self) -> Path:
        """Move every input and every model output of this run aside, keeping them for inspection."""
        target = self.run_dir / f"quarantine-{_now().replace(':', '').replace('.', '')}"
        target.mkdir()
        names = [*self.INPUT_FILES, "bundle", *self.MODEL_OUTPUTS, self.INPUTS_RECORD]
        for name in names:
            path = self.run_dir / name
            if path.exists():
                path.rename(target / name)
        return target

    def _protected_state(self) -> dict[str, str | None]:
        """Desk state outside git that a session must not touch: the thread registry."""
        try:
            key = self.registry.relative_to(self.repo).as_posix()
        except ValueError:
            key = str(self.registry)
        return {key: _digest(self.registry)}

    def _tree_digests(self) -> dict[str, str | None]:
        """The working tree's changed paths with their content, plus protected state outside git, so a
        session rewriting a file the owner already had open, or reverting it to the committed text,
        or touching desk state git ignores, is caught."""
        try:
            run_prefix = self.run_dir.relative_to(self.repo).as_posix() + "/"
        except ValueError:
            run_prefix = None
        digests = {p: _digest(self.repo / p) for p in self.stray_changes() if run_prefix is None or not p.startswith(run_prefix)}
        digests.update(self._protected_state())
        return digests

    def _session(self, call: Callable[[], Any]) -> Any:
        """Run a model session and refuse to go on if it wrote where it may not.

        Two comparisons bracket the session, and both run whatever the session's outcome. Outside the
        run directory, the set of changed paths and their contents must be the same afterwards (a path
        that vanished from the changed set was reverted, which counts). Inside it, the runner-owned
        inputs must be byte-identical to the runner's record; if not, they and everything made beside
        them are quarantined so the next run rebuilds from the verified source."""
        tree_before = self._tree_digests()
        failure: BaseException | None = None
        result = None
        try:
            result = call()
        except Exception as exc:  # noqa: BLE001 -- checked below, then re-raised.
            failure = exc
        tree_after = self._tree_digests()
        missing = object()
        stray = sorted(p for p in set(tree_before) | set(tree_after) if tree_before.get(p, missing) != tree_after.get(p, missing))
        if stray:
            details: dict[str, Any] = {"paths": stray[:20]}
            if isinstance(failure, RunFailure):
                details["after"] = failure.error_type
            elif failure:
                details["after"] = f"{type(failure).__name__}: {failure}"
            raise RunFailure("stray_edits", "the session wrote outside the run directory; sessions may only write there", details)
        record_path = self.run_dir / self.INPUTS_RECORD
        recorded = json.loads(record_path.read_text(encoding="utf8")) if record_path.is_file() else {}
        current = self._input_digests()
        modified = sorted(p for p, digest in recorded.items() if current.get(p) != digest)
        if modified:
            quarantine = self._quarantine()
            raise RunFailure("input_modified", "the session changed the runner's inputs; the evidence must stay as it was frozen, so it and the session's work are quarantined", {"paths": modified[:20], "quarantine": str(quarantine)})
        if failure:
            raise failure
        return result

    def _receipt(self) -> None:
        if self.dry_run:
            self._phase("receipt", skipped=True)
            return
        result = self.publisher("receipt", "--publish-root", str(self.publish_root), "--edition", self.edition_id, timeout=self._budget(2))
        if not result.get("activated"):
            raise RunFailure("not_activated", "block 3 holds no activated receipt for the edition", {"result": result})
        self.status["published"]["receipt"] = {"sequence": result.get("activation", {}).get("sequence"), "manifest_sha256": result.get("manifest_sha256"), "web_story_ids": result["receipt"]["web"]["story_ids"]}
        self._phase("receipt", activated=True, web_stories=len(result["receipt"]["web"]["story_ids"]))

    def _threads(self) -> None:
        """Advance the thread registry from the web set of an activated receipt, never earlier."""
        if self.dry_run or self.trial:
            self._phase("threads", skipped=True, **({"reason": "trial"} if self.trial else {}))
            return
        published = set(self.status["published"]["receipt"]["web_story_ids"])
        selection = self._read("selection.json") if (self.run_dir / "selection.json").is_file() else {"stories": []}
        checked = self._read("clusters-checked.json") if (self.run_dir / "clusters-checked.json").is_file() else {"clusters": []}
        ranking = self._read("ranking.json") if (self.run_dir / "ranking.json").is_file() else {"candidates": []}
        clusters = {c["id"]: c for c in checked["clusters"]}
        breadth = {c["id"]: c.get("breadth", 0) for c in ranking["candidates"]}
        registry = load_registry(self.registry)
        by_id = {t["id"]: t for t in registry["threads"]}
        date = edition_date_for(self.cutoff, self.policy)
        touched = 0
        for story in selection["stories"]:
            if story["id"] not in published:
                continue
            cluster = clusters.get(story.get("cluster"))
            thread = thread_ref((cluster or {}).get("thread"))
            if thread is None:
                continue
            tid, description = thread
            row = by_id.get(tid)
            if row is None:
                row = {"id": tid, "description": description or tid, "opened_edition_id": self.edition_id, "last_edition_id": None, "last_seen_date": date, "peak_breadth": 0, "story_ids": []}
                by_id[tid] = row
                registry["threads"].append(row)
            row["last_edition_id"] = self.edition_id
            row["last_seen_date"] = date
            row["peak_breadth"] = max(row.get("peak_breadth", 0), breadth.get(story.get("cluster"), 0))
            if story["id"] not in row["story_ids"]:
                row["story_ids"].append(story["id"])
            touched += 1
        save_registry(self.registry, registry)
        self._phase("threads", touched=touched, total=len(registry["threads"]))

    def _notify_failure(self) -> None:
        if not self.notifier:
            return
        failure = self.status["failure"] or {}
        subject = f"Copenhagen Daily: {self.edition_id} failed in {failure.get('phase')}"
        if self.status.get("published"):
            standing = (
                "The edition is activated in the newsroom's store but the steps after it did not complete, so the site may still show "
                "the previous edition. A retry resumes from the failed step without publishing again."
            )
        else:
            standing = "The last activated edition stays in place. A retry runs later in the morning; after that, read the status and rerun by hand."
        body = (
            f"Edition {self.edition_id} stopped in phase {failure.get('phase')}: {failure.get('type')}.\n"
            f"{failure.get('message')}\n\nRun directory: {self.run_dir}\nStatus: {self.run_dir / 'status.json'}\n{standing}"
        )
        try:
            self.notifier(subject, body)
        except Exception as exc:  # noqa: BLE001 -- a failed notification must not hide the failure it reports.
            sys.stderr.write(f"notification failed: {exc}\n")

    def _deliver(self) -> None:
        if self.dry_run or self.deliverer is None:
            self._phase("deliver", skipped=True)
            return
        result = self.deliverer(self.publish_root)
        self._phase("deliver", **(result or {}))

    def _archive(self) -> None:
        if self.trial and not self.dry_run:
            self._phase("archive", skipped=True, reason="trial", bundles_discarded=self._discard_bundles())
            return
        if self.dry_run or not self.commit:
            self._phase("archive", skipped=True)
            return
        try:
            relative = self.run_dir.relative_to(self.repo)
        except ValueError:
            self._phase("archive", skipped=True, reason="run directory outside the repository")
            return
        # The status committed with the run is the final one, so the outcome is settled here.
        self.status["outcome"] = "published"
        discarded = self._discard_bundles()
        self.status["phases"].append({"name": "archive", "finished_at": _now(), "committed": len([n for n in SMALL_FILES if (self.run_dir / n).exists()]), "bundles_discarded": discarded})
        self._write_status()
        paths = [str(relative / name) for name in SMALL_FILES if (self.run_dir / name).exists()]
        self.git("add", *paths)
        # Only the run's own files: anything else the owner had staged stays staged, uncommitted.
        self.git("commit", "-q", "--only", "-m", f"Archive the {self.edition_id} edition", "--", *paths)


    def _discard_bundles(self) -> int:
        """Remove block 1's export bundle from this run and from every earlier run that ended published.
        A bundle is a few hundred megabytes that nothing reads once the edition is built and checked;
        the window and the committed files keep what the record needs. A failed run keeps its bundle
        so a retry can resume. Returns how many were removed."""
        import shutil

        removed = 0
        for run_dir in sorted(self.run_dir.parent.glob("*/")):
            bundle = run_dir / "bundle"
            if not bundle.is_dir():
                continue
            if run_dir != self.run_dir:
                status_path = run_dir / "status.json"
                if not status_path.is_file():
                    continue
                try:
                    if json.loads(status_path.read_text(encoding="utf8")).get("outcome") != "published":
                        continue
                except json.JSONDecodeError:
                    continue
            shutil.rmtree(bundle, ignore_errors=True)
            removed += 1
        return removed


def run_edition(args: Any, policy: Policy) -> dict[str, Any]:
    config = load_desk_config()
    models = parse_desk_models(config).with_overrides(
        writer_provider=getattr(args, "writer", None),
        writer_model=getattr(args, "writer_model", None),
        checker_provider=getattr(args, "checker", None),
        checker_model=getattr(args, "checker_model", None),
    )
    cutoff = args.cutoff or cutoff_for(dt.datetime.now(zoneinfo.ZoneInfo(policy.timezone)).date().isoformat(), policy)
    if "." not in cutoff:
        cutoff = cutoff.replace("Z", ".000000Z")
    edition_id = args.edition or f"{edition_date_for(cutoff, policy)}-{policy.schedule.edition}"
    publish_root = publish_root_of(config, args.publish_root)
    trial = not is_live_root(publish_root, config)
    notifier = lambda subject, body: notify(subject, body, config.get("notify") or {})  # noqa: E731
    pool = build_provider_pool(models, notifier=notifier, edition_id=edition_id)
    cli_versions = {name: prov.version() for name, prov in pool.providers.items()}
    runner = Runner(
        policy=policy,
        # A trial's files stay out of the paper's runs: a trial of today's edition would otherwise be
        # taken for the paper itself, and the morning run would refuse to publish.
        run_dir=(VAR / "trials" if trial else RUNS) / edition_id,
        edition_id=edition_id,
        cutoff=cutoff,
        publish_root=publish_root,
        registry=VAR / "threads.json",
        editor=lambda mode, run_dir, timeout: invoke_editor(
            mode, run_dir, timeout, config, max_turns=policy.limits.editor_turns, models=models, pool=pool
        ),
        writer=lambda brief, timeout: invoke_writer(
            brief, timeout, config, max_turns=policy.limits.writer_turns, models=models, pool=pool
        ),
        checker=lambda run_dir, timeout: invoke_checker(
            run_dir, timeout, config, max_turns=policy.limits.checker_turns, models=models, pool=pool
        ),
        collect=config.get("collect_before_export", True) and not args.no_collect,
        dry_run=args.dry_run,
        commit=config.get("commit_runs", True),
        trial=trial,
        notifier=notifier,
        deliverer=deliverer_for(publish_root, config),
        device=bool(config.get("device", False)),
        retry=getattr(args, "retry", False),
        models=models,
        cli_versions=cli_versions,
    )
    return runner.run()
