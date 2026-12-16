"""Automated tests for FastAPI War Room server, SSE streaming, secret redaction, and CLI commands."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from council import cli
from council.config import CouncilConfig, HttpProviderConfig, SeatConfig, save_config
from council.process_utils import ProcessResult
from council.providers.base import HeartbeatCallback, SeatProvider
from council.schemas import (
    Ballot,
    InitialProposal,
    OutcomeType,
    ProbeAuditResult,
    ProbeRequest,
    SessionStatus,
    SessionTrace,
    TokenUsage,
    Verdict,
)
from council.server import create_app, parse_agy_models_stdout
from council.storage import CouncilStorage

_STATIC_PAYLOAD_RE = re.compile(
    r'<script\b[^>]*\bid=["\']council-static-payload["\'][^>]*>(.*?)</script>',
    flags=re.IGNORECASE | re.DOTALL,
)


def _extract_embedded_war_room_payload(html_text: str) -> dict[str, Any]:
    """Extract and JSON-parse the embedded `#council-static-payload` script tag."""
    match = _STATIC_PAYLOAD_RE.search(html_text)
    assert match is not None, "Missing <script id='council-static-payload'> tag in war_room.html"
    raw_json = match.group(1).strip()
    assert raw_json, "Static war_room.html payload is empty"
    # Verify no unescaped closing script tag escaped out of the JSON payload.
    assert "</script>" not in raw_json.lower()
    return json.loads(raw_json)


def _parse_sse_stream(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse standard text/event-stream blocks into (event_name, parsed_json) pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


class _ScriptedServerProvider(SeatProvider):
    """Deterministic mock provider exercising guard intercept, probe, draft diffs, and PARETO_FORK."""

    def __init__(self, seat: SeatConfig, *, mode: str = "pareto") -> None:
        super().__init__(seat)
        self.mode = mode
        self.remote_session_id = f"mock-sess-{seat.seat_id}"
        self._draft_idx = 0

    async def generate_proposal(
        self,
        question: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> InitialProposal:
        await self._emit_heartbeat(heartbeat, f"正在只读检查 {workspace_dir.name} 并撰写初稿")
        usage = TokenUsage(input_tokens=1200, cached_tokens=0, output_tokens=300)
        self._record_usage(usage)
        # Intentionally include a `</script>` literal in proposal content to verify safe HTML escaping!
        return InitialProposal(
            seat_id=self.seat.seat_id,
            model_id=self.seat.model_id,
            content=(
                f"## {self.seat.display_name} 盲写初稿\n\n"
                f"命题：{question}\n"
                "安全边界示例：`</script><script>window.__xss_test__=1</script>`\n"
            ),
            unverified_blockers=["需核实并发吞吐基线"],
            elapsed_sec=0.05,
            usage=usage,
        )

    async def synthesize_draft(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[str, TokenUsage]:
        self._draft_idx += 1
        await self._emit_heartbeat(heartbeat, f"正在统稿生成 draft_v{self._draft_idx}")
        usage = TokenUsage(input_tokens=1800, cached_tokens=900, output_tokens=400)
        self._record_usage(usage)
        if self._draft_idx == 1:
            content = (
                "# 草案 v1\n\n"
                "## 第 1 节：核心架构\n"
                "- 初始方案采用单库 SQLite。\n"
                "- 待实测并发吞吐并补齐锁安全参数。\n"
            )
        else:
            content = (
                f"# 草案 v{self._draft_idx}\n\n"
                "## 第 1 节：核心架构（已融合 PROBE-01 实测）\n"
                "- 强制开启 PRAGMA journal_mode=WAL 与 busy_timeout=5000。\n"
                "- 收盘执行 PRAGMA wal_checkpoint(TRUNCATE) 与原子替换归档。\n"
                "- 静态导出需安全转义 `</script>` 字符串。\n"
            )
        return content, usage

    async def submit_ballot(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[Ballot, TokenUsage]:
        await self._emit_heartbeat(heartbeat, "正在盲审最新草案并生成四态选票")
        usage = TokenUsage(input_tokens=1500, cached_tokens=1100, output_tokens=220)
        self._record_usage(usage)

        round_match = re.search(r"Round\s+(\d+)", prompt)
        round_num = int(round_match.group(1)) if round_match else 2
        is_reaudit = "SycophancyGuard 红牌拦截" in prompt
        sid = self.seat.seat_id

        if is_reaudit and sid == "neon":
            return (
                Ballot(
                    verdict=Verdict.APPROVE,
                    summary="重审确认 draft_v1 主干完整，等待探针验证并发锁表现后定稿。",
                    residual_risk="在 16 线程高频写入且未开启 WAL 时可能出现超过 50ms 的锁等待与 SQLITE_BUSY 错误。",
                    unverified_blockers=[],
                ),
                usage,
            )

        if round_num == 2:
            if sid == "neon":
                # Trigger SycophancyGuard Rule 1 + Rule 3 -> forces guard_intercepted SSE event!
                return (
                    Ballot(
                        verdict=Verdict.APPROVE,
                        summary="完全同意且无懈可击，没有任何问题。",
                        residual_risk="无风险。",
                        unverified_blockers=[],
                    ),
                    usage,
                )
            if sid == "sol":
                return (
                    Ballot(
                        verdict=Verdict.BLOCK_DEFECT,
                        summary="draft_v1 缺少并发写入探针实测与 WAL 截断条款。",
                        dispute_topic="wal-concurrency",
                        defect_claims=["缺少多线程 WAL 实测回执与 busy_timeout 配置"],
                        proposed_patch="开启 PRAGMA journal_mode=WAL、busy_timeout=5000 并运行隔离探针核验吞吐。",
                        needs_empirical_probe=True,
                        probe_request=ProbeRequest(
                            title="WAL 并发写入实测探针",
                            hypothesis="开启 WAL 后并发写入零错误且吞吐满足需求。",
                            target_files=["src/council/storage.py"],
                            verification_plan="运行 4 线程 SQLite WAL 写入基准脚本并采集 ops/sec。",
                            metrics_to_collect=["sqlite_wal_ops_per_sec", "error_rate"],
                        ),
                        unverified_blockers=[],
                    ),
                    usage,
                )
            return (
                Ballot(
                    verdict=Verdict.APPROVE,
                    summary="draft_v1 方向清晰，待 PROBE-01 补齐数据后即可进一步修订。",
                    residual_risk="当单盘 IOPS 低于 500 且持续高并发写入时，WAL checkpoint 截断可能带来短暂写毛刺。",
                    unverified_blockers=[],
                ),
                usage,
            )

        # Round 3+
        if self.mode == "unanimous":
            return (
                Ballot(
                    verdict=Verdict.APPROVE,
                    summary="已核实 PROBE-01 实测数据与 draft_v2 修订条款，所有阻断硬伤已消除。",
                    stance_shift_proof="依据 PROBE-01 实测零错误率回执与 draft_v2 第 1 节补齐的 WAL 约束改投 APPROVE。",
                    residual_risk="在跨网络文件系统 NFSv3 挂载盘直接运行 WAL 仍存在文件锁不兼容与性能退化风险。",
                    unverified_blockers=[],
                ),
                usage,
            )

        # Default mode == "pareto": Round 3 & Round 4 produce zero-defect, zero-probe PARETO_DEADLOCK -> PARETO_FORK!
        if sid == "sol":
            return (
                Ballot(
                    verdict=Verdict.PARETO_DEADLOCK,
                    summary="认可 PROBE-01 事实与 draft_v2 零硬伤，但在高吞吐权重下坚持 Branch B 微批提交路线。",
                    dispute_topic="direct-write-vs-batch-writer",
                    needs_empirical_probe=False,
                    alternative_design="### Branch B 规格\n采用有界内存环形队列 + 5ms 微批事务写入器提升峰值写入吞吐。",
                    re_evaluation_trigger="当持续写入吞吐超过 5,000 ops/sec 或 P99 延迟高于 15ms 时切至 Branch B。",
                    residual_risk="引入后台微批线程在极端 SIGKILL 强杀场景下存在最多 5ms 的内存尾日志丢失窗口。",
                    stance_shift_proof="依据 PROBE-01 与 draft_v2 第 1 节确认硬伤清零，转入目标权重权衡。",
                    unverified_blockers=[],
                ),
                usage,
            )

        return (
            Ballot(
                verdict=Verdict.APPROVE,
                summary="支持 Branch A 单库直写主干，保持零后台线程复杂度与极简可维护性。",
                dispute_topic="direct-write-vs-batch-writer",
                residual_risk="当持续并发写入吞吐超过 5,000 ops/sec 时，单连接同步直写可能出现 P99 延迟抬升。",
                unverified_blockers=[],
            ),
            usage,
        )

    async def run_probe_coder(
        self,
        prompt: str,
        sandbox_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[dict[str, Any], TokenUsage]:
        await self._emit_heartbeat(heartbeat, "在隔离沙箱执行 WAL 写入探针")
        usage = TokenUsage(input_tokens=800, cached_tokens=200, output_tokens=200)
        self._record_usage(usage)
        return (
            {
                "script_code": "import sqlite3\nprint('sqlite_wal_ops_per_sec=4321.5')\n",
                "command": "python bench_wal.py",
                "exit_code": 0,
                "stdout_text": "sqlite_wal_ops_per_sec=4321.5\nerror_rate=0.0\n",
                "metrics": {"sqlite_wal_ops_per_sec": 4321.5, "error_rate": 0.0},
                "empirical_verdict": "CONFIRMED",
            },
            usage,
        )

    async def audit_probe(
        self,
        prompt: str,
        workspace_dir: Path,
        heartbeat: HeartbeatCallback | None = None,
    ) -> tuple[ProbeAuditResult, TokenUsage]:
        await self._emit_heartbeat(heartbeat, "审计探针源码防作弊")
        usage = TokenUsage(input_tokens=600, cached_tokens=200, output_tokens=100)
        self._record_usage(usage)
        return (
            ProbeAuditResult(
                is_authentic=True,
                cheat_flags=[],
                audit_note="探针源码未发现硬编码或吞异常作弊，实测回执有效。",
            ),
            usage,
        )


# =============================================================================
# FastAPI Server Tests
# =============================================================================


class TestFastApiServer:
    def test_root_serves_war_room_html_in_live_mode(self, tmp_path: Path) -> None:
        storage = CouncilStorage(tmp_path / "council.db")
        try:
            app = create_app(
                workspace_dir=tmp_path,
                storage=storage,
                config_path=tmp_path / "providers.toml",
            )
            with TestClient(app) as client:
                resp = client.get("/")
                assert resp.status_code == 200
                assert "text/html" in resp.headers["content-type"]
                assert 'id="council-static-payload"' in resp.text
                defaults_line = next(
                    line for line in resp.text.splitlines() if line.strip().startswith("var defaults = ")
                )
                defaults = json.loads(defaults_line.split(" = ", 1)[1].removesuffix(";"))
                config = client.get("/api/config").json()
                assert defaults["seats"] == config["default_seats"] == config["seat_catalog"]
                assert defaults["presets"] == config["presets"]
                assert defaults["seats"]["astra"]["model_id"] == "gpt-6.3-astra"
                # Live API mode must ship with an empty static payload tag.
                match = _STATIC_PAYLOAD_RE.search(resp.text)
                assert match is not None
                assert match.group(1).strip() == ""
        finally:
            storage.close()

    def test_war_room_inline_script_has_no_html_double_escape_tokens(self) -> None:
        """Guard against HTML5 §13.2.5.27 Script data double escaped state swallowing </script>."""
        from council.server import load_war_room_html

        html = load_war_room_html()
        # Extract the main executable inline <script>...</script> body.
        parts = re.findall(r"<script(?![^>]*\btype=[\"']application/json[\"'])[^>]*>(.*?)</script>", html, re.S | re.I)
        assert len(parts) == 1, "Expected exactly one executable inline <script> block in war_room.html"
        js_body = parts[0]
        assert "<!--" not in js_body, "Literal '<!--' inside <script> triggers HTML5 script escaped state!"
        assert "-->" not in js_body, "Literal '-->' inside <script> can interfere with HTML5 script tokenization!"
        assert not re.search(r"<\s*/?\s*script", js_body, re.I), (
            "Literal '<script' or '</script' inside <script> triggers HTML5 double-escape or premature close!"
        )

    def test_config_get_put_secret_redaction_and_rejection(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret_value = "sk-super-secret-xyz999"
        monkeypatch.setenv("TEST_RELAY_SECRET", secret_value)
        config_path = tmp_path / "providers.toml"
        storage = CouncilStorage(tmp_path / "council.db")

        try:
            app = create_app(
                workspace_dir=tmp_path,
                storage=storage,
                config_path=config_path,
            )
            with TestClient(app) as client:
                # 1. PUT config with valid api_key_env AND stray raw secret fields -> stripped, never persisted/echoed.
                put_payload = {
                    "default_preset": "deep-systems",
                    "api_key": secret_value,
                    "custom_seats": [{
                        "seat_id": "astra", "display_name": "Local Astra",
                        "model_id": "private-test-model", "channel": "codex",
                    }],
                    "providers": [
                        {
                            "name": "corp-relay",
                            "base_url": "https://relay.internal.example/v1",
                            "api_key_env": "TEST_RELAY_SECRET",
                            "api_key": secret_value,
                            "secret": secret_value,
                            "token": secret_value,
                            "wire_api": "responses",
                            "models": ["gpt-6.2-sol", "gpt-6.3-astra"],
                            "timeout_sec": 90,
                        }
                    ],
                }
                put_resp = client.put("/api/config", json=put_payload)
                assert put_resp.status_code == 200
                assert secret_value not in put_resp.text

                # 2. Verify saved TOML file on disk never stores raw api_key or secret value.
                saved_toml = config_path.read_text(encoding="utf-8")
                assert secret_value not in saved_toml
                assert 'api_key_env = "TEST_RELAY_SECRET"' in saved_toml
                assert "api_key =" not in saved_toml

                # 3. Verify GET /api/config returns api_key_present=True and ZERO plaintext secret.
                get_resp = client.get("/api/config")
                assert get_resp.status_code == 200
                assert secret_value not in get_resp.text
                data = get_resp.json()
                assert data["default_preset"] == "deep-systems"
                assert data["seat_catalog"]["astra"]["model_id"] == "private-test-model"
                assert data["default_seats"]["astra"]["model_id"] == "gpt-6.3-astra"
                assert data["seat_catalog"]["corp-relay:gpt-6.3-astra"]["channel"] == "http"
                assert "private-test-model" not in client.get("/").text
                assert len(data["providers"]) == 1
                prov = data["providers"][0]
                assert prov["api_key_env"] == "TEST_RELAY_SECRET"
                assert prov["api_key_present"] is True
                assert "api_key" not in prov

                # 4. Attempting to put a plaintext secret directly into api_key_env -> 422 with ZERO echo.
                bad_resp = client.put(
                    "/api/config",
                    json={
                        "default_preset": "daily-core",
                        "providers": [
                            {
                                "name": "bad-relay",
                                "base_url": "https://relay.internal.example/v1",
                                "api_key_env": secret_value,
                                "wire_api": "responses",
                                "models": ["gpt-6.2-sol"],
                            }
                        ],
                    },
                )
                assert bad_resp.status_code == 422
                assert secret_value not in bad_resp.text
        finally:
            storage.close()

    def test_sessions_sse_stream_draft_diffs_adopt_branch_and_static_html(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret_value = "sk-super-secret-xyz999"
        monkeypatch.setenv("TEST_RELAY_SECRET", secret_value)

        workspace = tmp_path / "repo"
        workspace.mkdir()
        (workspace / "app.py").write_text("print('hello')\n", encoding="utf-8")

        storage = CouncilStorage(tmp_path / "council.db")
        out_root = tmp_path / "exports"

        def fake_factory(seat: SeatConfig, _cfg: CouncilConfig) -> SeatProvider:
            return _ScriptedServerProvider(seat, mode="pareto")

        try:
            app = create_app(
                workspace_dir=workspace,
                storage=storage,
                config_path=tmp_path / "providers.toml",
                provider_factory=fake_factory,
                out_dir=out_root,
            )
            with TestClient(app) as client:
                # Create a PARETO_FORK session with an intentional `</script>` tag in the question!
                create_resp = client.post(
                    "/api/sessions",
                    json={
                        "question": "存储选型方案与 </script> 安全转义校验",
                        "workspace_dir": str(workspace),
                        "preset": "daily-core",
                        "max_rounds": 6,
                    },
                )
                assert create_resp.status_code == 200
                created = create_resp.json()
                session_id = created["session_id"]
                assert created["status"] == SessionStatus.RUNNING.value

                # Consume full SSE stream until terminal event closes the connection cleanly.
                with client.stream("GET", f"/api/sessions/{session_id}/stream") as stream_resp:
                    assert stream_resp.status_code == 200
                    assert "text/event-stream" in stream_resp.headers["content-type"]
                    raw_sse = "".join(stream_resp.iter_text())

                parsed_events = _parse_sse_stream(raw_sse)
                event_types = [ev_name for ev_name, _ in parsed_events]

                for expected in (
                    "round_started",
                    "seat_heartbeat",
                    "guard_intercepted",
                    "ballot_submitted",
                    "probe_started",
                    "probe_audited",
                    "draft_updated",
                    "session_completed",
                ):
                    assert expected in event_types, f"Missing SSE event {expected!r} in {event_types}"
                assert event_types[-1] == "session_completed"

                # GET /api/sessions lists the session
                list_resp = client.get("/api/sessions")
                assert list_resp.status_code == 200
                sessions = list_resp.json()
                assert any(s["session_id"] == session_id for s in sessions)

                # GET /api/sessions/{id} returns full SessionTrace with precomputed draft_diffs
                detail_resp = client.get(f"/api/sessions/{session_id}")
                assert detail_resp.status_code == 200
                trace_json = detail_resp.json()
                assert trace_json["status"] == SessionStatus.CONVERGED_PARETO_FORK.value
                assert trace_json["outcome_type"] == OutcomeType.PARETO_FORK.value
                assert trace_json["active_branch"] == "branch_a"
                assert len(trace_json["draft_versions"]) >= 2
                assert len(trace_json["draft_diffs"]) == len(trace_json["draft_versions"]) - 1
                assert len(trace_json["draft_diffs"][0]["hunks"]) > 0
                assert len(trace_json["guard_events"]) >= 1
                assert len(trace_json["probes"]) == 1

                # Missing session returns 404
                assert client.get("/api/sessions/does-not-exist").status_code == 404

                # Check initial exported artifacts on disk
                session_out = out_root / session_id
                md_path = session_out / "FINAL_CONSENSUS.md"
                json_path = session_out / "council_trace.json"
                html_path = session_out / "war_room.html"
                assert md_path.exists() and json_path.exists() and html_path.exists()

                md_before = md_path.read_text(encoding="utf-8")
                assert "| 当前采纳分支 | `branch_a` |" in md_before

                # Validate exported static war_room.html: valid JSON payload, safe </script>, zero secret leak
                html_before = html_path.read_text(encoding="utf-8")
                assert secret_value not in html_before
                assert secret_value not in json_path.read_text(encoding="utf-8")
                assert secret_value not in md_before
                assert "<\\/script>" in html_before
                embedded_before = _extract_embedded_war_room_payload(html_before)
                assert embedded_before["session_id"] == session_id
                assert embedded_before["active_branch"] == "branch_a"
                assert "</script>" in embedded_before["question"]

                # POST /api/sessions/{id}/adopt-branch -> switch branch_a -> branch_b
                adopt_resp = client.post(
                    f"/api/sessions/{session_id}/adopt-branch",
                    json={"branch": "branch_b"},
                )
                assert adopt_resp.status_code == 200
                adopted_json = adopt_resp.json()
                assert adopted_json["active_branch"] == "branch_b"
                assert adopted_json["outcome"]["active_branch"] == "branch_b"

                # Verify all 3 artifacts on disk were rewritten with branch_b!
                md_after = md_path.read_text(encoding="utf-8")
                trace_after = json.loads(json_path.read_text(encoding="utf-8"))
                html_after = html_path.read_text(encoding="utf-8")
                embedded_after = _extract_embedded_war_room_payload(html_after)

                assert md_after != md_before
                assert "| 当前采纳分支 | `branch_b` |" in md_after
                assert "当前主导出采纳路线：`branch_b`" in md_after
                assert trace_after["active_branch"] == "branch_b"
                assert embedded_after["active_branch"] == "branch_b"
                assert secret_value not in html_after
        finally:
            storage.close()

    def test_adopt_branch_rejects_non_pareto_session(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        storage = CouncilStorage(tmp_path / "council.db")

        def unanimous_factory(seat: SeatConfig) -> SeatProvider:
            return _ScriptedServerProvider(seat, mode="unanimous")

        try:
            app = create_app(
                workspace_dir=workspace,
                storage=storage,
                config_path=tmp_path / "providers.toml",
                provider_factory=unanimous_factory,
                out_dir=tmp_path / "exports",
            )
            with TestClient(app) as client:
                res = client.post(
                    "/api/sessions",
                    json={"question": "全票通过测试命题", "preset": "daily-core"},
                )
                sid = res.json()["session_id"]
                with client.stream("GET", f"/api/sessions/{sid}/stream") as stream_resp:
                    _ = "".join(stream_resp.iter_text())

                bad_adopt = client.post(
                    f"/api/sessions/{sid}/adopt-branch",
                    json={"branch": "branch_b"},
                )
                assert bad_adopt.status_code == 400
                assert (
                    client.post(
                        "/api/sessions/missing-id/adopt-branch",
                        json={"branch": "branch_a"},
                    ).status_code
                    == 404
                )
        finally:
            storage.close()

    def test_doctor_endpoint_handles_windows_agy_rc1_and_redacts_secrets(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret_value = "sk-super-secret-xyz999"
        monkeypatch.setenv("TEST_RELAY_SECRET", secret_value)

        config_path = tmp_path / "providers.toml"
        for ds_env in ("DEEPSEEK_RELAY_API_KEY", "DEEPSEEK_INTRANET_API_KEY", "DEEPSEEK_API_KEY"):
            monkeypatch.delenv(ds_env, raising=False)
        save_config(
            CouncilConfig(
                default_preset="daily-core",
                providers=[
                    HttpProviderConfig(
                        name="relay-test",
                        base_url="https://relay.example.test/v1",
                        api_key_env="TEST_RELAY_SECRET",
                        wire_api="responses",
                        models=["custom-gpt-6.2"],
                    )
                ],
            ),
            config_path,
        )

        # Simulate Windows agy 1.5.22 where `agy models` prints tab-separated models to stdout
        # and progress to stderr while exiting with rc=1!
        async def fake_process_runner(argv: list[str], **_kwargs: Any) -> ProcessResult:
            exe = Path(argv[0]).name.lower()
            if "agy" in exe and "--version" in argv:
                return ProcessResult(0, "1.5.22\n", "", False, 0.02)
            if "agy" in exe and "models" in argv:
                return ProcessResult(
                    exit_code=1,
                    stdout=(
                        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
                        "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
                        "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
                        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
                    ),
                    stderr="Fetching models...\n",
                    timed_out=False,
                    elapsed_sec=0.05,
                )
            if "codex" in exe and "--version" in argv:
                return ProcessResult(0, "codex-cli 0.171.0\n", "", False, 0.02)
            return ProcessResult(1, "", "unknown command", False, 0.01)

        def fake_which(name: str) -> str | None:
            return f"C:\\Tools\\{name}.exe"

        def mock_http_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("authorization") == f"Bearer {secret_value}"
            return httpx.Response(200, json={"data": [{"id": "custom-gpt-6.2"}]})

        storage = CouncilStorage(tmp_path / "council.db")
        try:
            app = create_app(
                workspace_dir=tmp_path,
                storage=storage,
                config_path=config_path,
                process_runner=fake_process_runner,
                which_fn=fake_which,
                http_transport=httpx.MockTransport(mock_http_handler),
            )
            with TestClient(app) as client:
                resp = client.get("/api/doctor")
                assert resp.status_code == 200
                assert secret_value not in resp.text
                body = resp.json()

                assert body["agy"]["available"] is True
                assert body["agy"]["models_exit_code"] == 1
                assert set(body["agy"]["canonical_models"]) == {
                    "gemini-4-neon",
                    "gemini-4-carbon",
                    "claude-opus-5.5",
                }
                assert body["codex"]["available"] is True
                assert body["codex"]["version"] == "codex-cli 0.171.0"
                assert body["http_providers"][0]["ok"] is True
                assert body["http_providers"][0]["api_key_present"] is True

                seat_ids = {s["seat_id"] for s in body["available_seats"]}
                assert {"neon", "carbon", "opus", "astra", "sol", "relay-test:custom-gpt-6.2"} <= seat_ids
        finally:
            storage.close()


# =============================================================================
# CLI Tests
# =============================================================================


class TestCliCommands:
    def test_agy_models_parser_handles_windows_rows(self) -> None:
        raw, canonical = parse_agy_models_stdout(
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-carbon-low\tGemini 4 Carbon (Low)\n"
            "claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n"
            "not-a-tab-line\n"
        )
        assert len(raw) == 3
        assert canonical == ["gemini-4-neon", "gemini-4-carbon", "claude-opus-5.5"]

    def test_normalize_argv_supports_shorthand_and_subcommands(self) -> None:
        assert cli._normalize_argv(["设计存储架构", "--ui", "--preset", "deep-systems"]) == [
            "run",
            "设计存储架构",
            "--ui",
            "--preset",
            "deep-systems",
        ]
        assert cli._normalize_argv(["--ui", "设计存储架构"]) == ["run", "--ui", "设计存储架构"]
        assert cli._normalize_argv(["--ui", "--port", "9000"]) == ["ui", "--port", "9000"]
        assert cli._normalize_argv(["doctor"]) == ["doctor"]
        assert cli._normalize_argv(["demo", "--out-dir", "./demo_out"]) == [
            "demo",
            "--out-dir",
            "./demo_out",
        ]
        assert cli._normalize_argv(["resume", "sess-123"]) == ["resume", "sess-123"]
        assert cli._normalize_argv(["install-skill", "/tmp/repo"]) == [
            "install-skill",
            "/tmp/repo",
        ]

    def test_cli_demo_runs_real_sqlite_wal_vs_jsonl_benchmark_and_exports_artifacts(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        demo_out = tmp_path / "demo_out"
        rc = cli.main(["demo", "--out-dir", str(demo_out)])
        assert rc == 0

        captured = capsys.readouterr().out
        assert "CONVERGED_PARETO_FORK" in captured

        md_path = demo_out / "FINAL_CONSENSUS.md"
        trace_path = demo_out / "council_trace.json"
        html_path = demo_out / "war_room.html"
        assert md_path.exists()
        assert trace_path.exists()
        assert html_path.exists()

        trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
        trace = SessionTrace.model_validate(trace_data)

        # Verify full deliberation lifecycle in demo trace
        assert trace.status == SessionStatus.CONVERGED_PARETO_FORK
        assert trace.outcome_type == OutcomeType.PARETO_FORK
        assert len(trace.proposals) == 4
        assert len(trace.guard_events) >= 1
        assert trace.guard_events[0].resolved_after_retry is True
        assert len(trace.draft_versions) == 3
        assert len(trace.draft_diffs) == 2
        assert trace.outcome is not None
        assert trace.outcome.branch_a is not None and trace.outcome.branch_b is not None
        assert trace.outcome.branch_a.flip_trigger
        assert trace.outcome.branch_b.flip_trigger

        # Verify REAL local benchmark measurements inside PROBE-01
        assert len(trace.probes) == 1
        probe = trace.probes[0]
        assert probe.probe_id == "PROBE-01"
        assert probe.exit_code == 0
        assert probe.audit.is_authentic is True
        assert "Empirical Benchmark: SQLite WAL vs JSONL" in probe.stdout_text
        assert probe.metrics["threads"] == 8
        assert probe.metrics["total_writes"] == 800
        assert float(probe.metrics["sqlite_wal_ops_per_sec"]) > 0
        assert float(probe.metrics["jsonl_lock_ops_per_sec"]) > 0
        assert float(probe.metrics["sqlite_wal_error_rate"]) == 0.0
        assert float(probe.metrics["jsonl_lock_error_rate"]) == 0.0

        # Verify standalone offline war_room.html embeds matching valid JSON trace
        html_text = html_path.read_text(encoding="utf-8")
        embedded = _extract_embedded_war_room_payload(html_text)
        assert embedded["session_id"] == trace.session_id
        assert next(s for s in embedded["seats"] if s["seat_id"] == "astra")["model_id"] == "gpt-6.3-astra"
        assert "/*COUNCIL_DEFAULTS*/" not in html_text
        assert embedded["probes"][0]["metrics"]["sqlite_wal_ops_per_sec"] == probe.metrics["sqlite_wal_ops_per_sec"]

        # Verify FINAL_CONSENSUS.md includes Flip Trigger and both branches
        md_text = md_path.read_text(encoding="utf-8")
        assert "branch_a" in md_text and "branch_b" in md_text
        assert "Flip Trigger" in md_text

    def test_cli_doctor_with_mocked_windows_agy_rc1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        secret_value = "sk-super-secret-xyz999"
        monkeypatch.setenv("TEST_RELAY_SECRET", secret_value)
        cfg_path = tmp_path / "providers.toml"
        save_config(
            CouncilConfig(
                default_preset="daily-core",
                providers=[
                    HttpProviderConfig(
                        name="demo-relay",
                        base_url="https://relay.example.test/v1",
                        api_key_env="TEST_RELAY_SECRET",
                        wire_api="chat_completions",
                        models=["gpt-6.2-sol"],
                    )
                ],
            ),
            cfg_path,
        )

        async def fake_diag(*, config_path: Path | None = None, **_kwargs: Any) -> dict[str, Any]:
            from council.server import run_doctor_diagnostics

            async def fake_proc(argv: list[str], **_kw: Any) -> ProcessResult:
                exe = Path(argv[0]).name.lower()
                if "agy" in exe and "--version" in argv:
                    return ProcessResult(0, "1.5.22\n", "", False, 0.01)
                if "agy" in exe and "models" in argv:
                    return ProcessResult(
                        1,
                        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
                        "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
                        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n",
                        "progress stderr\n",
                        False,
                        0.02,
                    )
                if "codex" in exe and "--version" in argv:
                    return ProcessResult(0, "codex-cli 0.171.0\n", "", False, 0.01)
                return ProcessResult(1, "", "err", False, 0.01)

            transport = httpx.MockTransport(
                lambda _req: httpx.Response(200, json={"data": []})
            )
            return await run_doctor_diagnostics(
                config_path=config_path,
                process_runner=fake_proc,
                which_fn=lambda name: f"C:\\bin\\{name}.exe",
                http_transport=transport,
            )

        monkeypatch.setattr(cli, "run_doctor_diagnostics", fake_diag)
        rc = cli.main(["doctor", "--config", str(cfg_path)])
        assert rc == 0

        out = capsys.readouterr().out
        assert secret_value not in out
        assert "CLI: agy" in out
        assert "[OK]" in out
        assert "gemini-4-neon" in out
        assert "claude-opus-5.5" in out
        assert "codex-cli 0.171.0" in out
        assert "daily-core" in out
        assert "[READY]" in out

    def test_cli_install_skill_creates_valid_frontmatter(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        target_repo = tmp_path / "sample_repo"
        target_repo.mkdir()

        rc = cli.main(["install-skill", str(target_repo)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "SKILL.md" in out

        skill_file = target_repo / ".agents" / "skills" / "council" / "SKILL.md"
        assert skill_file.exists()
        text = skill_file.read_text(encoding="utf-8")

        # Validate YAML frontmatter delimiters and required keys (`name: council`, `description: ...`)
        assert text.startswith("---\n")
        parts = text.split("---\n", 2)
        assert len(parts) == 3
        frontmatter = parts[1]
        assert "name: council" in frontmatter
        assert "description:" in frontmatter
        assert "/council" in parts[2]
        assert "GPT-6.3 Astra" in parts[2]
        assert "FINAL_CONSENSUS.md" in parts[2]

    def test_cli_shorthand_run_headless_with_mock_providers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        out_dir = tmp_path / "out"

        monkeypatch.setattr(
            cli,
            "create_provider",
            lambda seat, _cfg=None: _ScriptedServerProvider(seat, mode="unanimous"),
        )
        rc = cli.main(
            [
                "无头 CLI 快捷入口验证命题",
                "--workspace",
                str(workspace),
                "--out-dir",
                str(out_dir),
                "--preset",
                "daily-core",
                "--config",
                str(tmp_path / "empty_providers.toml"),
            ]
        )
        assert rc == 0
        assert (out_dir / "FINAL_CONSENSUS.md").exists()
        assert (out_dir / "council_trace.json").exists()
        assert (out_dir / "war_room.html").exists()
        trace = json.loads((out_dir / "council_trace.json").read_text(encoding="utf-8"))
        assert trace["status"] == SessionStatus.CONVERGED_UNANIMOUS.value

    def test_cli_resume_from_quorum_pause(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        out_dir = tmp_path / "out"

        class _FailOnceProvider(_ScriptedServerProvider):
            fail_seat = True

            async def generate_proposal(self, question, workspace_dir, heartbeat=None):
                if self.seat.seat_id == "sol" and _FailOnceProvider.fail_seat:
                    raise RuntimeError("simulated transient codex timeout")
                return await super().generate_proposal(question, workspace_dir, heartbeat=heartbeat)

        monkeypatch.setattr(
            cli,
            "create_provider",
            lambda seat, _cfg=None: _FailOnceProvider(seat, mode="unanimous"),
        )

        # First run pauses cleanly with exit code 2 due to quorum failure (2/3 seats responded)
        rc_pause = cli.main(
            [
                "run",
                "法定人数断点续跑验证",
                "--workspace",
                str(workspace),
                "--out-dir",
                str(out_dir),
                "--preset",
                "daily-core",
                "--config",
                str(tmp_path / "empty_providers.toml"),
            ]
        )
        assert rc_pause == 2
        paused_trace = json.loads((out_dir / "council_trace.json").read_text(encoding="utf-8"))
        assert paused_trace["status"] == SessionStatus.PAUSED_QUORUM_FAILURE.value
        session_id = paused_trace["session_id"]

        # Recover failing seat and run `council resume <session_id>`
        _FailOnceProvider.fail_seat = False
        rc_resume = cli.main(
            [
                "resume",
                session_id,
                "--workspace",
                str(workspace),
                "--out-dir",
                str(out_dir),
                "--config",
                str(tmp_path / "empty_providers.toml"),
            ]
        )
        assert rc_resume == 0
        final_trace = json.loads((out_dir / "council_trace.json").read_text(encoding="utf-8"))
        assert final_trace["status"] == SessionStatus.CONVERGED_UNANIMOUS.value
        assert len(final_trace["proposals"]) == 3

