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

    kubernetes_namespace: str = Field(
        ...,
        description="Namespace to watch for Tekton PipelineRuns (via Kubernetes MCP)",
        validation_alias=AliasChoices("FIXER_WATCH_NAMESPACE", "FACTORY_WATCH_NAMESPACE"),
    )
    pipeline_name: str = Field(
        ...,
        description="Only failed PipelineRuns that reference this Tekton Pipeline (spec.pipelineRef.name)",
        validation_alias="FIXER_PIPELINE_NAME",
    )
    pipeline_namespace: str | None = Field(
        None,
        description="If set, Pipeline must resolve in this namespace "
        "(spec.pipelineRef.namespace, else PipelineRun namespace)",
        validation_alias="FIXER_PIPELINE_NAMESPACE",
    )
    poll_interval_seconds: int = Field(120, validation_alias="FIXER_POLL_INTERVAL_SECONDS")
    max_completion_age_seconds: int | None = Field(
        120,
        validation_alias="FIXER_MAX_COMPLETION_AGE_SECONDS",
        description="Cold-start lookback only: when Fixer has no saved completion cursor, consider "
        "failed PipelineRuns whose status.completionTime is within this many seconds (UTC). "
        "After the first poll, Fixer uses a cursor (last poll start) through 'now' instead. "
        "Empty/unset disables completion-time filtering (and cursor lookback on cold start).",
    )
    state_file_path: str = Field("/tmp/fixer-agent-state.json", validation_alias="FIXER_STATE_FILE")
    workspace_root: str = Field("/tmp/fixer-workspaces", validation_alias="FIXER_WORKSPACE_ROOT")

    llama_stack_base_url: str = Field(..., validation_alias="LLAMA_STACK_BASE_URL")
    llama_stack_api_key: str | None = Field(None, validation_alias="LLAMA_STACK_API_KEY")
    llama_stack_model_id: str | None = Field(None, validation_alias="LLAMA_STACK_MODEL_ID")

    tool_group_ids: str = Field(
        ...,
        description="Comma-separated Llama Stack connector / tool group IDs — GitHub MCP + OpenShift "
        "(Kubernetes) MCP, e.g. mcp-github,mcp-openshift",
        validation_alias="FIXER_TOOL_GROUP_IDS",
    )
    mcp_invoke_tool_group_id: str | None = Field(
        None,
        description="Optional connector id override for GitHub MCP single-tool Responses calls "
        "(list/create PR fallback); defaults to the GitHub-looking id in FIXER_TOOL_GROUP_IDS",
        validation_alias="FIXER_MCP_INVOKE_TOOL_GROUP_ID",
    )

    github_token: str | None = Field(
        None,
        description="Ignored: Fixer has no direct GitHub network access",
        validation_alias="GITHUB_TOKEN",
    )

    max_llm_iterations: int = Field(40, validation_alias="FIXER_MAX_LLM_ITERATIONS")
    log_truncate_bytes: int = Field(65536, validation_alias="FIXER_LOG_TRUNCATE_BYTES")
    pipelinerun_yaml_max_bytes: int = Field(131072, validation_alias="FIXER_PR_YAML_MAX_BYTES")

    pr_branch_prefix: str = Field("fixer-agent", validation_alias="FIXER_PR_BRANCH_PREFIX")
    dry_run_no_pr: bool = Field(False, validation_alias="FIXER_DRY_RUN_NO_PR")

    git_clone_url: str | None = Field(
        None,
        description="Optional fallback clone URL when the PipelineRun omits git-url "
        "(AliasChoices: FIXER_GIT_CLONE_URL, FACTORY_GIT_CLONE_URL)",
        validation_alias=AliasChoices("FIXER_GIT_CLONE_URL", "FACTORY_GIT_CLONE_URL"),
    )
    git_branch: str | None = Field(
        None,
        description="Optional fallback PR base branch when git-revision is missing",
        validation_alias=AliasChoices("FIXER_GIT_BRANCH", "FACTORY_GIT_BRANCH"),
    )

    # Kubernetes (openshift connector) MCP tool name overrides. Defaults match the sample
    # tool subset in apps/llama-stack-kube-github/chat-payload-openshift-tekton-subset.json.
    mcp_tool_resources_list: str = Field(
        "resources_list", validation_alias="FIXER_MCP_RESOURCES_LIST_TOOL"
    )
    mcp_tool_resources_get: str = Field(
        "resources_get", validation_alias="FIXER_MCP_RESOURCES_GET_TOOL"
    )
    mcp_tool_pods_list_in_namespace: str = Field(
        "pods_list_in_namespace", validation_alias="FIXER_MCP_PODS_LIST_IN_NAMESPACE_TOOL"
    )
    mcp_tool_pods_log: str = Field("pods_log", validation_alias="FIXER_MCP_PODS_LOG_TOOL")

    # GitHub MCP tool name override for the post-loop pull-request fallback (used only when the
    # model's own GitHub MCP call in the main loop did not yield a PR URL).
    mcp_tool_create_pull_request: str = Field(
        "create_pull_request", validation_alias="FIXER_MCP_TOOL_CREATE_PULL_REQUEST"
    )
    mcp_create_pull_request_extra_json: str | None = Field(
        None,
        description="Optional JSON object merged into the create_pull_request MCP kwargs",
        validation_alias="FIXER_MCP_CREATE_PULL_REQUEST_EXTRA_JSON",
    )

    mcp_registrations_json: str | None = Field(
        None,
        validation_alias="FIXER_MCP_REGISTRATIONS_JSON",
        description='Optional JSON list: [{"toolgroup_id":"mcp::x","provider_id":"model-context-protocol","mcp_uri":"http://host/sse"}]',
    )

    @property
    def tool_group_id_list(self) -> list[str]:
        return [x.strip() for x in self.tool_group_ids.split(",") if x.strip()]

    @field_validator("poll_interval_seconds", "max_llm_iterations")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @field_validator("max_completion_age_seconds", mode="before")
    @classmethod
    def _max_completion_age_optional(cls, v: Any) -> int | None:
        if v is None or v == "":
            return None
        i = int(v)
        if i < 1:
            raise ValueError("FIXER_MAX_COMPLETION_AGE_SECONDS must be >= 1 when set")
        return i

    def parsed_mcp_registrations(self) -> list[McpRegistration]:
        if not self.mcp_registrations_json:
            return []
        raw: list[Any] = json.loads(self.mcp_registrations_json)
        out: list[McpRegistration] = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("FIXER_MCP_REGISTRATIONS_JSON must be a JSON list of objects")
            out.append(
                McpRegistration(
                    toolgroup_id=str(item["toolgroup_id"]),
                    provider_id=str(item.get("provider_id") or "model-context-protocol"),
                    mcp_uri=str(item["mcp_uri"]),
                )
            )
        return out
