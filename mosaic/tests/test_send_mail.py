"""SMTP client behaviour against a recording stand-in for smtplib (no network). TESTED LOCALLY. A real SMTP provider is BLOCKED: needs your credentials and domain."""
import logging
import ssl
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import smtplib

from app.config import Settings
from app.main import send_mail

LOG = logging.getLogger("t")


class Rec:
    calls: list = []

    def __init__(self, host, port, timeout=None, context=None):
        Rec.calls.append(("connect", type(self).__name__, host, port, context is not None))

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self, context=None): Rec.calls.append(("starttls", isinstance(context, ssl.SSLContext), context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname))
    def login(self, u, p): Rec.calls.append(("login", u, p))
    def send_message(self, m): Rec.calls.append(("send", dict(m.items()), m.get_content()))


class RecSSL(Rec): pass


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    Rec.calls = []
    monkeypatch.setattr(smtplib, "SMTP", Rec)
    monkeypatch.setattr(smtplib, "SMTP_SSL", RecSSL)
    monkeypatch.setenv("MAIL_FROM", "Mosaic <no-reply@mosaic.example>")


def st(url, monkeypatch):
    monkeypatch.setenv("SMTP_URL", url)
    return Settings()


def test_starttls_on_587_with_verified_certificates_and_login(monkeypatch):
    assert send_mail(st("smtp://apikey:s3cret@smtp.example.com:587", monkeypatch), "u@x.com", "Hi", "body", LOG) is True
    kinds = [c[0] for c in Rec.calls]
    assert kinds == ["connect", "starttls", "login", "send"] and Rec.calls[0][1] == "Rec" and Rec.calls[1][1:] == (True, True)
    assert Rec.calls[2][1:] == ("apikey", "s3cret")


def test_percent_encoded_credentials_are_decoded(monkeypatch):
    send_mail(st("smtp://user%40corp.com:p%40ss%3Aw%2Frd@smtp.example.com:587", monkeypatch), "u@x.com", "Hi", "b", LOG)
    assert [c for c in Rec.calls if c[0] == "login"][0][1:] == ("user@corp.com", "p@ss:w/rd")


def test_smtps_uses_implicit_tls_and_never_starttls(monkeypatch):
    send_mail(st("smtps://u:p@smtp.example.com:465", monkeypatch), "u@x.com", "Hi", "b", LOG)
    assert Rec.calls[0][:4] == ("connect", "RecSSL", "smtp.example.com", 465) and "starttls" not in [c[0] for c in Rec.calls]


def test_message_carries_date_and_message_id_from_the_sending_domain(monkeypatch):
    send_mail(st("smtp://u:p@h:587", monkeypatch), "u@x.com", "Subject here", "hello", LOG)
    h = [c for c in Rec.calls if c[0] == "send"][0][1]
    assert h["To"] == "u@x.com" and h["Subject"] == "Subject here" and h["Date"] and h["Message-ID"].endswith("@mosaic.example>")


def test_without_smtp_url_nothing_is_sent_and_it_says_so(monkeypatch):
    monkeypatch.delenv("SMTP_URL", raising=False)
    assert send_mail(Settings(), "u@x.com", "Hi", "b", LOG) is False and Rec.calls == []


def test_a_refused_login_raises_so_the_caller_can_count_a_mail_failure(monkeypatch):
    def bad(self, u, p): raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
    monkeypatch.setattr(Rec, "login", bad)
    with pytest.raises(smtplib.SMTPAuthenticationError):
        send_mail(st("smtp://u:p@h:587", monkeypatch), "u@x.com", "Hi", "b", LOG)
