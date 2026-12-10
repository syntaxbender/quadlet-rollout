import argparse
import logging
import os
import pwd
from functools import partial
from pathlib import Path

from . import nginx, quadlet, users
from .git import Repository
from .models import DeployError
from .state import REQUEST_FILE, STATE_FILE
from .worker import run_pending

ROOT = Path("/var/lib/quadlet-rollout")


def main() -> int:
    parser = argparse.ArgumentParser(prog="quadlet-rollout")
    commands = parser.add_subparsers(dest="agent", required=True)
    commands.add_parser("quadlet")
    commands.add_parser("nginx")
    user_operations = commands.add_parser("user").add_subparsers(dest="action", required=True)
    for action in ("add", "remove"):
        user_operations.add_parser(action).add_argument("accounts", nargs="+")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.agent == "user":
        if os.geteuid() != 0:
            parser.error("Run rollout user management as root")
        try:
            users.configure(ROOT, args.action, args.accounts)
        except (DeployError, OSError) as error:
            logging.error("%s", error)
            return 1
        return 0

    url = os.environ["ROLLOUT_REPO_URL"]
    account = pwd.getpwuid(os.getuid())
    if args.agent == "quadlet":
        if account.pw_uid == 0:
            parser.error("Quadlet deployment requires a non-root account")
        home = Path(account.pw_dir).resolve()
        repository = Repository(url, home / ".local/share/quadlet-rollout/repository")
        state_path = ROOT / "state/quadlet" / account.pw_name / STATE_FILE
        apply = partial(quadlet.apply, user=account.pw_name, home=home)
    else:
        if account.pw_uid != 0:
            parser.error("Nginx deployment requires root")
        repository = Repository(url, ROOT / "repositories/nginx")
        state_path = ROOT / "state/nginx" / STATE_FILE
        apply = nginx.apply
    return run_pending(ROOT / "inbox" / REQUEST_FILE, state_path, repository, apply)


if __name__ == "__main__":
    raise SystemExit(main())
