import argparse
import logging
import os
import pwd
from functools import partial
from pathlib import Path

from . import nginx, quadlet
from .git import Repository
from .state import REQUEST_FILE, STATE_FILE
from .worker import run_pending

ROOT = Path("/var/lib/quadlet-rollout")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("agent", choices=["quadlet", "nginx"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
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
