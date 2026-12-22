"""The two hand-run ways to deliver: `deliver`, and `verify-live --fix`."""

import argparse
import fcntl

import pytest

from news_editorial import actions, deliver, run, verify
from news_editorial.cli import ActionError


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A desk whose configured publish root, lock and AWS delivery are all the test's own."""
    delivered = []
    monkeypatch.setattr(run, "LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(run, "load_desk_config", lambda: {"publish_root": str(tmp_path / "site"), "delivery": {"bucket": "b", "site_url": "https://example.test"}})
    monkeypatch.setattr(deliver, "deliver", lambda root, config: delivered.append(root) or {"synced": True})
    return delivered


def reports(monkeypatch, *states):
    """verify_live answers with these states in turn."""
    queue = [{"state": s, "fixable": s == "not_delivered", "problems": [] if s == "ok" else [s], "site": "x", "local_edition": "e"} for s in states]
    monkeypatch.setattr(verify, "verify_live", lambda *a, **k: queue.pop(0))


def args(**kwargs):
    return argparse.Namespace(**{"publish_root": None, "site_url": None, "fix": True, "notify": False, **kwargs})


def hold_lock(tmp_path):
    lock = (tmp_path / "run.lock").open("a+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def test_deliver_sends_the_configured_publish_root(desk, tmp_path):
    assert actions.deliver_action(args())["synced"] is True
    assert desk == [tmp_path / "site"]


def test_deliver_refuses_another_publish_root(desk, tmp_path):
    with pytest.raises(ActionError) as refused:
        actions.deliver_action(args(publish_root=str(tmp_path / "trial")))
    assert refused.value.error_type == "not_the_live_root" and desk == []


def test_deliver_refuses_while_a_run_holds_the_lock(desk, tmp_path):
    with hold_lock(tmp_path), pytest.raises(ActionError) as busy:
        actions.deliver_action(args())
    assert busy.value.error_type == "lock_busy" and desk == []


def test_verify_live_fix_delivers_when_nothing_else_is_running(desk, tmp_path, monkeypatch):
    reports(monkeypatch, "not_delivered", "ok")
    assert actions.verify_live_action(args())["fix"]["after"] == "ok"
    assert desk == [tmp_path / "site"]


def test_verify_live_fix_leaves_delivery_to_a_run_in_progress(desk, tmp_path, monkeypatch):
    reports(monkeypatch, "not_delivered")
    with hold_lock(tmp_path), pytest.raises(ActionError) as problem:
        actions.verify_live_action(args())
    assert desk == [] and "a run holds the lock" in problem.value.details["fix"]["error"]


def test_verify_live_fix_refuses_another_publish_root(desk, tmp_path, monkeypatch):
    reports(monkeypatch, "not_delivered")
    with pytest.raises(ActionError) as problem:
        actions.verify_live_action(args(publish_root=str(tmp_path / "trial")))
    assert desk == [] and "publish root" in problem.value.details["fix"]["error"]
