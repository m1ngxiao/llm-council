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
    """Lifecycle states of a council deliberation or forge pipeline session."""

    RUNNING = "RUNNING"
    CONVERGED_UNANIMOUS = "CONVERGED_UNANIMOUS"
    CONVERGED_ROUGH_CONSENSUS = "CONVERGED_ROUGH_CONSENSUS"
    CONVERGED_PARETO_FORK = "CONVERGED_PARETO_FORK"
    MAX_ROUNDS_REACHED = "MAX_ROUNDS_REACHED"
    PAUSED_QUORUM_FAILURE = "PAUSED_QUORUM_FAILURE"
    PAUSED_PARETO_APPROVAL = "PAUSED_PARETO_APPROVAL"
    PAUSED_STAGE1_APPROVAL = "PAUSED_STAGE1_APPROVAL"
    PAUSED_BLUEPRINT_APPROVAL = "PAUSED_BLUEPRINT_APPROVAL"
    FORGE_COMPLETED = "FORGE_COMPLETED"
    FAILED = "FAILED"


class PipelineStage(str, Enum):
    """Four-stage heterogeneous multi-model Forge development lifecycle stages."""

    STAGE1_COUNCIL = "STAGE1_COUNCIL"
    STAGE2_BLUEPRINT = "STAGE2_BLUEPRINT"
    STAGE3_CODING = "STAGE3_CODING"
    STAGE4_QA = "STAGE4_QA"
    PAUSED_PARETO = "PAUSED_PARETO"
    PAUSED_STAGE1 = "PAUSED_STAGE1"
    PAUSED_BLUEPRINT = "PAUSED_BLUEPRINT"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class QAVerdictType(str, Enum):
    """Three-way closed-loop routing verdict from Stage 4 Adversarial QA."""

    PASS = "PASS"
    FAIL_IMPLEMENTATION_BUG = "FAIL_IMPLEMENTATION_BUG"
    FAIL_DESIGN_FLAW = "FAIL_DESIGN_FLAW"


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
    CLAUDE_CODE = "claude_code"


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
    "forge_stage_started",
    "blueprint_compiled",
    "coding_iteration_started",
    "coding_iteration_completed",
    "qa_iteration_started",
    "qa_tamper_reverted",
    "qa_verdict_submitted",
    "forge_paused_pareto",
    "forge_paused_stage1",
    "forge_paused_blueprint",
    "forge_completed",
    "forge_applied",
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
    is_forge: bool = False
    forge_stage: PipelineStage | None = None


class FileContractSpec(BaseModel):
    """Exact per-file contract compiled by Stage 2 (Gemini 4 Neon XHigh)."""

    model_config = ConfigDict(extra="forbid")

    path: str
    action: Literal["modify", "create", "delete"]
    purpose: str
    interface_signatures: list[str] = Field(default_factory=list)
    step_by_step_instructions: str


class VerificationCaseSpec(BaseModel):
    """Mandatory test assertion entry targeting Stage 1 requirements and residual risks."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    target_risk_or_requirement: str
    test_description: str
    expected_assertion: str


class ImplementationBlueprint(BaseModel):
    """Stage 2 strict JSON implementation blueprint feeding Stage 3 Coder and Stage 4 QA."""

    model_config = ConfigDict(extra="forbid")

    blueprint_title: str
    architecture_summary: str
    target_files: list[FileContractSpec] = Field(default_factory=list)
    invariants: list[str] = Field(default_factory=list)
    accepted_tradeoffs: list[str] = Field(default_factory=list)
    verification_matrix: list[VerificationCaseSpec] = Field(default_factory=list)
    static_check_commands: list[str] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)

    @classmethod
    def strict_json_schema(cls) -> dict[str, Any]:
        """Export strict JSON schema for `agy --json-schema` enforcement."""
        raw = deepcopy(cls.model_json_schema())
        return _enforce_strict_object_schema(raw)


class CodingIterationRecord(BaseModel):
    """Immutable receipt of one Stage 3 isolated Git worktree coding pass."""

    session_id: str
    iteration_num: int
    blueprint_version: int = 1
    coder_model: str
    coder_effort: str = "max"
    route_name: str = ""
    base_url: str = ""
    remote_session_id: str | None = None
    worktree_dir: str = ""
    branch_name: str = ""
    changed_files: list[str] = Field(default_factory=list)
    diff_text: str = ""
    coder_summary: str = ""
    static_check_passed: bool = True
    static_check_output: str = ""
    elapsed_sec: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str = Field(default_factory=utc_now_iso)


class RiskVerificationItem(BaseModel):
    """Verification status of one Stage 1 residual boundary risk during Stage 4 QA."""

    model_config = ConfigDict(extra="forbid")

    risk_summary: str
    verified: bool
    evidence: str


class QAVerdict(BaseModel):
    """Stage 4 Adversarial QA structured verdict issued by GPT-6.3 Astra (Max)."""

    model_config = ConfigDict(extra="forbid")

    verdict: QAVerdictType
    summary: str
    test_commands_run: list[str] = Field(default_factory=list)
    all_tests_passed: bool
    test_output_excerpt: str
    added_test_files: list[str] = Field(default_factory=list)
    defect_details: list[str] = Field(default_factory=list)
    fix_instructions: str = ""
    risk_verifications: list[RiskVerificationItem] = Field(default_factory=list)

    @classmethod
    def strict_json_schema(cls) -> dict[str, Any]:
        """Export strict JSON schema for `codex --output-schema` enforcement."""
        raw = deepcopy(cls.model_json_schema())
        return _enforce_strict_object_schema(raw)


class QAIterationRecord(BaseModel):
    """Persisted Stage 4 QA verification pass including src/ immutability and anti-mock checks."""

    session_id: str
    iteration_num: int
    qa_model: str
    qa_effort: str = "max"
    verdict: QAVerdict
    src_tamper_detected: bool = False
    tampered_files_reverted: list[str] = Field(default_factory=list)
    mock_cheat_flags: list[str] = Field(default_factory=list)
    elapsed_sec: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str = Field(default_factory=utc_now_iso)


class ForgeRunRecord(BaseModel):
    """Complete 4-stage Forge development pipeline state attached to a SessionTrace."""

    session_id: str
    enabled: bool = True
    current_stage: PipelineStage = PipelineStage.STAGE1_COUNCIL
    architect_model: str = "gemini-4-neon"
    architect_effort: str = "xhigh"
    coder_model: str = "deepseek-flash"
    coder_effort: str = "max"
    qa_model: str = "gpt-6.3-astra"
    qa_effort: str = "max"
    max_fix_loops: int = 3
    pause_on_pareto: bool = False
    pause_after_stage1: bool = False
    pause_after_blueprint: bool = False
    worktree_dir: str = ""
    branch_name: str = ""
    blueprint_versions: list[ImplementationBlueprint] = Field(default_factory=list)
    coding_iterations: list[CodingIterationRecord] = Field(default_factory=list)
    qa_iterations: list[QAIterationRecord] = Field(default_factory=list)
    final_diff: str = ""
    applied_to_workspace: bool = False
    applied_at: str | None = None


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
    forge: ForgeRunRecord | None = None
