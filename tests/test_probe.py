"""Unit tests for ProbeSandboxRunner (Git worktree isolation, non-Git fallback, Sol anti-cheat retry)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from council.engine.probe import ProbeSandboxRunner
from council.schemas import CouncilEvent, ProbeAuditResult, ProbeRequest


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Council Test")
    _git(repo_dir, "config", "user.email", "council@example.test")
    (repo_dir / "app.py").write_text(
        "def compute_sum(n: int) -> int:\n    return sum(range(n))\n",
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text("# Temp Test Repo\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "Initial test commit")
    return repo_dir


def _sample_probe_request() -> ProbeRequest:
    return ProbeRequest(
        title="Verify compute_sum throughput in isolated sandbox",
        hypothesis="compute_sum(1000) returns 499500 deterministically",
        target_files=["app.py"],
        verification_plan="Import app.compute_sum inside sandbox and verify output & latency",
        metrics_to_collect=["result", "elapsed_ms"],
    )


class TestProbeSandboxRunner:
    async def test_git_worktree_isolation_and_clean_teardown(self, tmp_path: Path) -> None:
        repo_dir = _init_temp_git_repo(tmp_path / "temp_repo")
        seen_sandbox_dirs: list[Path] = []
        events: list[CouncilEvent] = []

        async def real_sandbox_executor(prompt: str, sandbox_dir: Path) -> dict[str, Any]:
            assert "Verify compute_sum throughput" in prompt
            seen_sandbox_dirs.append(sandbox_dir)

            # Sandbox must be physically outside repo_dir and contain committed files
            assert sandbox_dir.resolve() != repo_dir.resolve()
            assert not sandbox_dir.resolve().is_relative_to(repo_dir.resolve())
            assert (sandbox_dir / "app.py").exists()

            # Write dirty files & execute a real Python benchmark inside sandbox
            script_code = (
                "import json, time\n"
                "from app import compute_sum\n"
                "t0 = time.perf_counter()\n"
                "val = compute_sum(1000)\n"
                "ms = round((time.perf_counter() - t0) * 1000, 4)\n"
                "print(json.dumps({'result': val, 'elapsed_ms': ms}))\n"
            )
            script_path = sandbox_dir / "probe_bench.py"
            script_path.write_text(script_code, encoding="utf-8")
            (sandbox_dir / "dirty_artifact.log").write_text("temp output\n", encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(sandbox_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            metrics = json.loads(proc.stdout.strip())
            return {
                "script_code": script_code,
                "command": f"{sys.executable} probe_bench.py",
                "exit_code": proc.returncode,
                "stdout_text": proc.stdout.strip(),
                "metrics": metrics,
            }

        async def authentic_auditor(audit_prompt: str, workspace_dir: Path) -> ProbeAuditResult:
            assert workspace_dir == repo_dir
            assert "from app import compute_sum" in audit_prompt
            return ProbeAuditResult(
                is_authentic=True,
                cheat_flags=[],
                audit_note="Verified real import and execution against app.compute_sum.",
            )

        runner = ProbeSandboxRunner()
        receipt = await runner.run_probe(
            probe_id="PROBE-01",
            session_id="sess-git-01",
            round_num=2,
            triggered_by="sol",
            probe_request=_sample_probe_request(),
            workspace_dir=repo_dir,
            executor=real_sandbox_executor,
            auditor=authentic_auditor,
            event_callback=events.append,
        )

        assert receipt.probe_id == "PROBE-01"
        assert receipt.exit_code == 0
        assert receipt.metrics["result"] == 499500
        assert receipt.audit.is_authentic is True
        assert receipt.retried_after_rejection is False
        assert receipt.empirical_verdict == "CONFIRMED"

        assert [e.event_type for e in events] == ["probe_started", "probe_audited"]
        assert events[0].payload["sandbox_mode"] == "git_worktree"

        # Verify sandbox was completely removed and main repo has ZERO git pollution
        assert len(seen_sandbox_dirs) == 1
        assert not seen_sandbox_dirs[0].exists()
        assert not (repo_dir / "probe_bench.py").exists()
        assert not (repo_dir / "dirty_artifact.log").exists()

        status = _git(repo_dir, "status", "--porcelain")
        assert status.stdout.strip() == ""

        worktrees = _git(repo_dir, "worktree", "list", "--porcelain")
        worktree_entries = [
            line for line in worktrees.stdout.splitlines() if line.startswith("worktree ")
        ]
        assert len(worktree_entries) == 1

    async def test_git_worktree_cleaned_even_when_executor_raises(self, tmp_path: Path) -> None:
        repo_dir = _init_temp_git_repo(tmp_path / "temp_repo_err")
        seen_dir: list[Path] = []

        async def exploding_executor(_prompt: str, sandbox_dir: Path) -> dict[str, Any]:
            seen_dir.append(sandbox_dir)
            (sandbox_dir / "crash_leftover.txt").write_text("boom", encoding="utf-8")
            raise RuntimeError("simulated probe crash")

        async def unused_auditor(_prompt: str) -> ProbeAuditResult:
            raise AssertionError("auditor should not be called if executor crashes")

        runner = ProbeSandboxRunner()
        with pytest.raises(RuntimeError, match="simulated probe crash"):
            await runner.run_probe(
                probe_id="PROBE-ERR",
                session_id="sess-err",
                round_num=2,
                triggered_by="sol",
                probe_request=_sample_probe_request(),
                workspace_dir=repo_dir,
                executor=exploding_executor,
                auditor=unused_auditor,
            )

        assert len(seen_dir) == 1
        assert not seen_dir[0].exists()
        assert _git(repo_dir, "status", "--porcelain").stdout.strip() == ""
        wt_lines = [
            line
            for line in _git(repo_dir, "worktree", "list", "--porcelain").stdout.splitlines()
            if line.startswith("worktree ")
        ]
        assert len(wt_lines) == 1

    async def test_non_git_fallback_copies_minimal_files_and_cleans_up(
        self, tmp_path: Path
    ) -> None:
        ws_dir = tmp_path / "plain_workspace"
        (ws_dir / "src").mkdir(parents=True)
        (ws_dir / "src" / "main.py").write_text("VALUE = 42\n", encoding="utf-8")
        for excluded in (".venv", ".council", "__pycache__", "node_modules"):
            d = ws_dir / excluded
            d.mkdir(parents=True)
            (d / "ignored.txt").write_text("should not copy", encoding="utf-8")

        captured_sandbox: list[Path] = []
        events: list[CouncilEvent] = []

        async def inspect_executor(_prompt: str, sandbox_dir: Path) -> dict[str, Any]:
            captured_sandbox.append(sandbox_dir)
            assert (sandbox_dir / "src" / "main.py").exists()
            for excluded in (".venv", ".council", "__pycache__", "node_modules"):
                assert not (sandbox_dir / excluded).exists()
            return {
                "script_code": "import src.main; print(src.main.VALUE)",
                "command": "python -c ...",
                "exit_code": 0,
                "stdout_text": "42",
                "metrics": {"value": 42},
            }

        async def ok_auditor(_prompt: str) -> ProbeAuditResult:
            return ProbeAuditResult(is_authentic=True, cheat_flags=[], audit_note="Authentic.")

        runner = ProbeSandboxRunner()
        receipt = await runner.run_probe(
            probe_id="PROBE-02",
            session_id="sess-plain",
            round_num=2,
            triggered_by="neon",
            probe_request=_sample_probe_request(),
            workspace_dir=ws_dir,
            executor=inspect_executor,
            auditor=ok_auditor,
            event_callback=events.append,
        )

        assert receipt.empirical_verdict == "CONFIRMED"
        assert events[0].payload["sandbox_mode"] == "temp_copy"
        assert len(captured_sandbox) == 1
        assert not captured_sandbox[0].exists()

    async def test_sol_catches_hardcoded_cheat_and_retries_once_to_pass(
        self, tmp_path: Path
    ) -> None:
        ws_dir = tmp_path / "cheat_retry_ws"
        ws_dir.mkdir()
        (ws_dir / "worker.py").write_text("x = 1\n", encoding="utf-8")

        executor_prompts: list[str] = []
        events: list[CouncilEvent] = []

        async def cheating_then_honest_executor(prompt: str, _sandbox_dir: Path) -> dict[str, Any]:
            executor_prompts.append(prompt)
            if len(executor_prompts) == 1:
                return {
                    "script_code": "print('{\"ops_per_sec\": 999999}')  # hardcoded fake",
                    "command": "python fake.py",
                    "exit_code": 0,
                    "stdout_text": '{"ops_per_sec": 999999}',
                    "metrics": {"ops_per_sec": 999999},
                }
            return {
                "script_code": "import sqlite3; conn = sqlite3.connect(':memory:'); print('{\"ops_per_sec\": 4820}')",
                "command": "python real_bench.py",
                "exit_code": 0,
                "stdout_text": '{"ops_per_sec": 4820}',
                "metrics": {"ops_per_sec": 4820},
            }

        audit_calls = 0

        async def sol_auditor(audit_prompt: str) -> ProbeAuditResult:
            nonlocal audit_calls
            audit_calls += 1
            if "hardcoded fake" in audit_prompt:
                return ProbeAuditResult(
                    is_authentic=False,
                    cheat_flags=["hardcoded_metrics", "skipped_target_workload"],
                    audit_note="Probe hardcodes ops_per_sec=999999 without executing sqlite3 workload.",
                )
            return ProbeAuditResult(
                is_authentic=True,
                cheat_flags=[],
                audit_note="Retry script executes real sqlite3 workload and reports observed metrics.",
            )

        runner = ProbeSandboxRunner()
        receipt = await runner.run_probe(
            probe_id="PROBE-03",
            session_id="sess-cheat-pass",
            round_num=2,
            triggered_by="sol",
            probe_request=_sample_probe_request(),
            workspace_dir=ws_dir,
            executor=cheating_then_honest_executor,
            auditor=sol_auditor,
            event_callback=events.append,
        )

        assert len(executor_prompts) == 2
        assert audit_calls == 2
        # Retry prompt must explicitly pass Sol's cheat_flags and audit_note to Neon
        assert "hardcoded_metrics" in executor_prompts[1]
        assert "skipped_target_workload" in executor_prompts[1]
        assert "without executing sqlite3 workload" in executor_prompts[1]

        assert receipt.retried_after_rejection is True
        assert receipt.audit.is_authentic is True
        assert receipt.empirical_verdict == "CONFIRMED"
        assert receipt.metrics == {"ops_per_sec": 4820}

        audited_events = [e for e in events if e.event_type == "probe_audited"]
        assert len(audited_events) == 2
        assert audited_events[0].payload["is_authentic"] is False
        assert audited_events[0].payload["retried"] is False
        assert audited_events[1].payload["is_authentic"] is True
        assert audited_events[1].payload["retried"] is True

    async def test_sol_double_cheat_marks_rejected_cheat(self, tmp_path: Path) -> None:
        ws_dir = tmp_path / "double_cheat_ws"
        ws_dir.mkdir()

        exec_calls = 0
        audit_calls = 0

        async def always_cheating_executor(_prompt: str, _sandbox_dir: Path) -> dict[str, Any]:
            nonlocal exec_calls
            exec_calls += 1
            return {
                "script_code": "try:\n    1/0\nexcept Exception:\n    pass\nprint('ok')",
                "command": "python cheat.py",
                "exit_code": 0,
                "stdout_text": "ok",
                "metrics": {"pass": True},
            }

        async def strict_sol_auditor(_prompt: str) -> ProbeAuditResult:
            nonlocal audit_calls
            audit_calls += 1
            return ProbeAuditResult(
                is_authentic=False,
                cheat_flags=["swallowed_exception"],
                audit_note="Swallows exception with bare except and fakes exit_code=0.",
            )

        runner = ProbeSandboxRunner()
        receipt = await runner.run_probe(
            probe_id="PROBE-04",
            session_id="sess-double-cheat",
            round_num=3,
            triggered_by="sol",
            probe_request=_sample_probe_request(),
            workspace_dir=ws_dir,
            executor=always_cheating_executor,
            auditor=strict_sol_auditor,
        )

        # Exactly 1 retry allowed (2 attempts total), then marked REJECTED_CHEAT
        assert exec_calls == 2
        assert audit_calls == 2
        assert receipt.retried_after_rejection is True
        assert receipt.audit.is_authentic is False
        assert receipt.empirical_verdict == "REJECTED_CHEAT"
