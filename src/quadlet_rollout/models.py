from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

Status = Literal["running", "applied", "unchanged", "failed"]
Phase = Literal["fetch", "plan", "apply", "dns", "certificates", "validate", "reload", "verify"]


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class DeployRequest:
    request_id: str
    notified_sha: str
    issued_at: str


@dataclass
class DeployState:
    request_id: str = ""
    status: Status | None = None
    target_sha: str | None = None
    applied_sha: str | None = None
    phase: Phase | None = None
    error_code: str | None = None
    updated_at: str = field(default_factory=utc_now)
    managed_paths: list[str] = field(default_factory=list)
    pending_restarts: list[str] = field(default_factory=list)
    nginx_release: str | None = None


class DeployError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)
