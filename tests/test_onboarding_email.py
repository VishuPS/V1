from datetime import datetime, timedelta, timezone

from pydantic import SecretStr
from sqlalchemy import select

from app.config import get_settings
from app.models import OnboardingEmail, User
from app.onboarding_email import deliver_onboarding_emails
from app.registration import provision_free_account
from tests.test_admin import create_user


def register_verified(session_factory, email):
    with session_factory() as session:
        _, registration = provision_free_account(
            session, email=email, display_name=email, password_hash=None,
            organization=None, settings=get_settings(),
            email_verified_at=datetime.now(timezone.utc),
        )
    return registration.api_key


def test_day_three_reminder_skips_misses_matches_inactive_and_existing_accounts(
    unauthenticated_client, session_factory, monkeypatch,
):
    keys = {
        state: register_verified(session_factory, f"{state}@example.com")
        for state in ("idle", "missed", "matched", "inactive")
    }
    create_user(session_factory, email="existing@example.com", name="Existing")
    with session_factory() as session:
        inactive = session.scalar(select(User).where(User.email == "inactive@example.com"))
        inactive.active = False
        session.commit()

    sent = []
    monkeypatch.setattr("app.onboarding_email.send_support_message", lambda _, *args, **kwargs: sent.append(args))
    settings = get_settings().model_copy(update={"support_mail_password": SecretStr("fake")})
    now = datetime.now(timezone.utc)
    deliver_onboarding_emails(settings, session_factory, now=now)
    deliver_onboarding_emails(settings, session_factory, now=now)
    assert {email for email, _, _ in sent} == {"idle@example.com", "missed@example.com", "matched@example.com"}
    assert len(sent) == 3
    for _, subject, body in sent:
        assert subject.startswith("Welcome")
        assert "curl https://api.barcodenest.com/v1/public/demo/products/3017620422003" in body
        assert "/#homepage-lookup" in body
        assert all(key not in body for key in keys.values())

    assert unauthenticated_client.get(
        "/v1/products/4006381333931", headers={"X-API-Key": keys["missed"]},
    ).status_code == 404
    assert unauthenticated_client.get(
        "/v1/products/3017620422003", headers={"X-API-Key": keys["matched"]},
    ).status_code == 200
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(hours=71))
    assert len(sent) == 3
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(hours=72))
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(days=4))
    assert len(sent) == 4
    assert sent[-1][0] == "idle@example.com"
    assert "reply" in sent[-1][2]


def test_onboarding_retries_smtp_failures_before_marking_complete(session_factory, monkeypatch):
    register_verified(session_factory, "retry@example.com")
    attempts = []

    def flaky_mailer(settings, email, subject, body, *, message_id):
        attempts.append(message_id)
        if len(attempts) == 1:
            raise OSError("Temporary SMTP failure")

    monkeypatch.setattr("app.onboarding_email.send_support_message", flaky_mailer)
    settings = get_settings().model_copy(update={"support_mail_password": SecretStr("fake")})
    now = datetime.now(timezone.utc)
    deliver_onboarding_emails(settings, session_factory, now=now)
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(minutes=14))
    with session_factory() as session:
        welcome = session.scalar(select(OnboardingEmail).where(OnboardingEmail.kind == "welcome"))
        assert welcome.completed_at is None
    assert len(attempts) == 1
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(minutes=15))
    deliver_onboarding_emails(settings, session_factory, now=now + timedelta(minutes=16))
    assert len(attempts) == 2 and attempts[0] == attempts[1]
