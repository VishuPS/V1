import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete, or_, update
from sqlalchemy.orm import Session

from app.auth import AuthContext
from app.models import LookupAnalytics, User


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LookupOutcome:
    canonical_gtin: str
    barcode_type: str
    found: bool
    local_found: bool = False
    fallback_attempted: bool = False
    providers_attempted: tuple[str, ...] = ()
    provider_found: str | None = None


def record_lookup_outcomes_safely(
    source_session: Session,
    context: AuthContext,
    outcomes: list[LookupOutcome],
    *,
    endpoint_type: str,
    retention_days: int,
    now: datetime | None = None,
) -> None:
    """Persist valid lookup outcomes independently; telemetry must never fail an API call."""
    if not outcomes:
        return
    timestamp = now or datetime.now(timezone.utc)
    request_id = str(uuid4())
    bind = source_session.get_bind()
    try:
        owner_id = context.api_key.owner_user_id or context.client.owner_user_id
        with Session(bind=bind, expire_on_commit=False) as analytics_session:
            analytics_session.execute(
                delete(LookupAnalytics).where(
                    LookupAnalytics.occurred_at < timestamp - timedelta(days=retention_days)
                )
            )
            analytics_session.add_all(
                LookupAnalytics(
                    request_id=request_id,
                    api_key_id=context.api_key.id,
                    owner_user_id=owner_id,
                    canonical_gtin=outcome.canonical_gtin,
                    barcode_type=outcome.barcode_type,
                    endpoint_type=endpoint_type,
                    found=outcome.found,
                    local_found=outcome.local_found,
                    fallback_attempted=outcome.fallback_attempted,
                    providers_attempted=list(outcome.providers_attempted),
                    provider_found=outcome.provider_found,
                    resolution_source=outcome.provider_found,
                    resolution_timestamp=timestamp if outcome.provider_found else None,
                    plan_code=context.client.plan,
                    occurred_at=timestamp,
                )
                for outcome in outcomes
            )
            if owner_id and endpoint_type in {"single", "batch"} and any(outcome.found for outcome in outcomes):
                analytics_session.execute(
                    update(User)
                    .where(User.id == owner_id, or_(
                        User.first_successful_lookup_at.is_(None),
                        User.first_successful_lookup_at > timestamp,
                    ))
                    .values(first_successful_lookup_at=timestamp, updated_at=User.updated_at)
                )
            from app.config import get_settings
            if get_settings().recovery_enabled:
                from app.recovery import enqueue
                enqueue(analytics_session, [o.canonical_gtin for o in outcomes if not o.found], timestamp)
            analytics_session.commit()
    except Exception:
        logger.exception("Lookup analytics write failed")
