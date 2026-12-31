import logging
import smtplib
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import SessionLocal
from app.email_service import send_support_message
from app.models import LookupAnalytics, OnboardingEmail, User


logger = logging.getLogger(__name__)
WELCOME = "welcome"
REMINDER = "day-three"
SAMPLE_BARCODE = "3017620422003"


def enroll_verified_signup(session: Session, user_id: str, now: datetime) -> None:
    session.add_all([
        OnboardingEmail(user_id=user_id, kind=WELCOME, due_at=now),
        OnboardingEmail(user_id=user_id, kind=REMINDER, due_at=now + timedelta(days=3)),
    ])


def deliver_onboarding_emails(
    settings: Settings,
    session_factory: sessionmaker[Session] = SessionLocal,
    *,
    now: datetime | None = None,
    limit: int = 20,
) -> None:
    if not settings.support_mail_password:
        return
    timestamp = now or datetime.now(timezone.utc)
    for _ in range(limit):
        with session_factory() as session, session.begin():
            job = session.scalar(
                select(OnboardingEmail)
                .where(OnboardingEmail.completed_at.is_(None), OnboardingEmail.due_at <= timestamp)
                .order_by(OnboardingEmail.due_at, OnboardingEmail.user_id, OnboardingEmail.kind)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return
            user = session.get(User, job.user_id)
            if user and user.active and user.email_verified_at is not None:
                try:
                    if job.kind == WELCOME:
                        send_welcome(settings, user)
                    elif job.kind == REMINDER and not has_lookup_activity(session, user):
                        send_reminder(settings, user)
                except (smtplib.SMTPException, OSError) as exc:
                    job.due_at = timestamp + timedelta(minutes=15)
                    logger.warning("Onboarding email delivery deferred: %s", type(exc).__name__)
                    continue
            job.completed_at = timestamp


def has_lookup_activity(session: Session, user: User) -> bool:
    if user.first_successful_lookup_at is not None:
        return True
    return session.scalar(
        select(select(LookupAnalytics.id).where(LookupAnalytics.owner_user_id == user.id).exists())
    ) is True


def send_welcome(settings: Settings, user: User) -> None:
    website = settings.website_url.rstrip("/")
    send_support_message(
        settings, user.email, "Welcome to BarcodeNest — try your first lookup",
        "Welcome to BarcodeNest!\n\n"
        f"Try the lookup demo on the homepage: {website}/#homepage-lookup\n"
        f"Or run this example to get product JSON for Nutella without a key:\n\n"
        f"curl https://api.barcodenest.com/v1/public/demo/products/{SAMPLE_BARCODE}\n\n"
        f"To run it with your own key, open {website}/api-keys/ and use this request:\n\n"
        f'curl https://api.barcodenest.com/v1/products/{SAMPLE_BARCODE} -H "X-API-Key: YOUR_API_KEY"\n\n'
        "If you need help with your first request, reply to this email.\n\nThe BarcodeNest team",
        message_id=f"<onboarding-welcome.{user.id}@barcodenest.com>",
    )


def send_reminder(settings: Settings, user: User) -> None:
    website = settings.website_url.rstrip("/")
    send_support_message(
        settings, user.email, "Need help with your first BarcodeNest lookup?",
        "Have a UPC, EAN, or GTIN you’d like to look up?\n\n"
        f"Try a barcode in My Workspace: {website}/barcode-lookup/\n\n"
        "If you’re connecting the API or testing coverage, reply with what you’re building. "
        "We can help you get your first request working.\n\nThe BarcodeNest team",
        message_id=f"<onboarding-day-three.{user.id}@barcodenest.com>",
    )
