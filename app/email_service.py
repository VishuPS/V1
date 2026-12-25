import logging
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import httpx
from fastapi import HTTPException

from app.config import Settings
from app.mail_service import save_sent_copy

logger = logging.getLogger(__name__)

CHRISTMAS_OFFER_START = datetime(2026, 12, 9, tzinfo=timezone.utc)
CHRISTMAS_OFFER_END = datetime(2027, 1, 1, tzinfo=timezone.utc)


def send_registration_verification(settings: Settings, email: str, token: str) -> None:
    if not settings.support_mail_password:
        raise HTTPException(503, detail={
            "code": "verification_email_unavailable",
            "message": "Verification email is temporarily unavailable.",
        })
    message = EmailMessage()
    message["From"] = settings.support_mail_address
    message["To"] = email
    message["Subject"] = "Verify your BarcodeNest email"
    url = f"{settings.website_url.rstrip('/')}/verify-email/#token={token}"
    message.set_content(
        f"Confirm your BarcodeNest signup within 30 minutes:\n\n{url}\n\n"
        "You will need the password you entered when signing up. "
        "If you did not request this, you can ignore this message."
    )
    try:
        with smtplib.SMTP_SSL(
            "mail.spacemail.com", 465, timeout=10, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(settings.support_mail_address, settings.support_mail_password.get_secret_value())
            smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning("Registration verification email failed: %s", type(exc).__name__)
        raise HTTPException(503, detail={
            "code": "verification_email_unavailable",
            "message": "Verification email is temporarily unavailable.",
        }) from exc


def send_christmas_welcome(settings: Settings, user_id: str, email: str) -> None:
    if not CHRISTMAS_OFFER_START <= datetime.now(timezone.utc) < CHRISTMAS_OFFER_END:
        return
    if not settings.support_mail_password:
        logger.warning("Christmas welcome email unavailable: support mailbox is not configured")
        return

    url = f"{settings.website_url.rstrip('/')}/pricing/"
    offer = "Get 50% off your first 3 months of a monthly Creator or Starter subscription."
    redemption = "Choose a plan and enter XMAS50 at checkout by 31 December 2026."
    renewal = "After the first 3 months, Creator renews at $4.99/month and Starter at $9.99/month."
    try:
        send_support_message(
            settings, email, "Welcome to BarcodeNest — save 50% for 3 months",
            f"Welcome to BarcodeNest!\n\n{offer}\n{redemption}\n{renewal}\n\nView plans: {url}",
            message_id=f"<christmas-welcome-2026.{user_id}@barcodenest.com>",
        )
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning("Christmas welcome email delivery failed: %s", type(exc).__name__)


def send_support_message(
    settings: Settings, email: str, subject: str, body: str, *, message_id: str | None = None,
) -> None:
    if not settings.support_mail_password:
        raise RuntimeError("Support mailbox is not configured")
    message = EmailMessage()
    message["From"] = settings.support_mail_address
    message["To"] = email
    message["Subject"] = subject
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = message_id or make_msgid(domain=settings.support_mail_address.split("@")[-1])
    message.set_content(body)
    accepted = False
    try:
        with smtplib.SMTP_SSL(
            "mail.spacemail.com", 465,
            timeout=10,
            context=ssl.create_default_context(),
        ) as smtp:
            smtp.login(settings.support_mail_address, settings.support_mail_password.get_secret_value())
            smtp.send_message(message)
            accepted = True
    except (smtplib.SMTPException, OSError):
        if not accepted:
            raise
    try:
        save_sent_copy(settings, message)
    except HTTPException as exc:
        logger.warning("Support email sent, but Sent-folder filing failed: HTTP %s", exc.status_code)


@dataclass(frozen=True, slots=True)
class UsageWarning:
    email: str
    used: int
    limit: int
    period_end: datetime | None


@dataclass(frozen=True, slots=True)
class UsageLimitReached:
    email: str
    plan: str
    used: int
    limit: int
    period_end: datetime | None


class EmailProvider:
    def send_usage_warning(self, warning: UsageWarning) -> None:
        raise NotImplementedError

    def send_usage_limit_reached(self, notice: UsageLimitReached) -> None:
        raise NotImplementedError


class ResendEmailProvider(EmailProvider):
    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.resend_api_key
        self.sender = settings.email_from
        self.upgrade_url = f"{settings.website_url.rstrip('/')}/billing/"

    def send_usage_warning(self, warning: UsageWarning) -> None:
        if not self.api_key:
            return
        remaining = max(0, warning.limit - warning.used)
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "from": self.sender,
                "to": [warning.email],
                "subject": "You have used 90% of your BarcodeNest API allowance",
                "html": (
                    f"<p>You have used <strong>{warning.used}</strong> of {warning.limit} allowance units.</p>"
                    + (f"<p>{remaining} calls remain until {warning.period_end.date().isoformat()}.</p>" if warning.period_end else f"<p>{remaining} lifetime successful-result credits remain. Free credits do not reset.</p>")
                    + f'<p><a href="{self.upgrade_url}">View upgrade options</a></p>'
                ),
            },
            timeout=10,
        )
        response.raise_for_status()

    def send_usage_limit_reached(self, notice: UsageLimitReached) -> None:
        if not self.api_key:
            return
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "from": self.sender,
                "to": [notice.email],
                "subject": "You have reached your BarcodeNest API limit",
                "html": (
                    "<h1>Your API allowance has been used</h1>"
                    f"<p>Your <strong>{notice.plan.title()}</strong> plan has used "
                    f"<strong>{notice.used}</strong> of {notice.limit} API calls.</p>"
                    + (f"<p>Your allowance resets on {notice.period_end.date().isoformat()}. Until then, additional product lookups will be blocked.</p>" if notice.period_end else "<p>Your lifetime free-result credits do not reset. Upgrade to continue receiving matched products.</p>")
                    + f'<p><a href="{self.upgrade_url}">Upgrade your BarcodeNest plan</a> '
                    "to restore access with a higher monthly allowance.</p>"
                    "<p>â€” The BarcodeNest team</p>"
                ),
            },
            timeout=10,
        )
        response.raise_for_status()


def send_usage_warning_safely(settings: Settings, warning: UsageWarning | None) -> None:
    if warning is None:
        return
    try:
        if warning.period_end is None:
            send_free_upgrade_email(settings, warning)
        else:
            ResendEmailProvider(settings).send_usage_warning(warning)
    except Exception as exc:
        logger.warning("Usage warning email delivery failed: %s", type(exc).__name__)


def send_usage_limit_reached_safely(
    settings: Settings, notice: UsageLimitReached | None
) -> None:
    if notice is None:
        return
    try:
        if notice.plan == "FREE":
            send_free_upgrade_email(settings, notice)
        else:
            ResendEmailProvider(settings).send_usage_limit_reached(notice)
    except Exception as exc:
        logger.warning("Usage limit email delivery failed: %s", type(exc).__name__)


def send_free_upgrade_email(settings: Settings, notice: UsageWarning | UsageLimitReached) -> None:
    if isinstance(notice, UsageLimitReached):
        subject = "Limit reached - Upgrade to continue using BarcodeNest!"
        introduction = "You have reached the Free tier limit in BarcodeNest."
        next_step = "To continue using BarcodeNest, upgrade to Starter or purchase a one-time pack of 500 API calls."
    else:
        subject = "You’ve used more than 75% of your BarcodeNest Free credits"
        introduction = (
            f"You’ve used {notice.used} of your {notice.limit} Free lookup credits. "
            f"You have {notice.limit - notice.used} remaining."
        )
        next_step = "To keep using BarcodeNest after you reach the limit, upgrade to Starter or purchase a one-time pack of 500 API calls."
    base = settings.website_url.rstrip("/")
    offer = ""
    if CHRISTMAS_OFFER_START <= datetime.now(timezone.utc) < CHRISTMAS_OFFER_END:
        offer = (
            "\n\nGet 50% off your first 3 months of monthly Starter with code XMAS50. "
            "Enter it at checkout by 31 December 2026. Starter then renews at $9.99/month."
        )
    send_support_message(
        settings, notice.email, subject,
        f"Dear Customer,\n\n{introduction}\n\n{next_step}{offer}\n\n"
        f"Upgrade to Starter: {base}/billing/?plan=STARTER&interval=month\n"
        f"Buy a 500-call pack: {base}/billing/?plan=ONE_TIME\n\n"
        "Please reach out to us if you need any help!\n\nThank you,\nThe BarcodeNest team",
    )
