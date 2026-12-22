import logging
from datetime import datetime, timedelta, timezone

from app.services import email_service


def reset():
    email_service._daily.update(day=None, count=0, warned=set())


def test_counter_warns_once_at_80_and_100_percent(caplog):
    reset()
    now = datetime(2026, 12, 12, 10, tzinfo=timezone.utc)
    with caplog.at_level(logging.ERROR, logger="app.services.email_service"):
        for _ in range(12):
            email_service._record_sent(10, now)
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "%80" in messages[0] and "8 / 10" in messages[0]
    assert "%100" in messages[1] and "10 / 10" in messages[1]


def test_counter_resets_on_a_new_utc_day():
    reset()
    day1 = datetime(2026, 12, 12, 23, 59, tzinfo=timezone.utc)
    for _ in range(5):
        email_service._record_sent(300, day1)
    assert email_service._record_sent(300, day1 + timedelta(minutes=2)) == 1


def test_console_backend_does_not_count(monkeypatch):
    reset()

    class S:
        email_backend = "console"

    monkeypatch.setattr(email_service, "get_settings", lambda: S())
    assert email_service.send_email("a@example.com", "x", "y") is True
    assert email_service.sent_today() == 0


def test_smtp_send_is_counted(monkeypatch):
    reset()

    class S:
        email_backend = "smtp"
        email_from = "Luma <noreply@example.com>"
        smtp_host = "smtp.example.com"
        smtp_port = 587
        smtp_use_tls = False
        smtp_username = None
        smtp_password = None
        email_daily_limit = 300

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send_message(self, message):
            pass

    monkeypatch.setattr(email_service, "get_settings", lambda: S())
    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSMTP)
    email_service.send_email("a@example.com", "x", "y")
    assert email_service.sent_today() == 1
