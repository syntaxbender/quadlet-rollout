import hashlib
import hmac
from datetime import UTC, datetime, timedelta

from starlette.testclient import TestClient

from quadlet_rollout.models import DeployState
from quadlet_rollout.state import REQUEST_FILE, STATE_FILE, save
from quadlet_rollout.webhook import create_app

KEY = "test-signing-key".ljust(64, "0")
TOKEN = "test-status-token".ljust(64, "0")
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SHA = "1" * 40


def headers(when=None, sha=SHA):
    issued = (when or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    signature = hmac.new(KEY.encode(), f"{issued}\n{sha}".encode(), hashlib.sha256).hexdigest()
    return {"X-Deploy-Sha": sha, "X-Deploy-Time-UTC": issued, "X-Deploy-Signature": signature}


def test_delivery_status_and_retry(tmp_path):
    inbox, state = tmp_path / "inbox", tmp_path / "state"
    nginx, user = state / "nginx", state / "quadlet/ccrstack"
    inbox.mkdir()
    nginx.mkdir(parents=True)
    user.mkdir(parents=True)
    app = TestClient(create_app(inbox, state, KEY, TOKEN))

    assert app.get("/healthz").json() == {"ok": True}
    assert app.get("/deploy/status").status_code == 401
    assert app.get("/deploy/status", headers=AUTH).json()["request"] is None
    assert app.post("/deploy").status_code == 401
    expired = headers(datetime.now(UTC) - timedelta(minutes=6))
    assert app.post("/deploy", headers=expired).status_code == 401
    assert list(inbox.iterdir()) == []

    signed = headers()
    result = app.post("/deploy", headers=signed)
    assert result.status_code == 202
    assert result.headers["Cache-Control"] == "no-store"
    request = result.json()
    inode = (inbox / REQUEST_FILE).stat().st_ino
    assert app.post("/deploy", headers=signed).json() == request
    assert (inbox / REQUEST_FILE).stat().st_ino == inode
    assert app.get("/deploy/status", headers=AUTH).json()["targets"]["nginx"]["status"] == "pending"

    save(
        nginx / STATE_FILE,
        DeployState(
            request_id=request["request_id"], status="failed", phase="validate", error_code="command_failed"
        ),
    )
    save(
        user / STATE_FILE,
        DeployState(
            request_id=request["request_id"],
            status="applied",
            applied_sha=SHA,
            managed_paths=["internal-file"],
        ),
    )
    current = app.get("/deploy/status", headers=AUTH).json()["targets"]
    assert current["nginx"]["status"] == "failed"
    assert current["nginx"]["phase"] == "validate"
    assert current["quadlet/ccrstack"]["applied_sha"] == SHA
    assert "managed_paths" not in current["quadlet/ccrstack"]
    older = headers(datetime.now(UTC) - timedelta(seconds=10))
    assert app.post("/deploy", headers=older).status_code == 409


def test_agent_state_symlink_is_rejected(tmp_path):
    inbox, state = tmp_path / "inbox", tmp_path / "state"
    user = state / "quadlet/ccrstack"
    inbox.mkdir()
    user.mkdir(parents=True)
    app = TestClient(create_app(inbox, state, KEY, TOKEN))
    app.post("/deploy", headers=headers())
    (user / STATE_FILE).symlink_to(inbox / REQUEST_FILE)
    current = app.get("/deploy/status", headers=AUTH).json()["targets"]
    assert current["quadlet/ccrstack"]["error_code"] == "invalid_state"
