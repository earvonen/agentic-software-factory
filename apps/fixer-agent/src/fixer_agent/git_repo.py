from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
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


def _spec_param(pr: dict[str, Any], key: str) -> str | None:
    """Read a string value from PipelineRun spec.params by name."""
    spec = pr.get("spec") or {}
    for p in spec.get("params") or []:
        if not isinstance(p, dict) or p.get("name") != key:
            continue
        v = p.get("value")
        if v is None:
            return None
        if isinstance(v, str):
            s = v.strip()
            return s if s else None
        return str(v).strip() or None
    return None


def _owner_repo_from_clone_url(clone_url: str) -> tuple[str, str] | None:
    """Best-effort owner/repo for GitHub PRs and logging; supports https and git@ GitHub, else URL path tail."""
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


def _annotation(pr: dict[str, Any], key: str) -> str | None:
    md = pr.get("metadata") or {}
    ann = md.get("annotations") or {}
    v = ann.get(key)
    return str(v) if v else None


def _first_github_url(text: str | None) -> str | None:
    if not text:
        return None
    m = _GITHUB_HTTPS.search(text)
    return m.group(0).rstrip("/") if m else None


def discover_git_source(pipelinerun: dict[str, Any]) -> GitSource | None:
    """
    Resolve the GitHub repo (owner/repo) and revision from the PipelineRun. Fixer never clones or
    pushes; this is used only to scope GitHub MCP calls and the PR base branch.

    Primary: ``spec.params`` — ``git-url`` and ``git-revision``. The same ``git-revision`` value is used
    as the GitHub PR merge base (``base``).

    Fallback: Pipelines-as-Code annotations and GitHub URLs in annotations.
    """
    git_url = _spec_param(pipelinerun, "git-url")
    git_revision = _spec_param(pipelinerun, "git-revision")
    if git_url:
        parsed = _owner_repo_from_clone_url(git_url)
        if not parsed:
            logger.warning("Could not parse owner/repo from git-url param: %s", git_url)
            return None
        owner, repo = parsed
        return GitSource(
            owner=owner,
            repo=repo,
            clone_url=git_url,
            revision=git_revision,
            default_branch_hint=git_revision,
        )

    org = _annotation(pipelinerun, "pipelinesascode.tekton.dev/url-org")
    repo = _annotation(pipelinerun, "pipelinesascode.tekton.dev/url-repository")
    sha = _annotation(pipelinerun, "pipelinesascode.tekton.dev/sha")
    branch = _annotation(pipelinerun, "pipelinesascode.tekton.dev/source-branch")
    pr_url = _annotation(pipelinerun, "pipelinesascode.tekton.dev/original-pr-url")

    if org and repo:
        clone_url = f"https://github.com/{org}/{repo}.git"
        return GitSource(
            owner=org,
            repo=repo,
            clone_url=clone_url,
            revision=sha or branch,
            default_branch_hint=branch,
        )

    md = pipelinerun.get("metadata") or {}
    ann = md.get("annotations") or {}
    for val in ann.values():
        if not isinstance(val, str):
            continue
        url = _first_github_url(val)
        if url:
            m = _GITHUB_HTTPS.search(url)
            if m:
                o, r = m.group(1), m.group(2)
                return GitSource(
                    owner=o,
                    repo=r,
                    clone_url=f"https://github.com/{o}/{r}.git",
                    revision=sha,
                    default_branch_hint=branch,
                )

    src = _first_github_url(pr_url)
    if src:
        m = _GITHUB_HTTPS.search(src)
        if m:
            o, r = m.group(1), m.group(2)
            return GitSource(
                owner=o,
                repo=r,
                clone_url=f"https://github.com/{o}/{r}.git",
                revision=sha,
                default_branch_hint=branch,
            )

    return None
