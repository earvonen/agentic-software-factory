from __future__ import annotations

import hashlib
import logging
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from llama_stack_client import LlamaStackClient

from scribe_agent.config import McpRegistration, Settings
from scribe_agent.connector_tools import (
    _stack_http_client,
    list_connectors,
    resolve_connector,
)
from scribe_agent.git_repo import GitSource, git_source_from_clone_url
from scribe_agent.handoff_client import notify_handoff
from scribe_agent.llama_tools import run_tool_assisted_fix
from scribe_agent.observability import init_mlflow, trace_span
from scribe_agent.mcp_github import (
    create_issue_via_mcp,
    get_file_contents_via_mcp,
    parse_json_loose,
)
from scribe_agent.state_store import StateStore

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are **Scribe**, an agent that turns plain-text notes into well-scoped **GitHub issues**.

You receive the full text of a `.txt` file and metadata about the **target GitHub repository** (owner/repo and
branch). The agent has **no direct network access to GitHub**; use **GitHub MCP** via the Llama Stack gateway
to read repository context. A local **workspace** directory is available for staging notes if helpful.

Your job:
1. **Research first with GitHub MCP on the configured branch** before proposing any code change. Use tools such as
   `get_file_contents` (always pass the configured branch as `ref`), directory/search tools, and README reads.
   Workspace tools apply only to files you create locally in the workspace — they are **not** the GitHub tree.
2. Decompose the source text into **one or more** discrete issues. Each issue should be actionable and
   self-contained where possible.
3. Decide for **each** issue whether an **AI coding agent** (e.g. Developer agent) is expected to implement it.
   Set `"assign_to_agent": true` when the source text says that an AI agent, coding agent, **Developer** agent,
   automated agent, or similar must implement the change. Human-only or informational items should use
   `"assign_to_agent": false`.

**Evidence rules (mandatory for agent-assigned issues):**
- Do **not** invent file paths, identifiers, APIs, or current values.
- Every `assign_to_agent: true` issue MUST include an `evidence` array with at least one object
  `{"path":"<repo-relative path>","snippet":"<verbatim excerpt>"}`.
- Each `snippet` must be copied **verbatim** from a successful MCP file read on the configured branch (short is fine;
  include the exact lines that prove the current state, e.g. `const speed = 6;`).
- Cite **text/source files only** (e.g. `.js`, `.ts`, `.py`, `.yaml`, `.md`). Do **not** put binary assets
  (images, fonts, archives) in `evidence` — proving a file exists is not evidence; cite the **code that
  references** that asset instead.
- Issue bodies that prescribe edits must describe the **real** current code from that evidence — not a guessed
  alternative implementation.

**Do not** create GitHub issues yourself with MCP during this run; the service will create them from your plan.

When you are finished researching, respond with a **single JSON object** and **no tool calls** in that final
turn. The JSON must have this exact shape:
```json
{"issues":[{"title":"...","body":"...","assign_to_agent":true,"evidence":[{"path":"public/app.js","snippet":"const speed = 6;"}]}]}
```

Rules for the JSON:
- `issues` is a non-empty array unless the source text truly contains no actionable items (then use `[]`).
- Every issue must have a non-empty `title` and a `body` (markdown allowed) that includes enough context from
  the source text.
- Use `assign_to_agent: true` whenever the source assigns implementation to an AI/Developer/automated agent.
- For `assign_to_agent: false`, `evidence` may be omitted or `[]`.
- For `assign_to_agent: true`, `evidence` is required and must match MCP reads as above.

Ignore unrelated tool groups (e.g. Kubernetes) unless the text explicitly requires them."""


def _mcp_registrations_for_startup(
    client: LlamaStackClient,
    settings: Settings,
) -> list[McpRegistration]:
    registrations = settings.parsed_mcp_registrations()
    if registrations:
        return registrations

    connectors = list_connectors(client)
    out: list[McpRegistration] = []
    for gid in settings.tool_group_id_list:
        connector = resolve_connector(gid, connectors)
        if not connector:
            logger.warning(
                "No connector for tool group %r at startup; MCP tools may fail until toolgroups are registered",
                gid,
            )
            continue
        out.append(
            McpRegistration(
                toolgroup_id=gid,
                provider_id="model-context-protocol",
                mcp_uri=connector.url,
            )
        )
    return out


def _register_mcp_endpoints(client: LlamaStackClient, settings: Settings) -> None:
    registrations = _mcp_registrations_for_startup(client, settings)
    if not registrations:
        return

    for reg in registrations:
        try:
            if hasattr(client, "toolgroups"):
                client.toolgroups.register(
                    toolgroup_id=reg.toolgroup_id,
                    provider_id=reg.provider_id,
                    mcp_endpoint={"uri": reg.mcp_uri},
                )
            else:
                with _stack_http_client(client) as http:
                    resp = http.post(
                        "/v1/toolgroups",
                        json={
                            "toolgroup_id": reg.toolgroup_id,
                            "provider_id": reg.provider_id,
                            "mcp_endpoint": {"uri": reg.mcp_uri},
                        },
                    )
                    resp.raise_for_status()
            logger.info("Registered MCP toolgroup %s", reg.toolgroup_id)
        except Exception as e:
            logger.warning(
                "Could not register MCP toolgroup %s (may already exist): %s",
                reg.toolgroup_id,
                e,
            )


def _resolve_model_id(client: LlamaStackClient, configured: str | None) -> str:
    if configured:
        return configured
    models = client.models.list()
    if not models:
        raise RuntimeError("LLAMA_STACK_MODEL_ID is unset and Llama Stack returned no models")
    mid = models[0].id
    logger.info("Using first available Llama Stack model: %s", mid)
    return mid


def _build_user_prompt(
    source_path: Path,
    source_text: str,
    repo_path: Path,
    branch: str,
    owner: str,
    repo: str,
) -> str:
    return f"""## Source file
Path: `{source_path}`

## Target GitHub repository
- **owner:** `{owner}`
- **repo:** `{repo}`
- **branch (required MCP `ref` for every file read):** `{branch}`

## Local workspace
Path: `{repo_path}` (staging only; no git clone — use GitHub MCP to read remote repository files)

## Research requirements
1. Before writing the final JSON, call GitHub MCP `get_file_contents` (and related tools) against **`{owner}/{repo}`**
   with **`ref="{branch}"`** for every file you cite.
2. Agent-assigned issues must include `evidence[].path` + `evidence[].snippet` copied verbatim from those reads.
3. Prefer minimal, accurate edits to the real code on `{branch}`; never invent a different file shape.

## Plain text to decompose into issues

```
{source_text}
```
"""


def _normalize_for_snippet_match(text: str) -> str:
    return " ".join(text.replace("\r\n", "\n").split())


def _strip_snippet_fences(snippet: str) -> str:
    s = snippet.strip()
    fence = re.match(r"^```(?:\w+)?\s*\n([\s\S]*?)\n```\s*$", s)
    if fence:
        return fence.group(1).strip()
    return s


def _parse_evidence(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or item.get("file") or "").strip().lstrip("/")
        snippet = _strip_snippet_fences(str(item.get("snippet") or item.get("quote") or ""))
        if path and snippet:
            out.append({"path": path, "snippet": snippet})
    return out


def _parse_issue_plan(model_text: str) -> list[dict[str, Any]]:
    parsed = parse_json_loose(model_text)
    if not isinstance(parsed, dict):
        return []
    issues = parsed.get("issues")
    if not isinstance(issues, list):
        return []
    out: list[dict[str, Any]] = []
    for item in issues:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        body = str(item.get("body") or "").strip()
        raw_flag = item.get("assign_to_agent")
        if raw_flag is None:
            raw_flag = item.get("for_agent")
        if isinstance(raw_flag, bool):
            assign_to_agent = raw_flag
        else:
            assign_to_agent = str(raw_flag).lower() in ("true", "1", "yes")
        out.append(
            {
                "title": title,
                "body": body or "(no description)",
                "assign_to_agent": assign_to_agent,
                "evidence": _parse_evidence(item.get("evidence")),
            }
        )
    return out


def _snippet_found_in_file(snippet: str, file_text: str) -> bool:
    if snippet in file_text:
        return True
    return _normalize_for_snippet_match(snippet) in _normalize_for_snippet_match(file_text)


def _format_evidence_section(branch: str, evidence: list[dict[str, str]]) -> str:
    lines = [f"## Evidence (verified on branch `{branch}` via GitHub MCP)", ""]
    for ev in evidence:
        lines.append(f"### `{ev['path']}`")
        lines.append("")
        lines.append("```")
        lines.append(ev["snippet"])
        lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip()


def _verify_and_filter_planned_issues(
    settings: Settings,
    client: LlamaStackClient,
    model_id: str,
    owner: str,
    repo: str,
    branch: str,
    planned: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Keep human-only issues as-is. For agent-assigned issues, require evidence whose
    snippets appear in files on the configured branch (fetched via MCP).

    If some evidence items fail and others succeed, keep the issue with only the
    verified items (do not drop the whole issue for one bad citation).
    """
    file_cache: dict[str, str] = {}
    kept: list[dict[str, Any]] = []
    problems: list[str] = []

    for item in planned:
        if not item["assign_to_agent"]:
            kept.append(item)
            continue

        evidence = item.get("evidence") or []
        if not evidence:
            problems.append(f"{item['title']!r}: assign_to_agent true but evidence missing")
            continue

        verified: list[dict[str, str]] = []
        for ev in evidence:
            path = ev["path"]
            if path not in file_cache:
                try:
                    file_cache[path] = get_file_contents_via_mcp(
                        client,
                        settings,
                        model_id,
                        owner=owner,
                        repo=repo,
                        path=path,
                        ref=branch,
                    )
                except Exception as e:
                    problems.append(f"{item['title']!r}: failed to read `{path}`@{branch}: {e}")
                    continue
            if not _snippet_found_in_file(ev["snippet"], file_cache[path]):
                problems.append(
                    f"{item['title']!r}: snippet for `{path}` not found on `{branch}` "
                    f"(snippet={ev['snippet'][:120]!r})"
                )
                continue
            verified.append(ev)

        if not verified:
            problems.append(f"{item['title']!r}: no evidence snippets verified; dropping issue")
            continue
        enriched = dict(item)
        enriched["evidence"] = verified
        kept.append(enriched)

    return kept, problems


_EVIDENCE_RETRY_SUFFIX = """

## Correction required
Your previous plan failed evidence verification. Re-read **text/source** files with GitHub MCP using the
configured branch as `ref`, then return JSON again. Every `assign_to_agent: true` issue MUST include
`evidence` with `path` + `snippet` copied **verbatim** from those MCP reads. Do not invent code that is not
in the repository. Do not use binary asset paths (e.g. `.png`) as evidence — cite the code that references them.
"""


def _discover_txt_files(watch: Path, recursive: bool) -> list[Path]:
    if not watch.is_dir():
        return []
    if recursive:
        return sorted(
            {
                p.resolve()
                for p in watch.rglob("*.txt")
                if p.is_file() and not any(part.startswith(".") for part in p.relative_to(watch).parts)
            }
        )
    return sorted(
        p
        for p in watch.glob("*.txt")
        if p.is_file() and not p.name.startswith(".")
    )


def _maybe_notify_developer(
    settings: Settings,
    issue_number: int | None,
    issue_url: str,
) -> None:
    if not settings.event_handoff:
        return
    if issue_number is None:
        logger.warning(
            "Event handoff on but no issue number to notify Developer (url=%r)",
            issue_url,
        )
        return
    notify_handoff(
        settings.developer_handoff_url,
        {"kind": "issue", "number": issue_number},
    )


def process_text_file(
    settings: Settings,
    state: StateStore,
    client: LlamaStackClient,
    model_id: str,
    src: GitSource,
    txt_path: Path,
    content: str,
    content_sha256: str,
) -> dict[str, Any]:
    ws = Path(settings.workspace_root) / f"scribe-{content_sha256[:24]}"
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)
    logger.info("Prepared empty workspace at %s (GitHub access via Llama Stack MCP only)", ws)

    user_prompt = _build_user_prompt(
        txt_path.resolve(),
        content,
        ws,
        settings.git_branch,
        src.owner,
        src.repo,
    )

    logger.info("Invoking Llama Stack (model=%s) for %s", model_id, txt_path)
    model_reply = ""
    planned: list[dict[str, Any]] = []
    evidence_problems: list[str] = []
    try:
        for attempt in range(2):
            prompt = user_prompt if attempt == 0 else user_prompt + _EVIDENCE_RETRY_SUFFIX
            if attempt:
                logger.warning(
                    "Retrying Scribe research for %s after evidence failures: %s",
                    txt_path,
                    "; ".join(evidence_problems[:5]),
                )
            try:
                model_reply = run_tool_assisted_fix(
                    client=client,
                    model_id=model_id,
                    tool_group_ids=settings.tool_group_id_list,
                    repo_root=ws,
                    system_prompt=SYSTEM_PROMPT,
                    user_prompt=prompt,
                    max_iterations=settings.max_llm_iterations,
                )
            except Exception:
                logger.exception("Llama Stack run failed for %s", txt_path)
                state.mark_content_processed(
                    content_sha256,
                    {
                        "reason": "llm_failed",
                        "source_path": str(txt_path.resolve()),
                    },
                )
                return {
                    "source": txt_path.name,
                    "status": "llm_failed",
                }

            logger.info("Model reply (excerpt): %s", model_reply[:2000])
            raw_planned = _parse_issue_plan(model_reply)
            if not raw_planned:
                if attempt == 0:
                    evidence_problems = ["no issues parsed from model output"]
                    continue
                logger.warning(
                    "No issues parsed from model output for %s; marking processed to avoid a tight loop",
                    txt_path,
                )
                state.mark_content_processed(
                    content_sha256,
                    {
                        "reason": "no_issues_parsed",
                        "source_path": str(txt_path.resolve()),
                        "model_excerpt": model_reply[:8000],
                    },
                )
                return {
                    "source": txt_path.name,
                    "status": "no_issues_parsed",
                    "issues_created": 0,
                }

            planned, evidence_problems = _verify_and_filter_planned_issues(
                settings,
                client,
                model_id,
                src.owner,
                src.repo,
                settings.git_branch,
                raw_planned,
            )
            if evidence_problems:
                logger.warning(
                    "Evidence verification issues for %s: %s",
                    txt_path,
                    "; ".join(evidence_problems),
                )
            if planned:
                break
            if attempt == 1:
                logger.warning(
                    "All agent-assigned issues failed evidence checks for %s; not creating issues",
                    txt_path,
                )
                state.mark_content_processed(
                    content_sha256,
                    {
                        "reason": "evidence_verification_failed",
                        "source_path": str(txt_path.resolve()),
                        "problems": evidence_problems,
                        "model_excerpt": model_reply[:8000],
                    },
                )
                return {
                    "source": txt_path.name,
                    "status": "evidence_verification_failed",
                    "issues_created": 0,
                }
    finally:
        if ws.exists():
            try:
                shutil.rmtree(ws)
            except OSError as e:
                logger.warning("Could not remove workspace %s: %s", ws, e)

    if not planned:
        logger.warning("No verified issues to create for %s; marking processed", txt_path)
        state.mark_content_processed(
            content_sha256,
            {
                "reason": "no_verified_issues",
                "source_path": str(txt_path.resolve()),
                "problems": evidence_problems,
                "model_excerpt": model_reply[:8000],
            },
        )
        return {
            "source": txt_path.name,
            "status": "no_verified_issues",
            "issues_created": 0,
        }

    agent_label = settings.agent_implementation_label.strip() or "agent"
    created_urls: list[str] = []

    for item in planned:
        labels = [agent_label] if item["assign_to_agent"] else []
        title = item["title"][:250]
        body_parts = [
            f"Created by **Scribe** from `{txt_path.name}`.",
            "",
            "---",
            "",
            item["body"],
        ]
        if item.get("evidence"):
            body_parts.extend(
                [
                    "",
                    _format_evidence_section(settings.git_branch, item["evidence"]),
                ]
            )
        body = "\n".join(body_parts)
        if settings.dry_run_no_issues:
            logger.info(
                "SCRIBE_DRY_RUN_NO_ISSUES: would create issue %r labels=%s evidence=%s",
                title,
                labels,
                item.get("evidence"),
            )
            created_urls.append(f"(dry-run) {title}")
            continue
        try:
            url, issue_number = create_issue_via_mcp(
                client,
                settings,
                model_id,
                owner=src.owner,
                repo=src.repo,
                title=title,
                body=body,
                labels=labels,
            )
            created_urls.append(url)
            logger.info("Created issue: %s", url)
            if labels:
                _maybe_notify_developer(settings, issue_number, url)
        except Exception:
            logger.exception("create_issue MCP failed for %r", title)
            state.mark_content_processed(
                content_sha256,
                {
                    "reason": "create_issue_failed",
                    "source_path": str(txt_path.resolve()),
                    "partial_created": created_urls,
                    "failed_title": title,
                },
            )
            return {
                "source": txt_path.name,
                "status": "create_issue_failed",
                "issues_created": len(created_urls),
                "issue_urls": created_urls,
            }

    state.mark_content_processed(
        content_sha256,
        {
            "source_path": str(txt_path.resolve()),
            "issues_created": len(created_urls),
            "issue_urls": created_urls,
        },
    )
    return {
        "source": txt_path.name,
        "status": "completed",
        "issues_created": len(created_urls),
        "issue_urls": created_urls,
    }



def run_forever(settings: Settings, state: StateStore) -> None:
    src = git_source_from_clone_url(settings.git_clone_url, settings.git_branch)
    if not src:
        raise RuntimeError(
            "Could not derive GitHub owner/repo from SCRIBE_GIT_CLONE_URL; check the URL format."
        )

    watch = Path(settings.watch_directory)
    if not watch.is_dir():
        raise RuntimeError(f"SCRIBE_WATCH_DIRECTORY is not a directory: {watch}")

    client = LlamaStackClient(
        base_url=settings.llama_stack_base_url,
        api_key=settings.llama_stack_api_key,
        timeout=600.0,
    )
    model_id: str | None = None
    while model_id is None:
        try:
            _register_mcp_endpoints(client, settings)
            model_id = _resolve_model_id(client, settings.llama_stack_model_id)
        except Exception:
            logger.exception(
                "Cannot reach Llama Stack at %s; retrying in %ss",
                settings.llama_stack_base_url,
                settings.poll_interval_seconds,
            )
            time.sleep(settings.poll_interval_seconds)

    while True:
        try:
            files = _discover_txt_files(watch, settings.watch_recursive)
            pending: list[tuple[Path, str, str]] = []
            for path in files:
                raw = path.read_bytes()
                h = hashlib.sha256(raw).hexdigest()
                if not state.is_content_processed(h):
                    text = raw.decode("utf-8", errors="replace")
                    if settings.max_source_text_chars > 0 and len(text) > settings.max_source_text_chars:
                        text = (
                            text[: settings.max_source_text_chars]
                            + "\n\n... (truncated; SCRIBE_MAX_SOURCE_TEXT_CHARS)"
                        )
                    pending.append((path, text, h))

            if pending:
                logger.info(
                    "Poll: %s .txt file(s) in %s, %s new by content hash",
                    len(files),
                    watch,
                    len(pending),
                )
            else:
                logger.info(
                    "Poll: no new .txt content under %s; sleeping %ss",
                    watch,
                    settings.poll_interval_seconds,
                )

            for path, text, h in pending:
                logger.info("Processing %s (sha256=%s...)", path, h[:12])
                with trace_span(
                    "scribe.process_text_file",
                    span_type="AGENT",
                    inputs={"source": path.name, "sha256": h[:12]},
                    source=path.name,
                ) as trace:
                    result = process_text_file(
                        settings, state, client, model_id, src, path, text, h
                    )
                    trace.set_outputs(result)
        except Exception:
            logger.exception("Poll iteration failed")

        time.sleep(settings.poll_interval_seconds)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    settings = Settings()
    init_mlflow("scribe-agent")
    if settings.github_token:
        logger.warning(
            "GITHUB_TOKEN is set but ignored: Scribe has no direct GitHub network access; "
            "use GitHub MCP via Llama Stack only"
        )
    if settings.event_handoff:
        logger.info(
            "FACTORY_EVENT_HANDOFF=true: will notify Developer at %s after agent-labeled issues",
            settings.developer_handoff_url,
        )
    state = StateStore(settings.state_file_path)
    run_forever(settings, state)


if __name__ == "__main__":
    main()
