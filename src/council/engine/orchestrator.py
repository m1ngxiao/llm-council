"""Multi-round convergence state machine, stalemate detector, quorum guard, and Pareto ADR renderer."""

from __future__ import annotations

import asyncio
import difflib
import inspect
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence, runtime_checkable

from council.config import SeatConfig
from council.engine.guard import ContextWatermarkGuard, SycophancyGuard
from council.engine.probe import (
    EventCallback,
    HeartbeatCallback,
    ProbeSandboxRunner,
    ProviderProtocol,
)
from council.schemas import (
    Ballot,
    ConvergenceOutcome,
    CouncilEvent,
    DraftDiff,
    DraftVersion,
    ForgeRunRecord,
    GuardInterceptRecord,
    InitialProposal,
    OutcomeType,
    ParetoBias,
    ParetoBranchSpec,
    ProbeReceipt,
    RoundBallotRecord,
    SeatRuntimeInfo,
    SessionStatus,
    SessionTrace,
    TokenUsage,
    Verdict,
    utc_now_iso,
)

GREEK_ALIASES: tuple[str, ...] = (
    "席位 Alpha",
    "席位 Beta",
    "席位 Gamma",
    "席位 Delta",
    "席位 Epsilon",
    "席位 Zeta",
    "席位 Eta",
    "席位 Theta",
)

ANTI_FRANKENSTEIN_CLAUSE: str = (
    "【反缝合怪统稿铁律 / Anti-Frankenstein Clause】\n"
    "严禁为了拉拢选票或平息分歧，把两套相互冲突的架构双写并存，或叠加无意义的运行时兼容层、"
    "适配开关与折中胶水代码（STRICTLY FORBIDDEN: Do NOT dual-write two conflicting architectures "
    "side-by-side or add pointless runtime compatibility shims just to appease voters）。\n"
    "每一版演进草案必须保持单一、内聚、可落地的架构主线；仅吸收经过代码事实或实测探针验证的"
    "硬伤修补，不得用模糊折中稀释核心设计约束。"
)

PARETO_BIAS_LABELS: dict[str, str] = {
    ParetoBias.MAINTAINABILITY_FIRST.value: "可维护性与清晰度优先 (maintainability_first)",
    ParetoBias.PERFORMANCE_RIGOR_FIRST.value: "吞吐、延迟与事务严密性优先 (performance_rigor_first)",
    ParetoBias.LONG_HORIZON_COHESION.value: "跨模块长期演进稳健性优先 (long_horizon_cohesion)",
}


@runtime_checkable
class StorageProtocol(Protocol):
    """Structural interface matching council.storage.CouncilStorage."""

    def create_session(
        self,
        session_id: str,
        workspace_dir: str,
        question: str,
        preset: str,
        pareto_bias: str = "maintainability_first",
        status: SessionStatus = SessionStatus.RUNNING,
    ) -> None: ...

    def update_session_status(
        self,
        session_id: str,
        status: SessionStatus,
        outcome_type: OutcomeType | None = None,
        active_branch: str = "main",
        final_markdown: str = "",
        outcome: ConvergenceOutcome | None = None,
    ) -> None: ...

    def upsert_seat_session(self, session_id: str, seat: SeatRuntimeInfo) -> None: ...

    def save_initial_proposal(self, session_id: str, proposal: InitialProposal) -> None: ...

    def save_round_ballot(self, record: RoundBallotRecord) -> None: ...

    def save_guard_event(self, record: GuardInterceptRecord) -> None: ...

    def save_draft_version(self, draft: DraftVersion) -> None: ...

    def save_probe_receipt(self, receipt: ProbeReceipt) -> None: ...

    def load_session_trace(self, session_id: str) -> SessionTrace | None: ...

    def checkpoint_and_sync(
        self,
        session_id: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> dict[str, Path]: ...


def _compute_local_draft_diffs(drafts: Sequence[DraftVersion]) -> list[DraftDiff]:
    """Compute line-level diffs between consecutive drafts (used by InMemoryStorage)."""
    ordered = sorted(drafts, key=lambda d: d.version_num)
    diffs: list[DraftDiff] = []
    for prev, curr in zip(ordered, ordered[1:]):
        prev_lines = prev.content.splitlines()
        curr_lines = curr.content.splitlines()
        matcher = difflib.SequenceMatcher(a=prev_lines, b=curr_lines)
        hunks: list[dict[str, Any]] = []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for offset in range(i2 - i1):
                    hunks.append(
                        {
                            "type": "equal",
                            "old_line": i1 + offset + 1,
                            "new_line": j1 + offset + 1,
                            "text": prev_lines[i1 + offset],
                        }
                    )
            elif tag in ("replace", "delete"):
                for idx in range(i1, i2):
                    hunks.append(
                        {
                            "type": "delete",
                            "old_line": idx + 1,
                            "new_line": None,
                            "text": prev_lines[idx],
                        }
                    )
                if tag == "replace":
                    for idx in range(j1, j2):
                        hunks.append(
                            {
                                "type": "add",
                                "old_line": None,
                                "new_line": idx + 1,
                                "text": curr_lines[idx],
                            }
                        )
            elif tag == "insert":
                for idx in range(j1, j2):
                    hunks.append(
                        {
                            "type": "add",
                            "old_line": None,
                            "new_line": idx + 1,
                            "text": curr_lines[idx],
                        }
                    )
        diffs.append(
            DraftDiff(
                from_version=prev.version_num,
                to_version=curr.version_num,
                from_label=prev.label,
                to_label=curr.label,
                changelog=curr.changelog,
                hunks=hunks,
            )
        )
    return diffs


class InMemoryStorage:
    """Zero-dependency StorageProtocol implementation for in-memory runs and unit tests."""

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}
        self._seats: dict[str, dict[str, SeatRuntimeInfo]] = {}
        self._proposals: dict[str, dict[str, InitialProposal]] = {}
        self._ballots: dict[str, dict[tuple[int, str], RoundBallotRecord]] = {}
        self._guard_events: dict[str, list[GuardInterceptRecord]] = {}
        self._drafts: dict[str, dict[int, DraftVersion]] = {}
        self._probes: dict[str, dict[str, ProbeReceipt]] = {}
        self._forge_runs: dict[str, ForgeRunRecord] = {}

    def create_session(
        self,
        session_id: str,
        workspace_dir: str,
        question: str,
        preset: str,
        pareto_bias: str = "maintainability_first",
        status: SessionStatus = SessionStatus.RUNNING,
    ) -> None:
        existing = self._sessions.get(session_id)
        created_at = existing["created_at"] if existing else utc_now_iso()
        self._sessions[session_id] = {
            "session_id": session_id,
            "created_at": created_at,
            "workspace_dir": workspace_dir,
            "question": question,
            "preset": preset,
            "pareto_bias": pareto_bias,
            "status": status,
            "outcome_type": existing["outcome_type"] if existing else None,
            "active_branch": existing["active_branch"] if existing else "main",
            "final_markdown": existing["final_markdown"] if existing else "",
            "outcome": existing["outcome"] if existing else None,
        }
        self._seats.setdefault(session_id, {})
        self._proposals.setdefault(session_id, {})
        self._ballots.setdefault(session_id, {})
        self._guard_events.setdefault(session_id, [])
        self._drafts.setdefault(session_id, {})
        self._probes.setdefault(session_id, {})

    def update_session_status(
        self,
        session_id: str,
        status: SessionStatus,
        outcome_type: OutcomeType | None = None,
        active_branch: str = "main",
        final_markdown: str = "",
        outcome: ConvergenceOutcome | None = None,
    ) -> None:
        row = self._sessions[session_id]
        row["status"] = status
        if outcome_type is not None:
            row["outcome_type"] = outcome_type
        if active_branch:
            row["active_branch"] = active_branch
        if final_markdown or outcome is not None:
            row["final_markdown"] = final_markdown
        if outcome is not None:
            row["outcome"] = outcome.model_copy(deep=True)

    def upsert_seat_session(self, session_id: str, seat: SeatRuntimeInfo) -> None:
        self._seats.setdefault(session_id, {})[seat.seat_id] = seat.model_copy(deep=True)

    def save_initial_proposal(self, session_id: str, proposal: InitialProposal) -> None:
        self._proposals.setdefault(session_id, {})[proposal.seat_id] = proposal.model_copy(deep=True)

    def save_round_ballot(self, record: RoundBallotRecord) -> None:
        self._ballots.setdefault(record.session_id, {})[
            (record.round_num, record.seat_id)
        ] = record.model_copy(deep=True)

    def save_guard_event(self, record: GuardInterceptRecord) -> None:
        self._guard_events.setdefault(record.session_id, []).append(record.model_copy(deep=True))

    def save_draft_version(self, draft: DraftVersion) -> None:
        self._drafts.setdefault(draft.session_id, {})[draft.version_num] = draft.model_copy(deep=True)

    def save_probe_receipt(self, receipt: ProbeReceipt) -> None:
        self._probes.setdefault(receipt.session_id, {})[receipt.probe_id] = receipt.model_copy(deep=True)

    def save_forge_run(self, forge: ForgeRunRecord) -> None:
        self._forge_runs[forge.session_id] = forge.model_copy(deep=True)

    def load_forge_run(self, session_id: str) -> ForgeRunRecord | None:
        rec = self._forge_runs.get(session_id)
        return rec.model_copy(deep=True) if rec is not None else None

    def load_session_trace(self, session_id: str) -> SessionTrace | None:
        row = self._sessions.get(session_id)
        if row is None:
            return None
        drafts = sorted(self._drafts.get(session_id, {}).values(), key=lambda d: d.version_num)
        ballots = sorted(
            self._ballots.get(session_id, {}).values(),
            key=lambda b: (b.round_num, b.seat_id),
        )
        probes = sorted(
            self._probes.get(session_id, {}).values(),
            key=lambda p: (p.round_num, p.probe_id),
        )
        return SessionTrace(
            session_id=row["session_id"],
            created_at=row["created_at"],
            workspace_dir=row["workspace_dir"],
            question=row["question"],
            preset=row["preset"],
            pareto_bias=row["pareto_bias"],
            status=row["status"],
            outcome_type=row["outcome_type"],
            active_branch=row["active_branch"],
            seats=[s.model_copy(deep=True) for s in self._seats.get(session_id, {}).values()],
            proposals=[p.model_copy(deep=True) for p in self._proposals.get(session_id, {}).values()],
            ballots=[b.model_copy(deep=True) for b in ballots],
            guard_events=[g.model_copy(deep=True) for g in self._guard_events.get(session_id, [])],
            probes=[p.model_copy(deep=True) for p in probes],
            draft_versions=[d.model_copy(deep=True) for d in drafts],
            draft_diffs=_compute_local_draft_diffs(drafts),
            outcome=row["outcome"].model_copy(deep=True) if row["outcome"] is not None else None,
            final_markdown=row["final_markdown"],
            forge=self.load_forge_run(session_id),
        )

    def checkpoint_and_sync(
        self,
        session_id: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> dict[str, Path]:
        _ = (session_id, out_dir, war_room_template)
        return {}


class StalemateDetector:
    """Tracks normalized dispute_topic streaks to detect zero-defect, zero-probe Pareto deadlocks."""

    DEFAULT_TOPIC_FALLBACK: str = "unspecified pareto tradeoff"

    def __init__(self, required_consecutive_rounds: int = 2) -> None:
        if required_consecutive_rounds < 2:
            raise ValueError("required_consecutive_rounds must be >= 2")
        self.required_consecutive_rounds = required_consecutive_rounds
        self._topic_streaks: dict[str, int] = {}
        self._previous_topics: set[str] = set()
        self._last_round_num: int | None = None

    @property
    def topic_streaks(self) -> dict[str, int]:
        """Current consecutive zero-probe Pareto streak length per normalized topic."""
        return dict(self._topic_streaks)

    def reset(self) -> None:
        """Clear consecutive stalemate streak state."""
        self._topic_streaks.clear()
        self._previous_topics.clear()
        self._last_round_num = None

    @staticmethod
    def normalize_topic(topic: str) -> str:
        """Normalize a dispute topic string for cross-round fingerprint matching."""
        cleaned = re.sub(r"[\s_\-/·:：,，.。;；]+", " ", topic.strip().lower())
        return cleaned.strip()

    def record_round(
        self,
        round_num: int,
        ballots: Sequence[Ballot],
    ) -> tuple[bool, list[str]]:
        """Evaluate a voting round and return ``(should_trigger_pareto_fork, deadlocked_topics)``.

        Triggers PARETO_FORK strictly when:
        - ``block_count == 0``
        - ``pareto_count > 0``
        - NO ballot in the round has ``needs_empirical_probe == True``
        - At least one normalized ``dispute_topic`` has appeared in 2 consecutive rounds.
        """
        block_count = sum(1 for b in ballots if b.verdict == Verdict.BLOCK_DEFECT)
        pareto_ballots = [b for b in ballots if b.verdict == Verdict.PARETO_DEADLOCK]
        pareto_count = len(pareto_ballots)
        any_probe_requested = any(b.needs_empirical_probe for b in ballots)

        if block_count > 0 or pareto_count == 0 or any_probe_requested:
            self.reset()
            return (False, [])

        current_topics: set[str] = set()
        for ballot in pareto_ballots:
            norm = self.normalize_topic(ballot.dispute_topic)
            current_topics.add(norm or self.DEFAULT_TOPIC_FALLBACK)

        is_consecutive = self._last_round_num is not None and round_num == self._last_round_num + 1
        new_streaks: dict[str, int] = {}
        for topic in current_topics:
            if is_consecutive and topic in self._previous_topics:
                new_streaks[topic] = self._topic_streaks.get(topic, 1) + 1
            else:
                new_streaks[topic] = 1

        self._topic_streaks = new_streaks
        self._previous_topics = current_topics
        self._last_round_num = round_num

        deadlocked = sorted(
            topic
            for topic, count in new_streaks.items()
            if count >= self.required_consecutive_rounds
        )
        return (len(deadlocked) > 0, deadlocked)


def assign_blind_aliases(
    seat_ids: Sequence[str],
    *,
    seed: str | int,
    round_num: int,
) -> dict[str, str]:
    """Deterministically shuffle and assign Greek aliases for a specific round."""
    count = len(seat_ids)
    pool = list(GREEK_ALIASES[:count])
    while len(pool) < count:
        pool.append(f"席位 #{len(pool) + 1}")
    rng = random.Random(f"{seed}:round:{round_num}")
    rng.shuffle(pool)
    return {seat_id: alias for seat_id, alias in zip(seat_ids, pool)}


def check_quorum(
    seats: Sequence[SeatConfig],
    responded_seat_ids: set[str],
) -> tuple[bool, str]:
    """Verify minimum seat quorum and mandatory auditor representation.

    - For N >= 4: require ``responded >= N - 1`` AND >= 1 configured auditor responded.
    - For N < 4: require all N seats responded AND >= 1 configured auditor responded (if any exist).
    """
    total = len(seats)
    if total == 0:
        return (False, "Quorum failed: no seats configured")

    valid_ids = {s.seat_id for s in seats}
    responded = responded_seat_ids & valid_ids
    min_required = (total - 1) if total >= 4 else total

    if len(responded) < min_required:
        missing = sorted(valid_ids - responded)
        return (
            False,
            f"Quorum failed: {len(responded)}/{total} seats responded "
            f"(minimum required: {min_required}; missing: {', '.join(missing)})",
        )

    configured_auditors = [s.seat_id for s in seats if s.is_auditor]
    if configured_auditors:
        responded_auditors = [sid for sid in configured_auditors if sid in responded]
        if not responded_auditors:
            return (
                False,
                "Quorum failed: 0 configured auditor seats responded "
                f"(configured auditors: {', '.join(configured_auditors)})",
            )

    return (True, "ok")


def render_outcome_markdown(
    question: str,
    outcome: ConvergenceOutcome,
    *,
    preset: str = "",
    pareto_bias: str = "",
    probes: Sequence[ProbeReceipt] = (),
    seats: Sequence[SeatRuntimeInfo] = (),
) -> str:
    """Render a clean MADR / Martin Fowler ADR Markdown document for any ConvergenceOutcome."""
    bias_label = PARETO_BIAS_LABELS.get(pareto_bias, pareto_bias or "default")
    lines: list[str] = [
        f"# ADR 共识决策方案：{question}",
        "",
        "| 字段 | 值 |",
        "| :--- | :--- |",
        f"| 终局形态 | `{outcome.outcome_type.value}` |",
        f"| 会话状态 | `{outcome.status.value}` |",
        f"| 完成轮次 | {outcome.rounds_completed} |",
        f"| 当前采纳分支 | `{outcome.active_branch}` |",
    ]
    if preset:
        lines.append(f"| 出场预设 | `{preset}` ({bias_label}) |")
    if seats:
        seat_names = ", ".join(f"{s.display_name} (`{s.model_id}`)" for s in seats)
        lines.append(f"| 参会席位 | {seat_names} |")
    lines.append("")

    if outcome.outcome_type == OutcomeType.PARETO_FORK:
        adopted = (
            outcome.branch_b
            if outcome.active_branch == "branch_b" and outcome.branch_b is not None
            else outcome.branch_a
        )
        standby = (
            outcome.branch_a
            if adopted is outcome.branch_b
            else outcome.branch_b
        )

        lines.extend(
            [
                "## 1. 公共架构主干（Shared Trunk）",
                "",
                outcome.shared_trunk.strip() or "_（无额外公共主干说明）_",
                "",
            ]
        )

        if adopted is not None:
            champions = ", ".join(adopted.champion_seats) or "未指定"
            lines.extend(
                [
                    f"## 2. 当前主导出采纳路线：`{adopted.branch_id}` — {adopted.title}",
                    "",
                    f"- **代表席位（Champion Seats）**：{champions}",
                    f"- **实测探针证据**：{adopted.empirical_evidence}",
                    f"- **接受的工程代价**：{adopted.accepted_tradeoffs}",
                    f"- **量化反转阈值（Flip Trigger）**：{adopted.flip_trigger}",
                    "",
                    "### 完整落地规格",
                    "",
                    adopted.design_spec.strip(),
                    "",
                ]
            )

        if standby is not None:
            standby_champions = ", ".join(standby.champion_seats) or "未指定"
            lines.extend(
                [
                    f"## 3. 备选帕累托路线：`{standby.branch_id}` — {standby.title}",
                    "",
                    f"- **代表席位（Champion Seats）**：{standby_champions}",
                    f"- **实测探针证据**：{standby.empirical_evidence}",
                    f"- **接受的工程代价**：{standby.accepted_tradeoffs}",
                    f"- **切换到本路线的量化反转阈值（Flip Trigger）**：{standby.flip_trigger}",
                    "",
                    "### 备选替换规格",
                    "",
                    standby.design_spec.strip(),
                    "",
                ]
            )
    elif outcome.outcome_type == OutcomeType.ROUGH_CONSENSUS:
        lines.extend(
            [
                "## 1. 粗略共识主方案（Rough Consensus Primary Design）",
                "",
                outcome.primary_design.strip() or "_（无主方案正文）_",
                "",
                "## 2. 少数派保留意见与重评触发条件附录（Minority Dissent & Re-evaluation Trigger Appendix）",
                "",
            ]
        )
        if outcome.minority_dissents:
            for idx, item in enumerate(outcome.minority_dissents, start=1):
                seat_label = item.get("display_name") or item.get("seat_id") or f"席位 {idx}"
                alias = item.get("blind_alias") or ""
                topic = item.get("dispute_topic") or "架构权衡异议"
                lines.extend(
                    [
                        f"### 2.{idx} {seat_label}" + (f"（{alias}）" if alias else "") + f" — {topic}",
                        "",
                        f"- **核心异议摘要**：{item.get('summary', '')}",
                        f"- **替代设计提案**：{item.get('alternative_design') or '（未额外提供替代细节）'}",
                        f"- **重评触发条件（Re-evaluation Trigger）**：{item.get('re_evaluation_trigger') or '（达到性能或复杂度边界时重评）'}",
                        "",
                    ]
                )
        else:
            lines.extend(["_本轮无额外少数派异议条款。_", ""])
    else:
        lines.extend(
            [
                "## 1. 全员共识主方案（Unanimous Consensus Design）",
                "",
                outcome.primary_design.strip() or "_（无主方案正文）_",
                "",
            ]
        )

    # Residual boundary risks table
    lines.extend(["## 全席位残余边界风险汇总表（Residual Boundary Risks）", ""])
    if outcome.residual_risks:
        lines.extend(
            [
                "| 席位 | 投票结论 | 残余边界风险与触发阈值 |",
                "| :--- | :--- | :--- |",
            ]
        )
        for risk in outcome.residual_risks:
            name = risk.get("display_name") or risk.get("seat_id") or ""
            verdict = risk.get("verdict") or ""
            text = str(risk.get("residual_risk") or "").replace("\n", " ").replace("|", "\\|")
            lines.append(f"| {name} | `{verdict}` | {text} |")
        lines.append("")
    else:
        lines.extend(["_暂无记录的残余风险条目。_", ""])

    if probes:
        lines.extend(["## 实测探针证据清单（Empirical Probe Receipts）", ""])
        for probe in probes:
            seal = "验真通过" if probe.audit.is_authentic else "作弊驳回"
            lines.append(
                f"- **`{probe.probe_id}`**（Round {probe.round_num} · {probe.title}）："
                f"结论 `{probe.empirical_verdict}`，Sol 审验 `{seal}`，指标 `{probe.metrics}`"
            )
        lines.append("")

    if outcome.unverified_blockers_summary:
        lines.extend(["## 未核实阻碍与环境假设清单（Unverified Blockers）", ""])
        for blocker in outcome.unverified_blockers_summary:
            lines.append(f"- {blocker}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def adopt_pareto_branch(
    trace: SessionTrace,
    branch: Literal["branch_a", "branch_b"],
) -> SessionTrace:
    """Switch the active branch of a PARETO_FORK trace and cleanly rewrite final_markdown."""
    if branch not in ("branch_a", "branch_b"):
        raise ValueError(f"Unsupported Pareto branch: {branch!r}; expected 'branch_a' or 'branch_b'")
    if trace.outcome_type != OutcomeType.PARETO_FORK or trace.outcome is None:
        raise ValueError("adopt_pareto_branch is only valid for PARETO_FORK sessions")

    selected_spec = getattr(trace.outcome, branch, None)
    if selected_spec is None:
        raise ValueError(f"PARETO_FORK outcome does not define {branch!r}")

    updated = trace.model_copy(deep=True)
    assert updated.outcome is not None
    updated.active_branch = branch
    updated.outcome.active_branch = branch

    rewritten_md = render_outcome_markdown(
        updated.question,
        updated.outcome,
        preset=updated.preset,
        pareto_bias=updated.pareto_bias,
        probes=updated.probes,
        seats=updated.seats,
    )
    updated.final_markdown = rewritten_md
    updated.outcome.final_markdown = rewritten_md
    return updated


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


class CouncilOrchestrator:
    """Multi-model blind debate, SycophancyGuard, empirical probe, and Pareto convergence engine."""

    def __init__(
        self,
        providers: Sequence[ProviderProtocol] | Mapping[str, ProviderProtocol],
        storage: StorageProtocol | None = None,
        *,
        sycophancy_guard: SycophancyGuard | None = None,
        watermark_guard: ContextWatermarkGuard | None = None,
        probe_runner: ProbeSandboxRunner | None = None,
        event_callback: EventCallback | None = None,
        probe_executor: ProviderProtocol | Callable[..., Any] | None = None,
        probe_auditor: ProviderProtocol | Callable[..., Any] | None = None,
    ) -> None:
        if isinstance(providers, Mapping):
            provider_list = list(providers.values())
        else:
            provider_list = list(providers)
        if not provider_list:
            raise ValueError("CouncilOrchestrator requires at least one seat provider")

        self.sycophancy_guard = sycophancy_guard or SycophancyGuard()
        self.watermark_guard = watermark_guard or ContextWatermarkGuard()
        self.storage: StorageProtocol = storage if storage is not None else InMemoryStorage()
        self.event_callback = event_callback
        self.probe_runner = probe_runner or ProbeSandboxRunner()

        self.providers: dict[str, ProviderProtocol] = {}
        self.seats: dict[str, SeatConfig] = {}
        self._usage_ledger: dict[str, TokenUsage] = {}

        for prov in provider_list:
            enforced_seat = self.watermark_guard.enforce_seat_effort(prov.seat)
            # Keep provider.seat synchronized with Guardrail 2 locked effort.
            try:
                prov.seat = enforced_seat
            except AttributeError:
                pass
            sid = enforced_seat.seat_id
            self.providers[sid] = prov
            self.seats[sid] = enforced_seat
            self._usage_ledger[sid] = prov.usage.model_copy(deep=True)

        self._probe_executor = probe_executor
        self._probe_auditor = probe_auditor

    def _resolve_probe_executor(self) -> ProviderProtocol | Callable[..., Any]:
        if self._probe_executor is not None:
            return self._probe_executor
        for sid, seat in self.seats.items():
            if seat.is_probe_executor:
                return self.providers[sid]
        if "neon" in self.providers:
            return self.providers["neon"]
        return next(iter(self.providers.values()))

    def _resolve_probe_auditor(self) -> ProviderProtocol | Callable[..., Any]:
        if self._probe_auditor is not None:
            return self._probe_auditor
        for sid, seat in self.seats.items():
            if seat.is_probe_auditor:
                return self.providers[sid]
        if "sol" in self.providers:
            return self.providers["sol"]
        for sid, seat in self.seats.items():
            if seat.is_auditor:
                return self.providers[sid]
        return next(iter(self.providers.values()))

    def _editor_candidates(self, preferred_seat_ids: set[str] | None = None) -> list[str]:
        """Order editor candidates: primary editors first, then other seats (preferring responsive ones)."""
        preferred = preferred_seat_ids or set(self.seats.keys())
        primaries = [sid for sid, s in self.seats.items() if s.is_primary_editor]
        others = [sid for sid in self.seats if sid not in primaries]

        ordered_primaries = [s for s in primaries if s in preferred] + [
            s for s in primaries if s not in preferred
        ]
        ordered_others = [s for s in others if s in preferred] + [
            s for s in others if s not in preferred
        ]
        return ordered_primaries + ordered_others

    async def _emit(self, event: CouncilEvent) -> None:
        if self.event_callback is None:
            return
        await _maybe_await(self.event_callback(event))

    def _make_heartbeat(self, session_id: str, round_num: int) -> HeartbeatCallback:
        async def _cb(seat_id: str, message: str) -> None:
            await self._emit(
                CouncilEvent(
                    event_type="seat_heartbeat",
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=seat_id,
                    payload={"message": message},
                )
            )

        return _cb

    def _sync_seat_usage(
        self,
        session_id: str,
        seat_id: str,
        prev_provider_usage: TokenUsage,
        turn_usage: TokenUsage | None = None,
    ) -> SeatRuntimeInfo:
        """Persist updated remote_session_id and cumulative TokenUsage without double-counting."""
        prov = self.providers[seat_id]
        seat = self.seats[seat_id]

        if prov.usage != prev_provider_usage:
            cumulative = prov.usage.model_copy(deep=True)
        elif turn_usage is not None:
            cumulative = self._usage_ledger[seat_id].add(turn_usage)
            try:
                prov.usage = cumulative.model_copy(deep=True)
            except AttributeError:
                pass
        else:
            cumulative = self._usage_ledger[seat_id].model_copy(deep=True)

        self._usage_ledger[seat_id] = cumulative
        runtime = SeatRuntimeInfo(
            seat_id=seat.seat_id,
            display_name=seat.display_name,
            cli_type=seat.channel.value,
            model_id=seat.model_id,
            role_title=seat.role_title,
            remote_session_id=prov.remote_session_id,
            usage=cumulative,
        )
        self.storage.upsert_seat_session(session_id, runtime)
        return runtime

    def _persist_initial_seats(self, session_id: str) -> None:
        for sid, seat in self.seats.items():
            prov = self.providers[sid]
            runtime = SeatRuntimeInfo(
                seat_id=seat.seat_id,
                display_name=seat.display_name,
                cli_type=seat.channel.value,
                model_id=seat.model_id,
                role_title=seat.role_title,
                remote_session_id=prov.remote_session_id,
                usage=self._usage_ledger[sid].model_copy(deep=True),
            )
            self.storage.upsert_seat_session(session_id, runtime)

    def _build_stage2_synthesis_prompt(
        self,
        question: str,
        proposals: Sequence[InitialProposal],
        unverified_blockers: Sequence[str],
    ) -> str:
        ordered = sorted(proposals, key=lambda p: p.blind_alias or p.seat_id)
        proposal_sections: list[str] = []
        for idx, prop in enumerate(ordered, start=1):
            alias = prop.blind_alias or f"席位 #{idx}"
            proposal_sections.append(f"### {alias} 的盲写初始方案\n\n{prop.content.strip()}")

        blockers_section = ""
        if unverified_blockers:
            items = "\n".join(f"- {b}" for b in unverified_blockers)
            blockers_section = (
                "\n\n## 首轮暴露的未核实阻碍与环境假设（必须在草案中显式标注待核查项）\n"
                f"{items}"
            )

        joined_proposals = "\n\n---\n\n".join(proposal_sections)
        return (
            "【Stage 2：匿名统稿生成基准演进草案 draft_v1】\n"
            f"核心议题：{question}\n\n"
            "以下是各参会席位在物理隔离盲写阶段提交的匿名方案（已剥离真实模型身份）：\n\n"
            f"{joined_proposals}"
            f"{blockers_section}\n\n"
            f"{ANTI_FRANKENSTEIN_CLAUSE}\n\n"
            "请整合上述方案中的合理共识，输出结构清晰的 Markdown 基准草案 `draft_v1`：\n"
            "1. 明确列出已统一的架构主干与关键接口契约；\n"
            "2. 明确列出尚存分歧的待辩争议点（供下一轮盲审投票与实测探针裁决）；\n"
            "3. 严禁出现任何模型真实名称，仅允许引用盲审代号（如 席位 Alpha）。"
        )

    def _build_round_review_prompt(
        self,
        *,
        question: str,
        round_num: int,
        seat_id: str,
        latest_draft: DraftVersion,
        prior_round_records: Sequence[RoundBallotRecord],
        probes: Sequence[ProbeReceipt],
        open_unverified_blockers: Sequence[str],
        history_summaries: Sequence[str],
    ) -> str:
        prov_usage = self._usage_ledger[seat_id]
        context_block = ""
        if self.watermark_guard.needs_compression(prov_usage.input_tokens):
            context_block = "\n\n" + self.watermark_guard.compress_history(
                history_summaries, seat_id=seat_id
            )
        elif prior_round_records:
            feedback_lines: list[str] = []
            for rec in sorted(prior_round_records, key=lambda r: r.blind_alias):
                b = rec.ballot
                claims = "; ".join(b.defect_claims) if b.defect_claims else "无"
                feedback_lines.append(
                    f"- {rec.blind_alias} [{b.verdict.value}] (topic={b.dispute_topic or 'n/a'}): "
                    f"{b.summary} | 硬伤={claims}"
                )
            context_block = (
                "\n\n## 上一轮匿名评审反馈摘要\n" + "\n".join(feedback_lines)
            )

        probes_block = ""
        if probes:
            p_lines: list[str] = []
            for p in probes:
                p_lines.append(
                    f"- **{p.probe_id}** (Round {p.round_num}, {p.title}): "
                    f"verdict={p.empirical_verdict}, sol_authentic={p.audit.is_authentic}, "
                    f"exit_code={p.exit_code}, metrics={p.metrics}"
                )
            probes_block = "\n\n## 隔离沙箱实测探针回执（可作为证据锚点引用）\n" + "\n".join(p_lines)

        blockers_block = ""
        if open_unverified_blockers:
            b_lines = "\n".join(f"- {item}" for item in open_unverified_blockers)
            blockers_block = (
                "\n\n## 待核实阻碍与环境假设（Guardrail 3 — 请核查或补充）\n" + b_lines
            )

        return (
            f"【Stage 3 · Round {round_num} 去名盲审与四态结构化投票】\n"
            f"核心议题：{question}\n\n"
            f"## 当前最新演进草案：{latest_draft.label}（修订说明：{latest_draft.changelog}）\n\n"
            f"{latest_draft.content.strip()}"
            f"{probes_block}"
            f"{blockers_block}"
            f"{context_block}\n\n"
            "请以严格符合 Ballot JSON Schema 的 JSON 输出你的本轮选票：\n"
            "- `APPROVE`：认可主方案无硬伤；`residual_risk` 必须 >=25 字符。\n"
            "- `BLOCK_DEFECT`：发现事实/工程硬伤；`defect_claims` 非空，且必须给出 >=25 字符可执行 `proposed_patch` 或具体 `probe_request`。\n"
            "- `CONCUR_WITH_DISSENT`：认可主方案可行但保留异议；`residual_risk` >=25 字符，并填写 `alternative_design` 与 `re_evaluation_trigger`。\n"
            "- `PARETO_DEADLOCK`：事实一致但目标权重冲突；必须填写规范化 `dispute_topic`、`alternative_design` 与 `re_evaluation_trigger`。\n"
            "- 若上一轮投 `BLOCK_DEFECT` 而本轮改投放行，`stance_shift_proof` 必须引用具体证据锚点（如 `PROBE-01`、`draft_v2`、`第2节` 或源码文件路径）。\n"
            "- 必填 `unverified_blockers`（列出缺失文件、未确认版本或环境假设；无则填 `[]`）。"
        )

    def _build_draft_revision_prompt(
        self,
        *,
        question: str,
        latest_draft: DraftVersion,
        next_version: int,
        round_num: int,
        round_records: Sequence[RoundBallotRecord],
        round_probes: Sequence[ProbeReceipt],
        open_unverified_blockers: Sequence[str],
    ) -> str:
        blocker_sections: list[str] = []
        for rec in sorted(round_records, key=lambda r: r.blind_alias):
            b = rec.ballot
            if b.verdict == Verdict.BLOCK_DEFECT:
                claims = "\n  ".join(f"* {c}" for c in b.defect_claims)
                blocker_sections.append(
                    f"### {rec.blind_alias}（BLOCK_DEFECT | topic={b.dispute_topic or 'defect'}）\n"
                    f"- 摘要：{b.summary}\n"
                    f"- 硬伤清单：\n  {claims}\n"
                    f"- 建议补丁：{b.proposed_patch or '（待结合探针结果修复）'}"
                )
            elif b.verdict == Verdict.CONCUR_WITH_DISSENT:
                blocker_sections.append(
                    f"### {rec.blind_alias}（CONCUR_WITH_DISSENT）\n"
                    f"- 摘要：{b.summary}\n"
                    f"- 残余风险：{b.residual_risk}"
                )

        probes_section = ""
        if round_probes:
            p_blocks = [
                f"- `{p.probe_id}` ({p.title}): verdict={p.empirical_verdict}, "
                f"sol_authentic={p.audit.is_authentic}, metrics={p.metrics}, stdout={p.stdout_text[:300]}"
                for p in round_probes
            ]
            probes_section = "\n\n## 本轮实测探针回执\n" + "\n".join(p_blocks)

        unverified_section = ""
        if open_unverified_blockers:
            unverified_section = (
                "\n\n## 未核实阻碍清单（请保留透明标注）\n"
                + "\n".join(f"- {u}" for u in open_unverified_blockers)
            )

        feedback_body = "\n\n".join(blocker_sections) or "本轮根据最新实测探针数据修订主方案。"
        return (
            f"【演进草案修订：生成 draft_v{next_version}（响应 Round {round_num} 硬伤补丁与探针证据）】\n"
            f"核心议题：{question}\n\n"
            f"## 上一版草案（{latest_draft.label}）\n\n"
            f"{latest_draft.content.strip()}\n\n"
            f"## 本轮匿名评审意见与阻断补丁\n\n{feedback_body}"
            f"{probes_section}"
            f"{unverified_section}\n\n"
            f"{ANTI_FRANKENSTEIN_CLAUSE}\n\n"
            f"请输出修订后的完整 Markdown 草案 `draft_v{next_version}`，逐一修复所有已核实的 BLOCK_DEFECT 硬伤并标明对应章节修订。"
        )

    async def _synthesize_with_failover(
        self,
        *,
        session_id: str,
        round_num: int,
        prompt: str,
        workspace_dir: Path,
        preferred_seat_ids: set[str],
    ) -> tuple[str, str, str]:
        """Invoke primary editor with automatic failover to the next available seat.

        Returns ``(content, author_model, failover_note)``.
        """
        candidates = self._editor_candidates(preferred_seat_ids)
        heartbeat = self._make_heartbeat(session_id, round_num)
        errors: list[str] = []

        for idx, sid in enumerate(candidates):
            prov = self.providers[sid]
            seat = self.seats[sid]
            prev_usage = prov.usage.model_copy(deep=True)
            try:
                content, turn_usage = await prov.synthesize_draft(
                    prompt, workspace_dir, heartbeat=heartbeat
                )
                if not content or not content.strip():
                    raise RuntimeError(f"Editor {sid} returned empty draft content")
                self._sync_seat_usage(session_id, sid, prev_usage, turn_usage)
                failover_note = (
                    f"（首席执笔官降级接管：{seat.model_id}；前序失败：{'；'.join(errors)}）"
                    if idx > 0 and errors
                    else ""
                )
                return (content.strip(), seat.model_id, failover_note)
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{sid}({seat.model_id}): {exc}"
                errors.append(err_msg)
                await self._emit(
                    CouncilEvent(
                        event_type="seat_heartbeat",
                        session_id=session_id,
                        round_num=round_num,
                        seat_id=sid,
                        payload={
                            "message": f"Editor synthesis failed on {sid}, failing over to next seat: {exc}"
                        },
                    )
                )

        raise RuntimeError(f"All editor candidates failed to synthesize draft: {'; '.join(errors)}")

    async def _collect_single_ballot(
        self,
        *,
        session_id: str,
        round_num: int,
        seat_id: str,
        blind_alias: str,
        prompt: str,
        workspace_dir: Path,
        previous_verdict: Verdict | None,
    ) -> RoundBallotRecord:
        """Collect one seat's ballot, enforce SycophancyGuard with max 1 re-audit turn, and persist."""
        prov = self.providers[seat_id]
        heartbeat = self._make_heartbeat(session_id, round_num)
        start = time.monotonic()

        prev_usage = prov.usage.model_copy(deep=True)
        ballot, turn_usage = await prov.submit_ballot(prompt, workspace_dir, heartbeat=heartbeat)
        self._sync_seat_usage(session_id, seat_id, prev_usage, turn_usage)

        passed, violations = self.sycophancy_guard.audit_ballot(
            ballot, previous_verdict=previous_verdict
        )
        guard_intercepted = False
        guard_note = ""
        original_ballot_dict: dict[str, Any] | None = None

        if not passed:
            guard_intercepted = True
            original_ballot_dict = ballot.model_dump(mode="json")
            await self._emit(
                CouncilEvent(
                    event_type="guard_intercepted",
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=seat_id,
                    payload={
                        "seat_id": seat_id,
                        "blind_alias": blind_alias,
                        "original_verdict": ballot.verdict.value,
                        "violations": list(violations),
                    },
                )
            )

            re_audit_prompt = self.sycophancy_guard.build_re_audit_prompt(ballot, violations)
            resolved_after_retry = False
            retry_note = ""
            try:
                prev_retry_usage = prov.usage.model_copy(deep=True)
                retry_ballot, retry_usage = await prov.submit_ballot(
                    re_audit_prompt, workspace_dir, heartbeat=heartbeat
                )
                self._sync_seat_usage(session_id, seat_id, prev_retry_usage, retry_usage)
                retry_passed, retry_violations = self.sycophancy_guard.audit_ballot(
                    retry_ballot, previous_verdict=previous_verdict
                )
                ballot = retry_ballot
                resolved_after_retry = retry_passed
                if retry_passed:
                    retry_note = "重审放行"
                else:
                    retry_note = f"重审仍存警告: {'; '.join(retry_violations)}"
            except Exception as exc:  # noqa: BLE001
                retry_note = f"重审调用异常({exc})，保留原票并标记"

            guard_note = f"{'; '.join(violations)} | {retry_note}"
            self.storage.save_guard_event(
                GuardInterceptRecord(
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=seat_id,
                    blind_alias=blind_alias,
                    violations=list(violations),
                    original_ballot=original_ballot_dict,
                    resolved_after_retry=resolved_after_retry,
                )
            )

        elapsed = round(time.monotonic() - start, 3)
        record = RoundBallotRecord(
            session_id=session_id,
            round_num=round_num,
            seat_id=seat_id,
            blind_alias=blind_alias,
            ballot=ballot,
            guard_intercepted=guard_intercepted,
            guard_note=guard_note,
            original_ballot=original_ballot_dict,
            elapsed_sec=elapsed,
        )
        self.storage.save_round_ballot(record)
        await self._emit(
            CouncilEvent(
                event_type="ballot_submitted",
                session_id=session_id,
                round_num=round_num,
                seat_id=seat_id,
                payload={
                    "seat_id": seat_id,
                    "blind_alias": blind_alias,
                    "verdict": ballot.verdict.value,
                    "guard_intercepted": guard_intercepted,
                    "dispute_topic": ballot.dispute_topic,
                    "needs_empirical_probe": ballot.needs_empirical_probe,
                    "record": record.model_dump(mode="json"),
                },
            )
        )
        return record

    def _build_pareto_branches(
        self,
        *,
        latest_draft: DraftVersion,
        final_round_records: Sequence[RoundBallotRecord],
        deadlocked_topics: Sequence[str],
        pareto_bias: str,
        probes: Sequence[ProbeReceipt],
    ) -> tuple[ParetoBranchSpec, ParetoBranchSpec]:
        """Construct preset-biased Branch A and contrasting Branch B with quantified Flip Triggers."""
        bias_label = PARETO_BIAS_LABELS.get(pareto_bias, pareto_bias)
        topic_display = ", ".join(deadlocked_topics) if deadlocked_topics else "核心架构目标权衡"

        if probes:
            evidence_text = "; ".join(
                f"{p.probe_id} ({p.title}): verdict={p.empirical_verdict}, "
                f"sol_authentic={p.audit.is_authentic}, metrics={p.metrics}"
                for p in probes
            )
        else:
            evidence_text = "全体席位已基于仓库代码事实达成共识，且连续两轮无新增未测探针请求。"

        trunk_records = [
            r
            for r in final_round_records
            if r.ballot.verdict in (Verdict.APPROVE, Verdict.CONCUR_WITH_DISSENT)
        ]
        pareto_records = [
            r for r in final_round_records if r.ballot.verdict == Verdict.PARETO_DEADLOCK
        ]

        if trunk_records and pareto_records:
            branch_a_champions = [self.seats[r.seat_id].display_name for r in trunk_records]
            branch_b_champions = [self.seats[r.seat_id].display_name for r in pareto_records]

            a_tradeoffs = "；".join(
                _dedupe_preserve_order(
                    [r.ballot.residual_risk or r.ballot.summary for r in trunk_records]
                )
            )
            b_specs = "\n\n".join(
                _dedupe_preserve_order(
                    [r.ballot.alternative_design or r.ballot.summary for r in pareto_records]
                )
            )
            b_tradeoffs = "；".join(
                _dedupe_preserve_order(
                    [r.ballot.residual_risk or r.ballot.summary for r in pareto_records]
                )
            )
            b_flip = "；".join(
                _dedupe_preserve_order(
                    [r.ballot.re_evaluation_trigger for r in pareto_records if r.ballot.re_evaluation_trigger.strip()]
                )
            ) or f"当 `{topic_display}` 关键指标（如 P99 延迟、并发吞吐或维护成本）突破量化阈值时切向 Branch B。"
            a_flip = (
                f"当 `{topic_display}` 场景下上述负载或复杂度指标回落至基线以内，优先坚守 Preset 推荐的 Branch A（{bias_label}）。"
            )

            branch_a = ParetoBranchSpec(
                branch_id="branch_a",
                title=f"默认推荐路线（{bias_label}）— {latest_draft.label}",
                champion_seats=branch_a_champions,
                design_spec=latest_draft.content.strip(),
                empirical_evidence=evidence_text,
                accepted_tradeoffs=a_tradeoffs or "以当前主方案边界条件换取预设优先维度的最优平衡。",
                flip_trigger=b_flip,
            )
            branch_b = ParetoBranchSpec(
                branch_id="branch_b",
                title=f"帕累托备选路线 — 针对「{topic_display}」的替代架构",
                champion_seats=branch_b_champions,
                design_spec=b_specs,
                empirical_evidence=evidence_text,
                accepted_tradeoffs=b_tradeoffs or "接受更高的工程/维护代价以换取替代路线的目标函数优势。",
                flip_trigger=a_flip,
            )
            return (branch_a, branch_b)

        # Fallback when all participating seats voted PARETO_DEADLOCK: split into two contrasting tracks.
        ordered_pareto = list(pareto_records or final_round_records)
        mid = max(1, len(ordered_pareto) // 2)
        group_a = ordered_pareto[:mid]
        group_b = ordered_pareto[mid:] or ordered_pareto[-1:]

        a_spec = "\n\n".join(
            _dedupe_preserve_order(
                [r.ballot.alternative_design for r in group_a if r.ballot.alternative_design.strip()]
            )
        ) or latest_draft.content.strip()
        b_spec = "\n\n".join(
            _dedupe_preserve_order(
                [r.ballot.alternative_design or r.ballot.summary for r in group_b]
            )
        )
        if b_spec == a_spec:
            b_spec = "\n\n".join(
                _dedupe_preserve_order([r.ballot.summary for r in group_b])
            ) or "备选帕累托权衡方案（偏向另一侧目标权重）。"

        a_flip = "；".join(
            _dedupe_preserve_order([r.ballot.re_evaluation_trigger for r in group_b if r.ballot.re_evaluation_trigger.strip()])
        ) or f"当 `{topic_display}` 场景下目标指标超过量化反转阈值时切换至 Branch B。"
        b_flip = "；".join(
            _dedupe_preserve_order([r.ballot.re_evaluation_trigger for r in group_a if r.ballot.re_evaluation_trigger.strip()])
        ) or f"当 `{topic_display}` 场景更强调 {bias_label} 时切回 Branch A。"

        branch_a = ParetoBranchSpec(
            branch_id="branch_a",
            title=f"默认推荐路线（{bias_label}）— {topic_display}",
            champion_seats=[self.seats[r.seat_id].display_name for r in group_a],
            design_spec=a_spec,
            empirical_evidence=evidence_text,
            accepted_tradeoffs="；".join(
                _dedupe_preserve_order([r.ballot.residual_risk or r.ballot.summary for r in group_a])
            ),
            flip_trigger=a_flip,
        )
        branch_b = ParetoBranchSpec(
            branch_id="branch_b",
            title=f"帕累托备选路线 — {topic_display}",
            champion_seats=[self.seats[r.seat_id].display_name for r in group_b],
            design_spec=b_spec,
            empirical_evidence=evidence_text,
            accepted_tradeoffs="；".join(
                _dedupe_preserve_order([r.ballot.residual_risk or r.ballot.summary for r in group_b])
            ),
            flip_trigger=b_flip,
        )
        return (branch_a, branch_b)

    def _build_convergence_outcome(
        self,
        *,
        question: str,
        preset: str,
        pareto_bias: str,
        outcome_type: OutcomeType,
        status: SessionStatus,
        rounds_completed: int,
        latest_draft: DraftVersion,
        final_round_records: Sequence[RoundBallotRecord],
        deadlocked_topics: Sequence[str],
        probes: Sequence[ProbeReceipt],
        open_unverified_blockers: Sequence[str],
        seats_runtime: Sequence[SeatRuntimeInfo],
    ) -> ConvergenceOutcome:
        residual_risks = [
            {
                "seat_id": r.seat_id,
                "display_name": self.seats[r.seat_id].display_name,
                "blind_alias": r.blind_alias,
                "verdict": r.ballot.verdict.value,
                "residual_risk": r.ballot.residual_risk or r.ballot.summary,
            }
            for r in final_round_records
        ]

        minority_dissents = [
            {
                "seat_id": r.seat_id,
                "display_name": self.seats[r.seat_id].display_name,
                "blind_alias": r.blind_alias,
                "dispute_topic": r.ballot.dispute_topic,
                "summary": r.ballot.summary,
                "alternative_design": r.ballot.alternative_design,
                "re_evaluation_trigger": r.ballot.re_evaluation_trigger,
                "residual_risk": r.ballot.residual_risk,
            }
            for r in final_round_records
            if r.ballot.verdict == Verdict.CONCUR_WITH_DISSENT
        ]

        branch_a: ParetoBranchSpec | None = None
        branch_b: ParetoBranchSpec | None = None
        active_branch: Literal["main", "branch_a", "branch_b"] = "main"
        shared_trunk = ""
        primary_design = latest_draft.content.strip()

        if outcome_type == OutcomeType.PARETO_FORK:
            active_branch = "branch_a"
            shared_trunk = latest_draft.content.strip()
            branch_a, branch_b = self._build_pareto_branches(
                latest_draft=latest_draft,
                final_round_records=final_round_records,
                deadlocked_topics=deadlocked_topics,
                pareto_bias=pareto_bias,
                probes=probes,
            )

        outcome = ConvergenceOutcome(
            outcome_type=outcome_type,
            status=status,
            rounds_completed=rounds_completed,
            active_branch=active_branch,
            shared_trunk=shared_trunk,
            primary_design=primary_design,
            branch_a=branch_a,
            branch_b=branch_b,
            minority_dissents=minority_dissents,
            residual_risks=residual_risks,
            unverified_blockers_summary=list(open_unverified_blockers),
            final_markdown="",
        )
        outcome.final_markdown = render_outcome_markdown(
            question,
            outcome,
            preset=preset,
            pareto_bias=pareto_bias,
            probes=probes,
            seats=seats_runtime,
        )
        return outcome

    async def _pause_for_quorum(
        self,
        *,
        session_id: str,
        round_num: int,
        reason: str,
        responded_seats: set[str],
        out_dir: Path | None,
        war_room_template: str | None,
    ) -> SessionTrace:
        self.storage.update_session_status(
            session_id,
            SessionStatus.PAUSED_QUORUM_FAILURE,
        )
        self.storage.checkpoint_and_sync(
            session_id=session_id,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )
        missing = sorted(set(self.seats.keys()) - responded_seats)
        await self._emit(
            CouncilEvent(
                event_type="quorum_paused",
                session_id=session_id,
                round_num=round_num,
                payload={
                    "reason": reason,
                    "responded_seats": sorted(responded_seats),
                    "missing_seats": missing,
                },
            )
        )
        trace = self.storage.load_session_trace(session_id)
        assert trace is not None
        return trace

    async def _execute_deliberation(
        self,
        *,
        session_id: str,
        question: str,
        workspace_dir: Path,
        preset: str,
        pareto_bias: str,
        max_rounds: int,
        seed: str,
        resuming: bool,
        out_dir: Path | None,
        war_room_template: str | None,
    ) -> SessionTrace:
        seat_ids = list(self.seats.keys())
        seat_configs = list(self.seats.values())

        existing_trace = self.storage.load_session_trace(session_id)
        if not resuming:
            await self._emit(
                CouncilEvent(
                    event_type="session_started",
                    session_id=session_id,
                    round_num=0,
                    payload={
                        "question": question,
                        "preset": preset,
                        "pareto_bias": pareto_bias,
                        "seats": seat_ids,
                        "max_rounds": max_rounds,
                    },
                )
            )
        self._persist_initial_seats(session_id)

        # ------------------------------------------------------------------
        # Stage 1: Round 1 concurrent blind proposals (zero cross-seat leakage)
        # ------------------------------------------------------------------
        existing_proposals: dict[str, InitialProposal] = {
            p.seat_id: p for p in (existing_trace.proposals if existing_trace else [])
        }
        round1_aliases = assign_blind_aliases(seat_ids, seed=seed, round_num=1)

        missing_r1_seats = [sid for sid in seat_ids if sid not in existing_proposals]
        r1_quorum_ok, _ = check_quorum(seat_configs, set(existing_proposals.keys()))

        if missing_r1_seats and (not resuming or not r1_quorum_ok):
            await self._emit(
                CouncilEvent(
                    event_type="round_started",
                    session_id=session_id,
                    round_num=1,
                    payload={"stage": "blind_proposals", "resuming": resuming},
                )
            )
            r1_heartbeat = self._make_heartbeat(session_id, 1)

            async def _run_proposal(sid: str) -> None:
                prov = self.providers[sid]
                prev_u = prov.usage.model_copy(deep=True)
                start_t = time.monotonic()
                try:
                    prop = await prov.generate_proposal(
                        question, workspace_dir, heartbeat=r1_heartbeat
                    )
                except BaseException as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    await self._emit(
                        CouncilEvent(
                            event_type="error",
                            session_id=session_id,
                            round_num=1,
                            seat_id=sid,
                            payload={"stage": "round_1_proposal", "error": str(exc)},
                        )
                    )
                    return

                if prop.elapsed_sec <= 0:
                    prop.elapsed_sec = round(time.monotonic() - start_t, 3)
                prop.blind_alias = round1_aliases[sid]
                existing_proposals[sid] = prop
                self.storage.save_initial_proposal(session_id, prop)
                self._sync_seat_usage(session_id, sid, prev_u, prop.usage)
                await self._emit(
                    CouncilEvent(
                        event_type="proposal_submitted",
                        session_id=session_id,
                        round_num=1,
                        seat_id=sid,
                        payload={
                            "seat_id": sid,
                            "blind_alias": prop.blind_alias,
                            "unverified_blockers": list(prop.unverified_blockers),
                            "proposal": prop.model_dump(mode="json"),
                        },
                    )
                )

            await asyncio.gather(*(_run_proposal(sid) for sid in missing_r1_seats))

            r1_quorum_ok, r1_reason = check_quorum(seat_configs, set(existing_proposals.keys()))
            if not r1_quorum_ok:
                return await self._pause_for_quorum(
                    session_id=session_id,
                    round_num=1,
                    reason=r1_reason,
                    responded_seats=set(existing_proposals.keys()),
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )

        open_unverified_blockers = _dedupe_preserve_order(
            [
                b
                for prop in existing_proposals.values()
                for b in prop.unverified_blockers
            ]
        )

        # ------------------------------------------------------------------
        # Stage 2: Anonymous synthesis -> draft_v1
        # ------------------------------------------------------------------
        existing_drafts = sorted(
            existing_trace.draft_versions if existing_trace else [],
            key=lambda d: d.version_num,
        )
        if not existing_drafts:
            stage2_prompt = self._build_stage2_synthesis_prompt(
                question=question,
                proposals=list(existing_proposals.values()),
                unverified_blockers=open_unverified_blockers,
            )
            try:
                draft_content, author_model, failover_note = await self._synthesize_with_failover(
                    session_id=session_id,
                    round_num=1,
                    prompt=stage2_prompt,
                    workspace_dir=workspace_dir,
                    preferred_seat_ids=set(existing_proposals.keys()),
                )
            except RuntimeError as exc:
                return await self._pause_for_quorum(
                    session_id=session_id,
                    round_num=1,
                    reason=str(exc),
                    responded_seats=set(),
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )

            draft_v1 = DraftVersion(
                session_id=session_id,
                version_num=1,
                label="draft_v1",
                author_model=author_model,
                changelog=f"汇总 Round 1 匿名盲写初稿生成初始共识草案{failover_note}",
                content=draft_content,
            )
            self.storage.save_draft_version(draft_v1)
            existing_drafts.append(draft_v1)
            await self._emit(
                CouncilEvent(
                    event_type="draft_updated",
                    session_id=session_id,
                    round_num=1,
                    payload={
                        "version_num": draft_v1.version_num,
                        "label": draft_v1.label,
                        "author_model": draft_v1.author_model,
                        "changelog": draft_v1.changelog,
                    },
                )
            )
            self.storage.checkpoint_and_sync()

        latest_draft = existing_drafts[-1]

        # ------------------------------------------------------------------
        # Reconstruct prior Stage 3 state for idempotent resume
        # ------------------------------------------------------------------
        persisted_ballots_by_round: dict[int, dict[str, RoundBallotRecord]] = {}
        if existing_trace:
            for rec in existing_trace.ballots:
                persisted_ballots_by_round.setdefault(rec.round_num, {})[rec.seat_id] = rec

        all_probes: list[ProbeReceipt] = list(existing_trace.probes if existing_trace else [])
        stalemate_detector = StalemateDetector(required_consecutive_rounds=2)
        previous_verdicts: dict[str, Verdict] = {}
        history_summaries: list[str] = [
            f"Round 1: 收集 {len(existing_proposals)} 份盲写初稿并合成 draft_v1。"
        ]
        prior_round_records: list[RoundBallotRecord] = []
        start_round = 2

        for rnum in sorted(persisted_ballots_by_round.keys()):
            r_records_map = persisted_ballots_by_round[rnum]
            r_quorum_ok, _ = check_quorum(seat_configs, set(r_records_map.keys()))
            if not r_quorum_ok:
                # Resume directly inside this incomplete paused round!
                start_round = rnum
                break

            ordered_r = list(r_records_map.values())
            for rec in ordered_r:
                previous_verdicts[rec.seat_id] = rec.ballot.verdict
                if rec.ballot.unverified_blockers:
                    open_unverified_blockers = _dedupe_preserve_order(
                        [*open_unverified_blockers, *rec.ballot.unverified_blockers]
                    )
            stalemate_detector.record_round(rnum, [r.ballot for r in ordered_r])
            prior_round_records = ordered_r
            history_summaries.append(
                f"Round {rnum}: "
                + ", ".join(f"{r.blind_alias}={r.ballot.verdict.value}" for r in ordered_r)
            )
            start_round = rnum + 1

        # ------------------------------------------------------------------
        # Stage 3: Rounds 2..max_rounds blind voting, guard, probes, drafts
        # ------------------------------------------------------------------
        final_outcome_type: OutcomeType = OutcomeType.ROUGH_CONSENSUS
        final_status: SessionStatus = SessionStatus.MAX_ROUNDS_REACHED
        final_round_records: list[RoundBallotRecord] = list(prior_round_records)
        final_deadlocked_topics: list[str] = []
        completed_round = max(1, start_round - 1)

        effective_max_rounds = max(max_rounds, start_round)
        for round_num in range(start_round, effective_max_rounds + 1):
            completed_round = round_num
            await self._emit(
                CouncilEvent(
                    event_type="round_started",
                    session_id=session_id,
                    round_num=round_num,
                    payload={
                        "stage": "blind_review",
                        "draft_version": latest_draft.version_num,
                        "draft_label": latest_draft.label,
                    },
                )
            )

            aliases = assign_blind_aliases(seat_ids, seed=seed, round_num=round_num)
            existing_round_map = dict(persisted_ballots_by_round.get(round_num, {}))
            missing_seats = [sid for sid in seat_ids if sid not in existing_round_map]

            if missing_seats:
                tasks = []
                for sid in missing_seats:
                    seat_prompt = self._build_round_review_prompt(
                        question=question,
                        round_num=round_num,
                        seat_id=sid,
                        latest_draft=latest_draft,
                        prior_round_records=prior_round_records,
                        probes=all_probes,
                        open_unverified_blockers=open_unverified_blockers,
                        history_summaries=history_summaries,
                    )
                    tasks.append(
                        self._collect_single_ballot(
                            session_id=session_id,
                            round_num=round_num,
                            seat_id=sid,
                            blind_alias=aliases[sid],
                            prompt=seat_prompt,
                            workspace_dir=workspace_dir,
                            previous_verdict=previous_verdicts.get(sid),
                        )
                    )

                ballot_results = await asyncio.gather(*tasks, return_exceptions=True)
                for sid, res in zip(missing_seats, ballot_results):
                    if isinstance(res, BaseException):
                        await self._emit(
                            CouncilEvent(
                                event_type="error",
                                session_id=session_id,
                                round_num=round_num,
                                seat_id=sid,
                                payload={"stage": f"round_{round_num}_ballot", "error": str(res)},
                            )
                        )
                        continue
                    existing_round_map[sid] = res

            round_quorum_ok, round_quorum_reason = check_quorum(
                seat_configs, set(existing_round_map.keys())
            )
            if not round_quorum_ok:
                return await self._pause_for_quorum(
                    session_id=session_id,
                    round_num=round_num,
                    reason=round_quorum_reason,
                    responded_seats=set(existing_round_map.keys()),
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )

            round_records = [existing_round_map[sid] for sid in seat_ids if sid in existing_round_map]
            final_round_records = round_records

            for rec in round_records:
                previous_verdicts[rec.seat_id] = rec.ballot.verdict
                if rec.ballot.unverified_blockers:
                    open_unverified_blockers = _dedupe_preserve_order(
                        [*open_unverified_blockers, *rec.ballot.unverified_blockers]
                    )

            block_records = [r for r in round_records if r.ballot.verdict == Verdict.BLOCK_DEFECT]
            dissent_records = [
                r for r in round_records if r.ballot.verdict == Verdict.CONCUR_WITH_DISSENT
            ]
            pareto_records = [
                r for r in round_records if r.ballot.verdict == Verdict.PARETO_DEADLOCK
            ]

            is_pareto_fork, deadlocked_topics = stalemate_detector.record_round(
                round_num, [r.ballot for r in round_records]
            )

            # Check terminal convergence states
            if not block_records and not pareto_records:
                if not dissent_records:
                    final_outcome_type = OutcomeType.UNANIMOUS
                    final_status = SessionStatus.CONVERGED_UNANIMOUS
                else:
                    final_outcome_type = OutcomeType.ROUGH_CONSENSUS
                    final_status = SessionStatus.CONVERGED_ROUGH_CONSENSUS
                break

            if is_pareto_fork:
                final_outcome_type = OutcomeType.PARETO_FORK
                final_status = SessionStatus.CONVERGED_PARETO_FORK
                final_deadlocked_topics = deadlocked_topics
                break

            if round_num >= max_rounds:
                if not block_records and pareto_records:
                    final_outcome_type = OutcomeType.PARETO_FORK
                    final_deadlocked_topics = _dedupe_preserve_order(
                        [
                            StalemateDetector.normalize_topic(r.ballot.dispute_topic)
                            for r in pareto_records
                            if r.ballot.dispute_topic.strip()
                        ]
                    )
                else:
                    final_outcome_type = OutcomeType.ROUGH_CONSENSUS
                final_status = SessionStatus.MAX_ROUNDS_REACHED
                break

            # Execute empirical probes requested in this round
            round_probes: list[ProbeReceipt] = []
            seen_probe_keys: set[str] = set()
            executor = self._resolve_probe_executor()
            auditor = self._resolve_probe_auditor()
            probe_hb = self._make_heartbeat(session_id, round_num)

            for rec in round_records:
                if not (rec.ballot.needs_empirical_probe and rec.ballot.probe_request is not None):
                    continue
                req = rec.ballot.probe_request
                dedupe_key = f"{req.title.strip().lower()}::{req.hypothesis.strip().lower()}"
                if dedupe_key in seen_probe_keys:
                    continue
                seen_probe_keys.add(dedupe_key)

                probe_id = f"PROBE-{len(all_probes) + 1:02d}"
                exec_sid = (
                    executor.seat.seat_id
                    if hasattr(executor, "seat") and executor.seat.seat_id in self.providers
                    else None
                )
                aud_sid = (
                    auditor.seat.seat_id
                    if hasattr(auditor, "seat") and auditor.seat.seat_id in self.providers
                    else None
                )
                prev_exec_u = (
                    self.providers[exec_sid].usage.model_copy(deep=True) if exec_sid else None
                )
                prev_aud_u = (
                    self.providers[aud_sid].usage.model_copy(deep=True) if aud_sid else None
                )

                receipt = await self.probe_runner.run_probe(
                    probe_id=probe_id,
                    session_id=session_id,
                    round_num=round_num,
                    triggered_by=rec.seat_id,
                    probe_request=req,
                    workspace_dir=workspace_dir,
                    executor=executor,
                    auditor=auditor,
                    event_callback=self.event_callback,
                    heartbeat=probe_hb,
                )
                self.storage.save_probe_receipt(receipt)
                all_probes.append(receipt)
                round_probes.append(receipt)

                if exec_sid and prev_exec_u is not None:
                    self._sync_seat_usage(session_id, exec_sid, prev_exec_u)
                if aud_sid and prev_aud_u is not None:
                    self._sync_seat_usage(session_id, aud_sid, prev_aud_u)

            # Synthesize draft_v{k+1} on BLOCK_DEFECT or new empirical probe evidence
            if block_records or round_probes:
                next_ver = latest_draft.version_num + 1
                rev_prompt = self._build_draft_revision_prompt(
                    question=question,
                    latest_draft=latest_draft,
                    next_version=next_ver,
                    round_num=round_num,
                    round_records=round_records,
                    round_probes=round_probes,
                    open_unverified_blockers=open_unverified_blockers,
                )
                try:
                    rev_content, rev_author, failover_note = await self._synthesize_with_failover(
                        session_id=session_id,
                        round_num=round_num,
                        prompt=rev_prompt,
                        workspace_dir=workspace_dir,
                        preferred_seat_ids=set(existing_round_map.keys()),
                    )
                except RuntimeError as exc:
                    return await self._pause_for_quorum(
                        session_id=session_id,
                        round_num=round_num,
                        reason=str(exc),
                        responded_seats=set(),
                        out_dir=out_dir,
                        war_room_template=war_room_template,
                    )

                probe_ids = ", ".join(p.probe_id for p in round_probes)
                changelog_parts = [f"响应 Round {round_num}"]
                if block_records:
                    changelog_parts.append(f"修复 {len(block_records)} 项阻断硬伤")
                if probe_ids:
                    changelog_parts.append(f"融合探针实测数据 ({probe_ids})")
                changelog = "，".join(changelog_parts) + failover_note

                new_draft = DraftVersion(
                    session_id=session_id,
                    version_num=next_ver,
                    label=f"draft_v{next_ver}",
                    author_model=rev_author,
                    changelog=changelog,
                    content=rev_content,
                )
                self.storage.save_draft_version(new_draft)
                latest_draft = new_draft
                await self._emit(
                    CouncilEvent(
                        event_type="draft_updated",
                        session_id=session_id,
                        round_num=round_num,
                        payload={
                            "version_num": new_draft.version_num,
                            "label": new_draft.label,
                            "author_model": new_draft.author_model,
                            "changelog": new_draft.changelog,
                        },
                    )
                )

            prior_round_records = round_records
            history_summaries.append(
                f"Round {round_num}: "
                + ", ".join(
                    f"{r.blind_alias}={r.ballot.verdict.value}"
                    + (f"({r.ballot.dispute_topic})" if r.ballot.dispute_topic else "")
                    for r in round_records
                )
                + (
                    f" | probes={[p.probe_id for p in round_probes]}"
                    if round_probes
                    else ""
                )
            )
            self.storage.checkpoint_and_sync()

        # ------------------------------------------------------------------
        # Finalize convergence outcome, persist, checkpoint, and emit event
        # ------------------------------------------------------------------
        trace_before_final = self.storage.load_session_trace(session_id)
        seats_runtime = trace_before_final.seats if trace_before_final else []

        outcome = self._build_convergence_outcome(
            question=question,
            preset=preset,
            pareto_bias=pareto_bias,
            outcome_type=final_outcome_type,
            status=final_status,
            rounds_completed=completed_round,
            latest_draft=latest_draft,
            final_round_records=final_round_records,
            deadlocked_topics=final_deadlocked_topics,
            probes=all_probes,
            open_unverified_blockers=open_unverified_blockers,
            seats_runtime=seats_runtime,
        )

        self.storage.update_session_status(
            session_id,
            status=final_status,
            outcome_type=final_outcome_type,
            active_branch=outcome.active_branch,
            final_markdown=outcome.final_markdown,
            outcome=outcome,
        )
        self.storage.checkpoint_and_sync(
            session_id=session_id,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )
        await self._emit(
            CouncilEvent(
                event_type="session_completed",
                session_id=session_id,
                round_num=completed_round,
                payload={
                    "status": final_status.value,
                    "outcome_type": final_outcome_type.value,
                    "active_branch": outcome.active_branch,
                    "rounds_completed": completed_round,
                },
            )
        )

        final_trace = self.storage.load_session_trace(session_id)
        assert final_trace is not None
        return final_trace

    async def run_session(
        self,
        *,
        question: str,
        workspace_dir: Path,
        preset: str = "daily-core",
        pareto_bias: ParetoBias | str = ParetoBias.MAINTAINABILITY_FIRST,
        max_rounds: int = 6,
        session_id: str | None = None,
        random_seed: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> SessionTrace:
        """Start and execute a new multi-model deliberation session through convergence."""
        sid = session_id or f"council-{uuid.uuid4().hex[:12]}"
        bias_value = pareto_bias.value if isinstance(pareto_bias, ParetoBias) else str(pareto_bias)
        seed = random_seed if random_seed is not None else sid

        self.storage.create_session(
            session_id=sid,
            workspace_dir=str(workspace_dir),
            question=question,
            preset=preset,
            pareto_bias=bias_value,
            status=SessionStatus.RUNNING,
        )

        return await self._execute_deliberation(
            session_id=sid,
            question=question,
            workspace_dir=Path(workspace_dir),
            preset=preset,
            pareto_bias=bias_value,
            max_rounds=max_rounds,
            seed=seed,
            resuming=False,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )

    async def resume_session(
        self,
        session_id: str,
        *,
        max_rounds: int = 6,
        random_seed: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> SessionTrace:
        """Idempotently resume a PAUSED_QUORUM_FAILURE session from its persisted checkpoint."""
        trace = self.storage.load_session_trace(session_id)
        if trace is None:
            raise KeyError(f"Session not found in storage: {session_id}")

        terminal_states = {
            SessionStatus.CONVERGED_UNANIMOUS,
            SessionStatus.CONVERGED_ROUGH_CONSENSUS,
            SessionStatus.CONVERGED_PARETO_FORK,
        }
        if trace.status in terminal_states:
            return trace

        # Usage belongs to the seat, but remote threads belong to a specific model and channel.
        for seat_info in trace.seats:
            if seat_info.seat_id in self.providers:
                prov = self.providers[seat_info.seat_id]
                seat = self.seats[seat_info.seat_id]
                if seat_info.model_id != seat.model_id or seat_info.cli_type != seat.channel.value:
                    prov.remote_session_id = None
                elif seat_info.remote_session_id and not prov.remote_session_id:
                    try:
                        prov.remote_session_id = seat_info.remote_session_id
                    except AttributeError:
                        pass
                self._usage_ledger[seat_info.seat_id] = seat_info.usage.model_copy(deep=True)
                try:
                    prov.usage = seat_info.usage.model_copy(deep=True)
                except AttributeError:
                    pass

        self.storage.update_session_status(session_id, SessionStatus.RUNNING)
        seed = random_seed if random_seed is not None else session_id

        return await self._execute_deliberation(
            session_id=session_id,
            question=trace.question,
            workspace_dir=Path(trace.workspace_dir),
            preset=trace.preset,
            pareto_bias=trace.pareto_bias,
            max_rounds=max_rounds,
            seed=seed,
            resuming=True,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )

    async def adopt_branch(
        self,
        session_id: str,
        branch: Literal["branch_a", "branch_b"],
        *,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> SessionTrace:
        """Persist a PARETO_FORK branch selection and emit a branch_adopted event."""
        trace = self.storage.load_session_trace(session_id)
        if trace is None:
            raise KeyError(f"Session not found in storage: {session_id}")

        updated = adopt_pareto_branch(trace, branch)
        assert updated.outcome is not None
        self.storage.update_session_status(
            session_id,
            status=updated.status,
            outcome_type=updated.outcome_type,
            active_branch=updated.active_branch,
            final_markdown=updated.final_markdown,
            outcome=updated.outcome,
        )
        self.storage.checkpoint_and_sync(
            session_id=session_id,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )
        await self._emit(
            CouncilEvent(
                event_type="branch_adopted",
                session_id=session_id,
                round_num=updated.outcome.rounds_completed,
                payload={"active_branch": branch},
            )
        )
        reloaded = self.storage.load_session_trace(session_id)
        return reloaded if reloaded is not None else updated
