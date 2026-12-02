"""Run untrusted document parsing in a separate, resource-limited process.

What this protects against: a PDF/DOCX that makes the parser loop, allocate gigabytes, crash the interpreter or run for
minutes can no longer stall or kill the web server; at worst the worker dies and the upload is rejected.
What it does NOT do: it is not a sandbox (no seccomp/namespaces/container). The worker runs as the same OS user and could
read files that user can read if the parser had a code-execution bug. Production should additionally run the app as an
unprivileged user in a container with no secrets on disk (see docs/SECURITY_AUDIT.md)."""
from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from .files import FileRejected

log = logging.getLogger("mosaic.docparse")
WORKER = str(Path(__file__).with_name("docworker.py"))
HEADER = b"MOSAIC1\n"
MAX_RESULT_BYTES = 24 * 1024 * 1024  # 2M extracted chars can escape to ~12MB of JSON; anything above this is not a parser result

_sem: threading.BoundedSemaphore | None = None
_sem_lock = threading.Lock()


class ParseUnavailable(Exception):
    """Our side failed (cannot spawn, queue full). Not the user's file's fault: the route answers 503, not 422."""


def _semaphore(n: int) -> threading.BoundedSemaphore:
    global _sem
    with _sem_lock:
        if _sem is None:
            _sem = threading.BoundedSemaphore(max(1, n))
        return _sem


def _kill_group(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)  # worker is a session leader (start_new_session), so this also reaps anything it spawned
    except (ProcessLookupError, PermissionError):
        p.kill()


def parse(data: bytes, *, timeout_s: float = 30, cpu_s: int = 20, mem_mb: int = 1024, concurrency: int = 2,
          worker: str = WORKER) -> tuple[str, str]:
    """Returns (kind, text). Raises FileRejected (user-facing message) or ParseUnavailable. `worker` is overridable for tests only."""
    sem = _semaphore(concurrency)
    if not sem.acquire(timeout=timeout_s):
        raise ParseUnavailable("parser busy")
    tmp = tempfile.mkdtemp(prefix="mosaic-parse-")
    try:
        os.chmod(tmp, 0o700)
        env = {"MOSAIC_PARSE_MEM_MB": str(mem_mb), "MOSAIC_PARSE_CPU_S": str(cpu_s), "LANG": "C.UTF-8", "PYTHONHASHSEED": "0"}  # no API keys, no inherited env
        try:
            p = subprocess.Popen([sys.executable, "-I", "-B", worker], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, cwd=tmp, env=env, start_new_session=True, close_fds=True)
        except OSError as e:
            log.error("doc_parse_spawn_failed", extra={"error": type(e).__name__})
            raise ParseUnavailable("cannot start parser") from e
        try:
            out, _ = p.communicate(HEADER + data, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            p.communicate()
            log.warning("doc_parse_timeout", extra={"size": len(data)})
            raise FileRejected("This file took too long to process. Try a smaller or simpler document.")
        finally:
            if p.poll() is None:
                _kill_group(p)
                p.wait()
        if p.returncode != 0:
            # killed by SIGXCPU/SIGKILL/SIGSEGV (negative code) or exited abnormally: a limit was hit or the parser crashed
            log.warning("doc_parse_crash", extra={"returncode": p.returncode, "size": len(data)})
            raise FileRejected("We couldn't process this file. It may be corrupted or too complex.")
        if len(out) > MAX_RESULT_BYTES:
            raise FileRejected("This document is too large to process.")
        try:
            import json
            res = json.loads(out)
            if not isinstance(res, dict):
                raise ValueError
        except ValueError:
            log.warning("doc_parse_bad_output", extra={"size": len(out)})
            raise FileRejected("We couldn't read this file. It may be corrupted.")
        if res.get("ok") is True and isinstance(res.get("text"), str) and isinstance(res.get("kind"), str):
            return res["kind"], res["text"]
        if res.get("reason") == "memory":
            raise FileRejected("This document is too large or complex to process.")
        msg = res.get("message")
        raise FileRejected(msg if isinstance(msg, str) and len(msg) < 300 else "We couldn't read this file. It may be corrupted.")
    finally:
        sem.release()
        shutil.rmtree(tmp, ignore_errors=True)
