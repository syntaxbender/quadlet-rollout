import json
import os
import stat
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .models import DeployRequest, DeployState, utc_now

REQUEST_FILE = "deploy_request.json"
STATE_FILE = "deploy_state.json"
MAX_RECORD_BYTES = 256 * 1024


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"Expected a regular file at {path}")
        data = file.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError(f"Record exceeds {MAX_RECORD_BYTES} bytes at {path}")
    record = json.loads(data)
    if not isinstance(record, dict):
        raise ValueError(f"Expected a JSON object at {path}")
    return record


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def request_at(path: Path) -> DeployRequest | None:
    record = read_json(path)
    return DeployRequest(**record) if record is not None else None


def state_at(path: Path) -> DeployState:
    record = read_json(path)
    return DeployState(**record) if record is not None else DeployState()


def save(path: Path, record: DeployRequest | DeployState) -> None:
    if isinstance(record, DeployState):
        record.updated_at = utc_now()
    atomic_write(path, (json.dumps(asdict(record), sort_keys=True) + "\n").encode())
