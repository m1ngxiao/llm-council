"""SQLite WAL state storage, WSL2 drvfs/9p runtime redirection, diffs, and static exporters."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import posixpath
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
from enum import Enum
from pathlib import Path
from typing import Any

from council.config import DEFAULT_SEATS, PRESETS
from council.schemas import (
    Ballot,
    CodingIterationRecord,
    ConvergenceOutcome,
    DraftDiff,
    DraftVersion,
    ForgeRunRecord,
    GuardInterceptRecord,
    ImplementationBlueprint,
    InitialProposal,
    OutcomeType,
    PipelineStage,
    ProbeAuditResult,
    ProbeReceipt,
    QAIterationRecord,
    RoundBallotRecord,
    SeatRuntimeInfo,
    SessionStatus,
    SessionSummary,
    SessionTrace,
    TokenUsage,
    utc_now_iso,
)

DEFAULT_RUNTIME_CACHE_DIR = Path.home() / ".cache" / "llm-council" / "runtime"
WAR_ROOM_TEMPLATE_PATH = Path(__file__).resolve().parent / "ui" / "war_room.html"
_MINIMAL_WAR_ROOM_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>LLM Council War Room</title>
</head>
<body>
  <main id="app"><h1>LLM Council Static Archive</h1></main>
  <script id="council-static-payload" type="application/json"></script>
</body>
</html>
"""

_STATIC_PAYLOAD_RE = re.compile(
    r'(<script\b[^>]*\bid=["\']council-static-payload["\'][^>]*>)(.*?)(</script>)',
    flags=re.IGNORECASE | re.DOTALL,
)
_CLOSING_BODY_RE = re.compile(r"(</body>)", flags=re.IGNORECASE)
_CLOSING_HTML_RE = re.compile(r"(</html>)", flags=re.IGNORECASE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    workspace_dir TEXT NOT NULL,
    question TEXT NOT NULL,
    preset TEXT NOT NULL,
    pareto_bias TEXT NOT NULL DEFAULT 'maintainability_first',
    status TEXT NOT NULL DEFAULT 'RUNNING',
    outcome_type TEXT,
    active_branch TEXT NOT NULL DEFAULT 'main',
    outcome_json TEXT,
    final_markdown TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS seat_sessions (
    session_id TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    cli_type TEXT NOT NULL,
    model_id TEXT NOT NULL,
    role_title TEXT NOT NULL DEFAULT '',
    remote_session_id TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, seat_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS initial_proposals (
    session_id TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    blind_alias TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL,
    content TEXT NOT NULL,
    unverified_blockers_json TEXT NOT NULL DEFAULT '[]',
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    usage_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, seat_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS round_ballots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    blind_alias TEXT NOT NULL,
    verdict TEXT NOT NULL,
    ballot_json TEXT NOT NULL,
    guard_intercepted INTEGER NOT NULL DEFAULT 0,
    guard_note TEXT NOT NULL DEFAULT '',
    original_ballot_json TEXT,
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    UNIQUE (session_id, round_num, seat_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS guard_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    seat_id TEXT NOT NULL,
    blind_alias TEXT NOT NULL,
    violations_json TEXT NOT NULL DEFAULT '[]',
    original_ballot_json TEXT NOT NULL DEFAULT '{}',
    resolved_after_retry INTEGER NOT NULL DEFAULT 0,
    UNIQUE (session_id, round_num, seat_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS draft_versions (
    session_id TEXT NOT NULL,
    version_num INTEGER NOT NULL,
    label TEXT NOT NULL,
    author_model TEXT NOT NULL,
    changelog TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, version_num),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS empirical_probes (
    probe_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    triggered_by TEXT NOT NULL,
    title TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    script_code TEXT NOT NULL,
    command TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    stdout_text TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    audit_json TEXT NOT NULL,
    retried_after_rejection INTEGER NOT NULL DEFAULT 0,
    empirical_verdict TEXT NOT NULL DEFAULT 'CONFIRMED',
    PRIMARY KEY (session_id, probe_id),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS forge_runs (
    session_id TEXT PRIMARY KEY,
    current_stage TEXT NOT NULL DEFAULT 'STAGE1_COUNCIL',
    architect_model TEXT NOT NULL DEFAULT 'gemini-4-neon',
    architect_effort TEXT NOT NULL DEFAULT 'xhigh',
    coder_model TEXT NOT NULL DEFAULT 'deepseek-flash',
    coder_effort TEXT NOT NULL DEFAULT 'max',
    qa_model TEXT NOT NULL DEFAULT 'gpt-6.3-astra',
    qa_effort TEXT NOT NULL DEFAULT 'max',
    max_fix_loops INTEGER NOT NULL DEFAULT 3,
    pause_on_pareto INTEGER NOT NULL DEFAULT 0,
    pause_after_stage1 INTEGER NOT NULL DEFAULT 0,
    pause_after_blueprint INTEGER NOT NULL DEFAULT 0,
    worktree_dir TEXT NOT NULL DEFAULT '',
    branch_name TEXT NOT NULL DEFAULT '',
    final_diff TEXT NOT NULL DEFAULT '',
    applied_to_workspace INTEGER NOT NULL DEFAULT 0,
    applied_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS forge_blueprints (
    session_id TEXT NOT NULL,
    version_num INTEGER NOT NULL,
    blueprint_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, version_num),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS forge_coding_iterations (
    session_id TEXT NOT NULL,
    iteration_num INTEGER NOT NULL,
    record_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, iteration_num),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS forge_qa_iterations (
    session_id TEXT NOT NULL,
    iteration_num INTEGER NOT NULL,
    record_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, iteration_num),
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);
"""


def _enum_str(value: Enum | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def _atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text to dest via same-directory temp file + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_copy_file(src: Path, dest: Path) -> None:
    """Atomically copy src to dest via same-directory temp file + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as dst_handle:
            tmp_path = Path(dst_handle.name)
            with src.open("rb") as src_handle:
                shutil.copyfileobj(src_handle, dst_handle, length=1024 * 1024)
            dst_handle.flush()
            os.fsync(dst_handle.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def is_wsl_drvfs_mount(path: Path | str, mounts_content: str | None = None) -> bool:
    """Detect whether path resides on a Linux/WSL /mnt/* filesystem backed by drvfs or 9p.

    When ``mounts_content`` is None, reads ``/proc/mounts`` on Linux hosts (and returns
    False on non-Linux hosts). When ``mounts_content`` is supplied explicitly, parses it
    directly without calling host-OS path resolution for deterministic cross-platform tests.
    """
    if mounts_content is None:
        if sys.platform != "linux":
            return False
        try:
            mounts_text = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        try:
            resolved = os.path.realpath(str(path))
        except OSError:
            resolved = os.path.abspath(str(path))
        posix_target = posixpath.normpath(resolved.replace("\\", "/"))
    else:
        mounts_text = mounts_content
        posix_target = posixpath.normpath(str(path).replace("\\", "/"))

    if not posix_target.startswith("/"):
        return False

    best_mount = ""
    best_fstype = ""

    for raw_line in mounts_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue

        mount_point = posixpath.normpath(parts[1].replace("\\040", " "))
        fs_type = parts[2].lower()

        if mount_point == "/":
            matched = posix_target.startswith("/")
        else:
            matched = posix_target == mount_point or posix_target.startswith(mount_point + "/")

        if matched and len(mount_point) > len(best_mount):
            best_mount = mount_point
            best_fstype = fs_type

    if best_fstype not in {"drvfs", "9p"}:
        return False

    return (
        best_mount == "/mnt"
        or best_mount.startswith("/mnt/")
        or posix_target == "/mnt"
        or posix_target.startswith("/mnt/")
    )


def compute_draft_diffs(drafts: list[DraftVersion]) -> list[DraftDiff]:
    """Build structured line-level diffs between consecutive draft versions."""
    ordered = sorted(drafts, key=lambda item: item.version_num)
    if len(ordered) < 2:
        return []

    diffs: list[DraftDiff] = []
    for prev_draft, curr_draft in zip(ordered, ordered[1:]):
        old_lines = prev_draft.content.splitlines()
        new_lines = curr_draft.content.splitlines()
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)

        hunks: list[dict[str, Any]] = []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for offset in range(i2 - i1):
                    hunks.append(
                        {
                            "type": "equal",
                            "old_line": i1 + offset + 1,
                            "new_line": j1 + offset + 1,
                            "text": old_lines[i1 + offset],
                        }
                    )
            elif tag == "delete":
                for idx in range(i1, i2):
                    hunks.append(
                        {
                            "type": "delete",
                            "old_line": idx + 1,
                            "new_line": None,
                            "text": old_lines[idx],
                        }
                    )
            elif tag == "insert":
                for idx in range(j1, j2):
                    hunks.append(
                        {
                            "type": "add",
                            "old_line": None,
                            "new_line": idx + 1,
                            "text": new_lines[idx],
                        }
                    )
            elif tag == "replace":
                for idx in range(i1, i2):
                    hunks.append(
                        {
                            "type": "delete",
                            "old_line": idx + 1,
                            "new_line": None,
                            "text": old_lines[idx],
                        }
                    )
                for idx in range(j1, j2):
                    hunks.append(
                        {
                            "type": "add",
                            "old_line": None,
                            "new_line": idx + 1,
                            "text": new_lines[idx],
                        }
                    )

        diffs.append(
            DraftDiff(
                from_version=prev_draft.version_num,
                to_version=curr_draft.version_num,
                from_label=prev_draft.label,
                to_label=curr_draft.label,
                changelog=curr_draft.changelog,
                hunks=hunks,
            )
        )
    return diffs


def render_obsidian_forge_markdown(trace: SessionTrace) -> str:
    """Render an Obsidian-ready Markdown ledger summarizing all 4 Forge pipeline stages."""
    forge = trace.forge
    date_prefix = (trace.created_at or utc_now_iso())[:10]
    stage_str = forge.current_stage.value if forge else "REVIEW_ONLY"
    safe_q = trace.question.replace('"', '\\"').replace("\n", " ").strip()

    lines: list[str] = [
        "---",
        f'title: "{safe_q[:120]}"',
        f"date: {date_prefix}",
        f"session_id: {trace.session_id}",
        f"preset: {trace.preset}",
        f"status: {trace.status.value}",
        f"forge_stage: {stage_str}",
        "tags:",
        "  - llm-council",
        "  - adr",
        "  - forge-pipeline",
        "---",
        "",
        f"# 四阶段异构研发复盘：{trace.question}",
        "",
    ]

    if forge is not None:
        lines.extend(
            [
                "## 0. 流水线模型配置总览",
                "",
                "| 阶段 | 角色 | 模型与档位 | 当前状态 |",
                "| :--- | :--- | :--- | :--- |",
                f"| Stage 1 | 三巨头去名盲审 | `{trace.preset}` | `{trace.outcome_type.value if trace.outcome_type else trace.status.value}` |",
                f"| Stage 2 | 施工图强契约编译 | `{forge.architect_model}` (`{forge.architect_effort}`) | 共编译 {len(forge.blueprint_versions)} 版 |",
                f"| Stage 3 | 隔离工作树高吞吐编码 | `{forge.coder_model}` (`{forge.coder_effort}`) | 共迭代 {len(forge.coding_iterations)} 轮 |",
                f"| Stage 4 | 测改分离对抗验收 | `{forge.qa_model}` (`{forge.qa_effort}`) | 共核验 {len(forge.qa_iterations)} 轮 (`{stage_str}`) |",
                "",
            ]
        )

    lines.extend(
        [
            "---",
            "",
            "## Stage 1：架构共识决策（ADR）",
            "",
            trace.final_markdown.strip() or "_（尚未生成终版 ADR）_",
            "",
        ]
    )

    if forge is not None and forge.blueprint_versions:
        bp = forge.blueprint_versions[-1]
        lines.extend(
            [
                "---",
                "",
                f"## Stage 2：代码施工图契约（{bp.blueprint_title}）",
                "",
                bp.architecture_summary.strip(),
                "",
                "### 文件变更契约",
                "",
            ]
        )
        for tf in bp.target_files:
            sigs = ", ".join(f"`{s}`" for s in tf.interface_signatures) if tf.interface_signatures else "无新增公开签名"
            lines.append(f"- **`{tf.path}`** (`{tf.action}`)：{tf.purpose}（接口：{sigs}）")
        lines.append("")

        if bp.invariants:
            lines.extend(["### 严禁破坏的不变量（Invariants）", ""])
            for inv in bp.invariants:
                lines.append(f"- {inv}")
            lines.append("")

    if forge is not None and forge.coding_iterations:
        last_code = forge.coding_iterations[-1]
        changed = ", ".join(f"`{f}`" for f in last_code.changed_files) or "无"
        lines.extend(
            [
                "---",
                "",
                f"## Stage 3：隔离工作树编码回执（第 {last_code.iteration_num} 轮）",
                "",
                f"- **隔离分支**：`{last_code.branch_name or forge.branch_name}`",
                f"- **选定网关路由**：`{last_code.route_name}` (`{last_code.base_url}`)",
                f"- **变更文件**：{changed}",
                f"- **静态检查**：`{'PASS' if last_code.static_check_passed else 'FAIL'}`",
                f"- **编码摘要**：{last_code.coder_summary}",
                "",
            ]
        )

    if forge is not None and forge.qa_iterations:
        last_qa = forge.qa_iterations[-1]
        v = last_qa.verdict
        lines.extend(
            [
                "---",
                "",
                f"## Stage 4：对抗测试与风险核销（结论：`{v.verdict.value}`）",
                "",
                f"- **验收摘要**：{v.summary}",
                f"- **执行测试命令**：{', '.join(f'`{c}`' for c in v.test_commands_run) or '无'}",
                f"- **测试全绿灯**：`{v.all_tests_passed}`",
                f"- **业务代码防篡改校验**：`{'拦截并回滚偷改: ' + ', '.join(last_qa.tampered_files_reverted) if last_qa.src_tamper_detected else '通过 (src/ 零篡改)'}`",
                "",
            ]
        )
        if v.risk_verifications:
            lines.extend(
                [
                    "### 残余边界风险测试核销表",
                    "",
                    "| 风险项 | 核销状态 | 测试实测证据 |",
                    "| :--- | :---: | :--- |",
                ]
            )
            for rv in v.risk_verifications:
                mark = "PASS" if rv.verified else "UNVERIFIED"
                ev = rv.evidence.replace("\n", " ").replace("|", "\\|")
                rk = rv.risk_summary.replace("\n", " ").replace("|", "\\|")
                lines.append(f"| {rk} | `{mark}` | {ev} |")
            lines.append("")

        if v.test_output_excerpt.strip():
            lines.extend(
                [
                    "### 测试终端输出摘录",
                    "",
                    "```text",
                    v.test_output_excerpt.strip(),
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).strip() + "\n"


def render_static_war_room_html(template_html: str, trace: SessionTrace) -> str:
    """Inject a serialized SessionTrace into war_room.html with safe script-tag escaping."""
    raw_json = json.dumps(trace.model_dump(mode="json"), ensure_ascii=False)
    safe_json = (
        raw_json.replace("</", "<\\/")
        .replace("<!--", "\\u003c!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    if _STATIC_PAYLOAD_RE.search(template_html):
        return _STATIC_PAYLOAD_RE.sub(
            lambda m: f"{m.group(1)}{safe_json}{m.group(3)}",
            template_html,
            count=1,
        )

    injected_tag = f'<script id="council-static-payload" type="application/json">{safe_json}</script>'
    if _CLOSING_BODY_RE.search(template_html):
        return _CLOSING_BODY_RE.sub(
            lambda m: f"{injected_tag}\n{m.group(1)}",
            template_html,
            count=1,
        )
    if _CLOSING_HTML_RE.search(template_html):
        return _CLOSING_HTML_RE.sub(
            lambda m: f"{injected_tag}\n{m.group(1)}",
            template_html,
            count=1,
        )
    return f"{template_html}\n{injected_tag}\n"


def load_war_room_html() -> str:
    """Embed only built-in defaults, never a user's provider settings, in the shared shell."""
    template = WAR_ROOM_TEMPLATE_PATH.read_text(encoding="utf-8")
    defaults = {
        "seats": {k: v.model_dump(mode="json") for k, v in DEFAULT_SEATS.items()},
        "presets": {k: v.model_dump(mode="json") for k, v in PRESETS.items()},
    }
    data = json.dumps(defaults, ensure_ascii=False).replace("<", "\\u003c")
    return template.replace("/*COUNCIL_DEFAULTS*/{}", data, 1)


def _load_default_war_room_template() -> str:
    try:
        return load_war_room_html()
    except FileNotFoundError:
        return _MINIMAL_WAR_ROOM_TEMPLATE


class CouncilStorage:
    """SQLite WAL state store with WSL2 runtime redirection and atomic archive sync."""

    def __init__(
        self,
        db_path: Path,
        runtime_cache_dir: Path | None = None,
        force_wsl_redirect: bool | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self.archive_db_path = Path(db_path)

        if force_wsl_redirect is None:
            self.wsl_redirected = is_wsl_drvfs_mount(self.archive_db_path)
        else:
            self.wsl_redirected = bool(force_wsl_redirect)

        if self.wsl_redirected:
            cache_dir = Path(runtime_cache_dir) if runtime_cache_dir is not None else DEFAULT_RUNTIME_CACHE_DIR
            cache_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(str(self.archive_db_path).encode("utf-8")).hexdigest()[:8]
            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", self.archive_db_path.stem).strip("_") or "council"
            self.active_db_path = cache_dir / f"{stem}-{digest}.db"
            # Seed local runtime DB from existing archive DB when resuming after cache clear.
            if self.archive_db_path.exists() and not self.active_db_path.exists():
                _atomic_copy_file(self.archive_db_path, self.active_db_path)
        else:
            self.active_db_path = self.archive_db_path
            self.active_db_path.parent.mkdir(parents=True, exist_ok=True)

        self.db_path = self.active_db_path
        self._conn = sqlite3.connect(
            str(self.active_db_path),
            timeout=5.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self._init_schema()

    @classmethod
    def for_workspace(
        cls,
        workspace_dir: Path,
        session_id: str | None = None,
        out_dir: Path | None = None,
        runtime_cache_dir: Path | None = None,
        force_wsl_redirect: bool | None = None,
    ) -> CouncilStorage:
        """Create a CouncilStorage bound to a workspace's .council/ or explicit out_dir."""
        ws = Path(workspace_dir)
        if out_dir is not None:
            base_dir = Path(out_dir)
        elif session_id is not None:
            base_dir = ws / ".council" / session_id
        else:
            base_dir = ws / ".council"

        db_filename = f"{session_id}.db" if session_id else "council.db"
        return cls(
            db_path=base_dir / db_filename,
            runtime_cache_dir=runtime_cache_dir,
            force_wsl_redirect=force_wsl_redirect,
        )

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the active SQLite connection."""
        return self._conn

    def __enter__(self) -> CouncilStorage:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

    def _init_schema(self) -> None:
        with self._lock:
            with self._conn:
                self._conn.executescript(_SCHEMA_SQL)
                cols = {
                    row["name"]
                    for row in self._conn.execute("PRAGMA table_info(forge_runs);").fetchall()
                }
                if "pause_after_stage1" not in cols:
                    self._conn.execute(
                        "ALTER TABLE forge_runs ADD COLUMN pause_after_stage1 INTEGER NOT NULL DEFAULT 0;"
                    )
                if "pause_after_blueprint" not in cols:
                    self._conn.execute(
                        "ALTER TABLE forge_runs ADD COLUMN pause_after_blueprint INTEGER NOT NULL DEFAULT 0;"
                    )

    def create_session(
        self,
        session_id: str,
        workspace_dir: str | Path,
        question: str,
        preset: str,
        pareto_bias: str = "maintainability_first",
        status: SessionStatus = SessionStatus.RUNNING,
    ) -> None:
        """Create or idempotently update a deliberation session row."""
        now = utc_now_iso()
        bias_str = _enum_str(pareto_bias) or "maintainability_first"
        status_str = _enum_str(status) or SessionStatus.RUNNING.value

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, created_at, updated_at, workspace_dir,
                        question, preset, pareto_bias, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        updated_at = excluded.updated_at,
                        workspace_dir = excluded.workspace_dir,
                        question = excluded.question,
                        preset = excluded.preset,
                        pareto_bias = excluded.pareto_bias,
                        status = excluded.status
                    """,
                    (
                        session_id,
                        now,
                        now,
                        str(workspace_dir),
                        question,
                        preset,
                        bias_str,
                        status_str,
                    ),
                )

    def update_session_status(
        self,
        session_id: str,
        status: SessionStatus,
        outcome_type: OutcomeType | None = None,
        active_branch: str = "main",
        final_markdown: str = "",
        outcome: ConvergenceOutcome | None = None,
    ) -> None:
        """Update session lifecycle status, outcome metadata, active Pareto branch, and final ADR."""
        now = utc_now_iso()
        status_str = _enum_str(status) or SessionStatus.RUNNING.value
        resolved_outcome_type = _enum_str(
            outcome_type if outcome_type is not None else (outcome.outcome_type if outcome is not None else None)
        )
        resolved_branch = (
            active_branch
            if active_branch != "main"
            else (outcome.active_branch if outcome is not None else active_branch)
        )
        resolved_markdown = (
            final_markdown
            if final_markdown
            else (outcome.final_markdown if outcome is not None else "")
        )
        outcome_json = outcome.model_dump_json() if outcome is not None else None

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET updated_at = ?,
                        status = ?,
                        outcome_type = COALESCE(?, outcome_type),
                        active_branch = ?,
                        outcome_json = COALESCE(?, outcome_json),
                        final_markdown = CASE WHEN ? != '' THEN ? ELSE final_markdown END
                    WHERE session_id = ?
                    """,
                    (
                        now,
                        status_str,
                        resolved_outcome_type,
                        resolved_branch,
                        outcome_json,
                        resolved_markdown,
                        resolved_markdown,
                        session_id,
                    ),
                )

    def upsert_seat_session(self, session_id: str, seat: SeatRuntimeInfo) -> None:
        """Idempotently persist seat metadata, remote conversation/thread ID, and token ledger."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO seat_sessions (
                        session_id, seat_id, display_name, cli_type, model_id,
                        role_title, remote_session_id,
                        input_tokens, cached_tokens, output_tokens
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, seat_id) DO UPDATE SET
                        display_name = excluded.display_name,
                        cli_type = excluded.cli_type,
                        model_id = excluded.model_id,
                        role_title = excluded.role_title,
                        remote_session_id = excluded.remote_session_id,
                        input_tokens = excluded.input_tokens,
                        cached_tokens = excluded.cached_tokens,
                        output_tokens = excluded.output_tokens
                    """,
                    (
                        session_id,
                        seat.seat_id,
                        seat.display_name,
                        seat.cli_type,
                        seat.model_id,
                        seat.role_title,
                        seat.remote_session_id,
                        seat.usage.input_tokens,
                        seat.usage.cached_tokens,
                        seat.usage.output_tokens,
                    ),
                )

    def save_initial_proposal(self, session_id: str, proposal: InitialProposal) -> None:
        """Idempotently persist a Round 1 blind independent architecture proposal."""
        blockers_json = json.dumps(proposal.unverified_blockers, ensure_ascii=False)
        usage_json = proposal.usage.model_dump_json()

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO initial_proposals (
                        session_id, seat_id, blind_alias, model_id, content,
                        unverified_blockers_json, elapsed_sec, usage_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, seat_id) DO UPDATE SET
                        blind_alias = excluded.blind_alias,
                        model_id = excluded.model_id,
                        content = excluded.content,
                        unverified_blockers_json = excluded.unverified_blockers_json,
                        elapsed_sec = excluded.elapsed_sec,
                        usage_json = excluded.usage_json
                    """,
                    (
                        session_id,
                        proposal.seat_id,
                        proposal.blind_alias,
                        proposal.model_id,
                        proposal.content,
                        blockers_json,
                        proposal.elapsed_sec,
                        usage_json,
                    ),
                )

    def save_round_ballot(self, record: RoundBallotRecord) -> None:
        """Idempotently persist a seat's structured ballot for a given round."""
        ballot_json = record.ballot.model_dump_json()
        original_json = (
            json.dumps(record.original_ballot, ensure_ascii=False)
            if record.original_ballot is not None
            else None
        )

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO round_ballots (
                        session_id, round_num, seat_id, blind_alias, verdict,
                        ballot_json, guard_intercepted, guard_note,
                        original_ballot_json, elapsed_sec
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, round_num, seat_id) DO UPDATE SET
                        blind_alias = excluded.blind_alias,
                        verdict = excluded.verdict,
                        ballot_json = excluded.ballot_json,
                        guard_intercepted = excluded.guard_intercepted,
                        guard_note = excluded.guard_note,
                        original_ballot_json = excluded.original_ballot_json,
                        elapsed_sec = excluded.elapsed_sec
                    """,
                    (
                        record.session_id,
                        record.round_num,
                        record.seat_id,
                        record.blind_alias,
                        record.ballot.verdict.value,
                        ballot_json,
                        1 if record.guard_intercepted else 0,
                        record.guard_note,
                        original_json,
                        record.elapsed_sec,
                    ),
                )

    def save_guard_event(self, record: GuardInterceptRecord) -> None:
        """Idempotently persist a SycophancyGuard intercept audit event."""
        violations_json = json.dumps(record.violations, ensure_ascii=False)
        original_json = json.dumps(record.original_ballot, ensure_ascii=False)

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO guard_events (
                        session_id, round_num, seat_id, blind_alias,
                        violations_json, original_ballot_json, resolved_after_retry
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, round_num, seat_id) DO UPDATE SET
                        blind_alias = excluded.blind_alias,
                        violations_json = excluded.violations_json,
                        original_ballot_json = excluded.original_ballot_json,
                        resolved_after_retry = excluded.resolved_after_retry
                    """,
                    (
                        record.session_id,
                        record.round_num,
                        record.seat_id,
                        record.blind_alias,
                        violations_json,
                        original_json,
                        1 if record.resolved_after_retry else 0,
                    ),
                )

    def save_draft_version(self, draft: DraftVersion) -> None:
        """Idempotently persist an evolving consensus draft snapshot."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO draft_versions (
                        session_id, version_num, label, author_model,
                        changelog, content, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, version_num) DO UPDATE SET
                        label = excluded.label,
                        author_model = excluded.author_model,
                        changelog = excluded.changelog,
                        content = excluded.content,
                        created_at = excluded.created_at
                    """,
                    (
                        draft.session_id,
                        draft.version_num,
                        draft.label,
                        draft.author_model,
                        draft.changelog,
                        draft.content,
                        draft.created_at,
                    ),
                )

    def save_probe_receipt(self, receipt: ProbeReceipt) -> None:
        """Idempotently persist an isolated sandbox probe receipt and Sol audit result."""
        metrics_json = json.dumps(receipt.metrics, ensure_ascii=False)
        audit_json = receipt.audit.model_dump_json()

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO empirical_probes (
                        probe_id, session_id, round_num, triggered_by,
                        title, hypothesis, script_code, command,
                        exit_code, stdout_text, metrics_json, audit_json,
                        retried_after_rejection, empirical_verdict
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, probe_id) DO UPDATE SET
                        round_num = excluded.round_num,
                        triggered_by = excluded.triggered_by,
                        title = excluded.title,
                        hypothesis = excluded.hypothesis,
                        script_code = excluded.script_code,
                        command = excluded.command,
                        exit_code = excluded.exit_code,
                        stdout_text = excluded.stdout_text,
                        metrics_json = excluded.metrics_json,
                        audit_json = excluded.audit_json,
                        retried_after_rejection = excluded.retried_after_rejection,
                        empirical_verdict = excluded.empirical_verdict
                    """,
                    (
                        receipt.probe_id,
                        receipt.session_id,
                        receipt.round_num,
                        receipt.triggered_by,
                        receipt.title,
                        receipt.hypothesis,
                        receipt.script_code,
                        receipt.command,
                        receipt.exit_code,
                        receipt.stdout_text,
                        metrics_json,
                        audit_json,
                        1 if receipt.retried_after_rejection else 0,
                        receipt.empirical_verdict,
                    ),
                )

    def save_forge_run(self, forge: ForgeRunRecord) -> None:
        """Idempotently persist 4-stage Forge pipeline metadata, blueprints, coding passes, and QA verdicts."""
        now = utc_now_iso()
        stage_str = _enum_str(forge.current_stage) or PipelineStage.STAGE1_COUNCIL.value

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO forge_runs (
                        session_id, current_stage, architect_model, architect_effort,
                        coder_model, coder_effort, qa_model, qa_effort,
                        max_fix_loops, pause_on_pareto, pause_after_stage1, pause_after_blueprint,
                        worktree_dir, branch_name, final_diff, applied_to_workspace, applied_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        current_stage = excluded.current_stage,
                        architect_model = excluded.architect_model,
                        architect_effort = excluded.architect_effort,
                        coder_model = excluded.coder_model,
                        coder_effort = excluded.coder_effort,
                        qa_model = excluded.qa_model,
                        qa_effort = excluded.qa_effort,
                        max_fix_loops = excluded.max_fix_loops,
                        pause_on_pareto = excluded.pause_on_pareto,
                        pause_after_stage1 = excluded.pause_after_stage1,
                        pause_after_blueprint = excluded.pause_after_blueprint,
                        worktree_dir = excluded.worktree_dir,
                        branch_name = excluded.branch_name,
                        final_diff = excluded.final_diff,
                        applied_to_workspace = excluded.applied_to_workspace,
                        applied_at = excluded.applied_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        forge.session_id,
                        stage_str,
                        forge.architect_model,
                        forge.architect_effort,
                        forge.coder_model,
                        forge.coder_effort,
                        forge.qa_model,
                        forge.qa_effort,
                        int(forge.max_fix_loops),
                        1 if forge.pause_on_pareto else 0,
                        1 if forge.pause_after_stage1 else 0,
                        1 if forge.pause_after_blueprint else 0,
                        forge.worktree_dir,
                        forge.branch_name,
                        forge.final_diff,
                        1 if forge.applied_to_workspace else 0,
                        forge.applied_at,
                        now,
                    ),
                )

                for idx, bp in enumerate(forge.blueprint_versions, start=1):
                    self._conn.execute(
                        """
                        INSERT INTO forge_blueprints (session_id, version_num, blueprint_json, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(session_id, version_num) DO UPDATE SET
                            blueprint_json = excluded.blueprint_json
                        """,
                        (forge.session_id, idx, bp.model_dump_json(), now),
                    )

                for coding_rec in forge.coding_iterations:
                    self._conn.execute(
                        """
                        INSERT INTO forge_coding_iterations (session_id, iteration_num, record_json, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(session_id, iteration_num) DO UPDATE SET
                            record_json = excluded.record_json
                        """,
                        (
                            forge.session_id,
                            coding_rec.iteration_num,
                            coding_rec.model_dump_json(),
                            coding_rec.created_at,
                        ),
                    )

                for qa_rec in forge.qa_iterations:
                    self._conn.execute(
                        """
                        INSERT INTO forge_qa_iterations (session_id, iteration_num, record_json, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(session_id, iteration_num) DO UPDATE SET
                            record_json = excluded.record_json
                        """,
                        (
                            forge.session_id,
                            qa_rec.iteration_num,
                            qa_rec.model_dump_json(),
                            qa_rec.created_at,
                        ),
                    )

    def load_forge_run(self, session_id: str) -> ForgeRunRecord | None:
        """Load persisted 4-stage Forge pipeline record if this session is a Forge run."""
        with self._lock:
            run_row = self._conn.execute(
                "SELECT * FROM forge_runs WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if run_row is None:
                return None

            bp_rows = self._conn.execute(
                "SELECT blueprint_json FROM forge_blueprints WHERE session_id = ? ORDER BY version_num ASC",
                (session_id,),
            ).fetchall()
            coding_rows = self._conn.execute(
                "SELECT record_json FROM forge_coding_iterations WHERE session_id = ? ORDER BY iteration_num ASC",
                (session_id,),
            ).fetchall()
            qa_rows = self._conn.execute(
                "SELECT record_json FROM forge_qa_iterations WHERE session_id = ? ORDER BY iteration_num ASC",
                (session_id,),
            ).fetchall()

        return ForgeRunRecord(
            session_id=run_row["session_id"],
            enabled=True,
            current_stage=PipelineStage(run_row["current_stage"]),
            architect_model=run_row["architect_model"],
            architect_effort=run_row["architect_effort"],
            coder_model=run_row["coder_model"],
            coder_effort=run_row["coder_effort"],
            qa_model=run_row["qa_model"],
            qa_effort=run_row["qa_effort"],
            max_fix_loops=int(run_row["max_fix_loops"]),
            pause_on_pareto=bool(run_row["pause_on_pareto"]),
            pause_after_stage1=bool(run_row["pause_after_stage1"]) if "pause_after_stage1" in run_row.keys() else False,
            pause_after_blueprint=bool(run_row["pause_after_blueprint"]) if "pause_after_blueprint" in run_row.keys() else False,
            worktree_dir=run_row["worktree_dir"],
            branch_name=run_row["branch_name"],
            blueprint_versions=[
                ImplementationBlueprint.model_validate_json(r["blueprint_json"])
                for r in bp_rows
            ],
            coding_iterations=[
                CodingIterationRecord.model_validate_json(r["record_json"])
                for r in coding_rows
            ],
            qa_iterations=[
                QAIterationRecord.model_validate_json(r["record_json"])
                for r in qa_rows
            ],
            final_diff=run_row["final_diff"],
            applied_to_workspace=bool(run_row["applied_to_workspace"]),
            applied_at=run_row["applied_at"],
        )

    def list_sessions(self) -> list[SessionSummary]:
        """Return all persisted sessions ordered newest-first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    s.session_id,
                    s.created_at,
                    s.workspace_dir,
                    s.question,
                    s.preset,
                    s.status,
                    s.outcome_type,
                    s.active_branch,
                    s.outcome_json,
                    fr.current_stage AS forge_stage,
                    COALESCE(
                        (SELECT MAX(rb.round_num) FROM round_ballots rb WHERE rb.session_id = s.session_id),
                        0
                    ) AS max_ballot_round,
                    (SELECT COUNT(*) FROM initial_proposals ip WHERE ip.session_id = s.session_id) AS proposal_count
                FROM sessions s
                LEFT JOIN forge_runs fr ON fr.session_id = s.session_id
                ORDER BY s.created_at DESC, s.rowid DESC
                """
            ).fetchall()

        summaries: list[SessionSummary] = []
        for row in rows:
            rounds_completed = 0
            if row["outcome_json"]:
                try:
                    parsed_outcome = json.loads(row["outcome_json"])
                    if isinstance(parsed_outcome, dict):
                        rounds_completed = int(parsed_outcome.get("rounds_completed", 0) or 0)
                except (ValueError, TypeError):
                    rounds_completed = 0
            if rounds_completed <= 0:
                max_round = int(row["max_ballot_round"] or 0)
                if max_round > 0:
                    rounds_completed = max_round
                elif int(row["proposal_count"] or 0) > 0:
                    rounds_completed = 1

            forge_stage_val = row["forge_stage"]
            summaries.append(
                SessionSummary(
                    session_id=row["session_id"],
                    created_at=row["created_at"],
                    workspace_dir=row["workspace_dir"],
                    question=row["question"],
                    preset=row["preset"],
                    status=SessionStatus(row["status"]),
                    outcome_type=OutcomeType(row["outcome_type"]) if row["outcome_type"] else None,
                    active_branch=row["active_branch"],
                    rounds_completed=rounds_completed,
                    is_forge=bool(forge_stage_val),
                    forge_stage=PipelineStage(forge_stage_val) if forge_stage_val else None,
                )
            )
        return summaries

    def load_session_trace(self, session_id: str) -> SessionTrace | None:
        """Load the full SessionTrace including seats, proposals, ballots, guards, probes, drafts, and diffs."""
        with self._lock:
            sess_row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if sess_row is None:
                return None

            seat_rows = self._conn.execute(
                "SELECT * FROM seat_sessions WHERE session_id = ? ORDER BY rowid ASC",
                (session_id,),
            ).fetchall()
            proposal_rows = self._conn.execute(
                "SELECT * FROM initial_proposals WHERE session_id = ? ORDER BY rowid ASC",
                (session_id,),
            ).fetchall()
            ballot_rows = self._conn.execute(
                "SELECT * FROM round_ballots WHERE session_id = ? ORDER BY round_num ASC, id ASC",
                (session_id,),
            ).fetchall()
            guard_rows = self._conn.execute(
                "SELECT * FROM guard_events WHERE session_id = ? ORDER BY round_num ASC, id ASC",
                (session_id,),
            ).fetchall()
            probe_rows = self._conn.execute(
                "SELECT * FROM empirical_probes WHERE session_id = ? ORDER BY round_num ASC, probe_id ASC",
                (session_id,),
            ).fetchall()
            draft_rows = self._conn.execute(
                "SELECT * FROM draft_versions WHERE session_id = ? ORDER BY version_num ASC",
                (session_id,),
            ).fetchall()

        seats = [
            SeatRuntimeInfo(
                seat_id=row["seat_id"],
                display_name=row["display_name"],
                cli_type=row["cli_type"],
                model_id=row["model_id"],
                role_title=row["role_title"],
                remote_session_id=row["remote_session_id"],
                usage=TokenUsage(
                    input_tokens=int(row["input_tokens"]),
                    cached_tokens=int(row["cached_tokens"]),
                    output_tokens=int(row["output_tokens"]),
                ),
            )
            for row in seat_rows
        ]

        proposals = [
            InitialProposal(
                seat_id=row["seat_id"],
                blind_alias=row["blind_alias"],
                model_id=row["model_id"],
                content=row["content"],
                unverified_blockers=json.loads(row["unverified_blockers_json"] or "[]"),
                elapsed_sec=float(row["elapsed_sec"]),
                usage=TokenUsage.model_validate_json(row["usage_json"] or "{}"),
            )
            for row in proposal_rows
        ]

        ballots = [
            RoundBallotRecord(
                session_id=row["session_id"],
                round_num=int(row["round_num"]),
                seat_id=row["seat_id"],
                blind_alias=row["blind_alias"],
                ballot=Ballot.model_validate_json(row["ballot_json"]),
                guard_intercepted=bool(row["guard_intercepted"]),
                guard_note=row["guard_note"],
                original_ballot=(
                    json.loads(row["original_ballot_json"])
                    if row["original_ballot_json"] is not None
                    else None
                ),
                elapsed_sec=float(row["elapsed_sec"]),
            )
            for row in ballot_rows
        ]

        guard_events = [
            GuardInterceptRecord(
                session_id=row["session_id"],
                round_num=int(row["round_num"]),
                seat_id=row["seat_id"],
                blind_alias=row["blind_alias"],
                violations=json.loads(row["violations_json"] or "[]"),
                original_ballot=json.loads(row["original_ballot_json"] or "{}"),
                resolved_after_retry=bool(row["resolved_after_retry"]),
            )
            for row in guard_rows
        ]

        probes = [
            ProbeReceipt(
                probe_id=row["probe_id"],
                session_id=row["session_id"],
                round_num=int(row["round_num"]),
                triggered_by=row["triggered_by"],
                title=row["title"],
                hypothesis=row["hypothesis"],
                script_code=row["script_code"],
                command=row["command"],
                exit_code=int(row["exit_code"]),
                stdout_text=row["stdout_text"],
                metrics=json.loads(row["metrics_json"] or "{}"),
                audit=ProbeAuditResult.model_validate_json(row["audit_json"]),
                retried_after_rejection=bool(row["retried_after_rejection"]),
                empirical_verdict=row["empirical_verdict"],
            )
            for row in probe_rows
        ]

        draft_versions = [
            DraftVersion(
                session_id=row["session_id"],
                version_num=int(row["version_num"]),
                label=row["label"],
                author_model=row["author_model"],
                changelog=row["changelog"],
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in draft_rows
        ]

        draft_diffs = compute_draft_diffs(draft_versions)
        outcome = (
            ConvergenceOutcome.model_validate_json(sess_row["outcome_json"])
            if sess_row["outcome_json"]
            else None
        )

        forge_record = self.load_forge_run(session_id)

        return SessionTrace(
            session_id=sess_row["session_id"],
            created_at=sess_row["created_at"],
            workspace_dir=sess_row["workspace_dir"],
            question=sess_row["question"],
            preset=sess_row["preset"],
            pareto_bias=sess_row["pareto_bias"],
            status=SessionStatus(sess_row["status"]),
            outcome_type=(
                OutcomeType(sess_row["outcome_type"]) if sess_row["outcome_type"] else None
            ),
            active_branch=sess_row["active_branch"],
            seats=seats,
            proposals=proposals,
            ballots=ballots,
            guard_events=guard_events,
            probes=probes,
            draft_versions=draft_versions,
            draft_diffs=draft_diffs,
            outcome=outcome,
            final_markdown=sess_row["final_markdown"],
            forge=forge_record,
        )

    def checkpoint_wal(self) -> tuple[int, int, int]:
        """Run PRAGMA wal_checkpoint(TRUNCATE) and return (busy, log, checkpointed)."""
        with self._lock:
            self._conn.commit()
            row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if row is None:
                return (0, 0, 0)
            return (int(row[0]), int(row[1]), int(row[2]))

    def export_session_bundle(
        self,
        session_id: str,
        out_dir: Path,
        war_room_template: str | None = None,
    ) -> dict[str, Path]:
        """Export FINAL_CONSENSUS.md, council_trace.json, and static war_room.html atomically."""
        trace = self.load_session_trace(session_id)
        if trace is None:
            raise KeyError(f"Session not found: {session_id}")

        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        template = (
            war_room_template
            if war_room_template is not None
            else _load_default_war_room_template()
        )

        md_path = target_dir / "FINAL_CONSENSUS.md"
        json_path = target_dir / "council_trace.json"
        html_path = target_dir / "war_room.html"

        _atomic_write_text(md_path, trace.final_markdown)
        _atomic_write_text(
            json_path,
            json.dumps(trace.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
        _atomic_write_text(html_path, render_static_war_room_html(template, trace))

        exported: dict[str, Path] = {
            "final_consensus": md_path,
            "council_trace": json_path,
            "war_room": html_path,
        }

        if trace.forge is not None:
            if trace.forge.blueprint_versions:
                bp_path = target_dir / "IMPLEMENTATION_BLUEPRINT.json"
                _atomic_write_text(
                    bp_path,
                    json.dumps(
                        trace.forge.blueprint_versions[-1].model_dump(mode="json"),
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
                exported["blueprint"] = bp_path
            if trace.forge.final_diff:
                diff_path = target_dir / "implementation.diff"
                _atomic_write_text(diff_path, trace.forge.final_diff)
                exported["implementation_diff"] = diff_path
            forge_md_path = target_dir / "FORGE_REPORT.md"
            _atomic_write_text(forge_md_path, render_obsidian_forge_markdown(trace))
            exported["forge_report"] = forge_md_path

        return exported

    def checkpoint_and_sync(
        self,
        session_id: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
    ) -> dict[str, Path]:
        """Truncate WAL, atomically sync runtime DB back to archive_db_path on WSL, and export bundle."""
        artifacts: dict[str, Path] = {}
        with self._lock:
            self.checkpoint_wal()
            if self.wsl_redirected:
                _atomic_copy_file(self.active_db_path, self.archive_db_path)
                artifacts["archive_db"] = self.archive_db_path

            if session_id is not None and out_dir is not None:
                bundle = self.export_session_bundle(
                    session_id=session_id,
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )
                artifacts.update(bundle)

        return artifacts

    def close(self) -> None:
        """Close the SQLite connection cleanly (idempotent)."""
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
            self._conn.close()
            self._closed = True
