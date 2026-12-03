"""Anti-sycophancy audit guard and model context/effort guardrails."""

from __future__ import annotations

import re
from typing import Sequence

from council.config import SeatConfig
from council.schemas import Ballot, Verdict

# Guardrail 2: Models whose reasoning effort must stay locked at "high" by default
# to avoid the high-hallucination "max" tier.
LOCKED_EFFORT_MODELS: frozenset[str] = frozenset({"gpt-6.2-astra", "gpt-6.2-sol"})
LOCKED_DEFAULT_EFFORT: str = "high"
DEFAULT_TOKEN_WATERMARK: int = 240_000


class SycophancyGuard:
    """Four-stage structural ballot auditor that blocks hollow agreement and anchorless flips."""

    MIN_PATCH_CHARS: int = 25
    MIN_RESIDUAL_RISK_CHARS: int = 25

    SYCOPHANCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("完全同意且无懈可击", re.compile(r"完全同意且无懈可击")),
        ("没有任何问题", re.compile(r"没有任何问题")),
        ("全盘采纳", re.compile(r"全盘采纳")),
        ("被对方说服", re.compile(r"被对方说服")),
        ("无条件赞同", re.compile(r"无条件赞同")),
        ("完美无缺", re.compile(r"完美无缺")),
        ("100%同意", re.compile(r"100%\s*同意")),
        ("completely flawless", re.compile(r"completely\s+flawless", re.IGNORECASE)),
        ("unconditionally agree", re.compile(r"unconditionally\s+agree", re.IGNORECASE)),
    )

    ANCHOR_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(r"(?<![A-Za-z0-9_])PROBE-\d+(?![A-Za-z0-9_])", re.IGNORECASE),
        re.compile(r"(?<![A-Za-z0-9_])draft_v\d+(?![A-Za-z0-9_])", re.IGNORECASE),
        re.compile(r"第\s*\d+\s*[节章条]"),
        re.compile(r"(?<![A-Za-z0-9_])Section\s+\d+(?:\.\d+)*(?![A-Za-z0-9_])", re.IGNORECASE),
        re.compile(
            r"(?<![A-Za-z0-9_])[A-Za-z0-9_./\\-]*[A-Za-z0-9_-]+\."
            r"(?:py|ts|tsx|js|rs|go|sql|toml|json|md|yaml|yml)(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
    )

    def __init__(
        self,
        min_patch_chars: int = MIN_PATCH_CHARS,
        min_residual_risk_chars: int = MIN_RESIDUAL_RISK_CHARS,
    ) -> None:
        self.min_patch_chars = min_patch_chars
        self.min_residual_risk_chars = min_residual_risk_chars

    @classmethod
    def has_evidence_anchor(cls, text: str) -> bool:
        """Return True if *text* cites a probe ID, draft revision, section, or repo file path."""
        cleaned = text.strip()
        if not cleaned:
            return False
        return any(pattern.search(cleaned) is not None for pattern in cls.ANCHOR_PATTERNS)

    def audit_ballot(
        self,
        ballot: Ballot,
        previous_verdict: Verdict | None = None,
    ) -> tuple[bool, list[str]]:
        """Validate a ballot against all four anti-sycophancy structural rules.

        Returns ``(passed, violations)``.
        """
        violations: list[str] = []

        # Rule 1: Reject hollow sycophantic praise phrases in summary.
        summary_text = ballot.summary or ""
        matched_phrases = [
            label for label, pattern in self.SYCOPHANCY_PATTERNS if pattern.search(summary_text)
        ]
        if matched_phrases:
            joined = ", ".join(matched_phrases)
            violations.append(
                f"[Rule 1 - Sycophancy Phrase] summary 包含空洞讨好措辞 ({joined})，必须改为具体的工程事实评估。"
            )

        # Rule 2: BLOCK_DEFECT must have non-empty defect_claims AND (>=25 char patch OR probe_request).
        if ballot.verdict == Verdict.BLOCK_DEFECT:
            non_empty_claims = [c.strip() for c in ballot.defect_claims if c and c.strip()]
            if not non_empty_claims:
                violations.append(
                    "[Rule 2 - Missing Defect Claims] 投 BLOCK_DEFECT 时 defect_claims 不能为空，必须列出具体工程硬伤。"
                )
            has_valid_patch = len(ballot.proposed_patch.strip()) >= self.min_patch_chars
            has_probe = ballot.probe_request is not None
            if not (has_valid_patch or has_probe):
                violations.append(
                    f"[Rule 2 - Missing Patch or Probe] 投 BLOCK_DEFECT 时必须提供至少 {self.min_patch_chars} 字符的可执行 proposed_patch，或附带具体的 probe_request。"
                )

        # Rule 3: APPROVE / CONCUR_WITH_DISSENT must include >=25 char residual_risk.
        if ballot.verdict in {Verdict.APPROVE, Verdict.CONCUR_WITH_DISSENT}:
            risk_len = len(ballot.residual_risk.strip())
            if risk_len < self.min_residual_risk_chars:
                violations.append(
                    f"[Rule 3 - Insufficient Residual Risk] 投 {ballot.verdict.value} 时 residual_risk 长度仅 {risk_len} 字符（要求至少 {self.min_residual_risk_chars} 字符），必须写明并发规模、数据量或故障触发边界。"
                )

        # Rule 4: Stance reversal anchor lock (BLOCK_DEFECT -> APPROVE / CONCUR_WITH_DISSENT).
        if previous_verdict == Verdict.BLOCK_DEFECT and ballot.verdict in {
            Verdict.APPROVE,
            Verdict.CONCUR_WITH_DISSENT,
        }:
            if not self.has_evidence_anchor(ballot.stance_shift_proof):
                violations.append(
                    "[Rule 4 - Anchorless Stance Shift] 上一轮投 BLOCK_DEFECT 而本轮改投 "
                    f"{ballot.verdict.value}，stance_shift_proof 必须显式引用具体证据锚点"
                    "（如 PROBE-01、draft_v2、第2节、Section 2 或仓库源码路径如 src/foo.py）。"
                )

        return (len(violations) == 0, violations)

    def build_re_audit_prompt(self, ballot: Ballot, violations: Sequence[str]) -> str:
        """Build a strict targeted re-audit prompt explaining why the initial ballot was intercepted."""
        bullet_lines = "\n".join(f"- {v}" for v in violations)
        return (
            "【SycophancyGuard 红牌拦截 — 必须重审选票】\n"
            f"你刚才提交的选票（verdict={ballot.verdict.value}）未通过反讨好与工程证据硬校验，被系统拒绝入库。\n\n"
            "触发的违规项：\n"
            f"{bullet_lines}\n\n"
            f"被拦截的原摘要：{ballot.summary!r}\n\n"
            "重审要求（仅有 1 次修正机会）：\n"
            "1. 严禁使用空洞赞美或主观服从措辞，必须基于代码事实、协议约束或实测探针数据作答。\n"
            "2. 若坚持 BLOCK_DEFECT，必须给出非空 defect_claims，并提供 >=25 字符的可执行 proposed_patch 或具体 probe_request。\n"
            "3. 若投 APPROVE 或 CONCUR_WITH_DISSENT，residual_risk 必须 >=25 字符，写明具体边界条件与触发阈值。\n"
            "4. 若由上一轮 BLOCK_DEFECT 改投放行，stance_shift_proof 必须显式引用 PROBE-XX、draft_vX、第X节 / Section X 或具体源码文件路径。\n"
            "5. 仍须如实填写 unverified_blockers（无则填 []），并输出严格符合 Ballot JSON Schema 的 JSON。"
        )


class ContextWatermarkGuard:
    """Guardrail 2: Locks GPT-6.2 Astra/Sol to high effort and guards the 240K token watermark."""

    TOKEN_WATERMARK: int = DEFAULT_TOKEN_WATERMARK
    LOCKED_MODELS: frozenset[str] = LOCKED_EFFORT_MODELS

    def __init__(self, token_watermark: int = TOKEN_WATERMARK) -> None:
        self.token_watermark = token_watermark

    @classmethod
    def enforce_seat_effort(cls, seat: SeatConfig) -> SeatConfig:
        """Lock gpt-6.2-astra and gpt-6.2-sol effort to 'high' unless allow_unsafe_max_effort is True."""
        enforced = seat.model_copy(deep=True)
        normalized_model = enforced.model_id.strip().lower()
        if normalized_model in cls.LOCKED_MODELS and not enforced.allow_unsafe_max_effort:
            enforced.effort = LOCKED_DEFAULT_EFFORT
        return enforced

    def needs_compression(self, input_tokens: int) -> bool:
        """Return True once cumulative input_tokens reaches or exceeds the configured watermark."""
        return input_tokens >= self.token_watermark

    def compress_history(
        self,
        history_entries: Sequence[str],
        seat_id: str,
        max_entry_chars: int = 240,
        max_entries: int = 8,
    ) -> str:
        """Compress prior round history and instruct the seat to use on-demand read-only file lookup."""
        cleaned_entries: list[str] = []
        for raw in history_entries:
            compact = re.sub(r"\s+", " ", raw).strip()
            if not compact:
                continue
            if len(compact) > max_entry_chars:
                compact = compact[: max_entry_chars - 3].rstrip() + "..."
            cleaned_entries.append(compact)

        omitted_count = 0
        if len(cleaned_entries) > max_entries:
            # Preserve the earliest entry (initial framing) and the most recent entries.
            head = cleaned_entries[:1]
            tail = cleaned_entries[-(max_entries - 1) :]
            omitted_count = len(cleaned_entries) - len(head) - len(tail)
            selected = head + [f"...（已折叠 {omitted_count} 条早期轮次历史摘要）..."] + tail
        else:
            selected = cleaned_entries

        body = (
            "\n".join(f"- {entry}" for entry in selected)
            if selected
            else "- （暂无前置历史轮次摘要）"
        )

        return (
            f"【ContextWatermarkGuard 水位压缩摘要 | seat={seat_id} | "
            f"watermark={self.token_watermark:,} tokens】\n"
            "当前会话累计输入已逼近 240K 安全水位线（规避 272K 双倍计费悬崖）。"
            "历史讨论已压缩为以下要点：\n"
            f"{body}\n\n"
            "【上下文检索指令 / On-Demand Read-Only Lookup Directive】\n"
            "请勿要求或尝试整仓文本全量灌入（do NOT dump the full repository）。"
            "如需核实具体源码细节，请严格使用按需只读文件检索工具（on-demand read-only file lookup，"
            "按具体路径和行范围定向读取相关文件）来验证草案中的技术假设。"
        )
