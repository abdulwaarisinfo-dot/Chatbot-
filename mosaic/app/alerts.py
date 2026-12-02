"""Alerting interface. Maintenance jobs and the reconciliation job call `emit()`; what happens next is decided by registered sinks, so an external monitoring
service (pager, chat webhook, Prometheus Alertmanager bridge) can be attached later by adding one class, with no change to the callers.
Shipped sinks: LogSink (ERROR log line, always on) and, for tests, MemorySink. No external service is wired. Repeats of one fingerprint are throttled.
A sink that raises is counted and logged; it can never break a maintenance job."""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from . import metrics

log = logging.getLogger("mosaic.alerts")
SEVERITIES = ("info", "warning", "error", "critical")


@dataclass(frozen=True)
class Alert:
    name: str                      # stable machine name, e.g. "balance_ledger_mismatch"
    severity: str                  # one of SEVERITIES
    summary: str                   # one line, no secrets, no personal data (ids only)
    fingerprint: str               # identical fingerprints are throttled; use "<name>:<subject>"
    detail: dict = field(default_factory=dict)
    at: float = field(default_factory=time.time)


class AlertSink(Protocol):
    def send(self, alert: Alert) -> None: ...


class LogSink:
    def send(self, alert: Alert) -> None:
        level = logging.ERROR if alert.severity in ("error", "critical") else logging.WARNING if alert.severity == "warning" else logging.INFO
        log.log(level, "alert", extra={"alert": alert.name, "severity": alert.severity, "summary": alert.summary, "fingerprint": alert.fingerprint, "alert_detail": alert.detail})


class MemorySink:
    def __init__(self) -> None:
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.sent.append(alert)


class WebhookSink:
    """Posts alerts to a chat/incident webhook (Slack-compatible `{"text": ...}`, Discord-compatible `{"content": ...}` or plain JSON).
    Delivery happens on ONE background daemon thread fed by a bounded queue, so an alert raised on the event loop never waits on the network, a slow or
    dead endpoint can never stall the app, and a flood is dropped (counted in alert_webhook_dropped_total) instead of growing memory.
    No retries beyond one immediate retry: alert fingerprints repeat hourly while a problem persists. https:// only (http:// only for localhost, for tests)."""

    def __init__(self, url: str, fmt: str = "slack", timeout_s: float = 5.0, maxsize: int = 100, client=None):
        u = urlsplit(url)
        if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"))) or not u.hostname:
            raise ValueError("ALERT_WEBHOOK_URL must be an https:// URL")
        if fmt not in ("slack", "discord", "json"):
            raise ValueError("ALERT_WEBHOOK_FORMAT must be slack, discord or json")
        self.url, self.fmt, self.timeout_s = url, fmt, timeout_s
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._client = client
        self._thread = threading.Thread(target=self._run, name="alert-webhook", daemon=True)
        self._thread.start()

    def body(self, a: Alert) -> dict:
        line = f"[{a.severity.upper()}] {a.name}: {a.summary}"
        if self.fmt == "slack":
            return {"text": line}
        if self.fmt == "discord":
            return {"content": line[:1900]}
        return {"name": a.name, "severity": a.severity, "summary": a.summary, "fingerprint": a.fingerprint, "detail": a.detail, "at": a.at}

    def send(self, alert: Alert) -> None:
        try:
            self._q.put_nowait(alert)
        except queue.Full:
            metrics.inc("alert_webhook_dropped_total")

    def _post(self, alert: Alert) -> None:
        import httpx2 as httpx
        post = self._client.post if self._client else httpx.post
        r = post(self.url, json=self.body(alert), timeout=self.timeout_s)
        if not (200 <= r.status_code < 300):
            raise RuntimeError(f"status {r.status_code}")

    def _run(self) -> None:
        while True:
            alert = self._q.get()
            try:
                for attempt in (1, 2):
                    try:
                        self._post(alert)
                        metrics.inc("alert_webhook_delivered_total")
                        break
                    except Exception as e:
                        if attempt == 2:
                            metrics.inc("alert_webhook_failures_total")
                            log.error("alert_webhook_failed", extra={"detail": type(e).__name__})
            finally:
                self._q.task_done()

    def flush(self, timeout_s: float = 5.0) -> bool:
        """Test/CLI helper: wait until everything queued has been attempted."""
        end = time.time() + timeout_s
        while time.time() < end:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False


def sink_from_env(env: dict | None = None) -> WebhookSink | None:
    """ALERT_WEBHOOK_URL (+ ALERT_WEBHOOK_FORMAT=slack|discord|json). Returns None when unset; raises ValueError on a malformed value so a typo cannot silently disable alerting."""
    e = os.environ if env is None else env
    url = (e.get("ALERT_WEBHOOK_URL") or "").strip()
    return WebhookSink(url, (e.get("ALERT_WEBHOOK_FORMAT") or "slack").strip().lower()) if url else None


def has_external_sink() -> bool:
    with _lock:
        return any(not isinstance(s, (LogSink, MemorySink)) for s in _sinks)


_lock = threading.Lock()
_sinks: list[AlertSink] = [LogSink()]
_last: dict[str, float] = {}
REPEAT_S = 3600.0


def register_sink(sink: AlertSink) -> None:
    with _lock:
        _sinks.append(sink)


def reset(sinks: list[AlertSink] | None = None) -> None:
    """Test/ops helper: drop throttle state and restore the default sink list."""
    with _lock:
        _sinks[:] = sinks if sinks is not None else [LogSink()]
        _last.clear()


def emit(alert: Alert, repeat_s: float | None = None) -> bool:
    """Deliver to every sink unless the same fingerprint was delivered within repeat_s. Returns whether it was delivered."""
    if alert.severity not in SEVERITIES:
        raise ValueError("unknown severity")
    gap = REPEAT_S if repeat_s is None else repeat_s
    with _lock:
        prev = _last.get(alert.fingerprint)
        if prev is not None and alert.at - prev < gap:
            metrics.inc("alerts_throttled_total", alert=alert.name)
            return False
        _last[alert.fingerprint] = alert.at
        sinks = list(_sinks)
    metrics.inc("alerts_total", alert=alert.name, severity=alert.severity)
    for sk in sinks:
        try:
            sk.send(alert)
        except Exception as e:  # a broken monitoring hook must not break the job that found the problem
            metrics.inc("alert_sink_failures_total", sink=type(sk).__name__)
            log.error("alert_sink_failed", extra={"sink": type(sk).__name__, "detail": type(e).__name__})
    return True
