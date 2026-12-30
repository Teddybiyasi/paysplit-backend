"""Email adapters: ZeptoMail over SMTP, and a console/in-memory adapter for dev and tests."""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from app.ports.email import EmailProvider

logger = logging.getLogger(__name__)


class ZeptoMailSmtpEmailProvider(EmailProvider):
    """ZeptoMail SMTP relay: smtp.zeptomail.com, port 587 STARTTLS or port 465 implicit SSL.
    Username is ``emailapikey`` and the password is the SMTP send-mail token."""

    name = "zeptomail"

    def __init__(self, host: str, port: int, security: str, username: str, password: str,
                 from_email: str, from_name: str, timeout: float = 15.0):
        self.host = host
        self.port = port
        self.security = security.lower()
        self.username = username
        self.password = password
        self.from_email = from_email
        self.from_name = from_name
        self.timeout = timeout

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> bool:
        msg = EmailMessage()
        msg["From"] = formataddr((self.from_name, self.from_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        try:
            context = ssl.create_default_context()
            if self.security == "ssl" or self.port == 465:
                with smtplib.SMTP_SSL(self.host, self.port, context=context, timeout=self.timeout) as smtp:
                    smtp.login(self.username, self.password)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                    smtp.login(self.username, self.password)
                    smtp.send_message(msg)
            return True
        except Exception as exc:  # email failure must never break a financial flow
            logger.warning("zeptomail send failed: %s", exc.__class__.__name__)
            return False


class ConsoleEmailProvider(EmailProvider):
    """Logs that an email would be sent (without tokens or bodies) and keeps messages in memory for tests."""

    name = "console"
    outbox: list[dict] = []

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> bool:
        ConsoleEmailProvider.outbox.append({"to": to, "subject": subject, "text": text})
        logger.info("email queued (console adapter): subject=%s", subject)
        return True
