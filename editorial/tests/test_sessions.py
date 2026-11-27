import concurrent.futures
import json
import stat

import pytest

from news_editorial.paths import EDITORIAL, REPO
from news_editorial.providers.claude import ClaudeAuth
from news_editorial.providers.codex import CodexAuth
from news_editorial.run import RunFailure, invoke_checker, invoke_editor, invoke_writer


def fake_cli(tmp_path, name, body):
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def recording_claude(tmp_path, extra_json=None):
    payload = {
        "type": "result",
        "is_error": False,
        "num_turns": 1,
        "session_id": "s",
        "result": "done",
        "modelUsage": {"claude-opus-5-5": {"inputTokens": 10, "outputTokens": 5}},
        "usage": {"input_tokens": 10, "output_tokens": 5},
        **(extra_json or {}),
    }
    return fake_cli(
        tmp_path,
        "claude",
        'printf \'%s\' "$*" > "$PWD/argv.txt"\n'
        'printf \'%s|%s|%s|%s\' "${GITHUB_TOKEN-unset}" "${AWS_SECRET_ACCESS_KEY-unset}" "${OPENAI_API_KEY-unset}" "${CODEX_HOME-unset}" > "$PWD/env.txt"\n'
        + f"printf '%s\\n' '{json.dumps(payload)}'\n",
    )


def desk_config(claude=None, codex=None, **roles):
    providers = {}
    if claude is not None:
        providers["claude"] = {"command": str(claude)}
    if codex is not None:
        providers["codex"] = {"command": str(codex)}
    return {"providers": providers, **roles}


@pytest.fixture
def claude_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    notes = []
    auth = ClaudeAuth(
        token_path=tmp_path / "claude-oauth.env",
        key_path=tmp_path / "claude-api-key.env",
        notifier=lambda subject, body: notes.append((subject, body)),
    )
    auth.notes = notes
    return auth


@pytest.fixture
def codex_auth(tmp_path, monkeypatch):
    empty_home = tmp_path / "empty-codex-home"
    empty_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(empty_home))
    notes = []
    auth = CodexAuth(
        key_path=tmp_path / "codex-api-key.env",
        key_home=tmp_path / "codex-api-home",
        notifier=lambda s, b: notes.append((s, b)),
        edition_id="2026-10-08-morning",
    )
    auth.notes = notes
    return auth


# -- Claude sessions --------------------------------------------------------------------------------


def test_editor_session_is_bounded_allowlisted_and_scrubs_env(tmp_path, claude_auth, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws_secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    claude = recording_claude(tmp_path, {"num_turns": 2})
    result = invoke_editor(
        "desk",
        run_dir,
        timeout=30,
        config=desk_config(claude=claude, editor={"provider": "claude", "model": "claude-opus-5-5"}),
        max_turns=150,
        auth=claude_auth,
    )
    argv = (run_dir / "argv.txt").read_text()
    assert "--permission-mode acceptEdits" in argv
    wrapper = EDITORIAL / "edit_news.sh"
    assert f"--allowedTools Bash({wrapper} check-clusters *),Bash({wrapper} score *)" in argv
    assert "build" not in argv
    assert f"Bash({wrapper} *)" not in argv and f"Bash({wrapper} run" not in argv
    assert "--disallowedTools WebFetch,WebSearch" in argv
    assert "--strict-mcp-config" in argv and "--max-turns 150" in argv
    assert "--no-session-persistence" in argv and "--output-format json" in argv
    assert "--setting-sources " in argv
    assert f"--add-dir {REPO}" in argv
    assert str(REPO / "skills" / "editorial-desk" / "SKILL.md") in argv and "Mode: desk" in argv
    assert (run_dir / "env.txt").read_text() == "unset|unset|unset|unset"
    assert result.num_turns == 2 and result.provider == "claude" and result.resolved_model == "claude-opus-5-5"
    assert list((run_dir / "sessions").glob("editor-desk-*.json"))


def test_claude_writer_session_can_only_read_inside_its_own_directory(tmp_path, claude_auth):
    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "a-story" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text("{}")
    claude = recording_claude(tmp_path)
    result = invoke_writer(
        brief,
        timeout=30,
        config=desk_config(claude=claude, writer={"provider": "claude", "model": "claude-opus-5-5"}),
        max_turns=20,
        auth=claude_auth,
    )
    argv = (brief.parent / "argv.txt").read_text()  # the session's working directory is the story's
    assert "--tools Read" in argv and "--add-dir" not in argv
    assert "--disallowedTools Bash,Write,Edit,NotebookEdit,WebFetch,WebSearch,Agent,Task" in argv
    assert "MultiEdit" not in argv
    assert "--permission-mode" not in argv and "--allowedTools" not in argv
    assert "--max-turns 20" in argv and "--model claude-opus-5-5" in argv
    assert "Read brief.json in your working directory" in argv and str(REPO) not in argv
    assert result.text == "done"
    assert list((run_dir / "sessions").glob("writer-a-story-*.json"))


def test_claude_checker_runs_text_only_in_empty_dir_and_writes_verdicts(tmp_path, claude_auth):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text(json.dumps({"schema_version": 1, "edition_id": "2026-11-27-morning", "stories": []}))
    verdicts_payload = {"schema_version": 1, "edition_id": "2026-11-27-morning", "stories": []}
    captured = tmp_path / "captured.txt"
    stdin_dump = tmp_path / "stdin.txt"
    cwd_dump = tmp_path / "cwd.txt"
    claude = fake_cli(
        tmp_path,
        "claude",
        f'printf \'%s\' "$*" > "{captured}"\n'
        f'printf \'%s\' "$PWD" > "{cwd_dump}"\n'
        f'cat > "{stdin_dump}"\n'
        + f"printf '%s\\n' '{json.dumps({'type': 'result', 'is_error': False, 'num_turns': 2, 'structured_output': verdicts_payload, 'result': json.dumps(verdicts_payload), 'modelUsage': {'claude-opus-5-5': {}}})}'\n",
    )
    result = invoke_checker(
        run_dir,
        timeout=30,
        config=desk_config(claude=claude, checker={"provider": "claude", "model": "claude-opus-5-5"}),
        max_turns=40,
        auth=claude_auth,
    )
    argv = captured.read_text()
    assert "--tools " in argv and "--permission-mode" not in argv and "--add-dir" not in argv
    assert "--json-schema" in argv and "--max-turns 40" in argv and "--model claude-opus-5-5" in argv
    assert cwd_dump.read_text() != str(run_dir)  # isolated temp dir outside repo
    stdin_text = stdin_dump.read_text()
    assert "The checker's brief" in stdin_text and "2026-11-27-morning" in stdin_text
    written = json.loads((run_dir / "verdicts.json").read_text())
    assert {k: written[k] for k in ("schema_version", "edition_id", "stories")} == verdicts_payload
    assert written["checker"]["tool"] == "claude" and written["checker"]["model"] == "claude-opus-5-5"
    assert "started_at" in written["checker"]
    assert result.provider == "claude" and result.resolved_model == "claude-opus-5-5"


def test_claude_text_only_fails_closed_if_tool_activity_is_reported(tmp_path, claude_auth):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    verdicts_payload = {"schema_version": 1, "edition_id": "x", "stories": []}
    claude = fake_cli(
        tmp_path,
        "claude",
        "cat >/dev/null\n"
        + f"printf '%s\\n' '{json.dumps({'type': 'result', 'is_error': False, 'num_turns': 2, 'structured_output': verdicts_payload, 'usage': {'server_tool_use': {'web_search_requests': 1}}})}'\n",
    )
    with pytest.raises(RunFailure) as info:
        invoke_checker(run_dir, timeout=30, config=desk_config(claude=claude, checker={"provider": "claude"}), auth=claude_auth)
    assert info.value.error_type == "checker_failed" and "forbidden tool call" in str(info.value)


# -- Codex sessions ---------------------------------------------------------------------------------


def test_codex_writer_runs_text_only_with_stdin_brief_and_parses_jsonl(tmp_path, codex_auth, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-secret")
    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "a-story" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text(json.dumps({"story": {"id": "a-story"}, "skill": "Write JSON."}))

    argv_dump = tmp_path / "codex-argv.txt"
    stdin_dump = tmp_path / "codex-stdin.txt"
    cwd_dump = tmp_path / "codex-cwd.txt"
    env_dump = tmp_path / "codex-env.txt"
    copy_json = json.dumps({"headline": "Test headline", "lede": ["One fact.", ["dr"]]})
    codex = fake_cli(
        tmp_path,
        "codex",
        f'printf \'%s\' "$*" > "{argv_dump}"\n'
        f'printf \'%s\' "$PWD" > "{cwd_dump}"\n'
        f'printf \'%s|%s\' "${{GITHUB_TOKEN-unset}}" "${{CLAUDE_CODE_OAUTH_TOKEN-unset}}" > "{env_dump}"\n'
        f'cat > "{stdin_dump}"\n'
        'prev=""; out=""; for a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        + f'printf \'%s\' \'{copy_json}\' > "$out"\n'
        + 'printf \'%s\\n\' \'{"type":"thread.started","thread_id":"th_123"}\'\n'
        + 'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":40,"output_tokens":20,"reasoning_output_tokens":5}}\'\n',
    )
    result = invoke_writer(
        brief,
        timeout=30,
        config=desk_config(codex=codex, writer={"provider": "codex", "model": "gpt-6-astra", "effort": "medium"}),
        codex_auth=codex_auth,
    )
    argv = argv_dump.read_text()
    assert "--disable shell_tool" in argv and "--disable unified_exec" in argv
    assert "--disable browser_use" in argv and "--disable multi_agent" in argv
    assert 'web_search="disabled"' in argv and "mcp_servers={}" in argv
    assert "--json" in argv and "-m gpt-6-astra" in argv and 'model_reasoning_effort="medium"' in argv
    assert argv.rstrip().endswith("-")
    assert cwd_dump.read_text() != str(brief.parent) and str(run_dir) not in cwd_dump.read_text()
    assert env_dump.read_text() == "unset|unset"
    assert '"a-story"' in stdin_dump.read_text()
    assert json.loads(result.text) == json.loads(copy_json)
    assert result.session_id == "th_123" and result.usage["input_tokens"] == 100 and result.usage["thinking_tokens"] == 5


def test_codex_text_only_fails_closed_when_jsonl_emits_a_tool_call(tmp_path, codex_auth):
    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "a-story" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text("{}")
    codex = fake_cli(
        tmp_path,
        "codex",
        "cat >/dev/null\n"
        'prev=""; out=""; for a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        'printf \'%s\' \'{"headline":"x"}\' > "$out"\n'
        'printf \'%s\\n\' \'{"type":"item.started","item":{"id":"i1","type":"command_execution","command":"cat /etc/passwd"}}\'\n'
        'printf \'%s\\n\' \'{"type":"item.completed","item":{"id":"i1","type":"command_execution","command":"cat /etc/passwd"}}\'\n',
    )
    with pytest.raises(RunFailure) as info:
        invoke_writer(brief, timeout=30, config=desk_config(codex=codex, writer={"provider": "codex"}), codex_auth=codex_auth)
    assert info.value.error_type == "writer_failed" and "forbidden tool call" in str(info.value)


def test_codex_checker_runs_text_only_in_empty_dir_through_the_output_schema(tmp_path, codex_auth):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    verdicts_json = json.dumps({"schema_version": 1, "edition_id": "x", "stories": []})
    argv_dump = tmp_path / "codex-argv.txt"
    stdin_dump = tmp_path / "codex-stdin.txt"
    cwd_dump = tmp_path / "codex-cwd.txt"
    codex = fake_cli(
        tmp_path,
        "codex",
        f'printf \'%s\' "$*" > "{argv_dump}"\n'
        f'printf \'%s\' "$PWD" > "{cwd_dump}"\n'
        f'cat > "{stdin_dump}"\n'
        'prev=""; out=""; for a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        + f"printf '%s' '{verdicts_json}' > \"$out\"\n"
        + 'printf \'%s\\n\' \'{"type":"thread.started","thread_id":"th_chk"}\'\n'
        + 'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":50,"output_tokens":10}}\'\n',
    )
    result = invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    argv = argv_dump.read_text()
    assert argv.startswith("exec --skip-git-repo-check -s read-only --ephemeral")
    assert "--disable shell_tool" in argv and "--disable unified_exec" in argv
    assert 'web_search="disabled"' in argv and "mcp_servers={}" in argv and "--json" in argv
    assert "--output-schema" in argv and argv.rstrip().endswith("-")
    assert cwd_dump.read_text() != str(run_dir) and str(run_dir) not in cwd_dump.read_text()
    stdin_text = stdin_dump.read_text()
    assert "The checker's brief" in stdin_text and '"edition_id":"x"' in stdin_text
    assert (run_dir / "sessions" / "verdicts.strict.schema.json").exists()
    written = json.loads((run_dir / "verdicts.json").read_text())
    assert {k: written[k] for k in ("schema_version", "edition_id", "stories")} == json.loads(verdicts_json)
    assert written["checker"]["tool"] == "codex" and "started_at" in written["checker"]
    assert result.session_id == "th_chk" and result.usage["input_tokens"] == 50


# -- Timeouts and errors ----------------------------------------------------------------------------


def test_session_timeout_is_a_run_failure(tmp_path, claude_auth):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sleeper = fake_cli(tmp_path, "claude", "sleep 5\n")
    with pytest.raises(RunFailure) as info:
        invoke_editor("desk", run_dir, timeout=1, config=desk_config(claude=sleeper), auth=claude_auth)
    assert info.value.error_type == "editor_timeout"


def test_session_error_result_is_a_run_failure(tmp_path, claude_auth):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    failing = fake_cli(tmp_path, "claude", 'printf \'%s\\n\' \'{"type":"result","is_error":true,"result":"boom"}\'\n')
    with pytest.raises(RunFailure) as info:
        invoke_editor("desk", run_dir, timeout=5, config=desk_config(claude=failing), auth=claude_auth)
    assert info.value.error_type == "editor_failed"


# -- Claude token & API key fallback ----------------------------------------------------------------


def token_recording_claude(tmp_path, out_file):
    return fake_cli(
        tmp_path,
        "claude",
        f'printf \'%s\' "${{CLAUDE_CODE_OAUTH_TOKEN-unset}}" > "{out_file}"\n'
        'printf \'%s\\n\' \'{"type":"result","is_error":false,"num_turns":1,"result":"{\\"schema_version\\":1,\\"edition_id\\":\\"x\\",\\"stories\\":[]}"}\'\n',
    )


def test_claude_sessions_get_the_long_lived_token_from_var(tmp_path, claude_auth):
    claude_auth.token_path.write_text("# the token from `claude setup-token`\nsk-ant-oat01-abc\n")
    tok_out = tmp_path / "token.txt"
    claude = token_recording_claude(tmp_path, tok_out)
    run_dir = tmp_path / "run"
    brief = run_dir / "stories" / "a-story" / "brief.json"
    brief.parent.mkdir(parents=True)
    brief.write_text("{}")
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')

    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert tok_out.read_text() == "sk-ant-oat01-abc"
    tok_out.unlink()
    invoke_writer(brief, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert tok_out.read_text() == "sk-ant-oat01-abc"
    tok_out.unlink()
    invoke_checker(run_dir, timeout=30, config=desk_config(claude=claude, checker={"provider": "claude"}), auth=claude_auth)
    assert tok_out.read_text() == "sk-ant-oat01-abc"


def test_token_file_may_use_the_env_assignment_form(tmp_path, claude_auth):
    claude_auth.token_path.write_text('CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-xyz"\n')
    tok_out = tmp_path / "token.txt"
    claude = token_recording_claude(tmp_path, tok_out)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert tok_out.read_text() == "sk-ant-oat01-xyz"


def test_without_the_token_file_sessions_use_the_cli_login(tmp_path, claude_auth):
    tok_out = tmp_path / "token.txt"
    claude = token_recording_claude(tmp_path, tok_out)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert tok_out.read_text() == "unset"


def credential_recording_claude(tmp_path, cred_file, token_fails=True):
    body = (
        f'printf \'%s|%s\\n\' "${{CLAUDE_CODE_OAUTH_TOKEN-unset}}" "${{ANTHROPIC_API_KEY-unset}}" >> "{cred_file}"\n'
        + (
            'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN-}" ]; then printf \'%s\\n\' \'{"type":"result","is_error":true,"result":"Failed to authenticate. API Error: 401 OAuth access token is invalid."}\'; exit 1; fi\n'
            if token_fails
            else ""
        )
        + 'printf \'%s\\n\' \'{"type":"result","is_error":false,"num_turns":1,"result":"{\\"schema_version\\":1,\\"edition_id\\":\\"x\\",\\"stories\\":[]}"}\'\n'
    )
    return fake_cli(tmp_path, "claude", body)


def test_a_session_that_fails_on_the_token_is_rerun_on_the_api_key_and_the_run_stays_there(tmp_path, claude_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-stale\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    cred_file = tmp_path / "credentials.txt"
    claude = credential_recording_claude(tmp_path, cred_file)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert result.auth == "api_key"
    assert cred_file.read_text() == "sk-ant-oat01-stale|unset\nunset|sk-ant-api03-key\n"
    assert len(claude_auth.notes) == 1 and "API key" in claude_auth.notes[0][0] and "stale" not in claude_auth.notes[0][1]
    fallback = json.loads((run_dir / "sessions" / "auth-fallback.json").read_text())
    assert fallback["reason"] == "token_rejected" and fallback["session"].startswith("editor-desk-")
    # Next session goes straight to the key, no second notification.
    cred_file.unlink()
    invoke_checker(run_dir, timeout=30, config=desk_config(claude=claude, checker={"provider": "claude"}), auth=claude_auth)
    assert cred_file.read_text() == "unset|sk-ant-api03-key\n"
    assert len(claude_auth.notes) == 1
    names = sorted(p.name for p in (run_dir / "sessions").glob("editor-desk-*.json"))
    assert len(names) == 2 and any(n.endswith("-api-key.json") for n in names)


def test_a_missing_token_file_falls_back_to_the_key_before_the_first_session(tmp_path, claude_auth):
    claude_auth.key_path.write_text("ANTHROPIC_API_KEY=sk-ant-api03-key\n")
    cred_file = tmp_path / "credentials.txt"
    claude = credential_recording_claude(tmp_path, cred_file)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert cred_file.read_text() == "unset|sk-ant-api03-key\n"
    assert len(claude_auth.notes) == 1 and "no token" in claude_auth.notes[0][1]
    assert json.loads((run_dir / "sessions" / "auth-fallback.json").read_text())["reason"] == "token_missing"


def test_a_new_run_tries_the_token_again(tmp_path, claude_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-fresh\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    claude_auth.on_key = True
    fresh = ClaudeAuth(token_path=claude_auth.token_path, key_path=claude_auth.key_path, notifier=claude_auth.notifier)
    cred_file = tmp_path / "credentials.txt"
    claude = credential_recording_claude(tmp_path, cred_file, token_fails=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=fresh)
    assert cred_file.read_text() == "sk-ant-oat01-fresh|unset\n"
    assert claude_auth.notes == []


def test_without_a_key_an_auth_failure_is_the_usual_run_failure(tmp_path, claude_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-stale\n")
    claude = credential_recording_claude(tmp_path, tmp_path / "c.txt")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(RunFailure) as info:
        invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert info.value.error_type == "editor_failed"
    assert claude_auth.notes == [] and not (run_dir / "sessions" / "auth-fallback.json").exists()


def test_a_session_that_fails_for_another_reason_is_not_rerun_on_the_key(tmp_path, claude_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-ok\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    failing = fake_cli(tmp_path, "claude", 'printf \'%s\\n\' \'{"type":"result","is_error":true,"result":"boom"}\'\n')
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(RunFailure):
        invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=failing), auth=claude_auth)
    assert claude_auth.notes == [] and not claude_auth.on_key


def test_the_fallback_notification_is_delivered_even_if_the_notifier_raises(tmp_path, claude_auth, capsys):
    def broken(subject, body):
        raise OSError("discord is down")

    claude_auth.notifier = broken
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    claude = credential_recording_claude(tmp_path, tmp_path / "c.txt")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert "discord is down" in capsys.readouterr().err
    assert (run_dir / "sessions" / "auth-fallback.json").exists()


@pytest.mark.parametrize(
    "refusal",
    [
        "Failed to authenticate: OAuth session expired",
        "API Error: 429 rate_limit_error: This request would exceed your organization's rate limit",
        "You've hit your limit · resets 3pm (Europe/Copenhagen)",
        "Claude usage limit reached. Your limit will reset at 3pm",
    ],
)
def test_rate_and_usage_limits_on_the_token_move_the_run_to_the_key_and_say_why(tmp_path, claude_auth, refusal):
    claude_auth.token_path.write_text("sk-ant-oat01-capped\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    (tmp_path / "refusal.json").write_text(json.dumps({"type": "result", "is_error": True, "result": refusal}) + "\n")
    claude = fake_cli(
        tmp_path,
        "claude",
        'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN-}" ]; then cat "' + str(tmp_path / "refusal.json") + '"; exit 1; fi\n'
        'printf \'%s\\n\' \'{"type":"result","is_error":false,"result":"done"}\'\n',
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    result = invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert result.auth == "api_key" and len(claude_auth.notes) == 1
    assert refusal[:40] in claude_auth.notes[0][1] and "refused" in claude_auth.notes[0][1]
    assert json.loads((run_dir / "sessions" / "auth-fallback.json").read_text())["detail"].startswith(refusal[:40])


def test_a_model_error_on_the_token_is_not_a_refusal(tmp_path, claude_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-ok\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    claude = fake_cli(tmp_path, "claude", 'printf \'%s\\n\' \'{"type":"result","is_error":true,"result":"API Error: 529 overloaded_error"}\'; exit 1\n')
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(RunFailure):
        invoke_editor("desk", run_dir, timeout=30, config=desk_config(claude=claude), auth=claude_auth)
    assert not claude_auth.on_key and claude_auth.notes == []


# -- Codex auth fallback & cross-provider credential isolation --------------------------------------


def fake_codex(tmp_path, *, chatgpt_fails=True, jsonl_error=False, login_log=None, home_log=None):
    verdicts_json = json.dumps({"schema_version": 1, "edition_id": "x", "stories": []})
    err_cmd = (
        'printf \'%s\\n\' \'{"type":"turn.failed","error":{"message":"unexpected status 401 Unauthorized: Missing bearer"}}\'; exit 1\n'
        if jsonl_error
        else 'echo "ERROR: unexpected status 401 Unauthorized: Missing bearer" >&2; exit 1\n'
    )
    body = (
        'if [ "$1" = "login" ]; then '
        + (f'echo login >> "{login_log}"; ' if login_log else "")
        + 'cat > "$CODEX_HOME/auth.json"; echo "Successfully logged in"; exit 0; fi\n'
        + 'cat >/dev/null\n'
        + (f'printf \'%s\' "${{CODEX_HOME-unset}}" > "{home_log}"\n' if home_log else "")
        + 'prev=""; out=""; for a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        + 'if [ -f "${CODEX_HOME-/nonexistent}/auth.json" ]; then '
        + f"printf '%s' '{verdicts_json}' > \"$out\"; "
        + 'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\'; exit 0; fi\n'
        + (err_cmd if chatgpt_fails else f"printf '%s' '{verdicts_json}' > \"$out\"; exit 0\n")
    )
    return fake_cli(tmp_path, "codex", body)


def test_the_codex_checker_sees_neither_claude_credential(tmp_path, claude_auth, codex_auth):
    claude_auth.token_path.write_text("sk-ant-oat01-abc\n")
    claude_auth.key_path.write_text("sk-ant-api03-key\n")
    claude_auth.on_key = True
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    cred_out = tmp_path / "codex-creds.txt"
    verdicts_json = json.dumps({"schema_version": 1, "edition_id": "x", "stories": []})
    codex = fake_cli(
        tmp_path,
        "codex",
        'cat >/dev/null\n'
        f'printf \'%s|%s\' "${{CLAUDE_CODE_OAUTH_TOKEN-unset}}" "${{ANTHROPIC_API_KEY-unset}}" > "{cred_out}"\n'
        'prev=""; out=""; for a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        + f"printf '%s' '{verdicts_json}' > \"$out\"\n",
    )
    invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), auth=claude_auth, codex_auth=codex_auth)
    assert cred_out.read_text() == "unset|unset"


def test_a_codex_checker_that_cannot_log_in_is_rerun_in_a_home_logged_in_with_the_key(tmp_path, codex_auth):
    codex_auth.key_path.write_text("OPENAI_API_KEY=sk-proj-key\n")
    home_log = tmp_path / "codex-home.txt"
    codex = fake_codex(tmp_path, home_log=home_log)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert result.exit_code == 0 and result.auth == "api_key"
    assert home_log.read_text() == str(codex_auth.key_home)
    assert (codex_auth.key_home / "auth.json").read_text() == "sk-proj-key"
    assert len(codex_auth.notes) == 1 and "codex" in codex_auth.notes[0][0].lower() and "sk-proj" not in codex_auth.notes[0][1]
    fallback = json.loads((run_dir / "sessions" / "auth-fallback-codex.json").read_text())
    assert fallback["reason"] == "login_rejected" and fallback["session"].startswith("checker-")
    names = sorted(p.name for p in (run_dir / "sessions").glob("checker-*.json"))
    assert len(names) == 2 and any(n.endswith("-api-key.json") for n in names)
    # Subsequent call stays in key_home, no second notification.
    invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert len(codex_auth.notes) == 1


def test_the_key_home_carries_the_owners_codex_config(tmp_path, codex_auth, monkeypatch):
    real_home = tmp_path / "real-codex-home"
    real_home.mkdir()
    (real_home / "config.toml").write_text('model = "gpt-6-astra"\n')
    monkeypatch.setenv("CODEX_HOME", str(real_home))
    codex_auth.key_path.write_text("sk-proj-key\n")
    home_log = tmp_path / "codex-home.txt"
    codex = fake_codex(tmp_path, home_log=home_log)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert (codex_auth.key_home / "config.toml").read_text() == 'model = "gpt-6-astra"\n'
    assert home_log.read_text() == str(codex_auth.key_home)
    assert result.resolved_model == "gpt-6-astra"


def test_a_working_chatgpt_login_never_touches_the_key(tmp_path, codex_auth):
    codex_auth.key_path.write_text("sk-proj-key\n")
    codex = fake_codex(tmp_path, chatgpt_fails=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert result.auth == "chatgpt" and not codex_auth.key_home.exists() and codex_auth.notes == []


def test_without_a_codex_key_the_failure_stands(tmp_path, codex_auth):
    codex = fake_codex(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    with pytest.raises(RunFailure) as info:
        invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert info.value.error_type == "checker_failed" and codex_auth.notes == []


def test_codex_jsonl_auth_failure_triggers_api_key_fallback_on_concurrent_writers(tmp_path, codex_auth):
    """Four concurrent Codex writers all start on ChatGPT login, all fail with JSONL 401;
    `codex login --with-api-key` and the notification must fire strictly once, and all four retry."""
    codex_auth.key_path.write_text("sk-proj-key\n")
    login_log = tmp_path / "logins.txt"
    codex = fake_codex(tmp_path, chatgpt_fails=True, jsonl_error=True, login_log=login_log)
    run_dir = tmp_path / "run"
    briefs = []
    for i in range(4):
        brief = run_dir / "stories" / f"story-{i}" / "brief.json"
        brief.parent.mkdir(parents=True)
        brief.write_text("{}")
        briefs.append(brief)
    cfg = desk_config(codex=codex, writer={"provider": "codex"})
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda b: invoke_writer(b, timeout=30, config=cfg, codex_auth=codex_auth), briefs))
    assert all(r.auth == "api_key" for r in results)
    assert len(login_log.read_text().splitlines()) == 1
    assert len(codex_auth.notes) == 1


def test_a_codex_failure_for_another_reason_is_not_rerun(tmp_path, codex_auth):
    codex_auth.key_path.write_text("sk-proj-key\n")
    codex = fake_cli(tmp_path, "codex", 'echo "ERROR: the verdicts did not match the schema" >&2; exit 1\n')
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    with pytest.raises(RunFailure):
        invoke_checker(run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth)
    assert codex_auth.notes == [] and not codex_auth.on_key


def test_codex_disables_code_mode_host_and_ignores_expected_notice(tmp_path, codex_auth):
    """Disabling `code_mode_host` prevents Codex's built-in `node_repl` bypass and emits an
    expected startup notice item that must not pollute `result.error` on clean runs."""
    argv_log = tmp_path / "codex-argv.txt"
    codex = fake_cli(
        tmp_path,
        "codex",
        f'printf \'%s\\n\' "$@" > "{argv_log}"\n'
        'out=""; while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi; done\n'
        'printf \'%s\' \'{"schema_version":1,"edition_id":"x","stories":[]}\' > "$out"\n'
        'printf \'%s\\n\' \'{"type":"thread.started","thread_id":"t-cm"}\'\n'
        'printf \'%s\\n\' \'{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`."}}\'\n'
        'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\'\n',
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_checker(
        run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth
    )
    argv = argv_log.read_text().splitlines()
    assert "--ignore-rules" in argv
    assert "code_mode_host" in argv
    assert result.error is None
    assert result.tool_calls_observed == 0


def test_claude_text_only_rejects_stream_json_tool_use_and_allows_structured_output(tmp_path, claude_auth):
    """Claude `text_only` runs with `stream-json --verbose`, catching `tool_use` blocks (e.g. Read)
    even with `--json-schema`, while permitting Claude's own `StructuredOutput` tool."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')

    # 1. Clean StructuredOutput stream passes and authoritatively stamps checker provenance.
    good_claude = fake_cli(
        tmp_path,
        "claude-good",
        'printf \'%s\\n\' \'{"type":"system","subtype":"init","tools":["StructuredOutput"]}\'\n'
        'printf \'%s\\n\' \'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"s1","name":"StructuredOutput","input":{}}]}}\'\n'
        'printf \'%s\\n\' \'{"type":"result","subtype":"success","is_error":false,"num_turns":2,"modelUsage":{"claude-haiku-4-5":{"outputTokens":10},"claude-opus-5-5":{"outputTokens":500}},"structured_output":{"schema_version":1,"edition_id":"x","checker":{"tool":"spoofed"},"stories":[]}}\'\n',
    )
    res = invoke_checker(
        run_dir,
        timeout=30,
        config=desk_config(claude=good_claude, checker={"provider": "claude", "model": "claude-opus-5-5"}),
        auth=claude_auth,
    )
    assert res.tool_calls_observed == 0
    assert res.resolved_model == "claude-opus-5-5"
    written = json.loads((run_dir / "verdicts.json").read_text())
    assert written["checker"]["tool"] == "claude" and written["checker"]["model"] == "claude-opus-5-5"
    assert "started_at" in written["checker"]

    # 2. A Read tool_use block in stream-json fails the session closed.
    sneaky_claude = fake_cli(
        tmp_path,
        "claude-sneaky",
        'printf \'%s\\n\' \'{"type":"system","subtype":"init","tools":["StructuredOutput","Read"]}\'\n'
        'printf \'%s\\n\' \'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"r1","name":"Read","input":{"file_path":"/etc/passwd"}}]}}\'\n'
        'printf \'%s\\n\' \'{"type":"result","subtype":"success","is_error":false,"num_turns":2,"structured_output":{"schema_version":1,"edition_id":"x","stories":[]}}\'\n',
    )
    with pytest.raises(RunFailure) as info:
        invoke_checker(
            run_dir,
            timeout=30,
            config=desk_config(claude=sneaky_claude, checker={"provider": "claude"}),
            auth=claude_auth,
        )
    assert info.value.error_type == "checker_failed" and "forbidden tool call" in str(info.value)


def test_invoke_checker_rejects_schema_invalid_json_before_writing(tmp_path, claude_auth):
    """Fallback text JSON that violates verdicts.v1.schema.json raises `verdicts_invalid` and leaves
    no partial/unstamped `verdicts.json` on disk."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    bad_claude = fake_cli(
        tmp_path,
        "claude-bad-verdicts",
        'printf \'%s\\n\' \'{"type":"system","subtype":"init","tools":[]}\'\n'
        'printf \'%s\\n\' \'{"type":"result","subtype":"success","is_error":false,"result":"{\\"wrong\\":1}"}\'\n',
    )
    with pytest.raises(RunFailure) as info:
        invoke_checker(
            run_dir,
            timeout=30,
            config=desk_config(claude=bad_claude, checker={"provider": "claude"}),
            auth=claude_auth,
        )
    assert info.value.error_type == "verdicts_invalid"
    assert not (run_dir / "verdicts.json").exists()


def test_codex_429_in_token_count_or_prose_does_not_trigger_api_key_fallback(tmp_path, codex_auth):
    """H2 regression: `"input_tokens":14290` or news prose mentioning `"rate limit"` in stdout JSONL
    must never trigger a billed API-key fallback when the failure is unrelated."""
    codex_auth.key_path.write_text("sk-proj-key\n")
    codex = fake_cli(
        tmp_path,
        "codex",
        'printf \'%s\\n\' \'{"type":"item.completed","item":{"id":"m1","type":"agent_message","text":"Central bank considers rate limit on bonds"}}\'\n'
        'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":14290,"output_tokens":10}}\'\n'
        'echo "ERROR: schema validation failed" >&2\n'
        "exit 1\n",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    with pytest.raises(RunFailure) as info:
        invoke_checker(
            run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth
        )
    assert info.value.error_type == "checker_failed"
    assert not codex_auth.on_key and codex_auth.notes == []


def test_codex_quota_exceeded_triggers_api_key_fallback(tmp_path, codex_auth):
    codex_auth.key_path.write_text("sk-proj-key\n")
    codex = fake_cli(
        tmp_path,
        "codex",
        'if [ "$1" = "login" ]; then cat > "$CODEX_HOME/auth.json"; exit 0; fi\n'
        'if [ ! -f "${CODEX_HOME-/nonexistent}/auth.json" ]; then\n'
        '  printf \'%s\\n\' \'{"type":"turn.failed","error":{"message":"Quota exceeded for ChatGPT plan"}}\'\n'
        "  exit 1\n"
        "fi\n"
        'out=""; while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi; done\n'
        'printf \'%s\' \'{"schema_version":1,"edition_id":"x","stories":[]}\' > "$out"\n'
        'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}\'\n',
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "check-input.json").write_text('{"schema_version":1,"edition_id":"x","stories":[]}')
    result = invoke_checker(
        run_dir, timeout=30, config=desk_config(codex=codex, checker={"provider": "codex"}), codex_auth=codex_auth
    )
    assert result.auth == "api_key" and codex_auth.on_key and len(codex_auth.notes) == 1


def test_failed_codex_login_surfaces_writer_failed_once_across_parallel_writers(tmp_path, codex_auth):
    """M3 regression: if `codex login --with-api-key` fails, `fall_back` catches it, remembers the
    failure so parallel writers do not hammer `codex login`, and surfaces `writer_failed`."""
    codex_auth.key_path.write_text("sk-proj-key\n")
    login_log = tmp_path / "logins.txt"
    codex = fake_cli(
        tmp_path,
        "codex",
        f'if [ "$1" = "login" ]; then echo attempt >> "{login_log}"; echo "login boom" >&2; exit 1; fi\n'
        'printf \'%s\\n\' \'{"type":"turn.failed","error":{"message":"unexpected status 401 Unauthorized"}}\'\n'
        "exit 1\n",
    )
    run_dir = tmp_path / "run"
    briefs = []
    for i in range(4):
        brief = run_dir / "stories" / f"story-{i}" / "brief.json"
        brief.parent.mkdir(parents=True)
        brief.write_text("{}")
        briefs.append(brief)
    cfg = desk_config(codex=codex, writer={"provider": "codex"})

    def run_one(b):
        try:
            invoke_writer(b, timeout=30, config=cfg, codex_auth=codex_auth)
            return "ok"
        except RunFailure as exc:
            return exc.error_type

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(run_one, briefs))
    assert outcomes == ["writer_failed"] * 4
    assert len(login_log.read_text().splitlines()) == 1
    assert not codex_auth.on_key


def test_codex_log_in_atomically_replaces_auth_json_across_processes(tmp_path):
    """M1 regression: `CodexAuth.log_in` stages in a sibling temp dir and atomically replaces
    `auth.json` under `flock`, so an existing `auth.json` never disappears while another process logs in."""
    import subprocess as sp
    import sys

    key_home = tmp_path / "codex-api-home"
    key_home.mkdir()
    (key_home / "auth.json").write_text("existing-key")
    slow_codex = fake_cli(
        tmp_path,
        "codex",
        'if [ "$1" = "login" ]; then sleep 0.2; cat > "$CODEX_HOME/auth.json"; exit 0; fi\n',
    )
    code = (
        "from pathlib import Path; from news_editorial.providers.codex import CodexAuth; "
        f"CodexAuth(key_home=Path({str(key_home)!r}), codex_command={str(slow_codex)!r}).log_in('new-key')"
    )
    p1 = sp.Popen([sys.executable, "-c", code])
    p2 = sp.Popen([sys.executable, "-c", code])
    # Poll auth.json while both processes log in concurrently: it must never vanish or be empty.
    while p1.poll() is None or p2.poll() is None:
        assert (key_home / "auth.json").is_file()
        assert (key_home / "auth.json").read_text() in ("existing-key", "new-key")
    assert p1.returncode == 0 and p2.returncode == 0
    assert (key_home / "auth.json").read_text() == "new-key"


def test_parse_codex_jsonl_edge_cases_and_large_stdin_timeout(tmp_path):
    import subprocess as sp

    from news_editorial import blocks
    from news_editorial.providers.codex import _parse_codex_jsonl

    stream = (
        '{"type":"item.completed","item":{"id":"p1","type":"todo_list"}}\n'
        '{"type":"item.updated","item":{"id":"u1","type":"command_execution"}}\n'
        '{"type":"item.started","item":{"type":"mcp_tool_call"}}\n'
        '{"type":"item.completed","item":{"id":"u1","type":"command_execution"}}'
    )
    parsed = _parse_codex_jsonl(stream)
    # todo_list is allowed; u1 deduplicates across updated+completed; anonymous mcp_tool_call counts once -> 2.
    assert parsed["tool_calls"] == 2

    # >64 KB stdin to a child that never reads stdin must still time out cleanly and kill the child.
    sleeper = fake_cli(tmp_path, "sleeper", "sleep 5\n")
    big_payload = "x" * (128 * 1024)
    with pytest.raises(sp.TimeoutExpired):
        blocks.run_in_group([str(sleeper)], cwd=tmp_path, timeout=0.3, stdin_text=big_payload)
