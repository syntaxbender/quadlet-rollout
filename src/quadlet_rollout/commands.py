import os
import subprocess
from collections.abc import Sequence

from .models import DeployError


def run(
    args: Sequence[str],
    *,
    timeout: int = 90,
    allowed: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as error:
        raise DeployError("command_timeout", f"{args[0]} exceeded {timeout}s") from error
    except OSError as error:
        raise DeployError("command_unavailable", f"Could not start {args[0]}: {error}") from error
    if result.returncode not in allowed:
        detail = result.stderr.decode(errors="replace").strip()[-3000:]
        raise DeployError("command_failed", f"{args[0]} exited {result.returncode}: {detail}")
    return result
