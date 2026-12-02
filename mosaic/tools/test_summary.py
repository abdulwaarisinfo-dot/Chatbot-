"""Derives test counts from real pytest runs (never typed by hand). Usage: python3 tools/test_summary.py  -> writes docs/test_output/SUMMARY.md and the raw outputs.
Runs the whole suite twice: SQLite, and MOSAIC_TEST_DB=fakemongo (the in-memory MongoDB MOCK). Skipped tests are grouped by their stated reason: a skip is never a pass."""
import collections
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "test_output"


def run(name: str, env_extra: dict, args: list[str]) -> dict:
    env = {**os.environ, **env_extra}
    p = subprocess.run([sys.executable, "-m", "pytest", *args, "-q", "-p", "no:cacheprovider", "-rs"], cwd=ROOT, env=env, capture_output=True, text=True)
    text = p.stdout + p.stderr
    (OUT / f"pytest_{name}.txt").write_text(text)
    counts = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|skipped|error|errors|xfailed|xpassed)", text.splitlines()[-1])}
    reasons: collections.Counter = collections.Counter()
    for m in re.finditer(r"^SKIPPED \[(\d+)\] [^:]+:(?:\d+:)? (.*)$", text, re.M):
        r = m.group(2)
        r = ("real MongoDB (MONGODB_TEST_URI unset)" if "MONGODB_TEST_URI" in r else "live provider (LIVE_TESTS / keys unset)" if ("LIVE_TESTS" in r or "provider key" in r)
             else "SQLite/PostgreSQL-specific or FK-enforced backend only" if ("SQLite" in r or "FK-enforced" in r or "foreign keys" in r) else r[:90])
        reasons[r] += int(m.group(1))
    return {"name": name, "counts": counts, "reasons": reasons, "rc": p.returncode}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    runs = [run("sqlite", {"MOSAIC_TEST_DB": ""}, ["tests"]), run("fakemongo", {"MOSAIC_TEST_DB": "fakemongo"}, ["tests"])]
    lines = ["# Test summary (derived by tools/test_summary.py from the raw pytest output next to this file)", ""]
    for r in runs:
        c = r["counts"]
        lines += [f"## {r['name']}: {c.get('passed', 0)} passed, {c.get('failed', 0)} failed, {c.get('skipped', 0)} skipped, {c.get('error', 0) + c.get('errors', 0)} errors (exit {r['rc']})", ""]
        for reason, n in r["reasons"].most_common():
            lines.append(f"- {n} skipped: {reason}")
        lines.append("")
    (OUT / "SUMMARY.md").write_text("\n".join(lines))
    print("\n".join(lines))
    return 0 if all(r["rc"] == 0 for r in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
