"""Document parsing worker. Runs in its OWN process (see app/docparse.py), never inside the web server.

Contract: stdin = b"MOSAIC1\\n" + the raw file bytes. stdout = ONE line of JSON:
  {"ok": true, "kind": "...", "text": "..."}                       parsed
  {"ok": false, "reason": "rejected", "message": "<user safe>"}    the file is not acceptable (bad type, too large, corrupt...)
  {"ok": false, "reason": "memory"}                                 hit the address-space limit
Anything else (non-zero exit, killed by a signal) is treated by the parent as a crash/limit hit.
The worker gets no API keys (the parent passes a scrubbed environment), cannot create files (RLIMIT_FSIZE=0) and runs with
a CPU-seconds limit, an address-space limit and a small file-descriptor limit, where the OS supports them."""
from __future__ import annotations

import json
import os
import sys

HEADER = b"MOSAIC1\n"


def apply_limits() -> list[str]:
    """Best effort: returns the names of the limits that were actually applied (empty on platforms without `resource`)."""
    try:
        import resource
    except ImportError:  # Windows: documented residual limitation, the wall-clock timeout in the parent still applies
        return []
    mem = int(os.environ.get("MOSAIC_PARSE_MEM_MB", "1024")) * 1024 * 1024
    cpu = int(os.environ.get("MOSAIC_PARSE_CPU_S", "20"))
    applied = []
    for name, value in (("RLIMIT_AS", mem), ("RLIMIT_CPU", cpu), ("RLIMIT_FSIZE", 0), ("RLIMIT_CORE", 0), ("RLIMIT_NOFILE", 64)):
        try:
            lim = getattr(resource, name)
            resource.setrlimit(lim, (value, value))
            applied.append(name)
        except (ValueError, OSError, AttributeError):
            pass
    return applied


def main() -> int:
    apply_limits()
    raw = sys.stdin.buffer.read()
    if not raw.startswith(HEADER):
        return 2
    data = raw[len(HEADER):]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, root)  # -I removes the script directory from sys.path; add the project root explicitly
    from app import files
    try:
        kind = files.sniff_kind(data)
        text = files.extract_text(kind, data)
        out = {"ok": True, "kind": kind, "text": text}
    except files.FileRejected as e:
        out = {"ok": False, "reason": "rejected", "message": e.user_message}
    except MemoryError:
        out = {"ok": False, "reason": "memory"}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
