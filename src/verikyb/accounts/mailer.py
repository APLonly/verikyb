"""The emails that give people their temporary password: on a new account, and on a reset.

Sent over SMTP (any provider: Gmail, Brevo, SendGrid, Office 365) with STARTTLS or TLS. Without a
server configured, or when it refuses, nothing is sent, and the admin is shown the password once,
to pass on in person.
"""

import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from verikyb.accounts.models import Account
from verikyb.settings import Settings


class EmailNotSentError(Exception):
    """The email did not go; the message says why, for the admin."""


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str) -> None:
        """Sends the email, or raises EmailNotSentError."""
        ...


class SmtpMailer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def send(self, to: str, subject: str, body: str) -> None:
        settings = self._settings
        assert settings.smtp_host
        assert settings.smtp_sender
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = settings.smtp_sender, to, subject
        message.set_content(body)
        context = ssl.create_default_context()
        try:
            if settings.smtp_security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20, context=context)
            else:
                server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
            with server:
                if settings.smtp_security == "starttls":
                    server.starttls(context=context)
                if settings.smtp_username and settings.smtp_password:
                    server.login(settings.smtp_username, settings.smtp_password.get_secret_value())
                server.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            raise EmailNotSentError(f"the email server refused or could not be reached ({type(error).__name__}: {error})") from error


class NoMailer:
    """No email server configured: nothing is sent (nor logged: it holds a password), and the admin
    is told, and shown the password once instead."""

    def send(self, to: str, subject: str, body: str) -> None:
        raise EmailNotSentError("no email server is configured (VERIKYB_SMTP_HOST)")


def mailer_for(settings: Settings) -> Mailer:
    if settings.smtp_host and settings.smtp_sender:
        return SmtpMailer(settings)
    return NoMailer()


def password_email(account: Account, password: str, *, sign_in_url: str | None, new: bool) -> tuple[str, str]:
    """The subject and body for a new account's or a reset's temporary password."""
    expires = f"{account.password_expires_at:%d %B %Y}" if account.password_expires_at else "in 7 days"
    opening = f"An account has been created for you on VeriKYB, as {account.role}." if new else "Your VeriKYB password has been reset by an admin."
    where = f"Sign in at {sign_in_url} with:" if sign_in_url else "Sign in with:"
    body = (
        f"Hello {account.full_name},\n\n{opening}\n\n{where}\n\n"
        f"    Username: {account.username}\n    Temporary password: {password}\n\n"
        f"You will be asked to choose your own password straight away. The temporary password stops working on {expires}.\n\n"
        "If you did not expect this email, tell your VeriKYB admin.\n"
    )
    return ("Your VeriKYB account" if new else "Your VeriKYB password was reset"), body
