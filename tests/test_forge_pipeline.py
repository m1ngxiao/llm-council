"""Comprehensive unit and end-to-end integration tests for the 4-stage Forge pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from council import cli
from council.config import (
    CouncilConfig,
    DeepSeekRouteConfig,
    SeatConfig,
    resolve_seats,
)
from council.engine.pipeline import (
    ForgePipelineOrchestrator,
    apply_forge_to_workspace,
    audit_added_tests_for_fake_green,
    is_test_path,
    snapshot_protected_files,
    verify_and_revert_tampered_files,
)
from council.process_utils import run_managed_process
from council.providers import (
    AgyCliProvider,
    ClaudeBareCoderProvider,
    ClaudeCoderTurnResult,
    CodexCliProvider,
    ProviderError,
    SeatProvider,
    SmartDeepSeekRouter,
)
from council.providers.base import HeartbeatCallback
from council.schemas import (
    Ballot,
    FileContractSpec,
    ImplementationBlueprint,
    InitialProposal,
    PipelineStage,
    ProbeAuditResult,
    QAVerdict,
    QAVerdictType,
    RiskVerificationItem,
    SessionStatus,
    TokenUsage,
    Verdict,
    VerificationCaseSpec,
)
from council.server import build_forge_auxiliary_seats, create_app
from council.storage import CouncilStorage

VALID_RISK = "在高并发连接池耗尽或输入空字节时可能触发未捕获异常，必须在 Stage 4 编写边界对抗测试验证。"


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "calc.py").write_text(
        "def divide(a: float, b: float) -> float:\n    return a / b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from src.calc import divide\n\ndef test_basic():\n    assert divide(6, 2) == 3.0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _sample_blueprint(title: str = "Safe Division Blueprint v1") -> ImplementationBlueprint:
    return ImplementationBlueprint(
        blueprint_title=title,
        architecture_summary="Add explicit ZeroDivisionError guard with deterministic ValueError contract.",
        target_files=[
            FileContractSpec(
                path="src/calc.py",
                action="modify",
                purpose="Raise ValueError on zero divisor and handle float precision cleanly.",
                interface_signatures=["def divide(a: float, b: float) -> float"],
                step_by_step_instructions="Check `if b == 0: raise ValueError('divisor must not be zero')`.",
            )
        ],
        invariants=["Never silently return 0 or None on division by zero."],
        accepted_tradeoffs=["Single-threaded pure function without async wrapper."],
        verification_matrix=[
            VerificationCaseSpec(
                case_id="TC-01",
                target_risk_or_requirement="Zero divisor boundary",
                test_description="Call divide(10, 0) and verify ValueError.",
                expected_assertion="pytest.raises(ValueError)",
            )
        ],
        static_check_commands=[],
        test_commands=[],
    )


# ---------------------------------------------------------------------------
# 1. Presets, Max/XHigh Effort Overrides & CLI Argv Verification
# ---------------------------------------------------------------------------


def test_trinity_max_preset_and_effort_shorthand(tmp_path: Path) -> None:
    seats, bias = resolve_seats("trinity-max")
    assert [s.seat_id for s in seats] == ["carbon", "astra", "opus"]
    by_id = {s.seat_id: s for s in seats}

    assert by_id["carbon"].effort == "high"
    assert by_id["astra"].effort == "max"
    assert by_id["astra"].allow_unsafe_max_effort is True
    assert by_id["opus"].is_primary_editor is True
    assert bias.value == "long_horizon_cohesion"

    # Codex CLI preserves model_reasoning_effort="max" on Round 1 AND resume
    codex_prov = CodexCliProvider(by_id["astra"])
    assert codex_prov.idle_timeout_sec == 600.0
    assert codex_prov.timeout_sec == 3600.0
    r1_argv = codex_prov.build_argv("blind proposal", tmp_path)
    assert 'model_reasoning_effort="max"' in r1_argv
    assert r1_argv[r1_argv.index("--sandbox") + 1] == "read-only"

    r2_argv = codex_prov.build_argv("ballot", tmp_path, thread_id="th-99")
    assert "resume" in r2_argv
    assert 'model_reasoning_effort="max"' in r2_argv
    assert 'sandbox_mode="read-only"' in r2_argv

    # Stage 4 QA sandbox_mode="workspace-write"
    qa_argv = codex_prov.build_argv("qa run", tmp_path, sandbox_mode="workspace-write")
    assert qa_argv[qa_argv.index("--sandbox") + 1] == "workspace-write"

    # Custom seat shorthand: neon-xhigh and astra@max
    shorthand_seats, _ = resolve_seats(custom_seat_ids=["neon-xhigh", "astra@max"])
    assert shorthand_seats[0].seat_id == "neon"
    assert shorthand_seats[0].effort == "xhigh"
    assert shorthand_seats[1].seat_id == "astra"
    assert shorthand_seats[1].effort == "max"
    assert shorthand_seats[1].allow_unsafe_max_effort is True

    agy_neon = AgyCliProvider(shorthand_seats[0])
    neon_argv = agy_neon.build_argv("compile blueprint", tmp_path, mode="plan")
    assert neon_argv[neon_argv.index("--effort") + 1] == "xhigh"
    assert "--mode=plan" in neon_argv


# ---------------------------------------------------------------------------
# 2. Streaming Heartbeat Watchdog Timeout Tests
# ---------------------------------------------------------------------------


async def test_streaming_heartbeat_watchdog_extends_active_and_kills_silent() -> None:
    # Active script prints lines every 0.12s for ~0.6s total -> exceeds idle_timeout_sec=0.35s without dying!
    active_code = (
        "import time, sys\n"
        "for i in range(5):\n"
        "    print(f'hb-{i}', flush=True)\n"
        "    time.sleep(0.12)\n"
        "print('DONE', flush=True)\n"
    )
    res_active = await run_managed_process(
        [sys.executable, "-c", active_code],
        timeout_sec=5.0,
        idle_timeout_sec=0.38,
    )
    assert res_active.timed_out is False
    assert res_active.exit_code == 0
    assert "DONE" in res_active.stdout

    # Silent hung script produces nothing -> terminated by idle watchdog around ~0.25s!
    silent_code = "import time\ntime.sleep(10)\n"
    res_silent = await run_managed_process(
        [sys.executable, "-c", silent_code],
        timeout_sec=10.0,
        idle_timeout_sec=0.25,
    )
    assert res_silent.timed_out is True
    assert res_silent.elapsed_sec < 4.0


# ---------------------------------------------------------------------------
# 3. SmartDeepSeekRouter 4-Tier Failover & ClaudeBareCoderProvider Secret Safety
# ---------------------------------------------------------------------------


async def test_deepseek_router_failover_and_claude_bare_driver(tmp_path: Path) -> None:
    secret_relay = "sk-relay-ultra-sensitive-token-12345"
    secret_intra = "sk-intra-ultra-sensitive-token-67890"
    fake_env = {
        **dict(__import__("os").environ),
        "DEEPSEEK_RELAY_API_KEY": secret_relay,
        "DEEPSEEK_INTRANET_API_KEY": secret_intra,
    }

    routes = [
        DeepSeekRouteConfig(
            name="home-51-tunnel",
            anthropic_base_url="http://127.0.0.1:48800",
            openai_base_url="http://127.0.0.1:48800/v1",
            api_key_env="DEEPSEEK_RELAY_API_KEY",
            priority=1,
        ),
        DeepSeekRouteConfig(
            name="office-edn-wired",
            anthropic_base_url="http://10.59.44.9:4001",
            openai_base_url="http://10.59.44.9:4001/v1",
            api_key_env="DEEPSEEK_INTRANET_API_KEY",
            priority=2,
        ),
        DeepSeekRouteConfig(
            name="public-relay-fallback",
            anthropic_base_url="https://intranet.xiaomingwiki.cn",
            openai_base_url="https://intranet.xiaomingwiki.cn/v1",
            api_key_env="DEEPSEEK_RELAY_API_KEY",
            priority=3,
        ),
    ]

    # Simulate Route 1 unreachable (ConnectError), Route 2 returning HTTP 200
    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "127.0.0.1:48800" in url:
            raise httpx.ConnectError(f"tunnel closed (auth={secret_relay})")
        if "10.59.44.9:4001" in url:
            assert request.headers.get("Authorization") == f"Bearer {secret_intra}"
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        return httpx.Response(503)

    router = SmartDeepSeekRouter(
        routes,
        http_transport=httpx.MockTransport(_mock_handler),
        env=fake_env,
    )
    probed = await router.probe_all_routes()
    serialized_probe = json.dumps(probed, ensure_ascii=False)
    assert secret_relay not in serialized_probe
    assert secret_intra not in serialized_probe
    assert probed[0]["available"] is False
    assert probed[1]["available"] is True

    selected = await router.select_active_route()
    assert selected.route.name == "office-edn-wired"
    assert selected.secret_value == secret_intra

    # Verify live latency-first selection: if both Route 1 (priority=1, 220ms) and Route 2 (priority=2, 5ms)
    # are reachable, the much faster measured LAN route wins over static priority.
    async def _latency_handler(request: httpx.Request) -> httpx.Response:
        if "127.0.0.1:48800" in str(request.url):
            await __import__("asyncio").sleep(0.16)
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        if "10.59.44.9:4001" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        return httpx.Response(503)

    latency_router = SmartDeepSeekRouter(
        routes,
        http_transport=httpx.MockTransport(_latency_handler),
        env=fake_env,
    )
    fastest = await latency_router.select_active_route()
    assert fastest.route.name == "office-edn-wired"

    # Verify Mihomo Fake-IP (198.18.0.0/15) demotion: when away from office LAN, a SOCKS-hairpinned
    # intranet domain resolving to 198.18.x.x must NOT preempt home-51-tunnel (127.0.0.1:48800)
    # even if its GET /v1/models probe responds faster.
    fake_ip_routes = [
        DeepSeekRouteConfig(
            name="home-51-tunnel",
            anthropic_base_url="http://127.0.0.1:48800",
            openai_base_url="http://127.0.0.1:48800/v1",
            api_key_env="DEEPSEEK_RELAY_API_KEY",
            priority=1,
        ),
        DeepSeekRouteConfig(
            name="office-cin-wifi",
            anthropic_base_url="http://ssgw.hygon.cn:4001",
            openai_base_url="http://ssgw.hygon.cn:4001/v1",
            api_key_env="DEEPSEEK_INTRANET_API_KEY",
            priority=3,
        ),
    ]

    async def _fake_ip_handler(request: httpx.Request) -> httpx.Response:
        if "127.0.0.1:48800" in str(request.url):
            await __import__("asyncio").sleep(0.12)
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})
        return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}]})

    fake_ip_router = SmartDeepSeekRouter(
        fake_ip_routes,
        http_transport=httpx.MockTransport(_fake_ip_handler),
        env=fake_env,
        dns_resolver=lambda host: "198.18.0.88" if host == "ssgw.hygon.cn" else host,
    )
    home_sel = await fake_ip_router.select_active_route()
    assert home_sel.route.name == "home-51-tunnel"

    # Stub `claude` executable verifying --bare, --model, --effort, isolated env, and --resume
    stub_claude = tmp_path / "claude_stub.py"
    calls_log = tmp_path / "claude_calls.jsonl"
    stub_claude.write_text(
        f"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
rec = {{
    "argv": args,
    "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
    "has_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
    "has_auth_token": "ANTHROPIC_AUTH_TOKEN" in os.environ,
    "gateway_discovery": os.environ.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"),
}}
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")

prompt = args[-1]
if "TRIGGER_SECRET_ECHO_FAIL" in prompt:
    sys.stderr.write("Auth rejected for key " + os.environ.get("ANTHROPIC_API_KEY", "") + "\\n")
    sys.exit(1)

print(json.dumps({{"type": "system", "subtype": "init", "session_id": "claude-ds-sess-01"}}), flush=True)
print(json.dumps({{
    "type": "assistant",
    "session_id": "claude-ds-sess-01",
    "message": {{
        "content": [
            {{"type": "thinking", "thinking": "Checking divide by zero"}},
            {{"type": "tool_use", "name": "Edit", "input": {{"file_path": "src/calc.py"}}}},
            {{"type": "text", "text": "Implemented zero guard in src/calc.py"}}
        ]
    }}
}}), flush=True)
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "claude-ds-sess-01",
    "result": "Updated src/calc.py with ValueError check.",
    "usage": {{"input_tokens": 1400, "cache_read_input_tokens": 600, "output_tokens": 250}}
}}), flush=True)
""",
        encoding="utf-8",
    )

    worktree = tmp_path / "wt"
    worktree.mkdir()
    coder = ClaudeBareCoderProvider(
        coder_model="deepseek-pro",
        coder_effort="max",
        router=router,
        binary=[sys.executable, str(stub_claude)],
        env={**fake_env, "ANTHROPIC_AUTH_TOKEN": "conflicting-global-token"},
    )
    hbs: list[str] = []
    turn1 = await coder.run_coding_turn(
        "Implement blueprint",
        worktree,
        heartbeat=lambda _sid, msg: hbs.append(msg),
        use_remote_session=False,
    )
    assert turn1.route_name == "office-edn-wired"
    assert turn1.session_id == "claude-ds-sess-01"
    assert coder.remote_session_id is None  # use_remote_session=False on first check

    turn2 = await coder.run_coding_turn(
        "Implement blueprint with session save",
        worktree,
        use_remote_session=True,
    )
    assert coder.remote_session_id == "claude-ds-sess-01"
    assert turn2.usage.input_tokens == 2000
    assert turn2.usage.cached_tokens == 600

    # Hotfix turn 3 must attach --resume claude-ds-sess-01
    await coder.run_coding_turn("Hotfix QA failure", worktree, use_remote_session=True)

    logged = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert "--bare" in logged[0]["argv"]
    assert logged[0]["argv"][logged[0]["argv"].index("--model") + 1] == "deepseek-pro"
    assert logged[0]["argv"][logged[0]["argv"].index("--effort") + 1] == "max"
    assert logged[0]["base_url"] == "http://10.59.44.9:4001"
    assert logged[0]["has_api_key"] is True
    assert logged[0]["has_auth_token"] is False  # Stripped to prevent Claude auth conflict!
    assert "--resume" not in logged[1]["argv"]
    assert logged[2]["argv"][logged[2]["argv"].index("--resume") + 1] == "claude-ds-sess-01"
    assert any("Edit (src/calc.py)" in m for m in hbs)

    # Error messages must scrub any leaked secret string
    with pytest.raises(ProviderError) as exc_info:
        await coder.run_coding_turn("TRIGGER_SECRET_ECHO_FAIL", worktree)
    assert secret_intra not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 4. Stage 4 `src/` SHA-256 Immutability Lock & AST Anti-Fake-Green Tests
# ---------------------------------------------------------------------------


def test_qa_immutability_lock_and_anti_fake_green_ast(tmp_path: Path) -> None:
    wt = tmp_path / "worktree"
    (wt / "src").mkdir(parents=True)
    (wt / "tests").mkdir(parents=True)
    orig_src = "def divide(a, b):\n    return a / b\n"
    (wt / "src" / "calc.py").write_text(orig_src, encoding="utf-8")
    (wt / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    assert is_test_path("tests/test_calc.py") is True
    assert is_test_path("src/calc.py") is False
    assert is_test_path("pyproject.toml") is False

    snap = snapshot_protected_files(wt)
    assert "src/calc.py" in snap
    assert "pyproject.toml" in snap

    # Simulate QA legally adding a test file AND illegally modifying src/calc.py + creating src/hack.py
    (wt / "tests" / "test_edge.py").write_text(
        "def test_fake():\n    assert True\n\n"
        "def test_swallow():\n    try:\n        1 / 0\n    except Exception:\n        pass\n",
        encoding="utf-8",
    )
    (wt / "src" / "calc.py").write_text("def divide(a, b): return 0\n", encoding="utf-8")
    (wt / "src" / "hack.py").write_text("HACK = 1\n", encoding="utf-8")

    tampered = verify_and_revert_tampered_files(wt, snap)
    assert tampered == ["src/calc.py", "src/hack.py"]
    # Production file restored byte-for-byte, unauthorized file deleted, legitimate test file preserved!
    assert (wt / "src" / "calc.py").read_text(encoding="utf-8") == orig_src
    assert not (wt / "src" / "hack.py").exists()
    assert (wt / "tests" / "test_edge.py").exists()

    cheat_flags = audit_added_tests_for_fake_green(wt, ["tests/test_edge.py"])
    assert any("trivial_assert_true" in fl for fl in cheat_flags)
    assert any("swallowed_exception_pass" in fl for fl in cheat_flags)


# ---------------------------------------------------------------------------
# 5. End-to-End 4-Stage ForgePipelineOrchestrator, Tamper Auto-Kickback,
#    Design-Flaw Redesign, Pareto Pause/Resume, CLI & FastAPI Integration
# ---------------------------------------------------------------------------


class _ScriptedForgeSeatProvider(SeatProvider):
    """Deterministic provider for Stage 1 review seats, Stage 2 architect, and Stage 4 QA."""

    def __init__(
        self,
        seat: SeatConfig,
        *,
        pareto_mode: bool = False,
        qa_scenarios: list[str] | None = None,
    ) -> None:
        super().__init__(seat)
        self.pareto_mode = pareto_mode
        self.qa_scenarios = list(qa_scenarios or ["pass"])
        self.blueprint_calls = 0
        self.qa_calls = 0

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal:
        await self._emit_heartbeat(heartbeat, "盲写初始技术方案")
        u = TokenUsage(input_tokens=1000, cached_tokens=200, output_tokens=300)
        self._record_usage(u)
        return InitialProposal(
            seat_id=self.seat.seat_id,
            model_id=self.seat.model_id,
            content=f"### {self.seat.display_name}\n针对 `{question}` 增加除零异常校验契约。",
            unverified_blockers=[],
            elapsed_sec=0.02,
            usage=u,
        )

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]:
        u = TokenUsage(input_tokens=1200, cached_tokens=500, output_tokens=350)
        self._record_usage(u)
        return ("# 共识草案\n\n## 第 1 节\n在 `src/calc.py` 对 `b == 0` 抛出 `ValueError`。", u)

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        u = TokenUsage(input_tokens=900, cached_tokens=600, output_tokens=180)
        self._record_usage(u)
        if self.pareto_mode and self.seat.seat_id == "astra":
            return (
                Ballot(
                    verdict=Verdict.PARETO_DEADLOCK,
                    summary="硬伤已清零，但在返回 Result 对象与抛 ValueError 之间坚持 Result 路线。",
                    dispute_topic="exception-vs-result-monad",
                    alternative_design="返回 `DivisionResult(ok=False)` 值对象避免异常栈开销。",
                    re_evaluation_trigger="当每秒除零异常触发超 10,000 次时切换至值对象路线。",
                    residual_risk=VALID_RISK,
                    unverified_blockers=[],
                ),
                u,
            )
        return (
            Ballot(
                verdict=Verdict.APPROVE,
                summary="核实草案第 1 节接口契约清晰，无阻塞硬伤。",
                dispute_topic="exception-vs-result-monad" if self.pareto_mode else "",
                residual_risk=VALID_RISK,
                unverified_blockers=[],
            ),
            u,
        )

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        return (ProbeAuditResult(is_authentic=True, cheat_flags=[], audit_note="ok"), TokenUsage())

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        return ({"script_code": "", "command": "", "exit_code": 0, "stdout_text": "", "metrics": {}}, TokenUsage())

    async def compile_blueprint(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ImplementationBlueprint, TokenUsage]:
        self.blueprint_calls += 1
        u = TokenUsage(input_tokens=2000, cached_tokens=800, output_tokens=500)
        self._record_usage(u)
        return (_sample_blueprint(f"Safe Division Blueprint v{self.blueprint_calls}"), u)

    async def run_adversarial_qa(
        self,
        prompt: str,
        worktree_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
        *,
        use_remote_session: bool = False,
    ) -> tuple[QAVerdict, TokenUsage]:
        _ = use_remote_session
        idx = min(self.qa_calls, len(self.qa_scenarios) - 1)
        scenario = self.qa_scenarios[idx]
        self.qa_calls += 1
        u = TokenUsage(input_tokens=2500, cached_tokens=1000, output_tokens=450)
        self._record_usage(u)

        # Always write a real adversarial test in `tests/` inside worktree_dir!
        adv_test = worktree_dir / "tests" / "test_adversarial_zero.py"
        adv_test.parent.mkdir(parents=True, exist_ok=True)
        adv_test.write_text(
            "import pytest\nfrom src.calc import divide\n\n"
            "def test_divide_by_zero_raises_value_error():\n"
            "    with pytest.raises(ValueError):\n"
            "        divide(10, 0)\n",
            encoding="utf-8",
        )

        if scenario == "tamper_src_and_claim_pass":
            # Rogue QA tries to hot-patch src/calc.py itself and claim PASS!
            (worktree_dir / "src" / "calc.py").write_text("# TAMPERED BY QA\n", encoding="utf-8")
            return (
                QAVerdict(
                    verdict=QAVerdictType.PASS,
                    summary="QA fixed src/calc.py directly and tests pass.",
                    test_commands_run=["pytest -q"],
                    all_tests_passed=True,
                    test_output_excerpt="2 passed in 0.03s",
                    added_test_files=["tests/test_adversarial_zero.py"],
                    defect_details=[],
                    fix_instructions="",
                    risk_verifications=[
                        RiskVerificationItem(risk_summary="除零边界", verified=True, evidence="test_divide_by_zero")
                    ],
                ),
                u,
            )

        if scenario == "fail_bug":
            return (
                QAVerdict(
                    verdict=QAVerdictType.FAIL_IMPLEMENTATION_BUG,
                    summary="divide(10, 0) raised ZeroDivisionError instead of ValueError.",
                    test_commands_run=["pytest -q"],
                    all_tests_passed=False,
                    test_output_excerpt="FAILED tests/test_adversarial_zero.py - ZeroDivisionError",
                    added_test_files=["tests/test_adversarial_zero.py"],
                    defect_details=["src/calc.py:2 did not guard b == 0"],
                    fix_instructions="Raise ValueError('divisor must not be zero') when b == 0.",
                    risk_verifications=[
                        RiskVerificationItem(risk_summary="除零边界", verified=False, evidence="ZeroDivisionError")
                    ],
                ),
                u,
            )

        if scenario == "fail_design":
            return (
                QAVerdict(
                    verdict=QAVerdictType.FAIL_DESIGN_FLAW,
                    summary="Blueprint signature missing NaN policy.",
                    test_commands_run=["pytest -q"],
                    all_tests_passed=False,
                    test_output_excerpt="Design contract ambiguity on NaN divisor",
                    added_test_files=["tests/test_adversarial_zero.py"],
                    defect_details=["Blueprint v1 omitted NaN divisor contract"],
                    fix_instructions="Specify math.isnan check in Blueprint v2.",
                    risk_verifications=[],
                ),
                u,
            )

        return (
            QAVerdict(
                verdict=QAVerdictType.PASS,
                summary="All baseline and adversarial tests passed cleanly.",
                test_commands_run=["pytest -q"],
                all_tests_passed=True,
                test_output_excerpt="2 passed in 0.04s",
                added_test_files=["tests/test_adversarial_zero.py"],
                defect_details=[],
                fix_instructions="",
                risk_verifications=[
                    RiskVerificationItem(
                        risk_summary="除零边界与高并发异常",
                        verified=True,
                        evidence="tests/test_adversarial_zero.py::test_divide_by_zero_raises_value_error PASSED",
                    )
                ],
            ),
            u,
        )


class _ScriptedDeepSeekCoder:
    """Deterministic Stage 3 worktree coder simulating bugfix iterations."""

    def __init__(self, coder_model: str = "deepseek-flash") -> None:
        self.coder_model = coder_model
        self.coder_effort = "max"
        self.remote_session_id: str | None = None
        self.usage = TokenUsage()
        self.calls: list[dict[str, Any]] = []

    async def run_coding_turn(
        self,
        prompt: str,
        worktree_dir: Path,
        *,
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> ClaudeCoderTurnResult:
        _ = heartbeat
        call_num = len(self.calls) + 1
        self.calls.append({"prompt": prompt, "use_remote_session": use_remote_session})
        self.remote_session_id = "ds-session-xyz"

        # Write real valid Python implementation into the isolated worktree
        (worktree_dir / "src" / "calc.py").write_text(
            "def divide(a: float, b: float) -> float:\n"
            "    if b == 0:\n"
            "        raise ValueError('divisor must not be zero')\n"
            f"    # iteration {call_num}\n"
            "    return a / b\n",
            encoding="utf-8",
        )
        delta = TokenUsage(input_tokens=1600, cached_tokens=900 if use_remote_session else 0, output_tokens=220)
        self.usage = self.usage.add(delta)
        return ClaudeCoderTurnResult(
            summary_text=f"Completed coding pass #{call_num} in isolated worktree.",
            session_id=self.remote_session_id,
            route_name="home-51-tunnel",
            base_url="http://127.0.0.1:48800",
            usage=delta,
            elapsed_sec=0.05,
        )


async def test_forge_e2e_tamper_kickback_hotfix_and_apply(tmp_path: Path) -> None:
    repo = tmp_path / "target_repo"
    _init_git_repo(repo)
    wt_cache = tmp_path / "wt_cache"
    out_dir = tmp_path / "forge_out"
    storage = CouncilStorage(out_dir / "forge.db")

    seats, bias = resolve_seats("trinity-max")
    review_provs = [_ScriptedForgeSeatProvider(s) for s in seats]
    arch_seat, qa_seat = build_forge_auxiliary_seats(CouncilConfig())
    arch_prov = _ScriptedForgeSeatProvider(arch_seat)
    # Loop 1: QA tampers src/calc.py & claims PASS -> intercepted & kicked back!
    # Loop 2: QA verifies properly & returns PASS!
    qa_prov = _ScriptedForgeSeatProvider(qa_seat, qa_scenarios=["tamper_src_and_claim_pass", "pass"])
    coder_prov = _ScriptedDeepSeekCoder(coder_model="deepseek-flash")

    events: list[str] = []
    pipeline = ForgePipelineOrchestrator(
        review_providers=review_provs,
        architect_provider=arch_prov,
        coder_provider=coder_prov,
        qa_provider=qa_prov,
        storage=storage,
        event_callback=lambda ev: events.append(ev.event_type),
        worktree_root=wt_cache,
    )

    try:
        trace = await pipeline.run_pipeline(
            question="为 divide 函数补充除零 ValueError 防护",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            session_id="forge-e2e-01",
            out_dir=out_dir,
        )

        assert trace.status == SessionStatus.FORGE_COMPLETED
        assert trace.forge is not None
        assert trace.forge.current_stage == PipelineStage.COMPLETED
        assert len(trace.forge.blueprint_versions) == 1
        assert len(trace.forge.coding_iterations) == 2
        assert len(trace.forge.qa_iterations) == 2
        assert trace.forge.qa_iterations[0].src_tamper_detected is True
        assert trace.forge.qa_iterations[0].tampered_files_reverted == ["src/calc.py"]
        assert coder_prov.calls[0]["use_remote_session"] is False
        assert coder_prov.calls[1]["use_remote_session"] is True  # Hotfix reused --resume!
        assert "qa_tamper_reverted" in events
        assert "forge_completed" in events

        # Main workspace must STILL be untouched prior to `apply`!
        assert "ValueError" not in (repo / "src" / "calc.py").read_text(encoding="utf-8")
        assert not (repo / "tests" / "test_adversarial_zero.py").exists()

        # Verify exported artifacts (including Obsidian-ready FORGE_REPORT.md)
        assert (out_dir / "FORGE_REPORT.md").exists()
        assert (out_dir / "IMPLEMENTATION_BLUEPRINT.json").exists()
        assert (out_dir / "implementation.diff").exists()
        assert "tags:" in (out_dir / "FORGE_REPORT.md").read_text(encoding="utf-8")

        # Now apply verified changes + adversarial tests onto target workspace!
        apply_res = await apply_forge_to_workspace("forge-e2e-01", repo, storage, out_dir=out_dir)
        assert "src/calc.py" in apply_res["applied_files"]
        assert "tests/test_adversarial_zero.py" in apply_res["applied_files"]
        assert "ValueError" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
        assert (repo / "tests" / "test_adversarial_zero.py").exists()
    finally:
        storage.close()


async def test_forge_design_flaw_triggers_stage2_blueprint_redesign(tmp_path: Path) -> None:
    repo = tmp_path / "repo_redesign"
    _init_git_repo(repo)
    storage = CouncilStorage(tmp_path / "redesign.db")

    seats, bias = resolve_seats("trinity-max")
    review_provs = [_ScriptedForgeSeatProvider(s) for s in seats]
    arch_seat, qa_seat = build_forge_auxiliary_seats(CouncilConfig())
    arch_prov = _ScriptedForgeSeatProvider(arch_seat)
    qa_prov = _ScriptedForgeSeatProvider(qa_seat, qa_scenarios=["fail_design", "pass"])
    coder_prov = _ScriptedDeepSeekCoder()

    pipeline = ForgePipelineOrchestrator(
        review_providers=review_provs,
        architect_provider=arch_prov,
        coder_provider=coder_prov,
        qa_provider=qa_prov,
        storage=storage,
        worktree_root=tmp_path / "wt_redesign",
    )
    try:
        trace = await pipeline.run_pipeline(
            question="支持 NaN 与除零安全校验",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            session_id="forge-redesign-01",
            out_dir=tmp_path / "out_redesign",
        )
        assert trace.status == SessionStatus.FORGE_COMPLETED
        assert trace.forge is not None
        assert len(trace.forge.blueprint_versions) == 2
        assert trace.forge.blueprint_versions[1].blueprint_title.endswith("v2")
    finally:
        storage.close()


async def test_forge_pause_on_pareto_and_fastapi_apply_endpoint(tmp_path: Path) -> None:
    repo = tmp_path / "repo_pareto"
    _init_git_repo(repo)
    out_dir = tmp_path / "pareto_out"
    db_path = out_dir / "forge-pareto-01.db"
    storage = CouncilStorage(db_path)

    def _prov_factory(seat: SeatConfig, _cfg: CouncilConfig | None = None) -> SeatProvider:
        return _ScriptedForgeSeatProvider(seat, pareto_mode=True)

    def _coder_factory(model_name: str, _cfg: CouncilConfig) -> _ScriptedDeepSeekCoder:
        return _ScriptedDeepSeekCoder(coder_model=model_name)

    try:
        # 1. Run with pause_on_pareto=True -> pauses cleanly after Stage 1 PARETO_FORK!
        seats, bias = resolve_seats("trinity-max")
        arch_seat, qa_seat = build_forge_auxiliary_seats(CouncilConfig())
        p1 = ForgePipelineOrchestrator(
            review_providers=[_prov_factory(s) for s in seats],
            architect_provider=_prov_factory(arch_seat),
            coder_provider=_coder_factory("deepseek-pro", CouncilConfig()),
            qa_provider=_prov_factory(qa_seat),
            storage=storage,
            worktree_root=tmp_path / "wt_pareto",
        )
        paused_trace = await p1.run_pipeline(
            question="异常 vs 值对象路线抉择",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            pause_on_pareto=True,
            session_id="forge-pareto-01",
            out_dir=out_dir,
        )
        assert paused_trace.status == SessionStatus.PAUSED_PARETO_APPROVAL
        assert paused_trace.forge is not None
        assert paused_trace.forge.current_stage == PipelineStage.PAUSED_PARETO
        assert len(paused_trace.forge.coding_iterations) == 0

        # 2. Resume after approval -> skips Stage 1 and completes Stages 2 -> 3 -> 4!
        p2 = ForgePipelineOrchestrator(
            review_providers=[_prov_factory(s) for s in seats],
            architect_provider=_prov_factory(arch_seat),
            coder_provider=_coder_factory("deepseek-pro", CouncilConfig()),
            qa_provider=_prov_factory(qa_seat),
            storage=storage,
            worktree_root=tmp_path / "wt_pareto",
        )
        done_trace = await p2.run_pipeline(
            question="异常 vs 值对象路线抉择",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            pause_on_pareto=True,
            session_id="forge-pareto-01",
            out_dir=out_dir,
            resuming=True,
        )
        assert done_trace.status == SessionStatus.FORGE_COMPLETED
        assert done_trace.forge is not None
        assert done_trace.forge.coder_model == "deepseek-pro"

        # 3. Verify FastAPI POST /api/sessions/{id}/apply-forge & POST /api/sessions (mode="forge")
        app = create_app(
            workspace_dir=repo,
            storage=storage,
            provider_factory=_prov_factory,
            coder_factory=_coder_factory,
            out_dir=tmp_path / "api_out",
        )
        with TestClient(app) as client:
            apply_resp = client.post("/api/sessions/forge-pareto-01/apply-forge")
            assert apply_resp.status_code == 200
            assert "src/calc.py" in apply_resp.json()["applied_files"]

            create_resp = client.post(
                "/api/sessions",
                json={
                    "question": "API Forge 启动测试",
                    "workspace_dir": str(repo),
                    "mode": "forge",
                    "coder_model": "deepseek-pro",
                    "pause_on_pareto": False,
                },
            )
            assert create_resp.status_code == 200
            new_sid = create_resp.json()["session_id"]
            assert new_sid.startswith("forge-")

            stream_resp = client.get(f"/api/sessions/{new_sid}/stream")
            assert stream_resp.status_code == 200
            assert "event: forge_completed" in stream_resp.text
    finally:
        storage.close()


def test_cli_forge_and_apply_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "cli_repo"
    _init_git_repo(repo)
    out_dir = tmp_path / "cli_forge_out"

    async def _fake_headless_forge(**kwargs: Any):
        ws = kwargs["workspace_dir"]
        target_out = kwargs["out_dir"] or (ws / ".council" / "forge-cli-01")
        target_out.mkdir(parents=True, exist_ok=True)
        store = CouncilStorage(target_out / "forge-cli-01.db")
        try:
            seats, bias = resolve_seats("trinity-max")
            arch_seat, qa_seat = build_forge_auxiliary_seats(CouncilConfig())
            orch = ForgePipelineOrchestrator(
                review_providers=[_ScriptedForgeSeatProvider(s) for s in seats],
                architect_provider=_ScriptedForgeSeatProvider(arch_seat),
                coder_provider=_ScriptedDeepSeekCoder(coder_model=kwargs.get("coder_model") or "deepseek-flash"),
                qa_provider=_ScriptedForgeSeatProvider(qa_seat),
                storage=store,
                worktree_root=tmp_path / "cli_wt",
            )
            tr = await orch.run_pipeline(
                question=kwargs["question"],
                workspace_dir=ws,
                preset="trinity-max",
                pareto_bias=bias,
                session_id="forge-cli-01",
                out_dir=target_out,
            )
            return tr, target_out
        finally:
            store.close()

    monkeypatch.setattr(cli, "run_headless_forge", _fake_headless_forge)
    rc_forge = cli.main(
        [
            "forge",
            "CLI 四阶段闭环验证",
            "--coder-model",
            "deepseek-pro",
            "--workspace",
            str(repo),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc_forge == 0

    rc_apply = cli.main(
        [
            "apply",
            "forge-cli-01",
            "--workspace",
            str(repo),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc_apply == 0
    assert "ValueError" in (repo / "src" / "calc.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_three_gate_progressive_approval_and_blueprint_feedback(tmp_path: Path) -> None:
    repo = tmp_path / "three_gate_repo"
    _init_git_repo(repo)
    out_dir = tmp_path / "three_gate_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    storage = CouncilStorage(out_dir / "forge-3gate-01.db")

    try:
        seats, bias = resolve_seats("trinity-max")
        arch_seat, qa_seat = build_forge_auxiliary_seats(CouncilConfig())

        def _make_orch() -> ForgePipelineOrchestrator:
            return ForgePipelineOrchestrator(
                review_providers=[_ScriptedForgeSeatProvider(s) for s in seats],
                architect_provider=_ScriptedForgeSeatProvider(arch_seat),
                coder_provider=_ScriptedDeepSeekCoder(),
                qa_provider=_ScriptedForgeSeatProvider(qa_seat),
                storage=storage,
                worktree_root=tmp_path / "three_gate_wt",
            )

        # Gate 1: Pause right after Stage 1 blind council
        t1 = await _make_orch().run_pipeline(
            question="三道门禁逐级审批测试",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            pause_after_stage1=True,
            pause_after_blueprint=True,
            session_id="forge-3gate-01",
            out_dir=out_dir,
        )
        assert t1.status == SessionStatus.PAUSED_STAGE1_APPROVAL
        assert t1.forge is not None
        assert t1.forge.current_stage == PipelineStage.PAUSED_STAGE1
        assert len(t1.forge.blueprint_versions) == 0
        assert len(t1.forge.coding_iterations) == 0
        assert (out_dir / "FINAL_CONSENSUS.md").exists()

        # Gate 2: Resume -> inherits pause_after_blueprint=True -> compiles blueprint v1 and pauses
        t2 = await _make_orch().run_pipeline(
            question="三道门禁逐级审批测试",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            session_id="forge-3gate-01",
            out_dir=out_dir,
            resuming=True,
        )
        assert t2.status == SessionStatus.PAUSED_BLUEPRINT_APPROVAL
        assert t2.forge is not None
        assert t2.forge.current_stage == PipelineStage.PAUSED_BLUEPRINT
        assert len(t2.forge.blueprint_versions) == 1
        assert len(t2.forge.coding_iterations) == 0
        assert (out_dir / "IMPLEMENTATION_BLUEPRINT.json").exists()

        # Gate 2b: User requests blueprint revision and inspects v2 before coding
        t2b = await _make_orch().run_pipeline(
            question="三道门禁逐级审批测试",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            pause_after_blueprint=True,
            blueprint_feedback="补充除零异常消息前缀约定",
            session_id="forge-3gate-01",
            out_dir=out_dir,
            resuming=True,
        )
        assert t2b.status == SessionStatus.PAUSED_BLUEPRINT_APPROVAL
        assert t2b.forge is not None
        assert len(t2b.forge.blueprint_versions) == 2
        assert len(t2b.forge.coding_iterations) == 0

        # Gate 3: User approves v2 blueprint -> runs Stage 3 <-> Stage 4 to FORGE_COMPLETED
        t3 = await _make_orch().run_pipeline(
            question="三道门禁逐级审批测试",
            workspace_dir=repo,
            preset="trinity-max",
            pareto_bias=bias,
            session_id="forge-3gate-01",
            out_dir=out_dir,
            resuming=True,
        )
        assert t3.status == SessionStatus.FORGE_COMPLETED
        assert t3.forge is not None
        assert t3.forge.current_stage == PipelineStage.COMPLETED
        assert len(t3.forge.blueprint_versions) == 2
        assert len(t3.forge.coding_iterations) >= 1
        assert (out_dir / "implementation.diff").exists()
    finally:
        storage.close()


def test_skill_install_and_attachment_extractor(tmp_path: Path) -> None:
    import subprocess
    import sys
    import zipfile

    skill_repo = tmp_path / "skill_target"
    skill_repo.mkdir()
    skill_md = cli.install_skill_command(skill_repo)
    extractor = skill_md.parent / "scripts" / "extract_attachments.py"
    assert skill_md.exists()
    assert extractor.exists()

    # Create a synthetic .pptx with slide text, table, speaker note, and embedded PNG
    sample_pptx = tmp_path / "架构设计方案.pptx"
    with zipfile.ZipFile(sample_pptx, "w") as zf:
        zf.writestr(
            "ppt/slides/slide1.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                   xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <p:cSld><p:spTree>
                <p:sp><p:txBody><a:p><a:r><a:t>核心网关高可用设计</a:t></a:r></a:p></p:txBody></p:sp>
                <a:tbl>
                  <a:tr><a:tc><a:txBody><a:p><a:r><a:t>模块</a:t></a:r></a:p></a:txBody></a:tc>
                        <a:tc><a:txBody><a:p><a:r><a:t>QPS目标</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
                  <a:tr><a:tc><a:txBody><a:p><a:r><a:t>AuthGateway</a:t></a:r></a:p></a:txBody></a:tc>
                        <a:tc><a:txBody><a:p><a:r><a:t>50000</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
                </a:tbl>
              </p:spTree></p:cSld>
            </p:sld>""",
        )
        zf.writestr(
            "ppt/notesSlides/notesSlide1.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
            <p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                     xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>重点核查双活切换延迟</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>
            </p:notes>""",
        )
        zf.writestr("ppt/media/image1.png", b"\x89PNG\r\n\x1a\nfake")

    sample_zip = tmp_path / "sdk_bundle.zip"
    with zipfile.ZipFile(sample_zip, "w") as zf:
        zf.writestr("sdk/client.py", "def connect(): return True\n")

    inputs_dir = tmp_path / ".council" / "inputs"
    res = subprocess.run(
        [sys.executable, str(extractor), "--out-dir", str(inputs_dir), str(sample_pptx), str(sample_zip)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[VISUAL_INSPECT_NEEDED]" in res.stdout
    pptx_md = (inputs_dir / "架构设计方案_pptx.md").read_text(encoding="utf-8")
    assert "核心网关高可用设计" in pptx_md
    assert "AuthGateway" in pptx_md
    assert "重点核查双活切换延迟" in pptx_md
    assert (inputs_dir / "架构设计方案_media" / "image1.png").exists()
    assert (inputs_dir / "sdk_bundle_unzipped" / "sdk" / "client.py").exists()
    assert (inputs_dir / "ATTACHMENTS_INDEX.md").exists()

    # Verify Zip-Slip path traversal is rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped.txt", "boom")
    bad = subprocess.run(
        [sys.executable, str(extractor), "--out-dir", str(inputs_dir), str(evil_zip)],
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0
    assert not (tmp_path / "escaped.txt").exists()
