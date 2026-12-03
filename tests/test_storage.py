"""Tests for CouncilStorage (SQLite WAL, WSL2 redirection, static export) and run_managed_process."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from council.process_utils import ProcessResult, run_managed_process
from council.schemas import (
    Ballot,
    ConvergenceOutcome,
    DraftVersion,
    GuardInterceptRecord,
    InitialProposal,
    OutcomeType,
    ParetoBranchSpec,
    ProbeAuditResult,
    ProbeReceipt,
    ProbeRequest,
    RoundBallotRecord,
    SeatRuntimeInfo,
    SessionStatus,
    TokenUsage,
    Verdict,
)
from council.storage import (
    CouncilStorage,
    compute_draft_diffs,
    is_wsl_drvfs_mount,
    render_static_war_room_html,
)


def _sample_ballot(
    verdict: Verdict = Verdict.APPROVE,
    summary: str = "结构清晰，具备工程可落地性。",
    residual_risk: str = "单机写入 QPS 超过 8,000 时需评估 WAL checkpoint 抖动与连接池队列堆积。",
    **overrides,
) -> Ballot:
    data = {
        "verdict": verdict,
        "summary": summary,
        "dispute_topic": "",
        "defect_claims": [],
        "proposed_patch": "",
        "needs_empirical_probe": False,
        "probe_request": None,
        "alternative_design": "",
        "re_evaluation_trigger": "",
        "residual_risk": residual_risk,
        "stance_shift_proof": "",
        "unverified_blockers": [],
    }
    data.update(overrides)
    return Ballot(**data)


def _is_pid_alive(pid: int) -> bool:
    """Cross-platform check for whether an OS process with the given PID is still alive."""
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return f'"{pid}"' in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_wal_pragmas_and_checkpoint_truncate(tmp_path: Path) -> None:
    db_path = tmp_path / "council.db"
    storage = CouncilStorage(db_path, force_wsl_redirect=False)
    try:
        journal_mode = storage.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        synchronous = storage.conn.execute("PRAGMA synchronous;").fetchone()[0]
        busy_timeout = storage.conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        foreign_keys = storage.conn.execute("PRAGMA foreign_keys;").fetchone()[0]

        assert str(journal_mode).lower() == "wal"
        # NORMAL == 1 in SQLite
        assert int(synchronous) == 1
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1

        # Foreign key enforcement check: inserting ballot for unknown session must fail.
        orphan_ballot = RoundBallotRecord(
            session_id="missing-session",
            round_num=2,
            seat_id="sol",
            blind_alias="席位 Alpha",
            ballot=_sample_ballot(),
        )
        with pytest.raises(sqlite3.IntegrityError):
            storage.save_round_ballot(orphan_ballot)

        # Write enough data to populate the WAL file, then verify checkpoint(TRUNCATE).
        storage.create_session(
            session_id="sess-wal",
            workspace_dir=str(tmp_path),
            question="Verify WAL checkpoint truncation",
            preset="daily-core",
        )
        storage.save_draft_version(
            DraftVersion(
                session_id="sess-wal",
                version_num=1,
                label="draft_v1",
                author_model="claude-opus-5.5",
                changelog="Initial draft",
                content="# Draft v1\n" + ("wal payload line\n" * 400),
            )
        )

        wal_file = Path(f"{db_path}-wal")
        assert wal_file.exists()
        assert wal_file.stat().st_size > 0

        busy, log_frames, checkpointed = storage.checkpoint_wal()
        assert busy == 0
        assert log_frames >= 0
        assert checkpointed >= 0
        assert wal_file.stat().st_size == 0
    finally:
        storage.close()


def test_unique_key_idempotent_upserts_and_draft_diffs(tmp_path: Path) -> None:
    db_path = tmp_path / "idempotent.db"
    with CouncilStorage(db_path, force_wsl_redirect=False) as storage:
        sid = "sess-idem-01"
        storage.create_session(
            session_id=sid,
            workspace_dir=str(tmp_path),
            question="Initial question",
            preset="daily-core",
        )
        # Re-creating the same session updates in-place without duplicate rows.
        storage.create_session(
            session_id=sid,
            workspace_dir=str(tmp_path),
            question="Updated question",
            preset="deep-systems",
            pareto_bias="performance_rigor_first",
        )
        assert storage.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1

        # seat_sessions: PRIMARY KEY(session_id, seat_id)
        seat_v1 = SeatRuntimeInfo(
            seat_id="sol",
            display_name="GPT-6.2 Sol",
            cli_type="codex",
            model_id="gpt-6.2-sol",
            role_title="Red-team auditor",
            remote_session_id="thr_001",
            usage=TokenUsage(input_tokens=1000, cached_tokens=200, output_tokens=300),
        )
        seat_v2 = SeatRuntimeInfo(
            seat_id="sol",
            display_name="GPT-6.2 Sol",
            cli_type="codex",
            model_id="gpt-6.2-sol",
            role_title="Red-team auditor + Probe auditor",
            remote_session_id="thr_001",
            usage=TokenUsage(input_tokens=4500, cached_tokens=3100, output_tokens=900),
        )
        storage.upsert_seat_session(sid, seat_v1)
        storage.upsert_seat_session(sid, seat_v2)
        assert storage.conn.execute("SELECT COUNT(*) FROM seat_sessions").fetchone()[0] == 1

        # initial_proposals: PRIMARY KEY(session_id, seat_id)
        prop_v1 = InitialProposal(
            seat_id="sol",
            blind_alias="席位 Alpha",
            model_id="gpt-6.2-sol",
            content="First pass proposal",
            unverified_blockers=["Missing benchmark.py"],
            elapsed_sec=1.5,
            usage=TokenUsage(input_tokens=500, cached_tokens=0, output_tokens=120),
        )
        prop_v2 = prop_v1.model_copy(update={"content": "Revised proposal", "unverified_blockers": []})
        storage.save_initial_proposal(sid, prop_v1)
        storage.save_initial_proposal(sid, prop_v2)
        assert storage.conn.execute("SELECT COUNT(*) FROM initial_proposals").fetchone()[0] == 1

        # round_ballots: UNIQUE(session_id, round_num, seat_id)
        ballot_rec_1 = RoundBallotRecord(
            session_id=sid,
            round_num=2,
            seat_id="sol",
            blind_alias="席位 Alpha",
            ballot=_sample_ballot(
                verdict=Verdict.BLOCK_DEFECT,
                summary="缺少 WAL 截断检查",
                defect_claims=["关闭前未执行 wal_checkpoint(TRUNCATE)"],
                proposed_patch="在 checkpoint_and_sync 中强制执行 PRAGMA wal_checkpoint(TRUNCATE) 并校验返回值。",
                needs_empirical_probe=True,
                probe_request=ProbeRequest(
                    title="WAL vs JSONL benchmark",
                    hypothesis="WAL handles concurrent threads without lock corruption",
                    target_files=["src/council/storage.py"],
                    verification_plan="Run 8 writer threads for 200 writes each",
                    metrics_to_collect=["writes_per_sec", "errors"],
                ),
            ),
            guard_intercepted=False,
            elapsed_sec=2.1,
        )
        ballot_rec_2 = RoundBallotRecord(
            session_id=sid,
            round_num=2,
            seat_id="sol",
            blind_alias="席位 Alpha",
            ballot=_sample_ballot(
                verdict=Verdict.APPROVE,
                summary="经重审确认补丁充分",
                stance_shift_proof="PROBE-01 verified zero errors across 8 concurrent writers",
            ),
            guard_intercepted=True,
            guard_note="Intercepted hollow praise and verified after retry",
            original_ballot={"verdict": "APPROVE", "summary": "完全同意且无懈可击"},
            elapsed_sec=3.4,
        )
        storage.save_round_ballot(ballot_rec_1)
        storage.save_round_ballot(ballot_rec_2)
        assert storage.conn.execute("SELECT COUNT(*) FROM round_ballots").fetchone()[0] == 1

        # guard_events: idempotent upsert on (session_id, round_num, seat_id)
        guard_1 = GuardInterceptRecord(
            session_id=sid,
            round_num=2,
            seat_id="sol",
            blind_alias="席位 Alpha",
            violations=["Hollow sycophantic summary"],
            original_ballot={"verdict": "APPROVE", "summary": "完全同意且无懈可击"},
            resolved_after_retry=False,
        )
        guard_2 = guard_1.model_copy(update={"resolved_after_retry": True})
        storage.save_guard_event(guard_1)
        storage.save_guard_event(guard_2)
        assert storage.conn.execute("SELECT COUNT(*) FROM guard_events").fetchone()[0] == 1

        # draft_versions: PRIMARY KEY(session_id, version_num)
        d1_initial = DraftVersion(
            session_id=sid,
            version_num=1,
            label="draft_v1",
            author_model="claude-opus-5.5",
            changelog="Initial merge",
            content="line 1\nline 2 old\nline 3",
        )
        d1_updated = d1_initial.model_copy(update={"content": "line 1\nline 2\nline 3"})
        d2 = DraftVersion(
            session_id=sid,
            version_num=2,
            label="draft_v2",
            author_model="claude-opus-5.5",
            changelog="Added WAL truncation clause",
            content="line 1\nline 2 revised\nline 3\nline 4 added",
        )
        storage.save_draft_version(d1_initial)
        storage.save_draft_version(d1_updated)
        storage.save_draft_version(d2)
        assert storage.conn.execute("SELECT COUNT(*) FROM draft_versions").fetchone()[0] == 2

        # empirical_probes: PRIMARY KEY(session_id, probe_id)
        probe_v1 = ProbeReceipt(
            probe_id="PROBE-01",
            session_id=sid,
            round_num=2,
            triggered_by="sol",
            title="WAL Concurrency Probe",
            hypothesis="SQLite WAL outperforms JSONL under 8 threads",
            script_code="print('hardcoded fake')",
            command="python probe.py",
            exit_code=0,
            stdout_text="fake=100",
            metrics={"wal_ops_sec": 100},
            audit=ProbeAuditResult(
                is_authentic=False,
                cheat_flags=["hardcoded_output"],
                audit_note="Script printed static values without running sqlite3.",
            ),
            retried_after_rejection=False,
            empirical_verdict="REJECTED_CHEAT",
        )
        probe_v2 = probe_v1.model_copy(
            update={
                "script_code": "import sqlite3\nprint('wal_ops_sec=2400')",
                "stdout_text": "wal_ops_sec=2400",
                "metrics": {"wal_ops_sec": 2400, "jsonl_errors": 12},
                "audit": ProbeAuditResult(
                    is_authentic=True,
                    cheat_flags=[],
                    audit_note="Authentic benchmark verified.",
                ),
                "retried_after_rejection": True,
                "empirical_verdict": "CONFIRMED",
            }
        )
        storage.save_probe_receipt(probe_v1)
        storage.save_probe_receipt(probe_v2)
        assert storage.conn.execute("SELECT COUNT(*) FROM empirical_probes").fetchone()[0] == 1

        trace = storage.load_session_trace(sid)
        assert trace is not None
        assert trace.question == "Updated question"
        assert trace.preset == "deep-systems"
        assert trace.seats[0].usage.input_tokens == 4500
        assert trace.seats[0].usage.cached_tokens == 3100
        assert trace.proposals[0].content == "Revised proposal"
        assert trace.ballots[0].ballot.verdict == Verdict.APPROVE
        assert trace.ballots[0].guard_intercepted is True
        assert trace.ballots[0].original_ballot == {"verdict": "APPROVE", "summary": "完全同意且无懈可击"}
        assert trace.guard_events[0].resolved_after_retry is True
        assert trace.probes[0].audit.is_authentic is True
        assert trace.probes[0].retried_after_rejection is True
        assert trace.probes[0].metrics["wal_ops_sec"] == 2400

        # Check structured diff computation between draft_v1 and draft_v2
        assert len(trace.draft_diffs) == 1
        diff = trace.draft_diffs[0]
        assert diff.from_version == 1
        assert diff.to_version == 2
        assert diff.changelog == "Added WAL truncation clause"
        assert {"type": "equal", "old_line": 1, "new_line": 1, "text": "line 1"} in diff.hunks
        assert {"type": "delete", "old_line": 2, "new_line": None, "text": "line 2"} in diff.hunks
        assert {"type": "add", "old_line": None, "new_line": 2, "text": "line 2 revised"} in diff.hunks
        assert {"type": "add", "old_line": None, "new_line": 4, "text": "line 4 added"} in diff.hunks

        # Direct helper check with unordered input
        direct_diffs = compute_draft_diffs([d2, d1_updated])
        assert len(direct_diffs) == 1
        assert direct_diffs[0].from_version == 1
        assert direct_diffs[0].to_version == 2


def test_paused_quorum_failure_persistence_and_resume_reload(tmp_path: Path) -> None:
    db_path = tmp_path / "quorum.db"
    sid = "sess-quorum-01"

    with CouncilStorage(db_path, force_wsl_redirect=False) as storage:
        storage.create_session(
            session_id=sid,
            workspace_dir=str(tmp_path),
            question="Should we shard SQLite per tenant?",
            preset="deep-systems",
            pareto_bias="performance_rigor_first",
        )
        storage.upsert_seat_session(
            sid,
            SeatRuntimeInfo(
                seat_id="neon",
                display_name="Gemini 4 Neon",
                cli_type="agy",
                model_id="gemini-4-neon",
                remote_session_id="conv-neon-42",
                usage=TokenUsage(input_tokens=2000, cached_tokens=0, output_tokens=600),
            ),
        )
        storage.save_initial_proposal(
            sid,
            InitialProposal(
                seat_id="neon",
                blind_alias="席位 Beta",
                model_id="gemini-4-neon",
                content="Per-tenant SQLite files with WAL mode.",
                unverified_blockers=["Need tenant count distribution"],
            ),
        )
        storage.save_draft_version(
            DraftVersion(
                session_id=sid,
                version_num=1,
                label="draft_v1",
                author_model="claude-opus-5.5",
                changelog="Initial synthesis before quorum drop",
                content="# Draft v1\nPer-tenant SQLite architecture",
            )
        )
        storage.update_session_status(
            session_id=sid,
            status=SessionStatus.PAUSED_QUORUM_FAILURE,
        )

    # Re-open from disk with a brand-new CouncilStorage instance to simulate `council resume`.
    with CouncilStorage(db_path, force_wsl_redirect=False) as reopened:
        summaries = reopened.list_sessions()
        assert len(summaries) == 1
        assert summaries[0].session_id == sid
        assert summaries[0].status == SessionStatus.PAUSED_QUORUM_FAILURE
        assert summaries[0].outcome_type is None
        assert summaries[0].rounds_completed == 1

        trace = reopened.load_session_trace(sid)
        assert trace is not None
        assert trace.status == SessionStatus.PAUSED_QUORUM_FAILURE
        assert trace.outcome is None
        assert len(trace.seats) == 1
        assert trace.seats[0].remote_session_id == "conv-neon-42"
        assert len(trace.proposals) == 1
        assert len(trace.draft_versions) == 1

        # Simulate completing after resume into PARETO_FORK.
        outcome = ConvergenceOutcome(
            outcome_type=OutcomeType.PARETO_FORK,
            status=SessionStatus.CONVERGED_PARETO_FORK,
            rounds_completed=3,
            active_branch="branch_a",
            shared_trunk="Use WAL + strict schema migrations.",
            branch_a=ParetoBranchSpec(
                branch_id="branch_a",
                title="Per-tenant SQLite shards",
                champion_seats=["astra"],
                design_spec="One DB file per tenant.",
                empirical_evidence="PROBE-01: 4.2x write throughput",
                accepted_tradeoffs="More file descriptors to manage",
                flip_trigger="Tenant count > 50,000 on single host",
            ),
            branch_b=ParetoBranchSpec(
                branch_id="branch_b",
                title="Single shared SQLite DB",
                champion_seats=["opus"],
                design_spec="Single database with tenant_id index.",
                empirical_evidence="PROBE-01: simpler backup ops",
                accepted_tradeoffs="Lower parallel write ceiling",
                flip_trigger="Sustained writes > 2,000 ops/sec",
            ),
            final_markdown="# Final ADR (Branch A)\nPer-tenant SQLite shards.",
        )
        reopened.update_session_status(
            session_id=sid,
            status=SessionStatus.CONVERGED_PARETO_FORK,
            outcome_type=OutcomeType.PARETO_FORK,
            active_branch="branch_a",
            final_markdown=outcome.final_markdown,
            outcome=outcome,
        )

        resumed_trace = reopened.load_session_trace(sid)
        assert resumed_trace is not None
        assert resumed_trace.status == SessionStatus.CONVERGED_PARETO_FORK
        assert resumed_trace.outcome_type == OutcomeType.PARETO_FORK
        assert resumed_trace.active_branch == "branch_a"
        assert resumed_trace.outcome is not None
        assert resumed_trace.outcome.branch_b is not None
        assert resumed_trace.outcome.branch_b.flip_trigger == "Sustained writes > 2,000 ops/sec"

        assert reopened.load_session_trace("non-existent-id") is None


def test_wsl_drvfs_mount_detection_and_runtime_redirect_sync(tmp_path: Path) -> None:
    sample_mounts = "\n".join(
        [
            "/dev/sdc / ext4 rw,relatime,discard,errors=remount-ro 0 0",
            "tmpfs /mnt/wsl tmpfs rw,relatime 0 0",
            r"C:\134 /mnt/c 9p rw,dirsync,noatime,aname=drvfs;path=C:\;uid=1000 0 0",
            r"D:\ /mnt/d drvfs rw,noatime,uid=1000,gid=1000,case=off 0 0",
            "/dev/sdd /mnt/c/native_ext4 ext4 rw,relatime 0 0",
        ]
    )

    assert is_wsl_drvfs_mount(PurePosixPath("/mnt/c/Users/dev/repo/.council/s1.db"), sample_mounts) is True
    assert is_wsl_drvfs_mount(PurePosixPath("/mnt/d/work/db.sqlite"), sample_mounts) is True
    assert is_wsl_drvfs_mount(Path("/mnt/c/Users/dev/repo"), sample_mounts) is True
    assert is_wsl_drvfs_mount(PurePosixPath("/home/dev/repo/.council/s1.db"), sample_mounts) is False
    assert is_wsl_drvfs_mount(PurePosixPath("/mnt/wsl/shared/test.db"), sample_mounts) is False
    # Most-specific mount wins: /mnt/c/native_ext4 is ext4 inside /mnt/c (9p)
    assert is_wsl_drvfs_mount(PurePosixPath("/mnt/c/native_ext4/repo/s1.db"), sample_mounts) is False
    # Native Windows path string should never falsely match POSIX mounts
    assert is_wsl_drvfs_mount(Path(r"C:\Workspace\repo\council.db"), sample_mounts) is False

    # Simulate WSL2 redirection: archive lives in fake_mnt_c, active runtime DB lives in ext4_cache.
    fake_workspace = tmp_path / "fake_mnt_c_workspace"
    ext4_cache = tmp_path / "ext4_runtime_cache"
    export_dir = fake_workspace / ".council" / "sess-wsl-01"
    template_html = (
        "<!doctype html><html><body>"
        '<script id="council-static-payload" type="application/json"></script>'
        "</body></html>"
    )

    storage = CouncilStorage.for_workspace(
        workspace_dir=fake_workspace,
        session_id="sess-wsl-01",
        runtime_cache_dir=ext4_cache,
        force_wsl_redirect=True,
    )
    try:
        assert storage.wsl_redirected is True
        assert storage.active_db_path.parent == ext4_cache
        assert storage.archive_db_path == export_dir / "sess-wsl-01.db"
        assert storage.active_db_path != storage.archive_db_path

        storage.create_session(
            session_id="sess-wsl-01",
            workspace_dir=str(fake_workspace),
            question="Test WSL runtime redirect and atomic sync",
            preset="daily-core",
        )
        storage.update_session_status(
            session_id="sess-wsl-01",
            status=SessionStatus.CONVERGED_UNANIMOUS,
            outcome_type=OutcomeType.UNANIMOUS,
            final_markdown="# Unanimous Decision\nSynced safely across WSL boundary.",
        )

        # Before checkpoint_and_sync, archive DB and -wal/-shm must NOT exist on the mounted dir.
        assert not storage.archive_db_path.exists()
        assert not Path(f"{storage.archive_db_path}-wal").exists()
        assert not Path(f"{storage.archive_db_path}-shm").exists()

        artifacts = storage.checkpoint_and_sync(
            session_id="sess-wsl-01",
            out_dir=export_dir,
            war_room_template=template_html,
        )

        assert artifacts["archive_db"] == storage.archive_db_path
        assert storage.archive_db_path.exists()
        assert not Path(f"{storage.archive_db_path}-wal").exists()
        assert not Path(f"{storage.archive_db_path}-shm").exists()
        assert (export_dir / "FINAL_CONSENSUS.md").read_text(encoding="utf-8").startswith("# Unanimous Decision")
        assert (export_dir / "council_trace.json").exists()
        assert (export_dir / "war_room.html").exists()

        # Verify archived DB is completely self-contained and passes SQLite integrity check.
        check_conn = sqlite3.connect(str(storage.archive_db_path))
        try:
            integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()[0]
            assert integrity == "ok"
            row = check_conn.execute(
                "SELECT question, status FROM sessions WHERE session_id = ?",
                ("sess-wsl-01",),
            ).fetchone()
            assert row == ("Test WSL runtime redirect and atomic sync", "CONVERGED_UNANIMOUS")
        finally:
            check_conn.close()
    finally:
        storage.close()

    # Verify cache-wipe recovery: opening archive DB into a brand-new cache dir seeds from archive.
    fresh_cache = tmp_path / "fresh_ext4_cache"
    with CouncilStorage.for_workspace(
        workspace_dir=fake_workspace,
        session_id="sess-wsl-01",
        runtime_cache_dir=fresh_cache,
        force_wsl_redirect=True,
    ) as recovered:
        reloaded = recovered.load_session_trace("sess-wsl-01")
        assert reloaded is not None
        assert reloaded.status == SessionStatus.CONVERGED_UNANIMOUS
        assert "Synced safely" in reloaded.final_markdown


def test_render_static_war_room_html_escapes_script_closing_tags(tmp_path: Path) -> None:
    evil_payload = "Danger </script><script>alert(1)</script> AND </SCRIPT> <!-- comment --> \u2028\u2029"
    with CouncilStorage(tmp_path / "xss.db", force_wsl_redirect=False) as storage:
        sid = "sess-xss"
        storage.create_session(
            session_id=sid,
            workspace_dir=str(tmp_path),
            question=evil_payload,
            preset="daily-core",
        )
        storage.update_session_status(
            session_id=sid,
            status=SessionStatus.CONVERGED_UNANIMOUS,
            outcome_type=OutcomeType.UNANIMOUS,
            final_markdown=f"# ADR\n```html\n{evil_payload}\n```",
        )
        trace = storage.load_session_trace(sid)
        assert trace is not None

        template = (
            "<!DOCTYPE html><html><body>"
            '<script id="council-static-payload" type="application/json"></script>'
            "<script>console.log('boot');</script>"
            "</body></html>"
        )
        rendered = render_static_war_room_html(template, trace)

        # Extract the payload tag content and verify it did NOT terminate early.
        match = re.search(
            r'<script id="council-static-payload" type="application/json">(.*?)</script>',
            rendered,
            flags=re.DOTALL,
        )
        assert match is not None
        embedded_json = match.group(1)

        assert "</script>" not in embedded_json.lower()
        assert "</" not in embedded_json
        assert "<!--" not in embedded_json
        assert "\u2028" not in embedded_json
        assert "\u2029" not in embedded_json
        assert "<\\/script>" in embedded_json

        # Parsing the extracted JSON must losslessly recover the exact original strings.
        parsed = json.loads(embedded_json)
        assert parsed["question"] == evil_payload
        assert evil_payload in parsed["final_markdown"]

        # Also test export_session_bundle end-to-end.
        out_dir = tmp_path / "bundle_out"
        bundle = storage.export_session_bundle(sid, out_dir, war_room_template=template)
        assert set(bundle.keys()) == {"final_consensus", "council_trace", "war_room"}
        exported_html = bundle["war_room"].read_text(encoding="utf-8")
        assert "<\\/script>" in exported_html
        exported_json = json.loads(bundle["council_trace"].read_text(encoding="utf-8"))
        assert exported_json["session_id"] == sid


@pytest.mark.asyncio
async def test_run_managed_process_streaming_callbacks_and_large_utf8_lines(tmp_path: Path) -> None:
    script = tmp_path / "emitter.py"
    script.write_text(
        "\n".join(
            [
                "import sys",
                "sys.stdout.buffer.write('第一行 UTF-8 测试\\n'.encode('utf-8'))",
                "sys.stdout.buffer.write(b'bad_bytes_' + b'\\xff\\xfe' + b'\\n')",
                "sys.stdout.buffer.write(('X' * 90000 + '\\n').encode('utf-8'))",
                "sys.stdout.buffer.flush()",
                "sys.stderr.buffer.write('错误流一行\\n'.encode('utf-8'))",
                "sys.stderr.buffer.write('stderr second line\\n'.encode('utf-8'))",
                "sys.stderr.buffer.flush()",
            ]
        ),
        encoding="utf-8",
    )

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    async def on_stdout(line: str) -> None:
        await asyncio.sleep(0)
        stdout_lines.append(line)

    def on_stderr(line: str) -> None:
        stderr_lines.append(line)

    result = await run_managed_process(
        [sys.executable, str(script)],
        cwd=tmp_path,
        timeout_sec=15.0,
        on_stdout_line=on_stdout,
        on_stderr_line=on_stderr,
    )

    assert isinstance(result, ProcessResult)
    assert result.exit_code == 0
    assert result.timed_out is False
    assert result.elapsed_sec >= 0.0
    assert len(stdout_lines) == 3
    assert stdout_lines[0] == "第一行 UTF-8 测试"
    assert "bad_bytes_" in stdout_lines[1]
    assert "\ufffd" in stdout_lines[1]
    assert len(stdout_lines[2]) == 90000
    assert stderr_lines == ["错误流一行", "stderr second line"]
    assert "第一行 UTF-8 测试" in result.stdout
    assert "错误流一行" in result.stderr


@pytest.mark.asyncio
async def test_run_managed_process_timeout_kills_child_and_grandchild(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    spawner = tmp_path / "spawn_tree.py"
    spawner.write_text(
        "\n".join(
            [
                "import subprocess, sys, time",
                "from pathlib import Path",
                f"pid_file = Path({str(pid_file)!r})",
                "grandchild = subprocess.Popen(",
                "    [sys.executable, '-c', 'import sys, time; print(\"grandchild_ready\", flush=True); time.sleep(60)'],",
                ")",
                "pid_file.write_text(str(grandchild.pid), encoding='utf-8')",
                "print('parent_started', flush=True)",
                "time.sleep(60)",
            ]
        ),
        encoding="utf-8",
    )

    seen_lines: list[str] = []
    started = time.monotonic()
    result = await run_managed_process(
        [sys.executable, str(spawner)],
        cwd=tmp_path,
        timeout_sec=1.5,
        on_stdout_line=seen_lines.append,
    )
    wall_elapsed = time.monotonic() - started

    assert result.timed_out is True
    assert result.exit_code != 0
    # Must return promptly after timeout rather than hanging 60s on grandchild-held stdout pipe.
    assert wall_elapsed < 10.0
    assert "parent_started" in result.stdout
    assert "parent_started" in seen_lines

    assert pid_file.exists(), "Grandchild process should have spawned before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Allow brief OS process-table reaping before asserting grandchild is dead.
    deadline = time.monotonic() + 3.0
    while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not _is_pid_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} leaked after timeout"


@pytest.mark.asyncio
async def test_run_managed_process_cancel_kills_grandchild(tmp_path: Path) -> None:
    pid_file = tmp_path / "cancel_grandchild.pid"
    ready_event = asyncio.Event()
    spawner = tmp_path / "spawn_cancel.py"
    spawner.write_text(
        "\n".join(
            [
                "import subprocess, sys, time",
                "from pathlib import Path",
                f"pid_file = Path({str(pid_file)!r})",
                "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])",
                "pid_file.write_text(str(grandchild.pid), encoding='utf-8')",
                "print('ready_for_cancel', flush=True)",
                "time.sleep(60)",
            ]
        ),
        encoding="utf-8",
    )

    def _on_line(line: str) -> None:
        if "ready_for_cancel" in line:
            ready_event.set()

    task = asyncio.create_task(
        run_managed_process(
            [sys.executable, str(spawner)],
            cwd=tmp_path,
            timeout_sec=30.0,
            on_stdout_line=_on_line,
        )
    )
    await asyncio.wait_for(ready_event.wait(), timeout=10.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not _is_pid_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} leaked after cancel"
