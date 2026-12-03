"""Core Pydantic v2 data contracts and strict JSON schemas for llm-council."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat()


def _enforce_strict_object_schema(node: Any) -> Any:
    """Recursively enforce strict JSON Schema (additionalProperties=false + required keys)."""
    if isinstance(node, list):
        return [_enforce_strict_object_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    result = {k: _enforce_strict_object_schema(v) for k, v in node.items()}
    if result.get("type") == "object" and "properties" in result:
        result["additionalProperties"] = False
        props = list(result["properties"].keys())
        existing_req = list(result.get("required", []))
        for prop in props:
            if prop not in existing_req:
                existing_req.append(prop)
        result["required"] = existing_req
    return result


class Verdict(str, Enum):
    """Four-state rough consensus ballot verdict."""

    APPROVE = "APPROVE"
    BLOCK_DEFECT = "BLOCK_DEFECT"
    CONCUR_WITH_DISSENT = "CONCUR_WITH_DISSENT"
    PARETO_DEADLOCK = "PARETO_DEADLOCK"


class OutcomeType(str, Enum):
    """Three trusted terminal convergence outcome types."""

    UNANIMOUS = "UNANIMOUS"
    ROUGH_CONSENSUS = "ROUGH_CONSENSUS"
    PARETO_FORK = "PARETO_FORK"


class SessionStatus(str, Enum):
    """Lifecycle states of a council deliberation session."""

    RUNNING = "RUNNING"
    CONVERGED_UNANIMOUS = "CONVERGED_UNANIMOUS"
    CONVERGED_ROUGH_CONSENSUS = "CONVERGED_ROUGH_CONSENSUS"
    CONVERGED_PARETO_FORK = "CONVERGED_PARETO_FORK"
    MAX_ROUNDS_REACHED = "MAX_ROUNDS_REACHED"
    PAUSED_QUORUM_FAILURE = "PAUSED_QUORUM_FAILURE"
    FAILED = "FAILED"


class ParetoBias(str, Enum):
    """Default Pareto branch preference tied to seat preset."""

    MAINTAINABILITY_FIRST = "maintainability_first"
    PERFORMANCE_RIGOR_FIRST = "performance_rigor_first"
    LONG_HORIZON_COHESION = "long_horizon_cohesion"


class ChannelType(str, Enum):
    """Supported execution channel types."""

    AGY = "agy"
    CODEX = "codex"
    HTTP = "http"


EventType = Literal[
    "session_started",
    "round_started",
    "seat_heartbeat",
    "proposal_submitted",
    "guard_intercepted",
    "ballot_submitted",
    "probe_started",
    "probe_audited",
    "draft_updated",
    "branch_adopted",
    "quorum_paused",
    "session_completed",
    "error",
]


class TokenUsage(BaseModel):
    """Cumulative token and prompt-cache hit accounting."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0

    @property
    def cache_hit_rate(self) -> float:
        """Percentage (0-100) of input tokens served from prompt cache."""
        if self.input_tokens <= 0:
            return 0.0
        return round(min(100.0, (self.cached_tokens / self.input_tokens) * 100.0), 2)

    def add(self, other: TokenUsage) -> TokenUsage:
        """Return a new TokenUsage summing self and other."""
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )


class ProbeRequest(BaseModel):
    """Request for an isolated sandbox empirical verification probe."""

    model_config = ConfigDict(extra="forbid")

    title: str
    hypothesis: str
    target_files: list[str] = Field(default_factory=list)
    verification_plan: str
    metrics_to_collect: list[str] = Field(default_factory=list)


class ProbeAuditResult(BaseModel):
    """Anti-cheat static source audit verdict issued by GPT-6.2 Sol."""

    model_config = ConfigDict(extra="forbid")

    is_authentic: bool
    cheat_flags: list[str] = Field(default_factory=list)
    audit_note: str

    @classmethod
    def strict_json_schema(cls) -> dict[str, Any]:
        """Export strict JSON schema for CLI/HTTP structured output enforcement."""
        raw = deepcopy(cls.model_json_schema())
        return _enforce_strict_object_schema(raw)


class ProbeReceipt(BaseModel):
    """Complete immutable receipt of an empirical sandbox probe and its audit."""

    probe_id: str
    session_id: str
    round_num: int
    triggered_by: str
    title: str
    hypothesis: str
    script_code: str
    command: str
    exit_code: int
    stdout_text: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    audit: ProbeAuditResult
    retried_after_rejection: bool = False
    empirical_verdict: str = "CONFIRMED"


class Ballot(BaseModel):
    """Four-state structured ballot with Guardrail 3 mandatory unverified_blockers."""

    model_config = ConfigDict(extra="forbid")

    verdict: Verdict
    summary: str
    dispute_topic: str = ""
    defect_claims: list[str] = Field(default_factory=list)
    proposed_patch: str = ""
    needs_empirical_probe: bool = False
    probe_request: ProbeRequest | None = None
    alternative_design: str = ""
    re_evaluation_trigger: str = ""
    residual_risk: str = ""
    stance_shift_proof: str = ""
    unverified_blockers: list[str] = Field(
        ...,
        description=(
            "Mandatory list of missing files, unconfirmed external versions, or "
            "environmental assumptions encountered during review (empty list if none)."
        ),
    )

    @classmethod
    def strict_json_schema(cls) -> dict[str, Any]:
        """Export strict JSON schema compatible with agy --json-schema and codex --output-schema."""
        raw = deepcopy(cls.model_json_schema())
        return _enforce_strict_object_schema(raw)


class InitialProposal(BaseModel):
    """Stage 1 blind independent architecture proposal from a single seat."""

    seat_id: str
    blind_alias: str = ""
    model_id: str
    content: str
    unverified_blockers: list[str] = Field(default_factory=list)
    elapsed_sec: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)


class RoundBallotRecord(BaseModel):
    """Persisted round ballot along with SycophancyGuard audit metadata."""

    session_id: str
    round_num: int
    seat_id: str
    blind_alias: str
    ballot: Ballot
    guard_intercepted: bool = False
    guard_note: str = ""
    original_ballot: dict[str, Any] | None = None
    elapsed_sec: float = 0.0


class GuardInterceptRecord(BaseModel):
    """Audit event recorded whenever SycophancyGuard rejects an initial ballot."""

    session_id: str
    round_num: int
    seat_id: str
    blind_alias: str
    violations: list[str] = Field(default_factory=list)
    original_ballot: dict[str, Any] = Field(default_factory=dict)
    resolved_after_retry: bool = False


class DraftVersion(BaseModel):
    """Snapshot of an evolving consensus draft."""

    session_id: str
    version_num: int
    label: str
    author_model: str
    changelog: str
    content: str
    created_at: str = Field(default_factory=utc_now_iso)


class DraftDiff(BaseModel):
    """Precomputed line-level diff between two consecutive draft versions."""

    from_version: int
    to_version: int
    from_label: str
    to_label: str
    changelog: str = ""
    hunks: list[dict[str, Any]] = Field(default_factory=list)


class ParetoBranchSpec(BaseModel):
    """Structured specification of one branch in a PARETO_FORK dual-track outcome."""

    branch_id: Literal["branch_a", "branch_b"]
    title: str
    champion_seats: list[str] = Field(default_factory=list)
    design_spec: str
    empirical_evidence: str
    accepted_tradeoffs: str
    flip_trigger: str


class ConvergenceOutcome(BaseModel):
    """Final structured ADR convergence outcome."""

    outcome_type: OutcomeType
    status: SessionStatus
    rounds_completed: int
    active_branch: Literal["main", "branch_a", "branch_b"] = "main"
    shared_trunk: str = ""
    primary_design: str = ""
    branch_a: ParetoBranchSpec | None = None
    branch_b: ParetoBranchSpec | None = None
    minority_dissents: list[dict[str, Any]] = Field(default_factory=list)
    residual_risks: list[dict[str, Any]] = Field(default_factory=list)
    unverified_blockers_summary: list[str] = Field(default_factory=list)
    final_markdown: str = ""


class SeatRuntimeInfo(BaseModel):
    """Runtime metadata and cumulative token ledger for one council seat."""

    seat_id: str
    display_name: str
    cli_type: str
    model_id: str
    role_title: str = ""
    remote_session_id: str | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)


class CouncilEvent(BaseModel):
    """Server-Sent Event envelope pushed to live War Room clients."""

    event_type: EventType
    session_id: str
    timestamp: str = Field(default_factory=utc_now_iso)
    round_num: int = 0
    seat_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class SessionSummary(BaseModel):
    """Compact session listing entry for GET /api/sessions."""

    session_id: str
    created_at: str
    workspace_dir: str
    question: str
    preset: str
    status: SessionStatus
    outcome_type: OutcomeType | None = None
    active_branch: str = "main"
    rounds_completed: int = 0


class SessionTrace(BaseModel):
    """Complete serializable session bundle for API, JSON archive, and static War Room."""

    session_id: str
    created_at: str
    workspace_dir: str
    question: str
    preset: str
    pareto_bias: str = ParetoBias.MAINTAINABILITY_FIRST.value
    status: SessionStatus = SessionStatus.RUNNING
    outcome_type: OutcomeType | None = None
    active_branch: Literal["main", "branch_a", "branch_b"] = "main"
    seats: list[SeatRuntimeInfo] = Field(default_factory=list)
    proposals: list[InitialProposal] = Field(default_factory=list)
    ballots: list[RoundBallotRecord] = Field(default_factory=list)
    guard_events: list[GuardInterceptRecord] = Field(default_factory=list)
    probes: list[ProbeReceipt] = Field(default_factory=list)
    draft_versions: list[DraftVersion] = Field(default_factory=list)
    draft_diffs: list[DraftDiff] = Field(default_factory=list)
    outcome: ConvergenceOutcome | None = None
    final_markdown: str = ""
