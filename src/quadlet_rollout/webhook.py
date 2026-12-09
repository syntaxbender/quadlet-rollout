import hashlib
import hmac
import logging
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .git import SHA
from .models import DeployRequest
from .state import REQUEST_FILE, STATE_FILE, read_json, request_at, save

LOG = logging.getLogger(__name__)
SIGNATURE = re.compile(r"[0-9a-f]{64}")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
PUBLIC_STATE = ("status", "target_sha", "applied_sha", "phase", "error_code", "updated_at")
VALID_STATUS = {"running", "applied", "unchanged", "failed"}


def authenticate(sha: str, issued_at: str, signature: str, key: bytes) -> DeployRequest | None:
    if not (SHA.fullmatch(sha) and TIMESTAMP.fullmatch(issued_at) and SIGNATURE.fullmatch(signature)):
        return None
    try:
        timestamp = datetime.fromisoformat(issued_at)
    except ValueError:
        return None
    if abs(datetime.now(UTC) - timestamp) > timedelta(minutes=5):
        return None
    message = f"{issued_at}\n{sha}".encode()
    expected = hmac.digest(key, message, "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        return None
    return DeployRequest(hashlib.sha256(message).hexdigest(), sha, issued_at)


def response(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status, headers={"Cache-Control": "no-store"})


def agent_status(path: Path, request_id: str) -> dict:
    try:
        record = read_json(path / STATE_FILE) or {}
        if record.get("request_id") != request_id:
            return {"status": "pending", "applied_sha": record.get("applied_sha")}
        status = record.get("status")
        if not isinstance(status, str) or status not in VALID_STATUS:
            raise ValueError("Invalid agent state")
        return {key: record[key] for key in PUBLIC_STATE if isinstance(record.get(key), str)}
    except (OSError, ValueError):
        return {"status": "failed", "phase": "state", "error_code": "invalid_state"}


def get_targets(root: Path) -> dict[str, Path]:
    users = root / "quadlet"
    targets = {}
    if users.is_dir():
        targets.update(
            {f"quadlet/{p.name}": p for p in sorted(users.iterdir()) if p.is_dir() and not p.is_symlink()}
        )
    nginx = root / "nginx"
    if nginx.is_dir() and not nginx.is_symlink():
        targets["nginx"] = nginx
    return targets


def create_app(inbox: Path, status_root: Path, signing_key: str, status_token: str) -> Starlette:
    if min(len(signing_key), len(status_token)) < 32:
        raise ValueError("DEPLOY_SIGNING_KEY and DEPLOY_STATUS_TOKEN require at least 32 characters")
    request_file = inbox / REQUEST_FILE
    lock = Lock()

    def deploy(http: Request) -> JSONResponse:
        delivery = authenticate(
            http.headers.get("X-Deploy-Sha", ""),
            http.headers.get("X-Deploy-Time-UTC", ""),
            http.headers.get("X-Deploy-Signature", ""),
            signing_key.encode(),
        )
        if delivery is None:
            return response({"error": "invalid_signature_or_timestamp"}, 401)
        try:
            with lock:
                current = request_at(request_file)
                if current and delivery.issued_at < current.issued_at:
                    return response({"error": "superseded", "current_request_id": current.request_id}, 409)
                if current != delivery:
                    save(request_file, delivery)
        except (OSError, ValueError, TypeError):
            LOG.exception("Could not persist deployment notification")
            return response({"error": "write_failed"}, 503)
        return response(asdict(delivery), 202)

    def status(http: Request) -> JSONResponse:
        auth = http.headers.get("authorization", "").encode()
        if not hmac.compare_digest(auth, f"Bearer {status_token}".encode()):
            return response({"error": "invalid_status_token"}, 401)
        try:
            current = request_at(request_file)
            if current is None:
                return response({"request": None, "targets": {}})
            targets = {
                name: agent_status(path, current.request_id)
                for name, path in get_targets(status_root).items()
            }
        except (OSError, ValueError, TypeError):
            LOG.exception("Could not read rollout status")
            return response({"error": "status_unavailable"}, 503)
        return response({"request": asdict(current), "targets": targets})

    def health(_http: Request) -> JSONResponse:
        return response({"ok": True})

    return Starlette(
        routes=[
            Route("/deploy", deploy, methods=["POST"]),
            Route("/deploy/status", status, methods=["GET"]),
            Route("/healthz", health, methods=["GET"]),
        ]
    )


def from_env() -> Starlette:
    return create_app(
        Path("/data/inbox"),
        Path("/data/state"),
        os.environ["DEPLOY_SIGNING_KEY"],
        os.environ["DEPLOY_STATUS_TOKEN"],
    )
