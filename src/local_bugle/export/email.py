"""Email export destination: the paper's PDF sent as an attachment over SMTP.

``security`` chooses how the connection is protected:

* ``"starttls"`` (default, port 587): plain connect, then ``STARTTLS``.
* ``"ssl"`` (port 465): implicit TLS with :class:`smtplib.SMTP_SSL`.
* ``"none"``: no TLS. Only for a trusted local relay.

Email cannot be recalled once sent, so it never prunes (the base no-op), and it
is configured without ``per_destination_retention_days`` (SRS-BU-12).
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import ClassVar

from local_bugle.assembly.assembler import MASTHEAD_TITLE, format_issue_line
from local_bugle.export.base import ExportDestination, ExportError, paper_files
from local_bugle.models import DeliveryResult, DestinationType, Paper, ensure_utc

__all__ = ["SECURITY_MODES", "EmailExport"]

SECURITY_MODES = ("starttls", "ssl", "none")


class EmailExport(ExportDestination):
    """Send the paper PDF (optionally the EPUB too) to one or more recipients."""

    destination_type: ClassVar[DestinationType] = DestinationType.EMAIL

    def __init__(
        self,
        destination_id: str,
        *,
        smtp_host: str,
        from_addr: str,
        to_addrs: list[str] | tuple[str, ...] | str,
        smtp_port: int | None = None,
        security: str = "starttls",
        username: str | None = None,
        password: str | None = None,
        subject_prefix: str = MASTHEAD_TITLE,
        attach_epub: bool = False,
        retention_days: int | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        super().__init__(destination_id, retention_days)
        security = security.lower()
        if security not in SECURITY_MODES:
            raise ValueError(f"security must be one of {', '.join(SECURITY_MODES)}")
        recipients = [to_addrs] if isinstance(to_addrs, str) else list(to_addrs)
        recipients = [r.strip() for r in recipients if r and r.strip()]
        if not smtp_host:
            raise ValueError("smtp_host is required")
        if not from_addr or not recipients:
            raise ValueError("from_addr and at least one recipient are required")
        if (username is None) != (password is None):
            raise ValueError("username and password must be configured together")
        self.smtp_host = smtp_host
        self.smtp_port = int(smtp_port) if smtp_port else (465 if security == "ssl" else 587)
        self.security = security
        self.from_addr = from_addr
        self.to_addrs = recipients
        self.username = username
        self._password = password
        self.subject_prefix = subject_prefix
        self.attach_epub = attach_epub
        self.timeout_seconds = float(timeout_seconds)

    def build_message(self, paper: Paper) -> EmailMessage:
        formats = ["pdf", "epub"] if self.attach_epub and paper.epub_path else ["pdf"]
        files = paper_files(paper, formats)
        issue = format_issue_line(ensure_utc(paper.generated_at))
        msg = EmailMessage()
        msg["Subject"] = f"{self.subject_prefix} — {issue}"
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain="local-bugle.invalid")
        msg.set_content(
            f"Your edition of {MASTHEAD_TITLE} for {issue} is attached.\n\n"
            "This message was sent automatically by your self-hosted Local Bugle.\n"
        )
        for path in files:
            maintype, subtype = (
                ("application", "pdf") if path.suffix == ".pdf" else ("application", "epub+zip")
            )
            msg.add_attachment(
                Path(path).read_bytes(), maintype=maintype, subtype=subtype, filename=path.name
            )
        return msg

    def deliver(self, paper: Paper) -> DeliveryResult:
        msg = self.build_message(paper)
        try:
            self._send(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise ExportError(f"SMTP delivery failed: {type(exc).__name__}: {exc}") from exc
        return self.ok(f"emailed to {len(self.to_addrs)} recipient(s)")

    def _send(self, msg: EmailMessage) -> None:
        context = ssl.create_default_context()
        smtp: smtplib.SMTP
        if self.security == "ssl":
            smtp = smtplib.SMTP_SSL(
                self.smtp_host, self.smtp_port, timeout=self.timeout_seconds, context=context
            )
        else:
            smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout_seconds)
        with smtp:
            if self.security == "starttls":
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if self.username is not None and self._password is not None:
                smtp.login(self.username, self._password)
            refused = smtp.send_message(msg, from_addr=self.from_addr, to_addrs=self.to_addrs)
        if refused and len(refused) == len(self.to_addrs):
            raise smtplib.SMTPRecipientsRefused(refused)
