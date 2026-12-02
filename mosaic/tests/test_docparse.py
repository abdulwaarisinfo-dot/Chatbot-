"""Document parser isolation. Real subprocesses, real rlimits (Linux). Hostile behaviour is simulated with stand-in workers
(tests/workers/hostile_workers.py) and with genuinely hostile PDF/DOCX bytes fed to the REAL worker. Nothing here touches a provider."""
import io
import json
import os
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import pytest

from app import docparse
from app.files import FileRejected

HOSTILE = str(Path(__file__).parent / "workers" / "hostile_workers.py")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="rlimit behaviour is only asserted on Linux")


def parse_with(mode, **kw):
    (Path(HOSTILE).parent / "mode.txt").write_text(mode)
    return docparse.parse(b"data", worker=HOSTILE, **kw)


def leftover_tmp():
    return {p for p in os.listdir(tempfile.gettempdir()) if p.startswith("mosaic-parse-")}


# ---------- the real worker: normal files still work ----------
def make_docx(text="Hello DOCX world"):
    import docx
    d = docx.Document()
    d.add_paragraph(text)
    b = io.BytesIO()
    d.save(b)
    return b.getvalue()


def make_pdf(pages=1, text=None):
    from pypdf import PdfWriter
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(200, 200)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


def test_txt_and_docx_roundtrip_through_the_worker():
    assert docparse.parse(b"plain text here") == ("txt", "plain text here")
    kind, text = docparse.parse(make_docx())
    assert kind == "docx" and "Hello DOCX world" in text


# ---------- real worker, hostile or malformed bytes ----------
@pytest.mark.parametrize("name,data", [
    ("empty-ish pdf header", b"%PDF-1.7\n"),
    ("truncated pdf", make_pdf(1)[:200]),
    ("pdf garbage body", b"%PDF-1.4\n" + os.urandom(4000)),
    ("zip that is not a docx", (lambda b: (zipfile.ZipFile(b, "w").writestr("a.txt", "x"), b.getvalue())[1])(io.BytesIO())),
    ("corrupt zip", b"PK\x03\x04" + os.urandom(500)),
    ("elf binary", b"\x7fELF" + b"\x00" * 100),
    ("pe binary", b"MZ" + b"\x00" * 100),
    ("script", b"#!/bin/sh\nrm -rf /\n"),
    ("binary blob", os.urandom(5000) + b"\x00"),
    ("latin1 text", "caf\xe9".encode("latin-1")),
])
def test_malformed_files_are_rejected_cleanly(name, data):
    with pytest.raises(FileRejected) as e:
        docparse.parse(data)
    assert e.value.user_message and len(e.value.user_message) < 200


def test_blank_pdf_has_no_text():
    with pytest.raises(FileRejected) as e:
        docparse.parse(make_pdf(1))
    assert "No readable text" in e.value.user_message


def test_pdf_over_page_limit_rejected():
    with pytest.raises(FileRejected) as e:
        docparse.parse(make_pdf(301))
    assert "300 pages" in e.value.user_message


def test_docx_zip_bomb_rejected_without_expanding_in_the_server():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"<w:document>" + b"a" * (30 * 1024 * 1024) + b"</w:document>")  # 30MB of text compresses to ~30KB
    assert len(b.getvalue()) < 100_000
    with pytest.raises(FileRejected) as e:
        docparse.parse(b.getvalue())
    assert "too large" in e.value.user_message


def test_docx_with_thousands_of_entries_rejected():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<x/>")
        for i in range(5200):
            z.writestr(f"f{i}", "")
    with pytest.raises(FileRejected) as e:
        docparse.parse(b.getvalue())
    assert "complex" in e.value.user_message


def test_path_traversal_names_inside_a_docx_do_not_write_anywhere(tmp_path):
    marker = tmp_path / "escape.txt"
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", "<x/>")
        z.writestr("../../" + str(marker).lstrip("/"), "pwned")
        z.writestr("/etc/mosaic-test-absolute", "pwned")
    with pytest.raises(FileRejected):
        docparse.parse(b.getvalue())
    assert not marker.exists() and not Path("/etc/mosaic-test-absolute").exists()


@linux_only
def test_pdf_decompression_bomb_is_contained_by_the_memory_limit():
    """A tiny file whose content stream inflates to ~300MB. With a 200MB address-space cap the worker must die/refuse, and the
    server process (this test) must be untouched."""
    inflated = zlib.compress(b"0 0 m 1 1 l S\n" * 25_000_000, 1)  # ~350MB of operators
    head = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
            b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R>>endobj\n")
    obj = b"4 0 obj<</Length " + str(len(inflated)).encode() + b"/Filter/FlateDecode>>stream\n" + inflated + b"\nendstream endobj\n"
    body = head + obj + b"trailer<</Root 1 0 R/Size 5>>\n%%EOF"
    rss_before = Path("/proc/self/statm").read_text().split()[1]
    t0 = time.monotonic()
    with pytest.raises(FileRejected):
        docparse.parse(body, mem_mb=200, timeout_s=60)
    assert time.monotonic() - t0 < 60
    assert int(Path("/proc/self/statm").read_text().split()[1]) < int(rss_before) + 50_000, "parent memory must not grow by the bomb size"


# ---------- stand-in hostile workers: limits and containment ----------
@linux_only
def test_wall_clock_timeout_kills_a_hung_worker():
    t0 = time.monotonic()
    with pytest.raises(FileRejected) as e:
        parse_with("sleep", timeout_s=1.5)
    assert 1.4 < time.monotonic() - t0 < 6 and "too long" in e.value.user_message


@linux_only
def test_cpu_limit_kills_a_busy_loop_before_the_wall_clock():
    t0 = time.monotonic()
    with pytest.raises(FileRejected):
        parse_with("spin", cpu_s=1, timeout_s=30)
    assert time.monotonic() - t0 < 10, "RLIMIT_CPU (SIGXCPU) should end the loop long before the 30s wall clock"


@linux_only
@pytest.mark.parametrize("mode", ["memory", "memory_kill"])
def test_memory_limit_contains_a_hog(mode):
    with pytest.raises(FileRejected):
        parse_with(mode, mem_mb=256, timeout_s=30)


@pytest.mark.parametrize("mode", ["segv", "exit_nonzero", "garbage", "huge_output", "wrong_shape"])
def test_crashes_and_bad_output_become_clean_rejections(mode):
    with pytest.raises(FileRejected) as e:
        parse_with(mode, timeout_s=30)
    assert "traceback" not in e.value.user_message.lower()


@linux_only
def test_worker_cannot_write_files_and_has_a_private_empty_cwd():
    assert parse_with("write_file")[1] == "BLOCKED"
    cwd = parse_with("cwd")[1]
    assert cwd.startswith(tempfile.gettempdir()) and "mosaic-parse-" in cwd and not os.path.exists(cwd), "temp dir removed after the call"


def test_worker_environment_is_scrubbed(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-reach-the-worker")
    monkeypatch.setenv("DATABASE_PATH", "/secret")
    names = json.loads(parse_with("env")[1])
    assert not any(k.endswith("_API_KEY") or k in ("DATABASE_PATH", "BILLING_WEBHOOK_SECRET", "SMTP_URL") for k in names), names


def _procs_with(marker):
    hits = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if marker.encode() in Path(f"/proc/{pid}/cmdline").read_bytes():
                hits.append(int(pid))
        except OSError:
            pass
    return hits


@linux_only
def test_timeout_also_kills_grandchild_processes():
    import uuid
    marker = "MOSAIC_GC_" + uuid.uuid4().hex
    (Path(HOSTILE).parent / "marker.txt").write_text(marker)
    with pytest.raises(FileRejected):
        parse_with("grandchild", timeout_s=2)
    time.sleep(0.5)
    assert _procs_with(marker) == [], "a worker's child process must not outlive the timeout (process group is killed)"


def test_no_temp_dirs_left_behind_after_success_or_failure():
    before = leftover_tmp()
    docparse.parse(b"ok text")
    with pytest.raises(FileRejected):
        docparse.parse(b"%PDF-1.4\ngarbage")
    with pytest.raises(FileRejected):
        parse_with("segv")
    assert leftover_tmp() - before == set()


def test_spawn_failure_is_unavailable_not_a_rejection(monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise OSError("no fork")
    monkeypatch.setattr(subprocess, "Popen", boom)
    with pytest.raises(docparse.ParseUnavailable):
        docparse.parse(b"x")
    # the semaphore slot must have been released: a following call can still acquire it
    monkeypatch.undo()
    assert docparse.parse(b"fine")[1] == "fine"


def test_concurrent_parses_are_bounded_and_do_not_deadlock():
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda i: docparse.parse(f"doc {i}".encode(), concurrency=2)[1], range(8)))
    assert res == [f"doc {i}" for i in range(8)]


# ---------- through the real HTTP route ----------
def test_upload_route_survives_a_parser_crash_and_reports_503_when_the_parser_is_unavailable(app, monkeypatch):
    from conftest import Client, upgrade
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=50)
        r = c.post("/api/files", files={"file": ("a.docx", b"PK\x03\x04" + os.urandom(300), "application/octet-stream")})
        assert r.status_code == 422 and r.json()["error"]["code"] == "file_rejected"
        ok = c.post("/api/files", files={"file": ("a.txt", b"still alive", "text/plain")})
        assert ok.status_code == 201, "the server keeps working after a rejected file"

        def busy(*a, **k):
            raise docparse.ParseUnavailable("busy")
        monkeypatch.setattr(docparse, "parse", busy)
        r = c.post("/api/files", files={"file": ("b.txt", b"x", "text/plain")})
        assert r.status_code == 503 and r.json()["error"]["code"] == "parser_unavailable"
