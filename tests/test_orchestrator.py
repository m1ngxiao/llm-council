"""End-to-end tests for CouncilOrchestrator, StalemateDetector, quorum guard, failover, and Pareto branch switching."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from council.config import DEFAULT_SEATS, SeatConfig
from council.engine.orchestrator import (
    ANTI_FRANKENSTEIN_CLAUSE,
    CouncilOrchestrator,
    InMemoryStorage,
    StalemateDetector,
    StorageProtocol,
    adopt_pareto_branch,
    assign_blind_aliases,
    check_quorum,
)
from council.engine.probe import HeartbeatCallback, ProviderProtocol
from council.schemas import (
    Ballot,
    ChannelType,
    CouncilEvent,
    InitialProposal,
    OutcomeType,
    ParetoBias,
    ProbeAuditResult,
    ProbeRequest,
    SessionStatus,
    TokenUsage,
    Verdict,
)

VALID_RISK = "当单节点写入 QPS 超过 500 或数据库文件膨胀超过 2GB 时，需启用自动分片与后台 WAL 截断监控。"
VALID_PATCH = "在 storage.py 初始化事务时强制开启 PRAGMA journal_mode=WAL 与 busy_timeout=5000，并增加写冲突指数退避。"


class ScriptedSeatProvider:
    """Deterministic ProviderProtocol test double for multi-round orchestrator tests."""

    def __init__(
        self,
        seat: SeatConfig,
        *,
        proposal_text: str = "初始架构建议：采用清晰的模块化状态机与 WAL 存储。",
        proposal_blockers: list[str] | None = None,
        proposal_error: Exception | None = None,
        draft_responses: list[str | Exception] | None = None,
        ballot_responses: list[Ballot | Exception] | None = None,
        probe_outputs: list[dict[str, Any]] | None = None,
        audit_results: list[ProbeAuditResult] | None = None,
        initial_usage: TokenUsage | None = None,
    ) -> None:
        self.seat = seat.model_copy(deep=True)
        self.remote_session_id: str | None = f"conv-{seat.seat_id}-01"
        self.usage: TokenUsage = initial_usage.model_copy(deep=True) if initial_usage else TokenUsage()

        self.proposal_text = proposal_text
        self.proposal_blockers = list(proposal_blockers or [])
        self.proposal_error = proposal_error
        self.draft_responses = list(draft_responses or [])
        self.ballot_responses = list(ballot_responses or [])
        self.probe_outputs = list(probe_outputs or [])
        self.audit_results = list(audit_results or [])

        self.proposal_calls: list[str] = []
        self.draft_prompts: list[str] = []
        self.ballot_prompts: list[str] = []
        self.probe_prompts: list[str] = []
        self.audit_prompts: list[str] = []

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal:
        _ = workspace_dir
        self.proposal_calls.append(question)
        if heartbeat is not None:
            res = heartbeat(self.seat.seat_id, "Drafting blind Round 1 proposal")
            if res is not None:
                await res
        if self.proposal_error is not None:
            raise self.proposal_error
        turn_usage = TokenUsage(input_tokens=1200, cached_tokens=0, output_tokens=350)
        self.usage = self.usage.add(turn_usage)
        return InitialProposal(
            seat_id=self.seat.seat_id,
            model_id=self.seat.model_id,
            content=self.proposal_text,
            unverified_blockers=list(self.proposal_blockers),
            elapsed_sec=0.12,
            usage=turn_usage,
        )

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]:
        _ = workspace_dir
        self.draft_prompts.append(prompt)
        if heartbeat is not None:
            res = heartbeat(self.seat.seat_id, "Synthesizing consensus draft")
            if res is not None:
                await res
        if self.draft_responses:
            nxt = self.draft_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            content = nxt
        else:
            content = f"# 演进共识草案 v{len(self.draft_prompts)}\n\n核心主干：SQLite WAL 状态存储与四态收敛状态机。"
        turn_usage = TokenUsage(input_tokens=2000, cached_tokens=900, output_tokens=500)
        self.usage = self.usage.add(turn_usage)
        return content, turn_usage

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        _ = workspace_dir
        self.ballot_prompts.append(prompt)
        if heartbeat is not None:
            res = heartbeat(self.seat.seat_id, "Evaluating draft and casting ballot")
            if res is not None:
                await res
        if not self.ballot_responses:
            raise RuntimeError(f"No scripted ballot left for {self.seat.seat_id}")
        nxt = self.ballot_responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        turn_usage = TokenUsage(input_tokens=1800, cached_tokens=1400, output_tokens=280)
        self.usage = self.usage.add(turn_usage)
        return nxt, turn_usage

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        _ = (workspace_dir, heartbeat)
        self.audit_prompts.append(prompt)
        turn_usage = TokenUsage(input_tokens=900, cached_tokens=500, output_tokens=120)
        self.usage = self.usage.add(turn_usage)
        if self.audit_results:
            return self.audit_results.pop(0), turn_usage
        return (
            ProbeAuditResult(
                is_authentic=True,
                cheat_flags=[],
                audit_note="Static inspection confirmed real workload execution.",
            ),
            turn_usage,
        )

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        _ = (sandbox_dir, heartbeat)
        self.probe_prompts.append(prompt)
        turn_usage = TokenUsage(input_tokens=1100, cached_tokens=300, output_tokens=260)
        self.usage = self.usage.add(turn_usage)
        if self.probe_outputs:
            return self.probe_outputs.pop(0), turn_usage
        return (
            {
                "script_code": "print('{\"wal_qps\": 4200, \"jsonl_qps\": 610}')",
                "command": "python bench_wal.py",
                "exit_code": 0,
                "stdout_text": '{"wal_qps": 4200, "jsonl_qps": 610}',
                "metrics": {"wal_qps": 4200, "jsonl_qps": 610},
            },
            turn_usage,
        )


def _ballot(verdict: Verdict, **kwargs: Any) -> Ballot:
    base: dict[str, Any] = {
        "verdict": verdict,
        "summary": "基于当前草案架构契约与边界条件的客观工程评估。",
        "residual_risk": VALID_RISK if verdict in (Verdict.APPROVE, Verdict.CONCUR_WITH_DISSENT) else "",
        "unverified_blockers": [],
    }
    base.update(kwargs)
    return Ballot(**base)


class TestProtocolsAndHelpers:
    def test_protocol_conformance(self) -> None:
        prov = ScriptedSeatProvider(DEFAULT_SEATS["neon"])
        storage = InMemoryStorage()
        assert isinstance(prov, ProviderProtocol)
        assert isinstance(storage, StorageProtocol)

    def test_stalemate_detector_rules(self) -> None:
        detector = StalemateDetector()

        # Round 2: pareto with probe requested -> does NOT accumulate streak
        r2_probe = [
            _ballot(
                Verdict.PARETO_DEADLOCK,
                dispute_topic="SQLite-WAL vs Postgres",
                needs_empirical_probe=True,
            ),
            _ballot(Verdict.APPROVE),
        ]
        assert detector.record_round(2, r2_probe) == (False, [])
        assert detector.topic_streaks == {}

        # Round 3: first zero-probe Pareto round -> streak = 1, no fork yet
        r3_pareto = [
            _ballot(Verdict.PARETO_DEADLOCK, dispute_topic="SQLite-WAL_vs_Postgres"),
            _ballot(Verdict.APPROVE),
        ]
        assert detector.record_round(3, r3_pareto) == (False, [])
        assert detector.topic_streaks == {"sqlite wal vs postgres": 1}

        # Round 4: second consecutive zero-probe Pareto round with differently formatted topic -> FORK!
        r4_pareto = [
            _ballot(Verdict.PARETO_DEADLOCK, dispute_topic="  sqlite   wal vs. postgres "),
            _ballot(Verdict.APPROVE),
        ]
        triggered, topics = detector.record_round(4, r4_pareto)
        assert triggered is True
        assert topics == ["sqlite wal vs postgres"]

        # Any BLOCK_DEFECT resets streak
        r5_block = [
            _ballot(Verdict.BLOCK_DEFECT, defect_claims=["x"], proposed_patch=VALID_PATCH),
            _ballot(Verdict.PARETO_DEADLOCK, dispute_topic="sqlite wal vs postgres"),
        ]
        assert detector.record_round(5, r5_block) == (False, [])
        assert detector.topic_streaks == {}

    def test_check_quorum_thresholds(self) -> None:
        seats_3 = [DEFAULT_SEATS["neon"], DEFAULT_SEATS["opus"], DEFAULT_SEATS["sol"]]
        assert check_quorum(seats_3, {"neon", "opus", "sol"})[0] is True
        assert check_quorum(seats_3, {"neon", "opus"})[0] is False

        seats_4 = [
            DEFAULT_SEATS["neon"],
            DEFAULT_SEATS["opus"],
            DEFAULT_SEATS["sol"],
            DEFAULT_SEATS["astra"],
        ]
        # 3 of 4 with auditor present -> PASS
        assert check_quorum(seats_4, {"opus", "sol", "astra"})[0] is True
        # 2 of 4 -> FAIL
        assert check_quorum(seats_4, {"opus", "sol"})[0] is False

        # 4 seats with single auditor; auditor missing -> FAIL even though 3/4 responded
        custom_4 = [
            DEFAULT_SEATS["neon"].model_copy(update={"seat_id": "a", "is_auditor": False}),
            DEFAULT_SEATS["neon"].model_copy(update={"seat_id": "b", "is_auditor": False}),
            DEFAULT_SEATS["neon"].model_copy(update={"seat_id": "c", "is_auditor": False}),
            DEFAULT_SEATS["sol"].model_copy(update={"seat_id": "aud", "is_auditor": True}),
        ]
        ok, reason = check_quorum(custom_4, {"a", "b", "c"})
        assert ok is False
        assert "auditor" in reason.lower()

    def test_assign_blind_aliases_re_shuffles_deterministically(self) -> None:
        seat_ids = ["neon", "opus", "sol", "astra", "carbon"]
        r1 = assign_blind_aliases(seat_ids, seed="session-xyz", round_num=1)
        r1_repeat = assign_blind_aliases(seat_ids, seed="session-xyz", round_num=1)
        assert r1 == r1_repeat
        assert set(r1.values()) == {
            "席位 Alpha",
            "席位 Beta",
            "席位 Gamma",
            "席位 Delta",
            "席位 Epsilon",
        }
        # Across several rounds, permutation should change
        permutations = {
            tuple(assign_blind_aliases(seat_ids, seed="session-xyz", round_num=r).items())
            for r in range(1, 6)
        }
        assert len(permutations) > 1


class TestCouncilOrchestratorE2E:
    async def test_unanimous_convergence_with_guard_intercept_and_probe(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_unanimous"
        ws.mkdir()
        events: list[CouncilEvent] = []

        neon = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            proposal_text="建议采用 SQLite WAL 单文件存储与异步任务队列。",
            ballot_responses=[
                # Round 2 attempt 1: hollow sycophancy + short residual_risk -> intercepted!
                _ballot(
                    Verdict.APPROVE,
                    summary="完全同意且无懈可击，直接定稿。",
                    residual_risk="没啥风险",
                ),
                # Round 2 re-audit retry: valid APPROVE -> released!
                _ballot(
                    Verdict.APPROVE,
                    summary="经复核 WAL 写事务隔离与并发模型，同意作为当前主线继续验证。",
                    residual_risk=VALID_RISK,
                ),
                # Round 3: valid APPROVE after draft_v2 + PROBE-01
                _ballot(
                    Verdict.APPROVE,
                    summary="PROBE-01 实测确认 WAL 吞吐达标，draft_v2 接口契约完整。",
                    residual_risk=VALID_RISK,
                ),
            ],
        )
        opus = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            proposal_text="建议明确强类型 Pydantic 契约并强化 WAL checkpoint 保护。",
            draft_responses=[
                "# draft_v1\n\n## 第 1 节 核心骨架\n采用 SQLite WAL 存储与四态投票状态机。",
                "# draft_v2\n\n## 第 2 节 并发与实测修正\n依据 PROBE-01 实测结果固化 WAL + busy_timeout=5000。",
            ],
            ballot_responses=[
                _ballot(Verdict.APPROVE, residual_risk=VALID_RISK),
                _ballot(Verdict.APPROVE, residual_risk=VALID_RISK),
            ],
        )
        sol = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            proposal_text="红队视角：必须实测多线程并发写吞吐并检查 WAL 锁超时。",
            proposal_blockers=["目标主机 SQLite 版本是否 >= 3.35 尚未核实"],
            ballot_responses=[
                # Round 2: BLOCK_DEFECT requesting empirical probe + surfacing unverified blocker
                _ballot(
                    Verdict.BLOCK_DEFECT,
                    summary="SQLite WAL 相比 JSONL 并发写入吞吐假设未经实测，且缺少 busy_timeout 配置。",
                    dispute_topic="storage-concurrency",
                    defect_claims=["并发写吞吐未经实测", "缺少 PRAGMA busy_timeout=5000"],
                    proposed_patch=VALID_PATCH,
                    needs_empirical_probe=True,
                    probe_request=ProbeRequest(
                        title="SQLite WAL vs JSONL 多线程压测",
                        hypothesis="SQLite WAL 在 8 线程下写入吞吐优于 JSONL 文件锁",
                        target_files=["src/council/storage.py"],
                        verification_plan="运行 8 线程写入基准测试并统计 QPS",
                        metrics_to_collect=["wal_qps", "jsonl_qps"],
                    ),
                    unverified_blockers=["目标运行盘是否为 WSL2 /mnt/* 9P 挂载未确认"],
                ),
                # Round 3: stance shift BLOCK_DEFECT -> APPROVE citing PROBE-01 & draft_v2
                _ballot(
                    Verdict.APPROVE,
                    summary="实测探针数据与草案补丁已彻底消除原并发阻断项。",
                    residual_risk=VALID_RISK,
                    stance_shift_proof="依据 PROBE-01 实测数据 (wal_qps=4200 vs jsonl_qps=610) 及 draft_v2 第 2 节补丁，撤销阻断并赞成定稿。",
                ),
            ],
        )

        storage = InMemoryStorage()
        orchestrator = CouncilOrchestrator(
            [neon, opus, sol],
            storage=storage,
            event_callback=events.append,
        )

        trace = await orchestrator.run_session(
            question="如何设计高可靠多模型收敛引擎存储与状态机？",
            workspace_dir=ws,
            preset="daily-core",
            pareto_bias=ParetoBias.MAINTAINABILITY_FIRST,
            max_rounds=6,
            session_id="sess-unanimous",
            random_seed="seed-1",
        )

        assert trace.status == SessionStatus.CONVERGED_UNANIMOUS
        assert trace.outcome_type == OutcomeType.UNANIMOUS
        assert trace.active_branch == "main"
        assert trace.outcome is not None
        assert trace.outcome.rounds_completed == 3

        # Zero cross-seat leakage in Round 1: each seat saw only the raw question
        assert neon.proposal_calls == ["如何设计高可靠多模型收敛引擎存储与状态机？"]
        assert opus.proposal_calls == ["如何设计高可靠多模型收敛引擎存储与状态机？"]
        assert sol.proposal_calls == ["如何设计高可靠多模型收敛引擎存储与状态机？"]

        # Stage 2 prompt uses Anti-Frankenstein clause and blind Greek aliases only (no real model IDs)
        assert len(opus.draft_prompts) == 2
        assert ANTI_FRANKENSTEIN_CLAUSE in opus.draft_prompts[0]
        assert ANTI_FRANKENSTEIN_CLAUSE in opus.draft_prompts[1]
        assert "gemini-4-neon" not in opus.draft_prompts[0]
        assert "gpt-6.2-sol" not in opus.draft_prompts[0]
        assert "席位 Alpha" in opus.draft_prompts[0]

        # SycophancyGuard intercepted neon once, recorded event + original ballot, and released on retry
        assert len(trace.guard_events) == 1
        assert trace.guard_events[0].seat_id == "neon"
        assert trace.guard_events[0].resolved_after_retry is True
        assert trace.guard_events[0].original_ballot["summary"].startswith("完全同意且无懈可击")
        neon_r2_ballot = next(b for b in trace.ballots if b.round_num == 2 and b.seat_id == "neon")
        assert neon_r2_ballot.guard_intercepted is True
        assert neon_r2_ballot.original_ballot is not None

        # Empirical probe ran and was persisted as PROBE-01
        assert len(trace.probes) == 1
        assert trace.probes[0].probe_id == "PROBE-01"
        assert trace.probes[0].audit.is_authentic is True

        # Unverified blockers surfaced into Round 3 prompts and final outcome
        assert any("WSL2 /mnt/*" in p for p in opus.ballot_prompts[1:])
        assert "目标主机 SQLite 版本是否 >= 3.35 尚未核实" in trace.outcome.unverified_blockers_summary
        assert "目标运行盘是否为 WSL2 /mnt/* 9P 挂载未确认" in trace.outcome.unverified_blockers_summary

        # Draft evolution and diffs
        assert [d.label for d in trace.draft_versions] == ["draft_v1", "draft_v2"]
        assert len(trace.draft_diffs) == 1
        assert "UNANIMOUS" in trace.final_markdown
        assert "残余边界风险汇总表" in trace.final_markdown

        event_types = [e.event_type for e in events]
        assert "guard_intercepted" in event_types
        assert "probe_started" in event_types
        assert "probe_audited" in event_types
        assert "draft_updated" in event_types
        assert event_types[-1] == "session_completed"

    async def test_rough_consensus_with_minority_dissent_appendix(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws_rough"
        ws.mkdir()

        neon = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        opus = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        sol = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            ballot_responses=[
                _ballot(
                    Verdict.CONCUR_WITH_DISSENT,
                    dispute_topic="event-bus-transport",
                    summary="同意主方案采用内存队列 + SSE，无硬伤，但认为跨进程部署时应考虑 Redis Streams。",
                    alternative_design="使用 Redis Streams 持久化事件总线支持多 Worker 水平扩展。",
                    re_evaluation_trigger="当并发活跃 Web 战情室连接数 > 200 或需要多实例 HA 部署时重新评估。",
                    residual_risk=VALID_RISK,
                )
            ],
        )

        orchestrator = CouncilOrchestrator([neon, opus, sol])
        trace = await orchestrator.run_session(
            question="本地战情室事件流传输层选型",
            workspace_dir=ws,
            preset="daily-core",
            session_id="sess-rough",
        )

        assert trace.status == SessionStatus.CONVERGED_ROUGH_CONSENSUS
        assert trace.outcome_type == OutcomeType.ROUGH_CONSENSUS
        assert trace.active_branch == "main"
        assert trace.outcome is not None
        assert len(trace.outcome.minority_dissents) == 1
        assert trace.outcome.minority_dissents[0]["seat_id"] == "sol"
        assert "少数派保留意见与重评触发条件附录" in trace.final_markdown
        assert "Redis Streams" in trace.final_markdown
        assert "200" in trace.final_markdown

    async def test_pareto_fork_two_consecutive_zero_probe_rounds_and_adopt_branch(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_pareto"
        ws.mkdir()
        events: list[CouncilEvent] = []

        neon = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            ballot_responses=[
                _ballot(Verdict.APPROVE, dispute_topic="storage-backend", residual_risk=VALID_RISK),
                _ballot(Verdict.APPROVE, dispute_topic="storage-backend", residual_risk=VALID_RISK),
            ],
        )
        opus = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            draft_responses=[
                "# 公共主干与方案 A\n\n采用零依赖内嵌 SQLite WAL + 统一 Repository 接口。"
            ],
            ballot_responses=[
                _ballot(Verdict.APPROVE, dispute_topic="storage-backend", residual_risk=VALID_RISK),
                _ballot(Verdict.APPROVE, dispute_topic="storage-backend", residual_risk=VALID_RISK),
            ],
        )
        sol = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            ballot_responses=[
                _ballot(
                    Verdict.PARETO_DEADLOCK,
                    dispute_topic="SQLite-WAL vs Postgres",
                    summary="代码事实与单机基准均已确认，但坚持极高并发下应直接使用 PostgreSQL 连接池。",
                    alternative_design="Branch B 完整规格：使用 PostgreSQL 16 + asyncpg 连接池与原生 LISTEN/NOTIFY。",
                    re_evaluation_trigger="当写入 QPS 持续 > 3,000 或需要跨机多写 HA 时切向 Branch B。",
                    residual_risk="引入外部 PostgreSQL 运维依赖会提高本地开发者零配置上手门槛。",
                    needs_empirical_probe=False,
                ),
                _ballot(
                    Verdict.PARETO_DEADLOCK,
                    dispute_topic="  sqlite wal vs postgres ",
                    summary="目标权重冲突无新增探针可测，继续坚持 PostgreSQL 路线作为帕累托备选分支。",
                    alternative_design="Branch B 完整规格：使用 PostgreSQL 16 + asyncpg 连接池与原生 LISTEN/NOTIFY。",
                    re_evaluation_trigger="当写入 QPS 持续 > 3,000 或需要跨机多写 HA 时切向 Branch B。",
                    residual_risk="引入外部 PostgreSQL 运维依赖会提高本地开发者零配置上手门槛。",
                    needs_empirical_probe=False,
                ),
            ],
        )

        orchestrator = CouncilOrchestrator(
            [neon, opus, sol],
            event_callback=events.append,
        )
        trace = await orchestrator.run_session(
            question="核心状态库采用 SQLite WAL 还是 PostgreSQL？",
            workspace_dir=ws,
            preset="daily-core",
            pareto_bias=ParetoBias.MAINTAINABILITY_FIRST,
            max_rounds=6,
            session_id="sess-pareto",
        )

        # Must run Round 2 (streak 1) + Round 3 (streak 2) -> PARETO_FORK in Round 3!
        assert trace.status == SessionStatus.CONVERGED_PARETO_FORK
        assert trace.outcome_type == OutcomeType.PARETO_FORK
        assert trace.active_branch == "branch_a"
        assert trace.outcome is not None
        assert trace.outcome.rounds_completed == 3
        assert trace.outcome.shared_trunk
        assert trace.outcome.branch_a is not None
        assert trace.outcome.branch_b is not None
        assert "PostgreSQL 16" in trace.outcome.branch_b.design_spec
        assert "3,000" in trace.outcome.branch_a.flip_trigger
        assert "当前主导出采纳路线：`branch_a`" in trace.final_markdown

        # Pure helper adopt_pareto_branch switches branch_a -> branch_b -> branch_a cleanly
        switched_b = adopt_pareto_branch(trace, "branch_b")
        assert switched_b.active_branch == "branch_b"
        assert switched_b.outcome is not None
        assert switched_b.outcome.active_branch == "branch_b"
        assert "当前主导出采纳路线：`branch_b`" in switched_b.final_markdown
        # Original trace remains untouched
        assert trace.active_branch == "branch_a"

        switched_back_a = adopt_pareto_branch(switched_b, "branch_a")
        assert switched_back_a.active_branch == "branch_a"
        assert "当前主导出采纳路线：`branch_a`" in switched_back_a.final_markdown

        # Orchestrator adopt_branch persists and emits branch_adopted
        persisted_b = await orchestrator.adopt_branch("sess-pareto", "branch_b")
        assert persisted_b.active_branch == "branch_b"
        assert "当前主导出采纳路线：`branch_b`" in persisted_b.final_markdown
        assert any(e.event_type == "branch_adopted" and e.payload["active_branch"] == "branch_b" for e in events)

    async def test_primary_editor_automatic_failover(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws_failover"
        ws.mkdir()

        opus = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            draft_responses=[RuntimeError("opus quota exhausted")],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        neon = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            draft_responses=["# Failover Draft v1\n\n由 Neon 自动接管统稿生成的内聚架构方案。"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        sol = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )

        orchestrator = CouncilOrchestrator([opus, neon, sol])
        trace = await orchestrator.run_session(
            question="验证首席执笔官配额耗尽自动降级接管",
            workspace_dir=ws,
            session_id="sess-failover",
        )

        assert trace.status == SessionStatus.CONVERGED_UNANIMOUS
        assert len(trace.draft_versions) == 1
        assert trace.draft_versions[0].author_model == "gemini-4-neon"
        assert "降级接管" in trace.draft_versions[0].changelog

    async def test_quorum_pause_and_idempotent_resume_round1_and_round2(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_quorum"
        ws.mkdir()

        # --- Case A: Quorum failure in Round 1, then idempotent resume ---
        events_a: list[CouncilEvent] = []
        storage_a = InMemoryStorage()
        neon_a = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        opus_a = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        sol_a = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            proposal_error=RuntimeError("codex timeout in round 1"),
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )

        orch_a = CouncilOrchestrator(
            [neon_a, opus_a, sol_a],
            storage=storage_a,
            event_callback=events_a.append,
        )
        paused_trace_a = await orch_a.run_session(
            question="测试 Round 1 法定人数不足挂起与断点恢复",
            workspace_dir=ws,
            session_id="sess-quorum-r1",
        )
        assert paused_trace_a.status == SessionStatus.PAUSED_QUORUM_FAILURE
        assert len(paused_trace_a.proposals) == 2
        assert any(e.event_type == "quorum_paused" for e in events_a)

        # Recover sol and resume session idempotently
        sol_a.proposal_error = None
        resumed_a = await orch_a.resume_session("sess-quorum-r1")
        assert resumed_a.status == SessionStatus.CONVERGED_UNANIMOUS
        assert len(resumed_a.proposals) == 3
        # Neon & Opus must NOT have re-run Round 1 proposals!
        assert len(neon_a.proposal_calls) == 1
        assert len(opus_a.proposal_calls) == 1
        assert len(sol_a.proposal_calls) == 2

        # --- Case B: Quorum failure in Round 2 voting, then idempotent resume ---
        events_b: list[CouncilEvent] = []
        storage_b = InMemoryStorage()
        neon_b = ScriptedSeatProvider(
            DEFAULT_SEATS["neon"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        opus_b = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        sol_b = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            ballot_responses=[
                RuntimeError("codex transient network failure in round 2"),
                _ballot(Verdict.APPROVE, residual_risk=VALID_RISK),
            ],
        )

        orch_b = CouncilOrchestrator(
            [neon_b, opus_b, sol_b],
            storage=storage_b,
            event_callback=events_b.append,
        )
        paused_trace_b = await orch_b.run_session(
            question="测试 Round 2 法定人数不足挂起与断点恢复",
            workspace_dir=ws,
            session_id="sess-quorum-r2",
        )
        assert paused_trace_b.status == SessionStatus.PAUSED_QUORUM_FAILURE
        assert len(paused_trace_b.ballots) == 2
        assert any(
            e.event_type == "quorum_paused" and e.round_num == 2 for e in events_b
        )

        resumed_b = await orch_b.resume_session("sess-quorum-r2")
        assert resumed_b.status == SessionStatus.CONVERGED_UNANIMOUS
        assert len(resumed_b.ballots) == 3
        # Neon & Opus already persisted Round 2 ballots, so they were NOT polled again!
        assert len(neon_b.ballot_prompts) == 1
        assert len(opus_b.ballot_prompts) == 1
        assert len(sol_b.ballot_prompts) == 2

    @pytest.mark.parametrize(
        ("previous_route", "initial_thread", "expected_thread"),
        [
            ({}, None, "old-thread"),
            ({"model_id": "legacy-test-model"}, None, None),
            ({"model_id": "legacy-test-model"}, "old-thread", None),
            ({"channel": ChannelType.HTTP}, None, None),
        ],
    )
    async def test_resume_only_reuses_threads_for_the_same_model_and_channel(
        self,
        tmp_path: Path,
        previous_route: dict[str, Any],
        initial_thread: str | None,
        expected_thread: str | None,
    ) -> None:
        storage = InMemoryStorage()
        current = DEFAULT_SEATS["astra"]
        old = ScriptedSeatProvider(current.model_copy(update=previous_route))
        old.remote_session_id = "old-thread"
        paused = await CouncilOrchestrator([old], storage=storage).run_session(
            question="Resume after changing the seat route",
            workspace_dir=tmp_path,
        )
        assert paused.status == SessionStatus.PAUSED_QUORUM_FAILURE
        assert len(paused.proposals) == 1

        new = ScriptedSeatProvider(current, ballot_responses=[_ballot(Verdict.APPROVE)])
        new.remote_session_id = initial_thread
        resumed = await CouncilOrchestrator([new], storage=storage).resume_session(paused.session_id)

        assert resumed.status == SessionStatus.CONVERGED_UNANIMOUS
        assert resumed.proposals == paused.proposals
        assert not new.proposal_calls
        runtime = resumed.seats[0]
        assert runtime.model_id == current.model_id
        assert runtime.cli_type == current.channel.value
        assert runtime.remote_session_id == new.remote_session_id == expected_thread
        assert runtime.usage == paused.seats[0].usage.add(
            TokenUsage(input_tokens=1800, cached_tokens=1400, output_tokens=280)
        )

    async def test_effort_lock_and_240k_watermark_compression_in_orchestrator(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws_watermark"
        ws.mkdir()

        astra_unsafe_cfg = DEFAULT_SEATS["astra"].model_copy(
            update={"effort": "max", "allow_unsafe_max_effort": False}
        )
        astra = ScriptedSeatProvider(
            astra_unsafe_cfg,
            initial_usage=TokenUsage(input_tokens=245_000, cached_tokens=100_000, output_tokens=5000),
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        opus = ScriptedSeatProvider(
            DEFAULT_SEATS["opus"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )
        sol = ScriptedSeatProvider(
            DEFAULT_SEATS["sol"],
            ballot_responses=[_ballot(Verdict.APPROVE, residual_risk=VALID_RISK)],
        )

        orchestrator = CouncilOrchestrator([astra, opus, sol])
        # Guardrail 2 locked astra effort back to "high"
        assert orchestrator.seats["astra"].effort == "high"
        assert astra.seat.effort == "high"

        trace = await orchestrator.run_session(
            question="验证 240K 水位线触发历史摘要压缩",
            workspace_dir=ws,
            session_id="sess-watermark",
        )
        assert trace.status == SessionStatus.CONVERGED_UNANIMOUS
        assert len(astra.ballot_prompts) == 1
        assert "ContextWatermarkGuard" in astra.ballot_prompts[0]
        assert "on-demand read-only file lookup" in astra.ballot_prompts[0]
