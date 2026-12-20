import subprocess
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from quadlet_rollout import nginx
from quadlet_rollout.models import DeployError, DeployState

TEMPLATE = PurePosixPath("stream/acme-dns.conf.tmpl")
FILES = {TEMPLATE: b"server { listen @ACME_DNS_LISTEN_IP@:53; }"}
IP = "192.0.2.10"
OUTPUT = "quadlet-rollout-acme-dns.conf"


@pytest.mark.parametrize(
    "args",
    [
        ["acme-dns", "--acme-dns-domain", "example.com"],
        ["app", "--acme-dns-domain", "example.com", "--acme-dns-listen-ip", IP],
        ["acme-dns", "--acme-dns-domain", "example.com\nKEY=value", "--acme-dns-listen-ip", IP],
        ["acme-dns", "--acme-dns-domain", "example.com", "--acme-dns-listen-ip", "0.0.0.0"],
    ],
)
def test_installer_rejects_invalid_settings_before_installation(args):
    script = Path(__file__).parents[1] / "install.sh"
    result = subprocess.run(
        ["bash", script, "--domain", "deploy.example.com", "--email", "x@y.z", *args],
        capture_output=True,
    )
    assert result.returncode == 1
    assert b"acme-dns" in result.stderr.lower()


def test_stream_is_opt_in_and_can_be_updated_at_the_same_git_revision(tmp_path, monkeypatch):
    path = tmp_path / OUTPUT
    monkeypatch.setattr(nginx, "dns_listening", lambda address: True)
    reloads = []
    monkeypatch.setattr(nginx, "test_nginx", lambda *args: None)
    monkeypatch.setattr(nginx, "reload_nginx", lambda: reloads.append(True))
    assert not nginx.deploy_dns(tmp_path, FILES, None)
    assert not path.exists()
    assert nginx.deploy_dns(tmp_path, FILES, IP)
    assert path.read_bytes() == b"server { listen 192.0.2.10:53; }"
    assert not nginx.deploy_dns(tmp_path, FILES, IP)
    assert nginx.deploy_dns(tmp_path, FILES, "192.0.2.20")
    assert b"192.0.2.20" in path.read_bytes()
    with pytest.raises(DeployError, match="acme-dns.conf.tmpl"):
        nginx.deploy_dns(tmp_path, {}, IP)
    with pytest.raises(ValueError):
        nginx.deploy_dns(tmp_path, FILES, "192.0.2.20:53; include bad")
    with pytest.raises(DeployError, match="single host"):
        nginx.deploy_dns(tmp_path, FILES, "0.0.0.0")
    assert b"192.0.2.20" in path.read_bytes()
    assert nginx.deploy_dns(tmp_path, FILES, None)
    assert not path.exists()
    assert len(reloads) == 3


def test_dns_checks_both_nginx_sockets_and_restores_previous_listener(tmp_path, monkeypatch):
    path = tmp_path / OUTPUT
    path.write_bytes(b"previous")
    sockets = [
        f'tcp LISTEN 0 511 {IP}:53 0.0.0.0:* users:(("nginx",pid=5,fd=6))',
        f'udp UNCONN 0 0 {IP}:53 0.0.0.0:* users:(("other",pid=6,fd=7))',
    ]
    monkeypatch.setattr(
        nginx, "run", lambda *args, **kw: SimpleNamespace(stdout="\n".join(sockets).encode())
    )
    monkeypatch.setattr(nginx.time, "sleep", lambda _: None)
    reloads = []
    monkeypatch.setattr(nginx, "test_nginx", lambda candidate: None)
    monkeypatch.setattr(nginx, "reload_nginx", lambda: reloads.append(path.read_bytes()))
    with pytest.raises(DeployError, match="TCP and UDP"):
        nginx.deploy_dns(tmp_path, FILES, IP)
    assert reloads == [b"server { listen 192.0.2.10:53; }", b"previous"]
    assert path.read_bytes() == b"previous"
    sockets[1] = sockets[1].replace("other", "nginx")
    assert nginx.dns_listening(IP)


def test_dns_available_even_when_an_unrelated_site_certificate_fails(tmp_path, monkeypatch):
    files = {**FILES, PurePosixPath("http/default.conf"): b"server {}"}
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=tmp_path, stream_enabled=tmp_path)
    repo = SimpleNamespace(tree=lambda *args: files)
    monkeypatch.setenv("ACME_DNS_LISTEN_IP", IP)
    monkeypatch.setattr(nginx, "test_nginx", lambda candidate: None)
    monkeypatch.setattr(nginx, "reload_nginx", lambda: None)
    monkeypatch.setattr(nginx, "dns_listening", lambda address: True)

    def fail(_):
        raise DeployError("certificate_issue_failed", "failed")

    monkeypatch.setattr(sites, "issue_needed", fail)
    with pytest.raises(DeployError, match="failed"):
        nginx.apply(repo, "a" * 40, DeployState(), tmp_path / "state.json", sites=sites)
    assert IP.encode() in (tmp_path / OUTPUT).read_bytes()
