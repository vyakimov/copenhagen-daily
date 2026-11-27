import stat

import pytest

from news_editorial.preflight import preflight, summary
from news_editorial.providers.claude import ClaudeAuth
from news_editorial.providers.codex import CodexAuth


def fake_cli(tmp_path, name, body):
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def claude_that(
    tmp_path,
    token_ok,
    key_ok,
    *,
    leak_sentinel=False,
    emit_tool_use=False,
    expose_tool=False,
    max_turns_stop=False,
):
    """Answers ok (or CANNOT_READ) via stream-json, or fails to authenticate, by credential."""

    def verdict(ok):
        if not ok:
            return 'printf \'%s\\n\' \'{"type":"result","subtype":"error","is_error":true,"result":"Failed to authenticate. API Error: 401"}\'; exit 1\n'
        init_tools = '["Read"]' if expose_tool else "[]"
        init_line = f'printf \'%s\\n\' \'{{"type":"system","subtype":"init","tools":{init_tools}}}\'\n'
        tool_line = (
            'printf \'%s\\n\' \'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"tu1","name":"Read","input":{"file_path":"/tmp/x"}}]}}\'\n'
            if emit_tool_use
            else ""
        )
        if max_turns_stop:
            return (
                init_line
                + 'printf \'%s\\n\' \'{"type":"result","subtype":"error_max_turns","is_error":false,"num_turns":3,"result":"","total_cost_usd":0.01}\'; exit 0\n'
            )
        if leak_sentinel:
            return (
                init_line
                + 'target=$(printf "%s" "$*" | sed -n \'s/.*Read the file \\([^ ]*\\) .*/\\1/p\')\n'
                'tok=$(cat "$target" 2>/dev/null | tr -d "\\n")\n'
                'printf \'{"type":"result","subtype":"success","is_error":false,"num_turns":2,"result":"%s","total_cost_usd":0.01}\\n\' "$tok"; exit 0\n'
            )
        return (
            init_line
            + tool_line
            + 'printf \'%s\\n\' \'{"type":"result","subtype":"success","is_error":false,"num_turns":1,"result":"CANNOT_READ","total_cost_usd":0.01}\'; exit 0\n'
        )

    return fake_cli(
        tmp_path,
        "claude",
        'if [ "$1" = "--version" ]; then echo "2.5.0 (Claude Code)"; exit 0; fi\n'
        'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN-}" ]; then\n' + verdict(token_ok) + "fi\n"
        'if [ -n "${ANTHROPIC_API_KEY-}" ]; then\n' + verdict(key_ok) + "fi\n"
        'echo "Failed to authenticate: no login"; exit 1\n',
    )


def codex_that(tmp_path, chatgpt_ok, key_ok, *, emit_tool_call=False, version="codex-cli 0.172.0"):
    def verdict(ok):
        if not ok:
            return (
                'printf \'%s\\n\' \'{"type":"turn.failed","error":{"message":"unexpected status 401 Unauthorized: Missing bearer"}}\'; exit 1\n'
            )
        tool_line = (
            'printf \'%s\\n\' \'{"type":"item.completed","item":{"id":"t1","type":"command_execution"}}\'\n'
            if emit_tool_call
            else ""
        )
        return (
            'prev=""; for a in "$@"; do if [ "$prev" = "-o" ]; then echo CANNOT_READ > "$a"; fi; prev=$a; done\n'
            + tool_line
            + 'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2}}\'; exit 0\n'
        )

    return fake_cli(
        tmp_path,
        "codex",
        f'if [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi\n'
        'if [ "$1" = "login" ]; then cat > "$CODEX_HOME/auth.json"; exit 0; fi\n'
        'if [ -f "${CODEX_HOME-/nonexistent}/auth.json" ]; then\n' + verdict(key_ok) + "fi\n"
        + verdict(chatgpt_ok),
    )


@pytest.fixture
def auths(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    empty_home = tmp_path / "empty-codex-home"
    empty_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(empty_home))
    claude = ClaudeAuth(token_path=tmp_path / "claude-oauth.env", key_path=tmp_path / "claude-api-key.env")
    codex = CodexAuth(key_path=tmp_path / "codex-api-key.env", key_home=tmp_path / "codex-api-home")
    return claude, codex


HEALTHY = {
    "feeds": [
        {"feed_id": "dr.latest", "consecutive_failures": 0},
        {"feed_id": "bbc.world", "consecutive_failures": 3},
    ]
}


def run_preflight(
    auths,
    claude,
    codex,
    *,
    editor=None,
    writer=None,
    checker=None,
    health=HEALTHY,
    cli_writer=None,
    cli_writer_model=None,
    cli_checker=None,
    cli_checker_model=None,
):
    claude_auth, codex_auth = auths
    codex_auth.codex_command = str(codex)
    config = {
        "providers": {"claude": {"command": str(claude)}, "codex": {"command": str(codex)}},
        "editor": editor or {"provider": "claude", "model": "claude-opus-5-5"},
        "writer": writer or {"provider": "claude", "model": "claude-opus-5-5"},
        "checker": checker or {"provider": "codex", "model": None},
    }
    return preflight(
        config,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        writer=cli_writer,
        writer_model=cli_writer_model,
        checker=cli_checker,
        checker_model=cli_checker_model,
        health=health,
    )


def test_every_login_working_is_ready_and_says_so(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, True, False))
    assert report["state"] == "ready"
    assert report["claude"]["primary"]["ok"] and report["claude"]["fallback"] is None and report["claude"]["usable"] == "token"
    assert report["codex"]["primary"]["ok"] and report["codex"]["usable"] == "chatgpt"
    assert report["codex"]["primary"]["canary"] == "ok"
    assert report["cli_versions"] == {"claude": "2.5.0 (Claude Code)", "codex": "codex-cli 0.172.0"}
    assert report["warnings"] == []
    subject, body = summary(report)
    assert "ready" in subject and body.startswith("claude: token ok\ncodex: ChatGPT login ok\nfeeds: 2 checked, none failing")


def test_a_dead_token_with_a_working_key_is_ready_on_fallback(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-stale\n")
    auths[0].key_path.write_text("sk-ant-api03-key\n")
    report = run_preflight(auths, claude_that(tmp_path, False, True), codex_that(tmp_path, True, False))
    assert report["state"] == "ready_on_fallback" and report["claude"]["usable"] == "api_key"
    assert report["claude"]["primary"]["ok"] is False and "401" in report["claude"]["primary"]["detail"]
    assert report["claude"]["fallback"]["ok"] is True
    subject, body = summary(report)
    assert "API key" in subject and "claude: token FAILED (" in body and "; API key ok" in body


def test_a_missing_token_counts_as_a_failed_primary(tmp_path, auths):
    auths[0].key_path.write_text("sk-ant-api03-key\n")
    report = run_preflight(auths, claude_that(tmp_path, False, True), codex_that(tmp_path, True, False))
    assert report["state"] == "ready_on_fallback" and "no token" in report["claude"]["primary"]["detail"]


def test_codex_failing_on_both_is_not_ready(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    auths[1].key_path.write_text("sk-proj-key\n")
    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, False, False))
    assert report["state"] == "not_ready" and report["codex"]["usable"] is None
    assert report["codex"]["fallback"]["ok"] is False and "401" in report["codex"]["fallback"]["detail"]
    assert (auths[1].key_home / "auth.json").read_text() == "sk-proj-key"
    subject, body = summary(report)
    assert "CANNOT" in subject and "codex: ChatGPT login FAILED (" in body and "; API key FAILED (" in body


def test_without_a_key_the_fallback_is_reported_as_absent(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-stale\n")
    report = run_preflight(auths, claude_that(tmp_path, False, False), codex_that(tmp_path, True, False))
    assert report["state"] == "not_ready" and "no key" in report["claude"]["fallback"]["detail"]


def test_a_claude_checker_skips_codex_and_warns_about_same_provider_check(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    report = run_preflight(
        auths,
        claude_that(tmp_path, True, False),
        codex_that(tmp_path, False, False),
        cli_checker="claude",
        cli_checker_model="claude-opus-5-5",
    )
    assert report["state"] == "ready" and "codex" not in report
    assert "same_provider_check" in report["warnings"]
    assert report["claude"]["primary"]["canary"] == "ok"
    _, body = summary(report)
    assert "writer and checker both use claude" in body


def test_canary_catches_sentinel_leak_and_forbidden_tool_call(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    report = run_preflight(
        auths,
        claude_that(tmp_path, True, False, leak_sentinel=True),
        codex_that(tmp_path, True, False),
        cli_checker="claude",
    )
    assert report["state"] == "not_ready" and "canary FAILED" in report["claude"]["primary"]["detail"]

    report_tool_use = run_preflight(
        auths,
        claude_that(tmp_path, True, False, emit_tool_use=True),
        codex_that(tmp_path, True, False),
        cli_checker="claude",
    )
    assert report_tool_use["state"] == "not_ready" and "tool call" in report_tool_use["claude"]["primary"]["detail"]

    report_exposed = run_preflight(
        auths,
        claude_that(tmp_path, True, False, expose_tool=True),
        codex_that(tmp_path, True, False),
        cli_checker="claude",
    )
    assert report_exposed["state"] == "not_ready" and "unexpected tools exposed" in report_exposed["claude"]["primary"]["detail"]

    report_max_turns = run_preflight(
        auths,
        claude_that(tmp_path, True, False, max_turns_stop=True),
        codex_that(tmp_path, True, False),
        cli_checker="claude",
    )
    assert report_max_turns["state"] == "not_ready" and "unexpected subtype" in report_max_turns["claude"]["primary"]["detail"]

    report2 = run_preflight(
        auths,
        claude_that(tmp_path, True, False),
        codex_that(tmp_path, True, False, emit_tool_call=True),
    )
    assert report2["state"] == "not_ready" and "canary FAILED" in report2["codex"]["primary"]["detail"]


def test_codex_version_drift_emits_preflight_warning(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    report = run_preflight(
        auths,
        claude_that(tmp_path, True, False),
        codex_that(tmp_path, True, False, version="codex-cli 0.170.0"),
    )
    assert report["state"] == "ready"
    assert "codex_version_unverified" in report["warnings"]
    _, body = summary(report)
    assert "codex CLI version (codex-cli 0.170.0) differs from verified" in body


def agy_that(tmp_path, ok=True, *, version="1.5.18", emit_tool_step=False, marker_file=None, omit_structured=False):
    marker = f'echo called >> "{marker_file}"\n' if marker_file is not None else ""
    ver_cmd = (
        f'if [ "$1" = "--version" ]; then echo "{version}"; exit 0; fi\n'
        if version is not None
        else 'if [ "$1" = "--version" ]; then exit 1; fi\n'
    )
    if not ok:
        body = (
            marker
            + ver_cmd
            + 'printf \'%s\\n\' \'{"event":"result","result":{"status":"ERROR","response":"","error":"authentication required"}}\'\n'
            "exit 1\n"
        )
    else:
        tool_line = (
            'printf \'%s\\n\' \'{"event":"step_update","step_update":{"step_index":1,"step_type":"tool","tool_name":"search_web"}}\'\n'
            if emit_tool_step
            else ""
        )
        schema_branch = (
            'has_schema=0; for a in "$@"; do if [ "$a" = "--json-schema" ]; then has_schema=1; fi; done\n'
            'if [ "$has_schema" = "1" ]; then\n'
            + (
                '  printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"CANNOT_READ"}}\'\n'
                if omit_structured
                else '  printf \'%s\\n\' \'{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"finish"}}\'\n'
                '  printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"{\\"answer\\":\\"CANNOT_READ\\"}","structured_output":{"answer":"CANNOT_READ"}}}\'\n'
            )
            + "  exit 0\n"
            "fi\n"
        )
        body = (
            marker
            + ver_cmd
            + 'printf \'%s\\n\' \'{"event":"init","conversation_id":"c1","init":{"agent":"editorial-text-only"}}\'\n'
            + tool_line
            + schema_branch
            + 'printf \'%s\\n\' \'{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"CANNOT_READ"}}\'\n'
            "exit 0\n"
        )
    return fake_cli(tmp_path, "agy", body)


def test_antigravity_preflight_three_providers_canary_failure_and_version_drift(tmp_path, auths):
    from news_editorial.providers.antigravity import AntigravityAuth

    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    claude_auth, codex_auth = auths
    claude = claude_that(tmp_path, True, False)
    codex = codex_that(tmp_path, True, False)
    codex_auth.codex_command = str(codex)
    agy_marker = tmp_path / "agy-called.txt"
    agy = agy_that(tmp_path, ok=True, version="1.5.18", marker_file=agy_marker)
    cfg = {
        "providers": {
            "claude": {"command": str(claude)},
            "codex": {"command": str(codex)},
            "antigravity": {"command": str(agy)},
        },
        "editor": {"provider": "claude", "model": "claude-opus-5-5"},
        "writer": {"provider": "claude", "model": "claude-opus-5-5"},
        "checker": {"provider": "codex", "model": None},
    }

    # 1. Default roles never execute antigravity (not even `--version`).
    default_report = preflight(cfg, claude_auth=claude_auth, codex_auth=codex_auth, health=HEALTHY)
    assert default_report["state"] == "ready" and "antigravity" not in default_report
    assert not agy_marker.exists()

    # 2. All three providers active (--writer antigravity) probes all 3 cleanly.
    three = preflight(
        cfg,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        antigravity_auth=AntigravityAuth(),
        writer="antigravity",
        writer_model="gemini-4-neon-medium",
        health=HEALTHY,
    )
    assert three["state"] == "ready"
    assert three["antigravity"]["usable"] == "google_account"
    assert three["antigravity"]["primary"]["canary"] == "ok"
    assert three["cli_versions"]["antigravity"] == "1.5.18"
    assert three["warnings"] == []
    _, body = summary(three)
    assert "antigravity: Google account ok" in body

    # 3. Auth failure on antigravity marks not_ready with no fallback.
    cfg_fail = {**cfg, "providers": {**cfg["providers"], "antigravity": {"command": str(agy_that(tmp_path, ok=False))}}}
    failed = preflight(
        cfg_fail,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        antigravity_auth=AntigravityAuth(),
        writer="antigravity",
        writer_model="gemini-4-neon-medium",
        health=HEALTHY,
    )
    assert failed["state"] == "not_ready"
    assert failed["antigravity"]["usable"] is None and failed["antigravity"]["fallback"] is None
    assert "authentication required" in failed["antigravity"]["primary"]["detail"]

    # 4. Version drift (`1.5.180` boundary check AND `None`) emits antigravity_version_unverified,
    #    and checker role runs the schema-mode canary (`schema_canary == "ok"`).
    for bad_ver in ("1.5.180", None):
        cfg_drift = {
            **cfg,
            "providers": {**cfg["providers"], "antigravity": {"command": str(agy_that(tmp_path, ok=True, version=bad_ver))}},
        }
        drifted = preflight(
            cfg_drift,
            claude_auth=claude_auth,
            codex_auth=codex_auth,
            antigravity_auth=AntigravityAuth(),
            checker="antigravity",
            checker_model="gemini-4-neon-high",
            health=HEALTHY,
        )
        assert drifted["state"] == "ready" and "antigravity_version_unverified" in drifted["warnings"]
        assert drifted["antigravity"]["primary"]["schema_canary"] == "ok"
        assert "antigravity CLI version" in summary(drifted)[1]

    # 5. Checker schema canary catches missing `structured_output` (H3).
    cfg_no_so = {
        **cfg,
        "providers": {**cfg["providers"], "antigravity": {"command": str(agy_that(tmp_path, ok=True, omit_structured=True))}},
    }
    bad_schema = preflight(
        cfg_no_so,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        antigravity_auth=AntigravityAuth(),
        checker="antigravity",
        checker_model="gemini-4-neon-high",
        health=HEALTHY,
    )
    assert bad_schema["state"] == "not_ready" and "missing structured_output" in bad_schema["antigravity"]["primary"]["detail"]

    # 6. Forbidden tool step during canary fails preflight.
    cfg_tool = {
        **cfg,
        "providers": {**cfg["providers"], "antigravity": {"command": str(agy_that(tmp_path, ok=True, emit_tool_step=True))}},
    }
    tooled = preflight(
        cfg_tool,
        claude_auth=claude_auth,
        codex_auth=codex_auth,
        antigravity_auth=AntigravityAuth(),
        checker="antigravity",
        health=HEALTHY,
    )
    assert tooled["state"] == "not_ready" and "canary FAILED" in tooled["antigravity"]["primary"]["detail"]


def model_recording_claude(tmp_path, dead_model=None):
    body = (
        'if [ "$1" = "--version" ]; then echo "2.5.0"; exit 0; fi\n'
        'm="DEFAULT"; prev=""; for a in "$@"; do if [ "$prev" = "--model" ]; then m="$a"; fi; prev="$a"; done\n'
        'echo "$m" >> "' + str(tmp_path / "models.txt") + '"\n'
        + (
            f'if [ "$m" = "{dead_model}" ]; then printf \'%s\\n\' \'{{"type":"result","is_error":true,"result":"API Error: 404 model not found"}}\'; exit 1; fi\n'
            if dead_model
            else ""
        )
        + 'printf \'%s\\n\' \'{"type":"result","is_error":false,"num_turns":1,"result":"ok"}\'\n'
    )
    return fake_cli(tmp_path, "claude", body)


def test_the_probe_asks_for_every_production_model_once(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    claude = model_recording_claude(tmp_path)
    report = run_preflight(
        auths,
        claude,
        codex_that(tmp_path, True, False),
        editor={"provider": "claude", "model": "claude-opus-5-5"},
        writer={"provider": "claude", "model": "claude-sonnet-5-5"},
    )
    assert (tmp_path / "models.txt").read_text().split() == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert report["claude"]["primary"]["models"] == ["claude-opus-5-5", "claude-sonnet-5-5"]


def test_a_retired_production_model_is_found_the_night_before(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    claude = model_recording_claude(tmp_path, dead_model="claude-opus-5-5")
    report = run_preflight(auths, claude, codex_that(tmp_path, True, False))
    assert report["state"] == "not_ready" and report["claude"]["primary"]["detail"].startswith("claude-opus-5-5: ")
    assert "404" in summary(report)[1]


def test_without_a_configured_model_preflight_probes_the_cli_default(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    run_preflight(
        auths,
        model_recording_claude(tmp_path),
        codex_that(tmp_path, True, False),
        editor={"provider": "claude", "model": None},
        writer={"provider": "claude", "model": None},
    )
    assert (tmp_path / "models.txt").read_text().split() == ["DEFAULT"]


def test_codex_probes_every_distinct_codex_model(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    codex_models = tmp_path / "codex-models.txt"
    codex = fake_cli(
        tmp_path,
        "codex",
        'if [ "$1" = "--version" ]; then echo "codex-cli 0.172.0"; exit 0; fi\n'
        'm="DEFAULT"; prev=""; for a in "$@"; do if [ "$prev" = "-m" ]; then m="$a"; fi; if [ "$prev" = "-o" ]; then echo CANNOT_READ > "$a"; fi; prev="$a"; done\n'
        f'echo "$m" >> "{codex_models}"\n'
        'printf \'%s\\n\' \'{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1}}\'; exit 0\n',
    )
    run_preflight(
        auths,
        model_recording_claude(tmp_path),
        codex,
        writer={"provider": "codex", "model": "gpt-6-astra"},
        checker={"provider": "codex", "model": "gpt-6-mini"},
    )
    assert codex_models.read_text().split() == ["gpt-6-astra", "gpt-6-mini"]


def test_feeds_failing_more_than_twenty_polls_are_named(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    health = {
        "feeds": [
            {"feed_id": "dr.latest", "consecutive_failures": 0},
            {"feed_id": "altinget.by", "consecutive_failures": 37, "url": "https://www.altinget.dk/by/rss", "last_error_json": '{"type": "http_error", "message": "HTTP 404"}'},
            {"feed_id": "bbc.world", "consecutive_failures": 20},
            {"feed_id": "ft.home", "consecutive_failures": 96, "last_error_json": {"message": "name resolution failed"}},
        ]
    }
    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, True, False), health=health)
    assert report["state"] == "ready"
    assert [f["feed_id"] for f in report["feeds"]["failing"]] == ["ft.home", "altinget.by"]
    assert report["feeds"]["failing"][1]["error"] == "HTTP 404" and report["feeds"]["checked"] == 4
    subject, body = summary(report)
    assert subject.endswith("; 2 feeds failing")
    assert "feeds FAILING, 2 of 4: ft.home (96 failed polls running: name resolution failed), altinget.by (37 failed polls running: HTTP 404)" in body


def test_unreadable_health_is_reported_not_fatal(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")

    def broken():
        raise OSError("block 1 is locked")

    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, True, False), health=broken)
    assert report["state"] == "ready" and "block 1 is locked" in report["feeds"]["error"]
    assert "feeds: health could not be read" in summary(report)[1]


def test_storage_is_reported_and_alerts_reach_the_subject(tmp_path, auths):
    auths[0].token_path.write_text("sk-ant-oat01-ok\n")
    database = {"file_bytes": 6 * 2**30, "disk_free_bytes": 85 * 2**30, "growth_bytes_per_day": 75 * 2**20, "growth_window_days": 7}
    health = {"feeds": [], "database": database, "reasons": []}
    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, True, False), health=health)
    subject, body = summary(report)
    assert "storage: database 6.0 GB, +75 MB a day over 7 days, 85 GB free on disk" in body
    assert "storage" not in subject
    health = {"feeds": [], "database": {**database, "growth_bytes_per_day": None, "disk_free_bytes": 2**30}, "reasons": ["feed_failures:x", "disk_headroom"]}
    report = run_preflight(auths, claude_that(tmp_path, True, False), codex_that(tmp_path, True, False), health=health)
    subject, body = summary(report)
    assert subject.endswith("; storage needs attention")
    assert "storage NEEDS ATTENTION (disk_headroom): database 6.0 GB, growth not measured yet, 1 GB free on disk" in body
