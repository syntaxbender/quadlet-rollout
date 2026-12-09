import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .commands import run
from .git import Repository
from .models import DeployError, DeployState
from .state import atomic_write, save

LOG = logging.getLogger(__name__)
CONTAINER_DIR = PurePosixPath(".config/containers/systemd")
UNIT_DIR = PurePosixPath(".config/systemd/user")
NAME = re.compile(r"[A-Za-z0-9_.@-]+")
INSTALL_KEYS = {"WantedBy", "RequiredBy", "Alias", "Also", "UpheldBy"}
HEALTH_TIMEOUT = 180


@dataclass
class DeployPlan:
    writes: dict[PurePosixPath, bytes]
    removes: set[PurePosixPath]
    restarts: set[PurePosixPath]


def unit_path(path: PurePosixPath) -> bool:
    return (
        (
            (path.parent == CONTAINER_DIR and path.suffix == ".container")
            or (path.parent == UNIT_DIR and path.suffix in {".service", ".timer"})
        )
        and not path.name.startswith("-")
        and NAME.fullmatch(path.name) is not None
    )


def container_options(data: bytes) -> dict[str, str]:
    options = {}
    section = ""
    for line in data.decode().splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif section == "[Container]" and not line.startswith(("#", ";")) and "=" in line:
            key, value = line.split("=", 1)
            options[key.strip()] = value.strip()
    return options


def unit_name(path: PurePosixPath, data: bytes) -> str:
    if path.suffix != ".container":
        return path.name
    name = container_options(data).get("ServiceName") or path.stem
    if not NAME.fullmatch(name) or name.startswith("-"):
        raise DeployError("invalid_unit_name", f"Unsupported ServiceName for {path}")
    return f"{name}.service"


def has_install_section(path: PurePosixPath, data: bytes) -> bool:
    if path.suffix == ".container":
        return False
    section = ""
    for line in data.decode().splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif section == "[Install]":
            key, sep, value = line.partition("=")
            if sep and key.strip() in INSTALL_KEYS and value.strip():
                return True
    return False


def target(home: Path, path: PurePosixPath) -> Path:
    if not unit_path(path):
        raise DeployError("invalid_unit_path", f"Unsupported unit path {path}")
    destination = home / path
    if destination.resolve() != destination or destination.is_symlink():
        raise DeployError("unsafe_unit_path", f"Symlink in target {destination}")
    return destination


def plan(home: Path, desired: dict[PurePosixPath, bytes], state: DeployState) -> DeployPlan:
    owned = {PurePosixPath(path) for path in state.managed_paths}
    pending = {PurePosixPath(path) for path in state.pending_restarts}
    writes = {}
    if len({unit_name(path, data) for path, data in desired.items()}) != len(desired):
        raise DeployError("duplicate_unit", "Multiple definitions generate the same systemd unit")
    for path, data in desired.items():
        destination = target(home, path)
        if destination.exists():
            if not destination.is_file():
                raise DeployError("invalid_unit_path", f"Expected a regular file at {destination}")
            if destination.read_bytes() == data:
                continue
            if path not in owned:
                raise DeployError("unmanaged_unit", f"Conflicting unmanaged unit {destination}")
        writes[path] = data
    return DeployPlan(writes, owned - desired.keys(), (pending & desired.keys()) | writes.keys())


def systemctl(*args: str):
    return run(["systemctl", "--user", *args], timeout=240)


def verify_unit(name: str, path: PurePosixPath, data: bytes) -> None:
    fields = (
        systemctl("show", "--property=ActiveState,ConditionResult,Result,Type", name)
        .stdout.decode()
        .splitlines()
    )
    info = dict(line.split("=", 1) for line in fields if "=" in line)
    if info.get("ConditionResult") == "no":
        LOG.info("unit=%s result=skipped reason=condition", name)
        return
    if info.get("ActiveState") == "inactive" and info.get("Type") == "oneshot":
        if info.get("Result") == "success":
            return
    if info.get("ActiveState") != "active":
        raise DeployError("unit_not_active", f"{name} is {info.get('ActiveState', 'unknown')}")
    if path.suffix == ".container":
        verify_container(container_options(data).get("ContainerName") or f"systemd-{path.stem}")


def verify_container(name: str) -> None:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while True:
        payload = run(["podman", "container", "inspect", "--", name], timeout=10).stdout
        container = json.loads(payload)[0]
        status = container.get("State", {})
        if not status.get("Running"):
            raise DeployError("container_stopped", f"Container {name} is not running")
        health = (status.get("Health") or status.get("Healthcheck") or {}).get("Status")
        if health in (None, "", "healthy"):
            return
        if health == "unhealthy":
            raise DeployError("container_unhealthy", f"Healthcheck failed for {name}")
        if time.monotonic() >= deadline:
            raise DeployError("container_health_timeout", f"Timed out waiting for {name}")
        time.sleep(2)


def apply(
    repo: Repository, revision: str, state: DeployState, state_file: Path, *, user: str, home: Path
) -> bool:
    source = repo.tree(revision, f"quadlet-containers/{user}/")
    desired = {path: data for path, data in source.items() if unit_path(path)}
    unexpected = [
        str(path)
        for path in source
        if path.suffix in {".container", ".service", ".timer"} and not unit_path(path)
    ]
    if unexpected:
        raise DeployError("unsupported_unit_layout", f"Unsupported paths: {', '.join(unexpected)}")
    planned = plan(home, desired, state)
    changed = bool(planned.writes or planned.removes or planned.restarts)
    state.managed_paths = sorted(str(path) for path in desired.keys() | planned.removes)
    state.pending_restarts = sorted(str(path) for path in planned.restarts)
    state.phase = "apply"
    save(state_file, state)

    for path in sorted(planned.removes):
        destination = target(home, path)
        if destination.exists():
            data = destination.read_bytes()
            name = unit_name(path, data)
            load = systemctl("show", "--property=LoadState", "--value", name).stdout.strip()
            if load not in {b"not-found", b""}:
                systemctl("stop", name)
            if has_install_section(path, data):
                systemctl("disable", name)
            destination.unlink()
    for path, data in sorted(planned.writes.items()):
        destination = target(home, path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(destination, data)
    if changed:
        systemctl("daemon-reload")
    restart_paths = sorted(planned.restarts)
    for path in restart_paths:
        if has_install_section(path, desired[path]):
            systemctl("reenable", unit_name(path, desired[path]))
    if restart_paths:
        systemctl("restart", *(unit_name(path, desired[path]) for path in restart_paths))
    state.phase = "verify"
    save(state_file, state)
    for path in restart_paths:
        verify_unit(unit_name(path, desired[path]), path, desired[path])
    state.managed_paths = sorted(str(path) for path in desired)
    state.pending_restarts = []
    return changed
