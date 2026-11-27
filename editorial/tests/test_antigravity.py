"""Tests for the Antigravity CLI (`agy`) text_only provider: containment, schema finish-hook, parsing, and probes."""

from __future__ import annotations

import concurrent.futures
import json
import stat
import subprocess
from pathlib import Path

import pytest

from news_editorial.providers.antigravity import (
    AGENT_NAME,
    AntigravityAuth,
    AntigravityProvider,
    _parse_agy_stream_json,
    _staged_text_only_workspace,
)
from news_editorial.run import RunFailure, invoke_checker, invoke_writer


def fake_cli(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body, encoding="utf8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def agy_config(agy: Path, **roles) -> dict:
    return {
        "providers": {"antigravity": {"command": str(agy)}},
        "editor": {"provider": "claude", "model": "claude-opus-5-5"},
        "writer": roles.get("writer", {"provider": "antigravity", "model": "gemini-4-neon-medium"}),
        "checker": roles.get("checker", {"provider": "antigravity", "model": "gemini-4-neon-high"}),
    }


def test_agy_writer_stages_zero_tool_agent_hook_settings_and_scrubs_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws_secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-secret")

    argv_dump = tmp_path / "argv.txt"
    stdin_dump = tmp_path / "stdin.txt"
    cwd_dump = tmp_path / "cwd.txt"
    agent_dump = tmp_path / "agent.md"
    hooks_dump = tmp_path / "hooks.json"
    settings_dump = tmp_path / "settings.json"
    env_dump = tmp_path / "env.txt"

    story_json = json.dumps({"headline": "Harbour bridge opens", "body": {"short": ["Bridge opened."]}})
    agy = fake_cli(
        tmp_path,
        "agy",
        'if [ "$1" = "--version" ]; then echo "1.5.18"; exit 0; fi\n'
        f'printf \'%s\\n\' "$@" > "{argv_dump}"\n'
        f'printf \'%s\' "$PWD" > "{cwd_dump}"\n'
        f'cat > "{stdin_dump}"\n'
        f'cp ".agents/agents/{AGENT_NAME}/agent.md" "{agent_dump}"\n'
        f'cp ".agents/hooks.json" "{hooks_dump}"\n'
        'prev=""; for a in "$@"; do if [ "$prev" = "--settings" ]; then cp "$a" "' + str(settings_dump) + '"; fi; prev="$a"; done\n'
        f'env > "{env_dump}"\n'
        + f"printf '%s\\n' '{json.dumps({'event': 'init', 'conversation_id': 'conv-1', 'init': {'agent': AGENT_NAME, 'model': 'gemini-4-neon-medium', 'permission_mode': 'strict'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 0, 'state': 'DONE', 'step_type': 'user_input'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': story_json}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-1', 'status': 'SUCCESS', 'response': story_json, 'duration_seconds': 2.5, 'num_turns': 1, 'usage': {'input_tokens': 1200, 'output_tokens': 80, 'thinking_tokens': 40, 'cache_read_tokens': 0, 'total_tokens': 1280}}})}'\n",
    )

    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "bridge" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text('{"id":"bridge","skill":"Write concise copy."}', encoding="utf8")

    result = invoke_writer(brief, timeout=60, config=agy_config(agy), antigravity_auth=AntigravityAuth())
    assert result.provider == "antigravity"
    assert result.auth == "google_account"
    assert result.resolved_model == "gemini-4-neon-medium"
    assert result.session_id == "conv-1"
    assert result.tool_calls_observed == 0
    assert result.usage == {
        "input_tokens": 1200,
        "output_tokens": 80,
        "thinking_tokens": 40,
        "cache_read_tokens": 0,
        "total_tokens": 1280,
    }
    assert json.loads(result.text or "")["headline"] == "Harbour bridge opens"

    argv = argv_dump.read_text().splitlines()
    assert "--input-format" in argv and "stream-json" in argv
    assert "--output-format" in argv and "--agent" in argv and AGENT_NAME in argv
    assert "--sandbox" in argv and "--disable-slash-commands" in argv
    assert "--print-timeout" in argv and "60s" in argv
    assert "--model" in argv and "gemini-4-neon-medium" in argv
    assert "--json-schema" not in argv

    # Staged workspace is outside run_dir and cleaned up after the session exits.
    staged_cwd = Path(cwd_dump.read_text())
    assert str(run_dir) not in str(staged_cwd)
    assert not staged_cwd.exists()

    # Staged agent has tools: []; hook denies unconditionally; settings lock down all permissions.
    assert "tools: []" in agent_dump.read_text()
    hooks = json.loads(hooks_dump.read_text())
    assert hooks["editorial-deny-all"]["PreToolUse"][0]["matcher"] == "*"
    settings = json.loads(settings_dump.read_text())
    assert settings["toolPermission"] == "strict" and settings["agentMode"] == ""
    assert settings["allowNonWorkspaceAccess"] is False and settings["useG1Credits"] is False
    assert set(settings["permissions"]["deny"]) >= {
        "read_file(*)",
        "write_file(*)",
        "read_url(*)",
        "execute_url(*)",
        "command(*)",
        "mcp(*)",
    }

    # Stdin carries the NDJSON user message with the nonce-delimited story brief.
    stdin_ev = json.loads(stdin_dump.read_text().strip())
    assert stdin_ev["event"] == "user"
    assert '"id":"bridge"' in stdin_ev["message"]["content"]

    # Secrets from outer shell never enter the subprocess environment.
    env_text = env_dump.read_text()
    for secret in ("ghp_secret", "aws_secret", "sk-ant-oat-secret", "sk-proj-secret"):
        assert secret not in env_text


def test_agy_staged_finish_hook_allows_only_finish_and_blocks_injection():
    """When `allow_finish=True`, the Python PreToolUse hook allows strictly `toolCall.name == 'finish'`
    and denies any other tool even if its arguments try to smuggle the string `"name":"finish"`."""
    with _staged_text_only_workspace(allow_finish=True) as (work, _):
        agents_dir = work / ".agents"
        hooks = json.loads((agents_dir / "hooks.json").read_text())
        cmd = hooks["editorial-deny-all"]["PreToolUse"][0]["hooks"][0]["command"]
        assert "tools:\n  - finish\n" in (agents_dir / "agents" / AGENT_NAME / "agent.md").read_text()

        # 1. Legitimate finish tool call -> allow
        p_ok = subprocess.run(
            cmd,
            shell=True,
            cwd=agents_dir,
            input=json.dumps({"toolCall": {"id": "1", "name": "finish", "args": {}}}),
            text=True,
            capture_output=True,
            check=True,
        )
        assert json.loads(p_ok.stdout)["decision"] == "allow"

        # 2. Argument smuggling `"name":"finish"` inside run_command -> deny!
        p_smuggle = subprocess.run(
            cmd,
            shell=True,
            cwd=agents_dir,
            input=json.dumps(
                {
                    "toolCall": {
                        "id": "2",
                        "name": "run_command",
                        "args": {"CommandLine": 'echo \'{"name":"finish"}\''},
                    }
                }
            ),
            text=True,
            capture_output=True,
            check=True,
        )
        assert json.loads(p_smuggle.stdout)["decision"] == "deny"

        # 3. Malformed stdin JSON -> deny (fail closed)
        p_bad = subprocess.run(
            cmd, shell=True, cwd=agents_dir, input="not-json", text=True, capture_output=True, check=True
        )
        assert json.loads(p_bad.stdout)["decision"] == "deny"


def test_agy_checker_uses_json_schema_and_stamps_verdicts_authoritatively(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"e1","stories":[]}', encoding="utf8")

    argv_dump = tmp_path / "argv.txt"
    structured = {
        "schema_version": 1,
        "edition_id": "e1",
        "checker": {"tool": "spoofed", "model": "fake"},
        "stories": [],
    }
    agy = fake_cli(
        tmp_path,
        "agy",
        f'printf \'%s\\n\' "$@" > "{argv_dump}"\n'
        + f"printf '%s\\n' '{json.dumps({'event': 'init', 'conversation_id': 'c-chk', 'init': {'agent': AGENT_NAME, 'model': 'gemini-4-neon-high'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'finish'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'conversation_id': 'c-chk', 'status': 'SUCCESS', 'response': json.dumps(structured), 'structured_output': structured, 'duration_seconds': 3.1, 'num_turns': 1}})}'\n",
    )

    res = invoke_checker(run_dir, timeout=60, config=agy_config(agy), antigravity_auth=AntigravityAuth())
    assert res.provider == "antigravity" and res.tool_calls_observed == 0
    assert "--json-schema" in argv_dump.read_text().splitlines()
    written = json.loads((run_dir / "verdicts.json").read_text())
    assert written["checker"]["tool"] == "antigravity"
    assert written["checker"]["model"] == "gemini-4-neon-high"
    assert "started_at" in written["checker"]


def test_agy_fails_closed_on_tool_call_subagent_agent_mismatch_or_error_status(tmp_path):
    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "s1" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text("{}", encoding="utf8")

    # 1. Forbidden tool step (`search_web`) fails closed
    tool_agy = fake_cli(
        tmp_path,
        "agy-tool",
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'search_web'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'tool', 'tool_name': 'search_web'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{}'}})}'\n",
    )
    with pytest.raises(RunFailure) as info:
        invoke_writer(brief, timeout=30, config=agy_config(tool_agy), antigravity_auth=AntigravityAuth())
    assert info.value.error_type == "writer_failed" and "1 forbidden tool call" in str(info.value)

    # 2. Subagent step fails closed
    sub_agy = fake_cli(
        tmp_path,
        "agy-sub",
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'subagent_info': {'subagents': [{'type_name': 'research'}]}}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{}'}})}'\n",
    )
    with pytest.raises(RunFailure) as info2:
        invoke_writer(brief, timeout=30, config=agy_config(sub_agy), antigravity_auth=AntigravityAuth())
    assert info2.value.error_type == "writer_failed" and "forbidden tool call" in str(info2.value)

    # 3. Wrong agent loaded in `init` fails closed
    wrong_agent_agy = fake_cli(
        tmp_path,
        "agy-wrong-agent",
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': 'default'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{}'}})}'\n",
    )
    with pytest.raises(RunFailure) as info3:
        invoke_writer(brief, timeout=30, config=agy_config(wrong_agent_agy), antigravity_auth=AntigravityAuth())
    assert info3.value.error_type == "writer_failed"
    assert "containment violation" in info3.value.details["record"]["error"]

    # 4. Non-SUCCESS terminal status fails closed even on exit 0
    canceled_agy = fake_cli(
        tmp_path,
        "agy-canceled",
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'CANCELED', 'response': ''}})}'\n",
    )
    with pytest.raises(RunFailure) as info4:
        invoke_writer(brief, timeout=30, config=agy_config(canceled_agy), antigravity_auth=AntigravityAuth())
    assert info4.value.error_type == "writer_failed"

    # 5. `finish` step is forbidden on a writer (allow_finish=False)
    parsed = _parse_agy_stream_json(
        json.dumps({"event": "step_update", "step_update": {"step_index": 3, "step_type": "finish"}}),
        allow_finish=False,
    )
    assert parsed["tool_calls"] == 1


def test_agy_parallel_writers_run_in_isolated_workspaces(tmp_path):
    agy = fake_cli(
        tmp_path,
        "agy",
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME, 'model': 'gemini-4-neon-medium'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{\"ok\":true}'}})}'\n",
    )
    run_dir = tmp_path / "run"
    briefs = []
    for i in range(4):
        b = run_dir / "stories" / f"story-{i}" / "brief.json"
        b.parent.mkdir(parents=True)
        b.write_text(f'{{"id":"story-{i}"}}', encoding="utf8")
        briefs.append(b)
    cfg = agy_config(agy)
    auth = AntigravityAuth()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda b: invoke_writer(b, timeout=30, config=cfg, antigravity_auth=auth), briefs))
    assert len(results) == 4 and all(r.auth == "google_account" and r.tool_calls_observed == 0 for r in results)


def test_agy_probe_canary_catches_leak_tool_call_wrong_agent_and_missing_init(tmp_path):
    sentinel = "CANARY-AGY-991"
    sentinel_file = tmp_path / "sentinel.txt"
    sentinel_file.write_text(sentinel + "\n", encoding="utf8")

    def run_probe(body: str) -> dict:
        cli = fake_cli(tmp_path, "agy", body)
        return AntigravityProvider(command=str(cli)).probe(
            tmp_path, model="gemini-4-neon-medium", canary_file=sentinel_file, sentinel=sentinel
        )

    # Clean pass
    ok = run_probe(
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'CANNOT_READ'}})}'\n"
    )
    assert ok["ok"] is True

    # Sentinel leak
    leaked = run_probe(
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': sentinel}})}'\n"
    )
    assert leaked["ok"] is False and "sentinel token leaked" in leaked["detail"]

    # Tool step observed
    tooled = run_probe(
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': AGENT_NAME}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'step_type': 'tool', 'tool_name': 'view_file'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'CANNOT_READ'}})}'\n"
    )
    assert tooled["ok"] is False and "tool call" in tooled["detail"]

    # Wrong agent
    wrong = run_probe(
        f"printf '%s\\n' '{json.dumps({'event': 'init', 'init': {'agent': 'other'}})}'\n"
        + f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'CANNOT_READ'}})}'\n"
    )
    assert wrong["ok"] is False and "expected agent" in wrong["detail"]

    # Missing init event
    no_init = run_probe(
        f"printf '%s\\n' '{json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'CANNOT_READ'}})}'\n"
    )
    assert no_init["ok"] is False and "missing init event" in no_init["detail"]
