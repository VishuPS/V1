"""Preview or send the new upgrade emails to existing eligible Free accounts."""

import argparse
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.auth import claim_free_upgrade_notice
from app.config import get_settings
from app.db import SessionLocal
from app.email_service import FREE_UPGRADE_WARNING_PERCENT, send_free_upgrade_email
from app.models import Subscription, User

FREE_LIMIT = 250


def run(*, send: bool = False, exclude_name: str | None = None) -> None:
    settings = get_settings()
    if send and not settings.support_mail_password:
        raise RuntimeError("Configure the support mailbox before sending.")
    newer = aliased(Subscription)
    latest = ~select(newer.id).where(
        newer.user_id == Subscription.user_id, newer.created_at > Subscription.created_at,
    ).exists()
    customers = select(Subscription.id, Subscription.free_credits_used).join(User).where(
            latest, User.active.is_(True), User.is_admin.is_(False),
            Subscription.plan_code == "FREE", Subscription.status == "active",
            (
                (Subscription.free_credits_used >= FREE_LIMIT) & Subscription.free_limit_notice_at.is_(None)
            ) | (
                (Subscription.free_credits_used * 100 >= FREE_LIMIT * FREE_UPGRADE_WARNING_PERCENT)
                & (Subscription.free_credits_used < FREE_LIMIT)
                & Subscription.free_warning_notice_at.is_(None)
            ),
    )
    if exclude_name:
        customers = customers.where(func.lower(func.trim(User.display_name)) != exclude_name.strip().lower())
    with SessionLocal() as session:
        eligible = session.execute(customers).all()
    warnings = sum(used < FREE_LIMIT for _, used in eligible)
    print(f"Eligible accounts: {warnings} approaching the limit, {len(eligible) - warnings} at the limit.")
    if not send:
        return
    with SessionLocal() as session:
        sent = failures = 0
        for subscription_id, _ in eligible:
            subscription = session.scalar(select(Subscription).where(
                Subscription.id == subscription_id, latest,
            ))
            if subscription is None:
                continue
            notice = claim_free_upgrade_notice(
                session, subscription, subscription.free_credits_used, FREE_LIMIT, datetime.now(timezone.utc),
            )
            session.commit()
            if notice is not None:
                try:
                    send_free_upgrade_email(settings, notice)
                    sent += 1
                except (OSError, RuntimeError) as error:
                    failures += 1
                    print(f"Delivery could not be confirmed: {type(error).__name__}.")
        print(f"Accepted by mail server: {sent}. Unconfirmed: {failures}.")
        if failures:
            raise RuntimeError("Some Free upgrade email deliveries could not be confirmed.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="Send real customer email")
    parser.add_argument("--exclude-name", help="Exclude an account already contacted")
    args = parser.parse_args()
    run(send=args.send, exclude_name=args.exclude_name)


if __name__ == "__main__":
    main()
