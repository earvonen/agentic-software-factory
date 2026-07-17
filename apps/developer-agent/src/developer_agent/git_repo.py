from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_GITHUB_HTTPS = re.compile(
    r"https?://(?:[^@]+@)?github\.com/([^/]+)/([^/.]+)(?:\.git)?",
    re.I,
)
_GITHUB_SSH = re.compile(
    r"git@github\.com:([^/]+)/([^/.]+)(?:\.git)?\s*$",
    re.I,
)


@dataclass(frozen=True)
class GitSource:
    owner: str
    repo: str
    clone_url: str
    revision: str | None
    default_branch_hint: str | None


def git_source_from_clone_url(clone_url: str, branch: str) -> GitSource | None:
    """Build GitSource from configured clone URL and branch (PR base / context ref)."""
    url = clone_url.strip()
    if not url:
        return None
    b = branch.strip()
    parsed = _owner_repo_from_clone_url(url)
    if not parsed:
        logger.warning("Could not parse owner/repo from DEVELOPER_GIT_CLONE_URL: %s", url)
        return None
    owner, repo = parsed
    return GitSource(
        owner=owner,
        repo=repo,
        clone_url=url,
        revision=b or None,
        default_branch_hint=b or None,
    )


def _owner_repo_from_clone_url(clone_url: str) -> tuple[str, str] | None:
    """Best-effort owner/repo from HTTPS/SSH GitHub URLs or URL path tail."""
    u = clone_url.strip()
    m = _GITHUB_HTTPS.search(u)
    if m:
        return m.group(1), m.group(2)
    m = _GITHUB_SSH.match(u)
    if m:
        return m.group(1), m.group(2)
    if u.startswith("git@"):
        tail = u.split(":", 1)[-1]
        parts = tail.replace(".git", "").strip("/").split("/")
        if len(parts) >= 2:
            return parts[-2], parts[-1]
        return None
    path = urlparse(u).path.strip("/")
    parts = [x for x in path.split("/") if x]
    if len(parts) >= 2:
        return parts[-2], parts[-1].removesuffix(".git")
    return None
