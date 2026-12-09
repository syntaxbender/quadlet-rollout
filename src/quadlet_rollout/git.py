import re
from pathlib import Path, PurePosixPath

from .commands import run
from .models import DeployError

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MAIN_REF = "refs/remotes/origin/main"


class Repository:
    def __init__(self, url: str, directory: Path):
        self.url = url
        self.directory = directory

    def _run(self, *args: str, allowed: tuple[int, ...] = (0,)):
        return run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.directory), *args],
            allowed=allowed,
        )

    def fetch(self, notified_sha: str, applied_sha: str | None) -> str:
        if not SHA.fullmatch(notified_sha):
            raise DeployError("invalid_commit", "The notification contains an invalid commit SHA")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not (self.directory / ".git").is_dir():
            self._run("init", "--quiet")
        self._run("fetch", "--quiet", "--no-tags", self.url, f"+refs/heads/main:{MAIN_REF}")
        target = self._run("rev-parse", "--verify", MAIN_REF).stdout.decode().strip()
        self._require_ancestor(notified_sha, target, "notification_not_on_main")
        if applied_sha:
            self._require_ancestor(applied_sha, target, "main_rewritten")
        return target

    def _require_ancestor(self, earlier: str, later: str, code: str) -> None:
        if not SHA.fullmatch(earlier):
            raise DeployError(code, "Invalid saved commit")
        if self._run("merge-base", "--is-ancestor", earlier, later, allowed=(0, 1, 128)).returncode:
            raise DeployError(code, f"{earlier} is outside the history of {later}")

    def tree(self, revision: str, prefix: str) -> dict[PurePosixPath, bytes]:
        result = {}
        listing = self._run("ls-tree", "-rz", revision, "--", prefix).stdout
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, object_id = metadata.split()
            path = PurePosixPath(raw_path.decode()).relative_to(prefix.rstrip("/"))
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise DeployError("unsupported_git_entry", f"Expected a regular Git file at {prefix}{path}")
            result[path] = self._run("cat-file", "blob", object_id.decode()).stdout
        return result
