import subprocess
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from quadlet_rollout import nginx, quadlet
from quadlet_rollout.git import Repository
from quadlet_rollout.models import DeployError, DeployRequest, DeployState
from quadlet_rollout.state import save, state_at
from quadlet_rollout.worker import run_pending

UNIT = PurePosixPath(".config/containers/systemd/web.container")
OTHER_UNIT = PurePosixPath(".config/containers/systemd/other.container")
UNIT_DATA = b"[Container]\nImage=example.org/web:latest\n"


def test_quadlet_retries_after_copy_and_stops_only_managed_units(tmp_path, monkeypatch):
    home, state_file = tmp_path / "home", tmp_path / "deploy_state.json"
    home.mkdir()
    calls = []
    desired = {UNIT: UNIT_DATA}
    repo = SimpleNamespace(tree=lambda *_: desired)
    state = DeployState()
    failing = True

    def systemctl(*args):
        calls.append(args)
        if args[0] == "restart" and failing:
            raise DeployError("command_failed", "restart failed")
        return SimpleNamespace(stdout=b"loaded")

    monkeypatch.setattr(quadlet, "systemctl", systemctl)
    monkeypatch.setattr(quadlet, "verify_unit", lambda *args: calls.append(("verify", args[0])))
    with pytest.raises(DeployError):
        quadlet.apply(repo, "sha", state, state_file, user="app", home=home)
    assert (home / UNIT).read_bytes() == UNIT_DATA
    assert state_at(state_file).pending_restarts == [str(UNIT)]

    failing = False
    state = state_at(state_file)
    calls.clear()
    assert quadlet.apply(repo, "sha", state, state_file, user="app", home=home)
    assert calls == [("daemon-reload",), ("restart", "web.service"), ("verify", "web.service")]
    calls.clear()
    assert not quadlet.apply(repo, "sha", state, state_file, user="app", home=home)
    assert not calls

    (home / OTHER_UNIT).write_bytes(UNIT_DATA)
    env_file = (home / UNIT).with_suffix(".env")
    env_file.write_text("EXAMPLE=fixture")
    desired.clear()
    assert quadlet.apply(repo, "sha", state, state_file, user="app", home=home)
    assert ("stop", "web.service") in calls
    assert not (home / UNIT).exists()
    assert (home / OTHER_UNIT).is_file()
    assert env_file.read_text() == "EXAMPLE=fixture"


def test_existing_unmanaged_unit_conflict(tmp_path):
    destination = tmp_path / UNIT
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"local unit")
    with pytest.raises(DeployError, match="Conflicting unmanaged unit"):
        quadlet.plan(tmp_path, {UNIT: UNIT_DATA}, DeployState())
    assert destination.read_bytes() == b"local unit"


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def test_fetch_reads_user_partition_and_rejects_non_main_commit(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    git(source, "config", "user.email", "fixture@example.com")
    git(source, "config", "user.name", "Fixture")
    for user in ("a", "b"):
        path = source / "quadlet-containers" / user / UNIT
        path.parent.mkdir(parents=True)
        path.write_bytes(UNIT_DATA + user.encode())
    git(source, "add", ".")
    git(source, "commit", "-m", "initial")
    initial = git(source, "rev-parse", "HEAD")
    git(source, "commit", "--allow-empty", "-m", "newer")
    latest = git(source, "rev-parse", "HEAD")
    git(source, "switch", "-c", "other")
    git(source, "commit", "--allow-empty", "-m", "outside main")
    outside = git(source, "rev-parse", "HEAD")
    repo = Repository(str(source), tmp_path / "cache")
    assert repo.fetch(initial, None) == latest
    assert repo.tree(latest, "quadlet-containers/a/") == {UNIT: UNIT_DATA + b"a"}
    with pytest.raises(DeployError, match="outside the history"):
        repo.fetch(outside, latest)


def test_worker_keeps_applied_sha_and_consumes_new_notification(tmp_path):
    request_file, state_file = tmp_path / "request.json", tmp_path / "state.json"
    save(request_file, DeployRequest("one", "target-one", "time"))
    save(state_file, DeployState(applied_sha="prior"))
    repo = SimpleNamespace(fetch=lambda sha, previous: sha)
    calls = []

    def apply(_repo, target, state, _path):
        calls.append(target)
        assert state.applied_sha == "prior"
        if target == "target-one":
            save(request_file, DeployRequest("two", "target-two", "time"))
            raise DeployError("bad_configuration", "fixture")
        return False

    assert run_pending(request_file, state_file, repo, apply) == 0
    assert calls == ["target-one", "target-two"]
    assert state_at(state_file).applied_sha == "target-two"
    assert run_pending(request_file, state_file, repo, apply) == 0
    assert calls == ["target-one", "target-two"]


def test_nginx_restores_active_include_after_reload_failure(tmp_path, monkeypatch):
    enabled = tmp_path / "enabled"
    stream_enabled = tmp_path / "stream"
    enabled.mkdir()
    stream_enabled.mkdir()
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=enabled, stream_enabled=stream_enabled)
    previous, target = "a" * 40, "b" * 40
    sites.prepare(previous, {"http-old.conf": b"old config", "stream/dns.conf": b"old stream"})
    sites.prepare(target, {"http-new.conf": b"new config", "stream/dns.conf": b"new stream"})
    sites.write_active(previous)
    calls = []

    def reload():
        calls.append((sites.active.read_bytes(), sites.stream_active.read_bytes()))
        if calls[-1][0] == sites.include(target):
            raise DeployError("fixture_reload_failed", "reload failed")

    monkeypatch.setattr(nginx, "test_nginx", lambda _stream=None: None)
    monkeypatch.setattr(nginx, "reload_nginx", reload)
    with pytest.raises(DeployError, match="reload failed"):
        sites.activate(target, previous, {})
    assert calls == [
        (sites.include(target), sites.include(target, stream=True)),
        (sites.include(previous), sites.include(previous, stream=True)),
    ]


def test_nginx_deploys_and_removes_stream_configs(tmp_path, monkeypatch):
    enabled = tmp_path / "enabled"
    stream_enabled = tmp_path / "stream"
    enabled.mkdir()
    stream_enabled.mkdir()
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=enabled, stream_enabled=stream_enabled)
    first, second = "a" * 40, "b" * 40
    stream_config = PurePosixPath("stream/dns.conf")
    revisions = {first: {stream_config: b"server {}"}, second: {}}
    repo = SimpleNamespace(tree=lambda sha, prefix: revisions[sha])
    state = DeployState()
    state_file = tmp_path / "state.json"
    validated = []
    monkeypatch.setattr(nginx, "test_nginx", lambda stream=None: validated.append(stream))
    monkeypatch.setattr(nginx, "reload_nginx", lambda: None)

    assert nginx.apply(repo, first, state, state_file, sites=sites)
    assert (sites.releases / first / "stream/dns.conf").read_bytes() == b"server {}"
    assert sites.stream_active.read_bytes() == sites.include(first, stream=True)
    state.applied_sha = first
    assert nginx.apply(repo, second, state, state_file, sites=sites)
    assert not sites.stream_active.exists()
    assert validated == [sites.stream_active, None]


def test_certificate_bundle_is_literal_validated_data():
    path = PurePosixPath("cert-bundles/example.env")
    cert = b"CERT_NAME=example\nCERT_EMAIL=ops@example.org\nDOMAINS=example.org www.example.org\n"
    parsed = nginx.certificate_definitions({path: cert})
    assert parsed["example"].domains == {"example.org", "www.example.org"}
    with pytest.raises(DeployError, match="Invalid or repeated"):
        nginx.certificate_definitions({path: cert + b"DOMAINS=other.example.org\n"})
    with pytest.raises(DeployError, match="Invalid domain list"):
        nginx.certificate_definitions({path: cert.replace(b"www.example.org", b"invalid_domain")})
