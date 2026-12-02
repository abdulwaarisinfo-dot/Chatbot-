"""Turns the junit XML of a real-MongoDB run into the only statement the project may make about it. Usage: real_mongo_verdict.py <junit.xml>
The real-MongoDB cases are the tests whose id contains REAL_MONGODB plus everything in tests/test_mongo_real.py. The verdict is
VERIFIED AGAINST REAL MONGODB only if every one of them ran and passed (>=1 ran, 0 failed, 0 errored, 0 skipped). Anything else is NOT VERIFIED."""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def judge(xml_path: str) -> dict:
    counts = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
    failing: list[str] = []
    for tc in ET.parse(xml_path).getroot().iter("testcase"):
        ident = f"{tc.get('classname', '')}::{tc.get('name', '')}"
        if not ("REAL_MONGODB" in ident or "test_mongo_real" in ident):
            continue
        if tc.find("failure") is not None:
            counts["failed"] += 1; failing.append(ident)
        elif tc.find("error") is not None:
            counts["error"] += 1; failing.append(ident)
        elif tc.find("skipped") is not None:
            counts["skipped"] += 1
        else:
            counts["passed"] += 1
    total = sum(counts.values())
    ok = total > 0 and counts["failed"] == counts["error"] == counts["skipped"] == 0
    return {"real_mongodb_cases": total, **counts, "failing": failing[:50],
            "verdict": "VERIFIED AGAINST REAL MONGODB" if ok else "NOT VERIFIED" + (" (no real-MongoDB case ran)" if total == 0 else "")}


if __name__ == "__main__":
    r = judge(sys.argv[1])
    out = Path(__file__).resolve().parent.parent / "docs" / "test_output"
    out.mkdir(parents=True, exist_ok=True)
    (out / "real_mongo_verdict.json").write_text(json.dumps(r, indent=2))
    print(json.dumps(r, indent=2))
    sys.exit(0 if r["verdict"].startswith("VERIFIED") else 1)
