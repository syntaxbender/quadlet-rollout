import logging
from collections.abc import Callable
from pathlib import Path

from .git import Repository
from .models import DeployError, DeployState
from .state import request_at, save, state_at

LOG = logging.getLogger(__name__)
Apply = Callable[[Repository, str, DeployState, Path], bool]


def run_pending(request_file: Path, state_file: Path, repo: Repository, apply: Apply) -> int:
    state = state_at(state_file)
    request = request_at(request_file)
    exit_code = 0
    while request is not None:
        if state.request_id == request.request_id and state.status != "running":
            if state.status == "failed":
                return 1
            return exit_code
        state.request_id = request.request_id
        state.status = "running"
        state.target_sha = None
        state.phase = "fetch"
        state.error_code = None
        save(state_file, state)
        try:
            target = repo.fetch(request.notified_sha, state.applied_sha)
            state.target_sha = target
            state.phase = "plan"
            save(state_file, state)
            changed = apply(repo, target, state, state_file)
            state.applied_sha = target
            state.status = "applied" if changed else "unchanged"
            state.phase = None
            exit_code = 0
            LOG.info("request=%s commit=%s result=%s", state.request_id, target, state.status)
        except (DeployError, OSError, ValueError) as error:
            state.status = "failed"
            state.error_code = error.code if isinstance(error, DeployError) else "invalid_or_unreadable_file"
            exit_code = 1
            LOG.error(
                "request=%s phase=%s code=%s %s", state.request_id, state.phase, state.error_code, error
            )
        save(state_file, state)
        request = request_at(request_file)
        if request is None or request.request_id == state.request_id:
            break
    return exit_code
