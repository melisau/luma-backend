import logging
import smtplib
import threading
from datetime import datetime, timezone
from email.message import EmailMessage

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Daily SMTP send counter (UTC day). The API runs one worker, so a process-local count is enough;
# it restarts at zero after a deploy, which can only under-count.
_count_lock = threading.Lock()
_daily = {"day": None, "count": 0, "warned": set()}


def _record_sent(limit: int, now: datetime | None = None) -> int:
    day = (now or datetime.now(timezone.utc)).date()
    with _count_lock:
        if _daily["day"] != day:
            _daily.update(day=day, count=0, warned=set())
        _daily["count"] += 1
        count = _daily["count"]
        for share in (80, 100):
            if limit > 0 and count >= limit * share // 100 and share not in _daily["warned"]:
                _daily["warned"].add(share)
                logger.error(
                    "E-posta günlük sınırının %%%s noktasına gelindi: bugün %s / %s gönderildi",
                    share,
                    count,
                    limit,
                )
    return count


def sent_today() -> int:
    with _count_lock:
        return _daily["count"] if _daily["day"] == datetime.now(timezone.utc).date() else 0


def send_email(to: str, subject: str, body: str) -> bool:
    settings = get_settings()
    if settings.email_backend == "disabled":
        return False
    if settings.email_backend == "console":
        # Email bodies contain password-reset and verification credentials.
        logger.info("Email queued to=%s subject=%s", to, subject)
        return True
    if settings.email_backend != "smtp" or not settings.smtp_host:
        raise RuntimeError("SMTP e-posta yapılandırması eksik.")
    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_use_tls:
            smtp.starttls()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password or "")
        smtp.send_message(message)
    _record_sent(settings.email_daily_limit)
    return True
