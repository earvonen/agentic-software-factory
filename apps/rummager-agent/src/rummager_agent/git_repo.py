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
    revision: str | None
    default_branch_hint: str | None


def parse_repository_slug(slug: str) -> tuple[str, str] | None:
    """Parse ``owner/repo`` (exactly one slash, two non-empty parts)."""
    s = slug.strip()
    if not s or s.count("/") != 1:
        return None
    owner, _, name = s.partition("/")
    owner, name = owner.strip(), name.strip()
    if not owner or not name or "/" in name:
        return None
    return owner, name


def _owner_repo_from_clone_url(clone_url: str) -> tuple[str, str] | None:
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


def resolve_git_source(
    git_repository: str | None,
    git_clone_url: str | None,
    git_branch: str,
) -> GitSource:
    """
    Resolve owner/repo from ``RUMMAGER_GIT_REPOSITORY`` and/or ``RUMMAGER_GIT_CLONE_URL``.

    Rummager never clones; ``git_clone_url`` is only used to derive owner/repo when the slug is unset.
    """
    b = (git_branch or "").strip()
    url = (git_clone_url or "").strip()
    slug = (git_repository or "").strip()

    if slug:
        parsed = parse_repository_slug(slug)
        if not parsed:
            raise ValueError(
                "RUMMAGER_GIT_REPOSITORY must be exactly owner/repo (one slash, two non-empty parts)"
            )
        owner, repo = parsed
    elif url:
        parsed = _owner_repo_from_clone_url(url)
        if not parsed:
            raise ValueError(
                "Could not parse owner/repo from RUMMAGER_GIT_CLONE_URL; set RUMMAGER_GIT_REPOSITORY"
            )
        owner, repo = parsed
    else:
        raise ValueError("Set RUMMAGER_GIT_REPOSITORY (owner/repo) or RUMMAGER_GIT_CLONE_URL")

    return GitSource(
        owner=owner,
        repo=repo,
        revision=b or None,
        default_branch_hint=b or None,
    )
