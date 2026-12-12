import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

import pytest

from quadlet_rollout import nginx
from quadlet_rollout.commands import run
from quadlet_rollout.models import DeployError


@pytest.mark.skipif(shutil.which("nginx") is None, reason="Nginx binary is required")
def test_invalid_nginx_release_keeps_current_site_available(tmp_path, monkeypatch):
    enabled = tmp_path / "enabled"
    enabled.mkdir()
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=enabled, stream_enabled=tmp_path / "stream")
    previous, candidate = "a" * 40, "b" * 40

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    def vhost(value):
        return f"server {{ listen 127.0.0.1:{port}; location / {{ return 200 '{value}'; }} }}\n".encode()

    sites.prepare(previous, {"http-example.conf": vhost("previous")})
    sites.prepare(candidate, {"http-example.conf": b"invalid_directive;\n"})
    sites.write_active(previous)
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


@pytest.mark.skipif(shutil.which("nginx") is None, reason="Nginx binary is required")
def test_stream_release_fails_without_include_and_rolls_back_invalid_config(tmp_path, monkeypatch):
    module = Path("/usr/lib/nginx/modules/ngx_stream_module.so")
    if not module.exists():
        pytest.skip("The distribution's Nginx stream module is required")

    enabled = tmp_path / "enabled"
    stream_enabled = tmp_path / "stream"
    enabled.mkdir()
    stream_enabled.mkdir()
    sites = nginx.Sites(releases=tmp_path / "releases", enabled=enabled, stream_enabled=stream_enabled)
    previous, target, broken = (letter * 40 for letter in ("a", "b", "c"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    def stream_config(text):
        return f"server {{ listen 127.0.0.1:{port}; return '{text}'; }}\n".encode()

    sites.prepare(previous, {"stream/tcp.conf": stream_config("previous")})
    sites.prepare(target, {"stream/tcp.conf": stream_config("next")})
    sites.prepare(broken, {"stream/tcp.conf": b"invalid_stream_directive;\n"})
    base_config = f"load_module {module};\npid {tmp_path / 'nginx.pid'};\nevents {{}}\n"
    config = tmp_path / "nginx.conf"
    config.write_text(base_config)
    base = ["nginx", "-p", str(tmp_path), "-c", str(config)]
    run_command = nginx.run

    def run_fixture(args):
        assert args[0] == "nginx"
        return run_command([*base, *args[1:]])

    monkeypatch.setattr(nginx, "run", run_fixture)
    monkeypatch.setattr(nginx, "reload_nginx", lambda: None)
    with pytest.raises(DeployError, match="inside its stream block"):
        sites.activate(previous, None, {})
    assert not sites.stream_active.exists()

    config.write_text(base_config + f"stream {{ include {stream_enabled}/*.conf; }}\n")
    sites.write_active(previous)
    process = subprocess.Popen([*base, "-g", "daemon off;"], stderr=subprocess.PIPE)
    monkeypatch.setattr(nginx, "reload_nginx", lambda: run_command([*base, "-s", "reload"]))

    def wait_for(text):
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
                    if client.recv(128) == text:
                        return
            except OSError:
                pass
            time.sleep(0.02)
        pytest.fail(f"Nginx stream did not serve {text!r}")

    try:
        wait_for(b"previous")
        sites.activate(target, previous, {})
        wait_for(b"next")
        with pytest.raises(DeployError, match="invalid_stream_directive"):
            sites.activate(broken, target, {})
        assert sites.stream_active.read_bytes() == sites.include(target, stream=True)
        wait_for(b"next")
    finally:
        process.terminate()
        process.communicate(timeout=5)
