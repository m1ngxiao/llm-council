"""Cross-platform managed subprocess execution with process-tree teardown."""

from __future__ import annotations

import asyncio
import codecs
import inspect
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_READ_CHUNK_BYTES = 65536
_STREAM_READER_LIMIT = 16 * 1024 * 1024


@dataclass(slots=True)
class ProcessResult:
    """Result returned by run_managed_process."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    elapsed_sec: float


async def _invoke_line_callback(callback: Callable[[str], Any], line: str) -> None:
    """Invoke a sync or async line callback safely."""
    result = callback(line)
    if inspect.isawaitable(result):
        await result


async def _drain_stream(
    stream: asyncio.StreamReader | None,
    chunks: list[str],
    on_line: Callable[[str], Any] | None,
    on_activity: Callable[[], None] | None = None,
) -> None:
    """Incrementally decode UTF-8 chunks without line-length limits and emit lines."""
    if stream is None:
        return

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""

    while True:
        data = await stream.read(_READ_CHUNK_BYTES)
        if not data:
            break
        if on_activity is not None:
            on_activity()
        text = decoder.decode(data, final=False)
        if not text:
            continue
        chunks.append(text)
        if on_line is not None:
            pending += text
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                await _invoke_line_callback(on_line, line.rstrip("\r"))

    tail = decoder.decode(b"", final=True)
    if tail:
        chunks.append(tail)
        if on_line is not None:
            pending += tail

    if on_line is not None and pending:
        await _invoke_line_callback(on_line, pending.rstrip("\r"))


async def _terminate_process_tree(
    proc: asyncio.subprocess.Process,
    grace_sec: float = 1.0,
) -> None:
    """Forcefully tear down a child process and all its descendants."""
    pid = proc.pid
    if pid is None:
        return

    if os.name == "nt":
        # Kill the entire process tree on Windows so grandchild processes release pipes.
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                try:
                    killer.kill()
                except ProcessLookupError:
                    pass
                await killer.wait()
        except OSError:
            pass

        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass
    else:
        # POSIX: proc was spawned with start_new_session=True, so pgid == proc.pid.
        killpg = getattr(os, "killpg", None)
        sigterm = getattr(signal, "SIGTERM", None)
        sigkill = getattr(signal, "SIGKILL", None)

        if killpg is not None and sigterm is not None:
            try:
                killpg(pid, sigterm)
            except (ProcessLookupError, PermissionError, OSError):
                if proc.returncode is None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
        elif proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        except asyncio.TimeoutError:
            pass

        # Always issue SIGKILL to the process group so stubborn grandchildren die too.
        if killpg is not None and sigkill is not None:
            try:
                killpg(pid, sigkill)
            except (ProcessLookupError, PermissionError, OSError):
                pass

        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass


async def _cleanup_tasks(
    proc: asyncio.subprocess.Process,
    tasks: Sequence[asyncio.Task[Any]],
    drain_timeout_sec: float = 2.0,
) -> None:
    """Wait briefly for drain/wait tasks to reach EOF after teardown, then cancel any stragglers."""
    pending = [task for task in tasks if not task.done()]
    if pending:
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=drain_timeout_sec,
            )
        except asyncio.TimeoutError:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass

    # Retrieve any exceptions from already-finished tasks so asyncio logs nothing.
    for task in tasks:
        if task.done() and not task.cancelled():
            _ = task.exception()


async def run_managed_process(
    argv: Sequence[str],
    cwd: Path | str | None = None,
    timeout_sec: float = 300.0,
    env: Mapping[str, str] | None = None,
    on_stdout_line: Callable[[str], Any] | None = None,
    on_stderr_line: Callable[[str], Any] | None = None,
    *,
    idle_timeout_sec: float | None = None,
) -> ProcessResult:
    """Run a subprocess in an isolated process group with streaming output and safe teardown.

    When ``idle_timeout_sec`` is set (> 0), acts as a streaming heartbeat watchdog:
    as long as stdout/stderr continues producing chunks, execution extends up to ``timeout_sec``
    (max wall-clock ceiling); if the process goes completely silent for ``idle_timeout_sec``,
    it is terminated cleanly.

    Windows uses CREATE_NEW_PROCESS_GROUP + ``taskkill /T /F /PID`` (+ ``proc.kill()`` fallback).
    POSIX uses ``start_new_session=True`` + ``os.killpg(pid, SIGTERM)`` -> grace -> ``SIGKILL``.
    """
    argv_list = [str(arg) for arg in argv]
    if not argv_list:
        raise ValueError("argv must contain at least one element")

    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(cwd) if cwd is not None else None,
        "env": dict(env) if env is not None else None,
        "limit": _STREAM_READER_LIMIT,
    }
    if os.name == "nt":
        spawn_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        spawn_kwargs["start_new_session"] = True

    started_at = time.monotonic()
    last_activity_at = started_at

    def _touch_activity() -> None:
        nonlocal last_activity_at
        last_activity_at = time.monotonic()

    proc = await asyncio.create_subprocess_exec(*argv_list, **spawn_kwargs)

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    stdout_task = asyncio.create_task(
        _drain_stream(proc.stdout, stdout_chunks, on_stdout_line, _touch_activity)
    )
    stderr_task = asyncio.create_task(
        _drain_stream(proc.stderr, stderr_chunks, on_stderr_line, _touch_activity)
    )
    wait_task = asyncio.create_task(proc.wait())
    all_done = asyncio.gather(stdout_task, stderr_task, wait_task)

    async def _await_with_watchdog() -> None:
        assert idle_timeout_sec is not None and idle_timeout_sec > 0
        poll_interval = max(0.02, min(0.5, idle_timeout_sec / 4.0))
        shielded = asyncio.shield(all_done)
        while not all_done.done():
            now = time.monotonic()
            idle_remaining = idle_timeout_sec - (now - last_activity_at)
            if idle_remaining <= 0:
                raise asyncio.TimeoutError("Subprocess exceeded idle heartbeat timeout")
            wait_slice = min(poll_interval, idle_remaining)
            if timeout_sec is not None and timeout_sec > 0:
                wall_remaining = timeout_sec - (now - started_at)
                if wall_remaining <= 0:
                    raise asyncio.TimeoutError("Subprocess exceeded maximum wall-clock timeout")
                wait_slice = min(wait_slice, wall_remaining)
            try:
                await asyncio.wait_for(asyncio.shield(shielded), timeout=wait_slice)
                return
            except asyncio.TimeoutError:
                if all_done.done():
                    return
                now_after = time.monotonic()
                if (now_after - last_activity_at) >= idle_timeout_sec:
                    raise
                if timeout_sec is not None and timeout_sec > 0 and (now_after - started_at) >= timeout_sec:
                    raise

    timed_out = False
    try:
        if idle_timeout_sec is not None and idle_timeout_sec > 0:
            await _await_with_watchdog()
            await all_done
        elif timeout_sec is not None and timeout_sec > 0:
            await asyncio.wait_for(asyncio.shield(all_done), timeout=timeout_sec)
        else:
            await all_done
    except asyncio.TimeoutError:
        timed_out = True
        await _terminate_process_tree(proc)
        await _cleanup_tasks(proc, (stdout_task, stderr_task, wait_task))
        await asyncio.gather(all_done, return_exceptions=True)
    except asyncio.CancelledError:
        await _terminate_process_tree(proc)
        await _cleanup_tasks(proc, (stdout_task, stderr_task, wait_task), drain_timeout_sec=1.0)
        await asyncio.gather(all_done, return_exceptions=True)
        raise
    except BaseException:
        await _terminate_process_tree(proc)
        await _cleanup_tasks(proc, (stdout_task, stderr_task, wait_task), drain_timeout_sec=1.0)
        await asyncio.gather(all_done, return_exceptions=True)
        raise

    elapsed_sec = round(time.monotonic() - started_at, 4)
    if timed_out:
        exit_code = proc.returncode if (proc.returncode is not None and proc.returncode != 0) else -1
    else:
        exit_code = int(proc.returncode) if proc.returncode is not None else -1

    return ProcessResult(
        exit_code=exit_code,
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
        timed_out=timed_out,
        elapsed_sec=elapsed_sec,
    )
