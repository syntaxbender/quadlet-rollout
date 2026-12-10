import os
import pwd
from types import SimpleNamespace

import pytest

from quadlet_rollout import users
from quadlet_rollout.models import DeployError, DeployState
from quadlet_rollout.state import STATE_FILE, save, state_at
from quadlet_rollout.webhook import get_targets


@pytest.fixture
def enrollment(tmp_path, monkeypatch):
    active = tmp_path / "state/quadlet"
    active.mkdir(parents=True)
    uid, gid = os.getuid() or 12345, os.getgid() or 12345
    calls = []

    def get_account(name):
        if name == "missing":
            raise KeyError(name)
        return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", "/bin/bash"))

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(users.pwd, "getpwnam", get_account)
    monkeypatch.setattr(users, "run", run)
    return tmp_path, active, calls


def user_commands(calls):
    return [args[args.index("--user") + 1 :] for args in calls if args[0] == "runuser"]


def test_add_remove_and_readd_preserve_state_and_isolate_target(enrollment):
    root, registry, calls = enrollment
    users.configure(root, "add", ["app", "other"])
    original = DeployState(request_id="accepted", status="applied", applied_sha="a" * 40)
    save(registry / "app" / STATE_FILE, original)
    assert get_targets(root / "state").keys() == {"quadlet/app", "quadlet/other"}
    assert ["start", "--no-block", "quadlet-agent.service"] in user_commands(calls)

    calls.clear()
    users.configure(root, "remove", ["app"])
    assert get_targets(root / "state").keys() == {"quadlet/other"}
    archive = root / "inactive/quadlet" / f"app.{os.getuid() or 12345}"
    assert state_at(archive / STATE_FILE) == original
    assert (root / "inactive").stat().st_mode & 0o077 == 0
    assert user_commands(calls) == [["disable", "--now", *users.AGENT_UNITS]]
    assert [command[0] for command in calls] == ["systemctl", "runuser"]
    assert all("other" not in command for command in calls)

    calls.clear()
    users.configure(root, "remove", ["app"])
    assert not calls

    users.configure(root, "add", ["app"])
    assert state_at(registry / "app" / STATE_FILE) == original
    assert not archive.exists()


@pytest.mark.parametrize("name", ["missing", "quadlet-rollout", "../unsafe"])
def test_invalid_or_missing_account_is_rejected_before_enrolling_anyone(enrollment, name):
    root, registry, calls = enrollment
    with pytest.raises(DeployError):
        users.configure(root, "add", ["app", name])
    assert not calls
    assert not list(registry.iterdir())


def test_failed_activation_restores_inactive_membership(enrollment, monkeypatch):
    root, registry, calls = enrollment

    def user_systemctl(account, *args):
        calls.append(list(args))
        if args[0] == "start":
            raise DeployError("command_failed", "Could not start user unit")

    monkeypatch.setattr(users, "user_systemctl", user_systemctl)
    with pytest.raises(DeployError, match="Could not start user unit"):
        users.configure(root, "add", ["app"])
    assert not (registry / "app").exists()
    assert not get_targets(root / "state")
    assert ["disable", "--now", *users.AGENT_UNITS] in calls


def test_removing_inactive_account_does_not_start_user_manager(enrollment, monkeypatch):
    root, registry, calls = enrollment
    users.configure(root, "add", ["app"])
    calls.clear()

    def inactive(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=3 if args[:2] == ["systemctl", "is-active"] else 0)

    monkeypatch.setattr(users, "run", inactive)
    users.configure(root, "remove", ["app"])
    assert user_commands(calls) == [["--root=/", "disable", *users.AGENT_UNITS]]
    assert not any("start" in call for call in calls)
    assert not (registry / "app").exists()
