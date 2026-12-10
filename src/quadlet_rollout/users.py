import fcntl
import logging
import os
import pwd
import re
import stat
from pathlib import Path

from .commands import run
from .models import DeployError

LOG = logging.getLogger(__name__)
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]*")
AGENT_UNITS = ("quadlet-agent.path", "quadlet-agent.service")


def find_account(name: str) -> pwd.struct_passwd | None:
    if not ACCOUNT.fullmatch(name) or name == "quadlet-rollout":
        raise DeployError("invalid_account", f"Invalid service account: {name}")
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        return None
    if account.pw_uid == 0:
        raise DeployError("invalid_account", "Use a non-root service account.")
    return account


def directory_owner(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise DeployError("invalid_registration", f"Expected a real directory at {path}")
    return info.st_uid


def user_systemctl(account: pwd.struct_passwd, *args: str) -> None:
    runtime = f"/run/user/{account.pw_uid}"
    run(
        [
            "runuser",
            "-u",
            account.pw_name,
            "--",
            "env",
            f"XDG_RUNTIME_DIR={runtime}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
            "systemctl",
            "--user",
            *args,
        ]
    )


def archived_registration(root: Path, active: Path, uid: int) -> Path:
    inactive = root / "inactive"
    inactive.mkdir(mode=0o700, exist_ok=True)
    by_user = inactive / "quadlet"
    by_user.mkdir(mode=0o700, exist_ok=True)
    return by_user / f"{active.name}.{uid}"


def add(root: Path, active: Path, account: pwd.struct_passwd) -> None:
    uid = account.pw_uid
    owner = directory_owner(active)
    if owner is not None and owner != uid:
        raise DeployError("registration_owner_changed", f"Remove the old registration for {active.name}")
    archive = archived_registration(root, active, uid)
    archived_owner = directory_owner(archive)
    if archived_owner is not None and (archived_owner != uid or owner is not None):
        raise DeployError("registration_conflict", f"Conflicting archived registration at {archive}")

    run(["loginctl", "enable-linger", account.pw_name])
    run(["systemctl", "start", f"user@{uid}.service"])
    user_systemctl(account, "daemon-reload")
    user_systemctl(account, "enable", *AGENT_UNITS)

    if owner is None:
        if archived_owner is None:
            archive.mkdir(mode=0o700)
            try:
                archive.chmod(0o755)
                os.chown(archive, uid, account.pw_gid)
            except OSError:
                archive.rmdir()
                raise
        archive.rename(active)
    try:
        user_systemctl(account, "start", "quadlet-agent.path")
        user_systemctl(account, "start", "--no-block", "quadlet-agent.service")
    except (DeployError, OSError):
        if owner is None:
            try:
                user_systemctl(account, "disable", "--now", *AGENT_UNITS)
            except DeployError as error:
                LOG.warning("Could not disable rollout units for %s: %s", account.pw_name, error)
            active.rename(archive)
        raise
    LOG.info("Rollout enabled for %s", account.pw_name)


def remove(root: Path, active: Path, account: pwd.struct_passwd | None) -> None:
    owner = directory_owner(active)
    if owner is None:
        LOG.info("Rollout is already disabled for %s", active.name)
        return
    archive = archived_registration(root, active, owner)
    if directory_owner(archive) is not None:
        raise DeployError("registration_conflict", f"An archived registration already exists at {archive}")

    if account is not None and account.pw_uid == owner:
        manager = run(["systemctl", "is-active", "--quiet", f"user@{owner}.service"], allowed=(0, 3, 4))
        if manager.returncode == 0:
            user_systemctl(account, "disable", "--now", *AGENT_UNITS)
        else:
            user_systemctl(account, "--root=/", "disable", *AGENT_UNITS)
    active.rename(archive)
    LOG.info("Rollout disabled for %s. State archived at %s", active.name, archive)


def configure(root: Path, action: str, names: list[str]) -> None:
    registrations = root / "state" / "quadlet"
    if not registrations.is_dir():
        raise DeployError("rollout_not_installed", "Install Quadlet Rollout before configuring users.")
    accounts = {name: find_account(name) for name in names}
    if action == "add":
        missing = [name for name, account in accounts.items() if account is None]
        if missing:
            raise DeployError("account_missing", f"Create the account with Shman first: {', '.join(missing)}")

    fd = os.open(registrations, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for name, account in accounts.items():
            if action == "add" and account is not None:
                add(root, registrations / name, account)
            else:
                remove(root, registrations / name, account)
    finally:
        os.close(fd)
