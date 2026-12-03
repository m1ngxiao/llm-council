"""Unit tests for SycophancyGuard and ContextWatermarkGuard."""

from __future__ import annotations

import pytest

from council.config import DEFAULT_SEATS, SeatConfig
from council.engine.guard import ContextWatermarkGuard, SycophancyGuard
from council.schemas import Ballot, ChannelType, ProbeRequest, Verdict

VALID_RISK = "当单机并发写入超过 200 req/s 或 WAL 文件体积超过 512MB 时，需触发自动 checkpoint 限流并评估切分冷热库。"
VALID_PATCH = "在 SQLite 连接初始化阶段强制执行 PRAGMA busy_timeout=5000 与 WAL 截断检查点，并添加写事务重试边界。"


def _make_ballot(**overrides) -> Ballot:
    data = {
        "verdict": Verdict.APPROVE,
        "summary": "经过逐行核查存储契约与并发锁边界，主方案结构清晰可执行。",
        "residual_risk": VALID_RISK,
        "unverified_blockers": [],
    }
    data.update(overrides)
    return Ballot(**data)


class TestSycophancyGuard:
    @pytest.mark.parametrize(
        "phrase",
        [
            "完全同意且无懈可击",
            "方案没有任何问题，直接上",
            "建议全盘采纳对方方案",
            "我已经完全被对方说服了",
            "对此表示无条件赞同",
            "这个设计堪称完美无缺",
            "我 100%同意 当前草案",
            "This design is completely flawless and ready.",
            "I unconditionally agree with the current draft.",
        ],
    )
    def test_rule1_rejects_sycophantic_phrases(self, phrase: str) -> None:
        guard = SycophancyGuard()
        ballot = _make_ballot(summary=f"评审结论：{phrase}")
        passed, violations = guard.audit_ballot(ballot)
        assert passed is False
        assert any("Rule 1" in v for v in violations)

    def test_rule2_block_defect_requires_claims_and_patch_or_probe(self) -> None:
        guard = SycophancyGuard()

        # Missing both defect_claims and patch/probe
        bad_empty = _make_ballot(
            verdict=Verdict.BLOCK_DEFECT,
            defect_claims=[],
            proposed_patch="",
            probe_request=None,
            residual_risk="",
        )
        passed, violations = guard.audit_ballot(bad_empty)
        assert passed is False
        assert any("Missing Defect Claims" in v for v in violations)
        assert any("Missing Patch or Probe" in v for v in violations)

        # Has defect_claims but proposed_patch is too short (<25 chars) and no probe_request
        bad_short_patch = _make_ballot(
            verdict=Verdict.BLOCK_DEFECT,
            defect_claims=["WAL 缺少 busy_timeout 配置导致写锁直接抛错"],
            proposed_patch="加上超时配置即可",
            probe_request=None,
            residual_risk="",
        )
        passed2, violations2 = guard.audit_ballot(bad_short_patch)
        assert passed2 is False
        assert any("Missing Patch or Probe" in v for v in violations2)

        # Valid BLOCK_DEFECT with >=25 char proposed_patch
        good_with_patch = _make_ballot(
            verdict=Verdict.BLOCK_DEFECT,
            defect_claims=["WAL 缺少 busy_timeout 配置导致写锁直接抛错"],
            proposed_patch=VALID_PATCH,
            probe_request=None,
            residual_risk="",
        )
        assert guard.audit_ballot(good_with_patch) == (True, [])

        # Valid BLOCK_DEFECT with short patch but explicit probe_request
        good_with_probe = _make_ballot(
            verdict=Verdict.BLOCK_DEFECT,
            defect_claims=["并发写吞吐假设未经实测验证"],
            proposed_patch="",
            needs_empirical_probe=True,
            probe_request=ProbeRequest(
                title="SQLite WAL vs JSONL 并发压测",
                hypothesis="8 线程并发写入下 SQLite WAL 吞吐优于文件锁 JSONL",
                verification_plan="编写多线程基准测试比较吞吐与锁冲突次数",
                metrics_to_collect=["writes_per_sec", "lock_errors"],
            ),
            residual_risk="",
        )
        assert guard.audit_ballot(good_with_probe) == (True, [])

    @pytest.mark.parametrize("verdict", [Verdict.APPROVE, Verdict.CONCUR_WITH_DISSENT])
    def test_rule3_approve_and_dissent_require_residual_risk_25_chars(
        self, verdict: Verdict
    ) -> None:
        guard = SycophancyGuard()
        short_risk = _make_ballot(verdict=verdict, residual_risk="在高负载下可能有延迟风险")
        passed, violations = guard.audit_ballot(short_risk)
        assert passed is False
        assert any("Rule 3" in v for v in violations)

        valid = _make_ballot(verdict=verdict, residual_risk=VALID_RISK)
        assert guard.audit_ballot(valid) == (True, [])

    @pytest.mark.parametrize("new_verdict", [Verdict.APPROVE, Verdict.CONCUR_WITH_DISSENT])
    def test_rule4_rejects_anchorless_stance_reversal(self, new_verdict: Verdict) -> None:
        guard = SycophancyGuard()
        ballot = _make_ballot(
            verdict=new_verdict,
            stance_shift_proof="重新思考后觉得当前方案整体方向不错，可以接受。",
        )
        passed, violations = guard.audit_ballot(ballot, previous_verdict=Verdict.BLOCK_DEFECT)
        assert passed is False
        assert any("Rule 4" in v for v in violations)

        # Bare extension without filename should also be rejected
        bare_ext = _make_ballot(
            verdict=new_verdict,
            stance_shift_proof="我觉得 .py 实现风格看着挺合理的。",
        )
        passed_bare, violations_bare = guard.audit_ballot(
            bare_ext, previous_verdict=Verdict.BLOCK_DEFECT
        )
        assert passed_bare is False
        assert any("Rule 4" in v for v in violations_bare)

    @pytest.mark.parametrize(
        "anchor_proof",
        [
            "依据 PROBE-01 实测结果，WAL 并发写入零锁冲突，原硬伤已消除。",
            "根据PROBE-12数据与压测输出，延迟满足 SLA。",
            "draft_v2 已补齐 busy_timeout 与 checkpoint 截断机制。",
            "草案第 2 节新增的事务边界修复了并发覆盖隐患。",
            "核查第3章重试逻辑后确认满足幂等性。",
            "Updated constraints in Section 4 resolve the deadlock condition.",
            "已核对 src/council/storage.py 中的 WAL checkpoint 实现，原阻断项已关闭。",
            "Reviewed config.toml and schema.sql definitions; constraints are consistent.",
            "Checked deploy/prod.yaml timeouts and verified bounds.",
        ],
    )
    def test_rule4_accepts_concrete_evidence_anchors(self, anchor_proof: str) -> None:
        guard = SycophancyGuard()
        ballot = _make_ballot(
            verdict=Verdict.APPROVE,
            stance_shift_proof=anchor_proof,
        )
        assert guard.audit_ballot(ballot, previous_verdict=Verdict.BLOCK_DEFECT) == (True, [])

    def test_build_re_audit_prompt_includes_violations_and_context(self) -> None:
        guard = SycophancyGuard()
        ballot = _make_ballot(summary="完全同意且无懈可击", residual_risk="太短")
        passed, violations = guard.audit_ballot(ballot, previous_verdict=Verdict.BLOCK_DEFECT)
        assert passed is False
        assert len(violations) == 3

        prompt = guard.build_re_audit_prompt(ballot, violations)
        assert "SycophancyGuard" in prompt
        assert "APPROVE" in prompt
        for violation in violations:
            assert violation in prompt


class TestContextWatermarkGuard:
    def test_enforce_seat_effort_locks_astra_and_sol_to_high_by_default(self) -> None:
        astra_max = DEFAULT_SEATS["astra"].model_copy(
            update={"effort": "max", "allow_unsafe_max_effort": False}
        )
        sol_max = DEFAULT_SEATS["sol"].model_copy(
            update={"effort": "max", "allow_unsafe_max_effort": False}
        )
        enforced_astra = ContextWatermarkGuard.enforce_seat_effort(astra_max)
        enforced_sol = ContextWatermarkGuard.enforce_seat_effort(sol_max)

        assert enforced_astra.effort == "high"
        assert enforced_sol.effort == "high"
        # Ensure caller's input objects were not mutated
        assert astra_max.effort == "max"
        assert sol_max.effort == "max"

    def test_enforce_seat_effort_respects_allow_unsafe_max_effort_and_other_models(self) -> None:
        astra_unsafe = DEFAULT_SEATS["astra"].model_copy(
            update={"effort": "max", "allow_unsafe_max_effort": True}
        )
        opus_max = SeatConfig(
            seat_id="opus",
            display_name="Claude Opus 5.5",
            channel=ChannelType.AGY,
            model_id="claude-opus-5.5",
            effort="max",
            allow_unsafe_max_effort=False,
        )
        assert ContextWatermarkGuard.enforce_seat_effort(astra_unsafe).effort == "max"
        assert ContextWatermarkGuard.enforce_seat_effort(opus_max).effort == "max"

    def test_watermark_threshold_and_compression(self) -> None:
        guard = ContextWatermarkGuard()
        assert guard.TOKEN_WATERMARK == 240_000
        assert guard.needs_compression(0) is False
        assert guard.needs_compression(239_999) is False
        assert guard.needs_compression(240_000) is True
        assert guard.needs_compression(272_000) is True

        custom_guard = ContextWatermarkGuard(token_watermark=120_000)
        assert custom_guard.needs_compression(119_999) is False
        assert custom_guard.needs_compression(120_000) is True

        entries = [
            f"Round {i}: " + ("详细论证存储引擎锁竞争与吞吐曲线 " * 20)
            for i in range(1, 13)
        ]
        compressed = guard.compress_history(entries, seat_id="astra")
        assert "seat=astra" in compressed
        assert "240,000" in compressed
        assert "已折叠" in compressed
        assert "on-demand read-only file lookup" in compressed
        assert "do NOT dump the full repository" in compressed
        assert len(compressed) < sum(len(e) for e in entries)
