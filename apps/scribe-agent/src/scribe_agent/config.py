from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True)
class McpRegistration:
    """Optional MCP registration applied at startup (Llama Stack toolgroups.register)."""

    toolgroup_id: str
    provider_id: str
    mcp_uri: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    watch_directory: str = Field(
        ...,
        description="Directory to scan for .txt files",
        validation_alias="SCRIBE_WATCH_DIRECTORY",
    )
    watch_recursive: bool = Field(False, validation_alias="SCRIBE_WATCH_RECURSIVE")

    git_clone_url: str = Field(
        ...,
        description="HTTPS or SSH URL used to derive GitHub owner/repo (not fetched directly by the agent)",
        validation_alias=AliasChoices("SCRIBE_GIT_CLONE_URL", "FACTORY_GIT_CLONE_URL"),
    )
    git_branch: str = Field(
        ...,
        description="Default branch name for GitHub MCP context",
        validation_alias=AliasChoices("SCRIBE_GIT_BRANCH", "FACTORY_GIT_BRANCH"),
    )

    poll_interval_seconds: int = Field(60, validation_alias="SCRIBE_POLL_INTERVAL_SECONDS")
    event_handoff: bool = Field(
        False,
        validation_alias="FACTORY_EVENT_HANDOFF",
        description=(
            "When true, POST to Developer after creating agent-labeled issues "
            "(Developer must also have handoff enabled)."
        ),
    )
    developer_handoff_url: str = Field(
        "http://developer-agent:8090/handoff",
        validation_alias="DEVELOPER_HANDOFF_URL",
        description="POST target to wake Developer after an agent-labeled issue is created.",
    )
    state_file_path: str = Field(
        "/tmp/scribe-agent-state.json",
        validation_alias="SCRIBE_STATE_FILE",
    )

    llama_stack_base_url: str = Field(..., validation_alias="LLAMA_STACK_BASE_URL")
    llama_stack_api_key: str | None = Field(None, validation_alias="LLAMA_STACK_API_KEY")
    llama_stack_model_id: str | None = Field(None, validation_alias="LLAMA_STACK_MODEL_ID")

    tool_group_ids: str = Field(
        ...,
        description="Comma-separated Llama Stack tool group IDs (include GitHub MCP)",
        validation_alias="SCRIBE_TOOL_GROUP_IDS",
    )

    mcp_create_issue_tool: str = Field(
        "issue_write",
        description="MCP tool name (GitHub) to create issues; invoked via Llama Stack",
        validation_alias="SCRIBE_MCP_CREATE_ISSUE_TOOL",
    )
    mcp_create_issue_extra_json: str | None = Field(
        None,
        description="Optional JSON object merged into create-issue MCP kwargs",
        validation_alias="SCRIBE_MCP_CREATE_ISSUE_EXTRA_JSON",
    )
    mcp_create_issue_method: str | None = Field(
        None,
        description="GitHub MCP issue_write: required `method` (e.g. create). If unset and tool is issue_write, defaults to create",
        validation_alias="SCRIBE_MCP_CREATE_ISSUE_METHOD",
    )
    mcp_get_file_contents_tool: str = Field(
        "get_file_contents",
        description="MCP tool used to verify evidence snippets against the configured branch",
        validation_alias="SCRIBE_MCP_GET_FILE_CONTENTS_TOOL",
    )
    mcp_invoke_tool_group_id: str | None = Field(
        None,
        description="Tool group id for direct MCP invoke_tool (issue_write / create); auto-detected if unset",
        validation_alias="SCRIBE_MCP_INVOKE_TOOL_GROUP_ID",
    )

    agent_implementation_label: str = Field(
        "agent",
        description="GitHub label when the source asks an AI/Developer agent to implement",
        validation_alias="SCRIBE_AGENT_IMPLEMENTATION_LABEL",
    )

    mcp_registrations_json: str | None = Field(
        None,
        validation_alias="SCRIBE_MCP_REGISTRATIONS_JSON",
        description='Optional JSON list: [{"toolgroup_id":"mcp::x","provider_id":"model-context-protocol","mcp_uri":"http://host/sse"}]',
    )

    github_token: str | None = Field(
        None,
        validation_alias="GITHUB_TOKEN",
        description="Ignored: agents have no direct GitHub network access (use MCP via Llama Stack).",
    )
    workspace_root: str = Field("/tmp/scribe-workspaces", validation_alias="SCRIBE_WORKSPACE_ROOT")

    max_llm_iterations: int = Field(40, validation_alias="SCRIBE_MAX_LLM_ITERATIONS")
    max_source_text_chars: int = Field(120_000, validation_alias="SCRIBE_MAX_SOURCE_TEXT_CHARS")

    dry_run_no_issues: bool = Field(False, validation_alias="SCRIBE_DRY_RUN_NO_ISSUES")

    @property
    def tool_group_id_list(self) -> list[str]:
        return [x.strip() for x in self.tool_group_ids.split(",") if x.strip()]

    @field_validator("poll_interval_seconds", "max_llm_iterations")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @field_validator("max_source_text_chars")
    @classmethod
    def _non_negative_size(cls, v: int) -> int:
        if v < 0:
            raise ValueError("must be >= 0")
        return v

    def parsed_mcp_registrations(self) -> list[McpRegistration]:
        if not self.mcp_registrations_json:
            return []
        raw: list[Any] = json.loads(self.mcp_registrations_json)
        out: list[McpRegistration] = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("SCRIBE_MCP_REGISTRATIONS_JSON must be a JSON list of objects")
            out.append(
                McpRegistration(
                    toolgroup_id=str(item["toolgroup_id"]),
                    provider_id=str(item.get("provider_id") or "model-context-protocol"),
                    mcp_uri=str(item["mcp_uri"]),
                )
            )
        return out
