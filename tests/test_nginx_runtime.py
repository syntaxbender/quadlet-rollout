import shutil
import socket
import subprocess
import time
from urllib.request import urlopen

import pytest

from quadlet_rollout import nginx
from quadlet_rollout.commands import run
from quadlet_rollout.models import DeployError


@pytest.mark.skipif(shutil.which("nginx") is None, reason="Nginx binary is required")
def test_invalid_nginx_release_keeps_current_site_available(tmp_path, monkeypatch):
    enabled = tmp_path / "enabled"
    enabled.mkdir()
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=enabled)
    previous, candidate = "a" * 40, "b" * 40

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    def vhost(value):
        return f"server {{ listen 127.0.0.1:{port}; location / {{ return 200 '{value}'; }} }}\n".encode()

    sites.prepare(previous, {"http-example.conf": vhost("previous")})
    sites.prepare(candidate, {"http-example.conf": b"invalid_directive;\n"})
    sites.write_active(sites.include(previous))
    config = tmp_path / "nginx.conf"
    config.write_text(
        f"pid {tmp_path / 'nginx.pid'};\n"
        "error_log stderr;\n"
        "events {}\n"
        f"http {{ access_log off; include {enabled}/*.conf; }}\n"
    )
    base = ["nginx", "-p", str(tmp_path), "-c", str(config)]
    process = subprocess.Popen([*base, "-g", "daemon off;"], stderr=subprocess.PIPE)
    endpoint = f"http://127.0.0.1:{port}"

    def wait_for(value):
        for _ in range(50):
            try:
                with urlopen(endpoint, timeout=1) as response:
                    if response.read() == value:
                        return
            except OSError:
                pass
            time.sleep(0.02)
        pytest.fail(f"Nginx did not serve {value!r}")

    monkeypatch.setattr(nginx, "test_nginx", lambda: run([*base, "-t"]))
    monkeypatch.setattr(nginx, "reload_nginx", lambda: run([*base, "-s", "reload"]))
    try:
        wait_for(b"previous")
        with pytest.raises(DeployError):
            sites.activate(candidate, previous, {})
        assert sites.active.read_bytes() == sites.include(previous)
        wait_for(b"previous")
        new_commit = "c" * 40
        sites.prepare(new_commit, {"http-example.conf": vhost("new")})
        sites.activate(new_commit, previous, {})
        wait_for(b"new")
    finally:
        process.terminate()
        process.communicate(timeout=5)
