"""The safety rules and the verdict logic of the real-MongoDB harness. TESTED LOCALLY with synthetic inputs (no database involved)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import mongo_preflight as pf
import real_mongo_verdict as rv

OK = {"MOSAIC_CONFIRM_DISPOSABLE_MONGODB": pf.PHRASE}


def test_refuses_without_the_exact_confirmation_phrase():
    for env in ({}, {"MOSAIC_CONFIRM_DISPOSABLE_MONGODB": "yes"}, {"MOSAIC_CONFIRM_DISPOSABLE_MONGODB": ""}):
        with pytest.raises(pf.Refused):
            pf.check_uri("mongodb://127.0.0.1:27017", env)


@pytest.mark.parametrize("uri", ["", "http://x", "postgres://x/db", "mongodb://", "mongodb://prod-db.example.com/?replicaSet=r", "mongodb+srv://u:p@cluster-production.abc.mongodb.net/",
                                 "mongodb://127.0.0.1/mosaic", "mongodb://127.0.0.1/mosaic_prod"])
def test_refuses_bad_or_production_looking_uris(uri):
    with pytest.raises(pf.Refused):
        pf.check_uri(uri, OK)


@pytest.mark.parametrize("uri,host", [("mongodb://127.0.0.1:27017/?replicaSet=rs0", "127.0.0.1"), ("mongodb+srv://u:p@cluster0.abc12.mongodb.net/", "cluster0.abc12.mongodb.net"),
                                      ("mongodb+srv://u:p@cluster0.abc12.mongodb.net/mosaic_test?retryWrites=true", "cluster0.abc12.mongodb.net")])
def test_accepts_disposable_looking_uris_and_returns_only_the_host(uri, host):
    assert pf.check_uri(uri, OK) == host


def test_foreign_database_detection_allows_system_test_and_atlas_sample():
    assert pf.foreign_databases(["admin", "local", "config", "mosaic_test_ab12", "sample_mflix", "customers", "mosaic"]) == ["customers", "mosaic"]


def _xml(tmp_path, cases):
    body = "".join(f'<testcase classname="{c}" name="{n}">{extra}</testcase>' for c, n, extra in cases)
    p = tmp_path / "j.xml"; p.write_text(f'<testsuites><testsuite>{body}</testsuite></testsuites>')
    return str(p)


def test_verdict_verified_only_if_every_real_case_ran_and_passed(tmp_path):
    ok = _xml(tmp_path, [("tests.test_mongo_real", "test_a", ""), ("tests.test_x", "test_b[REAL_MONGODB]", ""), ("tests.test_x", "test_b[sqlite]", "<skipped/>")])
    r = rv.judge(ok)
    assert r["verdict"] == "VERIFIED AGAINST REAL MONGODB" and r["real_mongodb_cases"] == 2 and r["passed"] == 2


@pytest.mark.parametrize("extra,key", [("<skipped/>", "skipped"), ("<failure/>", "failed"), ("<error/>", "error")])
def test_any_skip_failure_or_error_in_a_real_case_means_not_verified(tmp_path, extra, key):
    r = rv.judge(_xml(tmp_path, [("tests.test_mongo_real", "test_a", ""), ("tests.test_x", "test_b[REAL_MONGODB]", extra)]))
    assert r["verdict"].startswith("NOT VERIFIED") and r[key] == 1


def test_no_real_case_at_all_is_not_verified_never_vacuously_verified(tmp_path):
    r = rv.judge(_xml(tmp_path, [("tests.test_x", "test_b[sqlite]", "")]))
    assert r["verdict"].startswith("NOT VERIFIED") and r["real_mongodb_cases"] == 0


def test_preflight_reports_the_missing_driver_honestly_instead_of_crashing(monkeypatch, tmp_path):
    monkeypatch.setenv("MONGODB_TEST_URI", "mongodb://127.0.0.1:27017")
    monkeypatch.setenv("MOSAIC_CONFIRM_DISPOSABLE_MONGODB", pf.PHRASE)
    monkeypatch.setitem(sys.modules, "pymongo", None)  # simulates "not installed"
    monkeypatch.setattr(pf, "ROOT", tmp_path)
    assert pf.main() == 2
    assert "pymongo is not installed" in (tmp_path / "docs/test_output/real_mongo_preflight.json").read_text()


def test_collecting_the_whole_tests_directory_has_no_errors_and_exactly_71_real_cases():
    """Regression: tests/live/conftest.py once shadowed tests/conftest.py, which broke `pytest tests` (what run_real_mongo_tests.sh runs) with 25 collection errors."""
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, "-m", "pytest", "tests", "-p", "no:cacheprovider", "--collect-only", "-q", "-k", "REAL_MONGODB or test_mongo_real"], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "error" not in r.stdout.splitlines()[-1].lower(), r.stdout[-800:]
    assert r.stdout.splitlines()[-1].startswith("71/"), r.stdout.splitlines()[-1]
