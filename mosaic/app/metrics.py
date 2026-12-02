"""In-process application metrics. No external service, no content, no identifiers beyond bounded labels (provider, model id, status, code).
Counters reset on restart (single process); scrape /metrics (bearer METRICS_TOKEN) or read /api/admin/metrics, or ship the JSON log lines.
Never put prompts, replies, filenames, emails or keys into a label or a log field."""
import re
import threading

_lock = threading.Lock()
_counters: dict[tuple, float] = {}
_BUCKETS = (0.25, 0.5, 1, 2, 5, 10, 20, 40, 80, float("inf"))
_hist: dict[tuple, list[int]] = {}
_gauges: dict[tuple, float] = {}
_SAFE = re.compile(r"[^a-zA-Z0-9_.:/-]")


def _key(name: str, labels: dict) -> tuple:
    return (name, tuple(sorted((k, _SAFE.sub("_", str(v))[:60]) for k, v in labels.items())))


def inc(name: str, value: float = 1, **labels) -> None:
    k = _key(name, labels)
    with _lock:
        _counters[k] = _counters.get(k, 0) + value


def set_gauge(name: str, value: float, **labels) -> None:
    with _lock:
        _gauges[_key(name, labels)] = value


def observe_seconds(name: str, seconds: float, **labels) -> None:
    k = _key(name, labels)
    with _lock:
        h = _hist.setdefault(k, [0] * (len(_BUCKETS) + 1))
        for i, b in enumerate(_BUCKETS):
            if seconds <= b:
                h[i] += 1
        h[-1] += 1  # count


def value(name: str, **labels) -> float:
    """Current counter value (0 if never incremented). Used by the CLI self-test and tests."""
    with _lock:
        return _counters.get(_key(name, labels), 0)


def reset() -> None:
    with _lock:
        _counters.clear(); _hist.clear(); _gauges.clear()


def snapshot() -> dict:
    with _lock:
        c = [{"name": n, "labels": dict(l), "value": v} for (n, l), v in sorted(_counters.items())]
        h = [{"name": n, "labels": dict(l), "buckets_le": {str(b): h_[i] for i, b in enumerate(_BUCKETS)}, "count": h_[-1]} for (n, l), h_ in sorted(_hist.items())]
    with _lock:
        g = [{"name": n, "labels": dict(l), "value": v} for (n, l), v in sorted(_gauges.items())]
    return {"counters": c, "gauges": g, "latency_seconds": h}


def prometheus() -> str:
    def lbl(l):
        return "{" + ",".join(f'{k}="{v}"' for k, v in l) + "}" if l else ""
    out = []
    with _lock:
        for (n, l), v in sorted(_counters.items()):
            out.append(f"mosaic_{n}{lbl(l)} {v}")
        for (n, l), v in sorted(_gauges.items()):
            out.append(f"mosaic_{n}{lbl(l)} {v}")
        for (n, l), h_ in sorted(_hist.items()):
            for i, b in enumerate(_BUCKETS):
                out.append(f"mosaic_{n}_bucket{lbl(l + (('le', '+Inf' if b == float('inf') else str(b)),))} {h_[i]}")
            out.append(f"mosaic_{n}_count{lbl(l)} {h_[-1]}")
    return "\n".join(out) + "\n"


_SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|AIza[0-9A-Za-z_\-]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}|(?i:api[_-]?key|password|secret|token)\s*[=:]\s*\S+)")


def redact(text: str) -> str:
    """Belt and braces for log text that might embed a credential (for example a provider error message)."""
    return _SECRET.sub("[redacted]", text)[:500]
