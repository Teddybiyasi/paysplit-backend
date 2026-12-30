"""Email adapters: ZeptoMail over SMTP, and a console/in-memory adapter for dev and tests."""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

import httpx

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

    def _send_api(self, to: str, subject: str, text: str, html: str | None = None) -> bool:
        """Send over ZeptoMail's HTTPS API.

        Render's free web services block outbound SMTP ports 25, 465 and 587,
        so the HTTP API is the path that works on the free plan. The SMTP
        password from the brief is the same send-mail token the API accepts.
        """
        token = self.password.strip()
        if token.lower().startswith("zoho-enczapikey "):
            token = token.split(" ", 1)[1].strip()
        payload: dict = {
            "from": {"address": self.from_email, "name": self.from_name},
            "to": [{"email_address": {"address": to}}],
            "subject": subject,
            "textbody": text,
        }
        if html:
            payload["htmlbody"] = html
        try:
            response = httpx.post(
                "https://api.zeptomail.com/v1.1/email",
                headers={
                    "Authorization": f"Zoho-enczapikey {token}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
            if response.status_code < 300:
                return True
            logger.warning("zeptomail api send failed: HTTP %s", response.status_code)
            return False
        except Exception as exc:
            logger.warning("zeptomail api send failed: %s", exc.__class__.__name__)
            return False

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> bool:
        if self._send_api(to, subject, text, html):
            return True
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
