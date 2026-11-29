import pytest

from news_editorial.config import ConfigError, load_desk_config, parse_desk_models


def test_the_local_overlay_fills_in_deployment_names_one_level_deep(tmp_path):
    base = tmp_path / "desk.yaml"
    base.write_text("publish_root: x\ndelivery:\n  bucket: null\n  aws_command: aws\n")
    local = tmp_path / "desk.local.yaml"
    local.write_text("delivery:\n  bucket: live-bucket\n")
    config = load_desk_config(base, local)
    assert config["delivery"] == {"bucket": "live-bucket", "aws_command": "aws"}
    assert config["publish_root"] == "x"
    assert load_desk_config(base, tmp_path / "missing.yaml")["delivery"]["bucket"] is None


def test_role_blocks_replace_whole_so_switching_provider_drops_old_model(tmp_path):
    base = tmp_path / "desk.yaml"
    base.write_text(
        "providers:\n  claude:\n    command: claude\n  codex:\n    command: codex\n"
        "editor:\n  provider: claude\n  model: claude-opus-5-5\n"
        "writer:\n  provider: claude\n  model: claude-opus-5-5\n  effort: high\n"
        "checker:\n  provider: codex\n  model: null\n"
    )
    local = tmp_path / "desk.local.yaml"
    local.write_text(
        "providers:\n  codex:\n    command: /opt/bin/codex\n"
        "writer:\n  provider: codex\n"
    )
    config = load_desk_config(base, local)
    models = parse_desk_models(config)
    assert models.command_for("claude") == "claude"
    assert models.command_for("codex") == "/opt/bin/codex"
    assert models.writer.provider == "codex"
    assert models.writer.model is None and models.writer.effort is None
    assert models.same_provider_check is True


def test_cli_overrides_clear_stale_model_only_when_provider_changes():
    models = parse_desk_models(
        {
            "editor": {"provider": "claude", "model": "claude-opus-5-5"},
            "writer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            "checker": {"provider": "codex", "model": "gpt-6-astra", "effort": "medium"},
        }
    )
    # Switching writer to codex without --writer-model clears the Claude model & effort.
    switched = models.with_overrides(writer_provider="codex")
    assert switched.writer.provider == "codex" and switched.writer.model is None and switched.writer.effort is None
    # Switching checker to claude WITH --checker-model sets the new model.
    opus_checker = models.with_overrides(checker_provider="claude", checker_model="claude-opus-5-5")
    assert opus_checker.checker.provider == "claude" and opus_checker.checker.model == "claude-opus-5-5"
    assert opus_checker.checker.effort is None
    # Changing only the model keeps the existing provider and effort.
    same_prov = models.with_overrides(checker_model="gpt-6-mini")
    assert same_prov.checker.provider == "codex" and same_prov.checker.model == "gpt-6-mini" and same_prov.checker.effort == "medium"


def test_unknown_provider_or_unsupported_editor_provider_fails_fast():
    with pytest.raises(ConfigError) as err:
        parse_desk_models({"writer": {"provider": "opnai"}})
    assert err.value.error_type == "invalid_config"

    with pytest.raises(ConfigError) as err:
        parse_desk_models({"editor": {"provider": "codex"}})
    assert err.value.error_type == "invalid_config"
    assert "editor" in str(err.value) and "claude" in str(err.value)


def test_committed_desk_yaml_parses_with_production_defaults():
    models = parse_desk_models(load_desk_config(local=load_desk_config.__defaults__[0].with_name("nonexistent.yaml")))
    assert models.editor.provider == "claude" and models.editor.model == "claude-opus-5-5" and models.editor.effort == "medium"
    assert models.writer.provider == "claude" and models.writer.model == "claude-opus-5-5" and models.writer.effort == "medium"
    assert models.checker.provider == "codex" and models.checker.model == "gpt-6.2-sol" and models.checker.effort == "medium"
    assert models.defaults_for("antigravity") == ("gemini-4-neon-medium", None)
    assert models.same_provider_check is False


def test_provider_defaults_apply_on_cli_switch_and_local_overlay(tmp_path):
    base = load_desk_config(local=tmp_path / "nonexistent.yaml")
    models = parse_desk_models(base)

    # CLI switches without explicit --*-model pick up each target provider's configured default.
    codex_writer = models.with_overrides(writer_provider="codex")
    assert codex_writer.writer.provider == "codex" and codex_writer.writer.model == "gpt-6.2-sol" and codex_writer.writer.effort == "medium"

    claude_checker = models.with_overrides(checker_provider="claude")
    assert claude_checker.checker.provider == "claude" and claude_checker.checker.model == "claude-opus-5-5" and claude_checker.checker.effort == "medium"

    agy_writer = models.with_overrides(writer_provider="antigravity")
    assert agy_writer.writer.provider == "antigravity" and agy_writer.writer.model == "gemini-4-neon-medium" and agy_writer.writer.effort is None

    agy_high = models.with_overrides(checker_provider="antigravity", checker_model="gemini-4-neon-high")
    assert agy_high.checker.provider == "antigravity" and agy_high.checker.model == "gemini-4-neon-high" and agy_high.checker.effort is None

    # Local overlay omitting model/effort inherits from providers.<name>; explicit null stays null.
    local = tmp_path / "desk.local.yaml"
    local.write_text("writer:\n  provider: antigravity\nchecker:\n  provider: codex\n  model: null\n")
    overlaid = parse_desk_models(load_desk_config(local=local))
    assert overlaid.writer.model == "gemini-4-neon-medium" and overlaid.writer.effort is None
    assert overlaid.checker.model is None and overlaid.checker.effort == "medium"

    # Omitted role blocks also inherit from their default provider's defaults.
    omitted = parse_desk_models(
        {"providers": {"codex": {"command": "codex", "default_model": "gpt-6.2-astra", "default_effort": "low"}}}
    )
    assert omitted.checker.provider == "codex" and omitted.checker.model == "gpt-6.2-astra" and omitted.checker.effort == "low"


def test_legacy_config_keys_null_role_and_unsafe_effort_fail_fast():
    for old_key in ("editor_model", "writer_model", "checker_model", "editor_command", "codex_command"):
        with pytest.raises(ConfigError) as err:
            parse_desk_models({old_key: "something"})
        assert err.value.error_type == "invalid_config" and old_key in str(err.value)

    with pytest.raises(ConfigError) as err:
        parse_desk_models({"writer": None})
    assert err.value.error_type == "invalid_config" and "writer" in str(err.value)

    with pytest.raises(ConfigError) as err:
        parse_desk_models({"checker": {"provider": "codex", "effort": 'high"\n[evil]'}})
    assert err.value.error_type == "invalid_config"


def test_profile_for_is_single_source_of_truth():
    from news_editorial.config import profile_for

    assert profile_for("editor", "claude") == "desk"
    assert profile_for("writer", "claude") == "read_dir"
    assert profile_for("writer", "codex") == "text_only"
    assert profile_for("writer", "antigravity") == "text_only"
    assert profile_for("checker", "claude") == "text_only"
    assert profile_for("checker", "codex") == "text_only"
    assert profile_for("checker", "antigravity") == "text_only"
    with pytest.raises(ConfigError):
        profile_for("editor", "codex")
    with pytest.raises(ConfigError):
        profile_for("editor", "antigravity")


def test_committed_desk_yaml_includes_agy_provider_with_unchanged_defaults():
    models = parse_desk_models(load_desk_config(local=load_desk_config.__defaults__[0].with_name("nonexistent.yaml")))
    assert models.command_for("antigravity") == "agy"
    assert models.editor.provider == "claude" and models.writer.provider == "claude" and models.checker.provider == "codex"
