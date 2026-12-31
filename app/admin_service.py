from app.models import InventoryItem,StockMovement,AssetRecord,AssetEvent
from app import allowances
from app.call_packs import details as pack_details
from app.models import CallPack
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.admin_schemas import (
    AdminActivity,
    AdminApiKey,
    AdminDashboardSummary,
    LookupActivationWeek,
    LookupAnalyticsSummary,
    LookupMissItem,
    LookupMissList,
    AdminRegeneratedKey,
    AdminSubscription,
    AdminUserDetails,
    AdminUserList,
    AdminUserListItem,
    AdminWorkspaceUsage,
    AdminToolUsage,
)
from app.auth import current_period, issue_api_key
from app.config import Settings, get_settings
from app.entitlements import capacity_for
from app.models import (
    ApiClient,
    ApiKey,
    AuthSession,
    DailyUsage,
    FallbackProviderState,
    MonthlyUsage,
    LookupAnalytics,
    Product,
    Subscription,
    User,
    ServiceUsage,
    VaultProduct,
    SkuAllocation,
    LabelTemplate,
)


def lookup_activation_weeks(session: Session, *, weeks: int) -> list[LookupActivationWeek]:
    now = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    starts = [monday - timedelta(weeks=offset) for offset in range(weeks)]
    activated = User.first_successful_lookup_at
    counts = session.execute(select(*[
        func.count().filter(activated >= start, activated < start + timedelta(weeks=1))
        for start in starts
    ]).where(activated >= starts[-1], activated <= now)).one()
    return [LookupActivationWeek(week_start=start.date(), activated_accounts=count)
            for start, count in zip(starts, counts)]


def lookup_analytics_summary(session: Session, *, days: int) -> LookupAnalyticsSummary:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    valid, found, unique_gtins, unique_misses, single, batch, local_hits, attempts, fallback_hits = session.execute(
        select(
            func.count(LookupAnalytics.id),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.found.is_(True)),
            func.count(func.distinct(LookupAnalytics.canonical_gtin)),
            func.count(func.distinct(LookupAnalytics.canonical_gtin)).filter(LookupAnalytics.found.is_(False)),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.endpoint_type == "single"),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.endpoint_type == "batch"),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.local_found.is_(True)),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.fallback_attempted.is_(True)),
            func.count(LookupAnalytics.id).filter(LookupAnalytics.provider_found.is_not(None)),
        ).where(LookupAnalytics.occurred_at >= since)
    ).one()
    valid = int(valid or 0)
    found = int(found or 0)
    local_hits = int(local_hits or 0)
    local_misses = valid - local_hits
    fallback_hits = int(fallback_hits or 0)
    missed_gtins = (
        select(LookupAnalytics.canonical_gtin)
        .where(
            LookupAnalytics.occurred_at >= since,
            LookupAnalytics.found.is_(False),
        )
        .distinct()
        .subquery()
    )
    currently_unresolved = session.scalar(
        select(func.count())
        .select_from(missed_gtins)
        .where(
            ~select(Product.barcode)
            .where(Product.barcode == missed_gtins.c.canonical_gtin)
            .exists()
        )
    ) or 0
    resolved_after_miss = session.scalar(
        select(func.count())
        .select_from(missed_gtins)
        .where(
            select(Product.barcode)
            .where(Product.barcode == missed_gtins.c.canonical_gtin)
            .exists()
        )
    ) or 0
    return LookupAnalyticsSummary(
        period_days=days,
        valid_lookups=valid,
        found_lookups=found,
        missed_lookups=valid - found,
        hit_rate=round(found / valid * 100, 1) if valid else None,
        unique_gtins=int(unique_gtins or 0),
        unique_missed_gtins=int(unique_misses or 0),
        single_lookups=int(single or 0),
        batch_lookups=int(batch or 0),
        local_hits=local_hits,
        local_misses=local_misses,
        fallback_attempts=int(attempts or 0),
        fallback_hits=fallback_hits,
        final_misses=valid - found,
        currently_unresolved_gtins=currently_unresolved,
        resolved_after_miss_gtins=resolved_after_miss,
        local_hit_rate=round(local_hits / valid * 100, 1) if valid else None,
        fallback_recovery_rate=round(fallback_hits / local_misses * 100, 1) if local_misses else None,
        effective_hit_rate=round(found / valid * 100, 1) if valid else None,
    )


def lookup_misses(session: Session, *, days: int, limit: int) -> LookupMissList:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    unresolved_filter = ~select(Product.barcode).where(
        Product.barcode == LookupAnalytics.canonical_gtin
    ).exists()
    base = (
        select(
            LookupAnalytics.canonical_gtin,
            LookupAnalytics.barcode_type,
            func.count(LookupAnalytics.id).label("request_count"),
            func.count(func.distinct(LookupAnalytics.owner_user_id)).label("unique_accounts"),
            func.min(LookupAnalytics.occurred_at).label("first_seen_at"),
            func.max(LookupAnalytics.occurred_at).label("last_seen_at"),
            func.max(LookupAnalytics.occurred_at).filter(LookupAnalytics.fallback_attempted.is_(True)).label("last_fallback_check"),
            func.max(LookupAnalytics.provider_found).label("provider_found"),
        )
        .where(
            LookupAnalytics.occurred_at >= since,
            LookupAnalytics.found.is_(False),
            unresolved_filter,
        )
        .group_by(LookupAnalytics.canonical_gtin, LookupAnalytics.barcode_type)
    )
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.execute(
        base
        .order_by(func.count(LookupAnalytics.id).desc(), func.max(LookupAnalytics.occurred_at).desc())
        .limit(limit)
    ).all()
    return LookupMissList(
        period_days=days,
        items=[_lookup_miss_item(session, row) for row in rows],
        total=total,
    )


def _lookup_miss_item(session: Session, row) -> LookupMissItem:
    states = session.scalars(
        select(FallbackProviderState).where(
            FallbackProviderState.canonical_gtin == row.canonical_gtin
        ).order_by(FallbackProviderState.checked_at.desc())
    ).all()
    last_check = states[0].checked_at if states else row.last_fallback_check
    if row.provider_found:
        status_label = "Recovered"
    elif states and states[0].status == "unavailable":
        status_label = "Provider unavailable"
    elif states or row.last_fallback_check:
        status_label = "Still missing"
    else:
        status_label = "Not checked"
    return LookupMissItem(
        canonical_gtin=row.canonical_gtin, barcode_type=row.barcode_type,
        request_count=row.request_count, unique_accounts=row.unique_accounts,
        first_seen_at=row.first_seen_at, last_seen_at=row.last_seen_at,
        fallback_status=status_label, last_fallback_check=last_check,
    )


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "user_not_found", "message": "The user was not found"},
    )


def _start_of_today() -> datetime:
    now = datetime.now(timezone.utc)
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc)


TOOL_CATEGORIES=("generation","scans","labels","enrichment","validation","vault_exports","sku_generation","bulk_rows","audit_rows")


def workspace_usage(session: Session, plans: dict[str,str]) -> dict[str,AdminWorkspaceUsage]:
    settings=get_settings();period=current_period()
    result={uid:AdminWorkspaceUsage(period_start=period,tools={
        category:AdminToolUsage(limit=getattr(settings.service_limits.get(plan),category,settings.workspace_monthly_limits.get(plan,{}).get(category)),
            remaining=getattr(settings.service_limits.get(plan),category,settings.workspace_monthly_limits.get(plan,{}).get(category))) for category in TOOL_CATEGORIES},
        vault_capacity=settings.vault_limits.get(plan,0),sku_capacity=settings.sku_record_limits.get(plan,0),label_template_capacity=settings.label_template_limits.get(plan,0)) for uid,plan in plans.items()}
    if not plans:
        return result
    for user in session.scalars(select(User).where(User.id.in_(plans))):
        result[user.id].vault_capacity=capacity_for(user,plans[user.id],settings)
    for model,field in [(AssetRecord,"asset_records"),(AssetEvent,"asset_events"),(InventoryItem,"inventory_records"),(StockMovement,"stock_movements"),(SkuAllocation,"sku_allocations"),(LabelTemplate,"label_templates")]:
        for uid,count in session.execute(select(model.user_id,func.count()).where(model.user_id.in_(plans)).group_by(model.user_id)):
            setattr(result[uid],field,count)
    scopes={"user:"+uid:uid for uid in plans}
    for usage in session.scalars(select(ServiceUsage).where(ServiceUsage.account_scope.in_(scopes),ServiceUsage.period_start==period)):
        if usage.category in TOOL_CATEGORIES:
            item=result[scopes[usage.account_scope]].tools[usage.category]
            item.used=usage.units;item.last_used_at=usage.updated_at
            item.remaining=max(0,item.limit-item.used) if item.limit is not None else None
    for uid,count,last in session.execute(select(VaultProduct.user_id,func.count(),func.max(VaultProduct.updated_at)).where(VaultProduct.user_id.in_(plans)).group_by(VaultProduct.user_id)):
        result[uid].vault_products=count;result[uid].vault_last_updated_at=last
    for uid,count in session.execute(select(VaultProduct.user_id,func.count()).where(VaultProduct.user_id.in_(plans),VaultProduct.created_at>=datetime(period.year,period.month,1,tzinfo=timezone.utc)).group_by(VaultProduct.user_id)):
        result[uid].vault_created_this_month=count
    return result


def dashboard_summary(session: Session) -> AdminDashboardSummary:
    today = _start_of_today()
    month = datetime(today.year, today.month, 1, tzinfo=timezone.utc)
    usage_month = current_period(today)
    return AdminDashboardSummary(
        asset_records=session.scalar(select(func.count()).select_from(AssetRecord)) or 0,
        asset_events=session.scalar(select(func.count()).select_from(AssetEvent)) or 0,
        inventory_records=session.scalar(select(func.count()).select_from(InventoryItem)) or 0,
        stock_movements=session.scalar(select(func.count()).select_from(StockMovement)) or 0,
        sku_allocations=session.scalar(select(func.count()).select_from(SkuAllocation)) or 0,
        label_templates=session.scalar(select(func.count()).select_from(LabelTemplate)) or 0,
        tool_units_month={category:count for category,count in session.execute(select(ServiceUsage.category,func.sum(ServiceUsage.units)).where(ServiceUsage.period_start==usage_month,ServiceUsage.category.in_(TOOL_CATEGORIES)).group_by(ServiceUsage.category))},
        vault_products=session.scalar(select(func.count()).select_from(VaultProduct)) or 0,
        vault_accounts=session.scalar(select(func.count(func.distinct(VaultProduct.user_id)))) or 0,
        active_call_packs=session.scalar(select(func.count()).select_from(CallPack).where(CallPack.expires_at > datetime.now(timezone.utc), CallPack.used < CallPack.calls)) or 0,
        total_users=session.scalar(select(func.count()).select_from(User)) or 0,
        new_users_today=session.scalar(
            select(func.count()).select_from(User).where(User.created_at >= today)
        ) or 0,
        new_users_this_month=session.scalar(
            select(func.count()).select_from(User).where(User.created_at >= month)
        ) or 0,
        total_api_keys=session.scalar(select(func.count()).select_from(ApiKey)) or 0,
        active_api_keys=session.scalar(
            select(func.count()).select_from(ApiKey).where(ApiKey.active.is_(True))
        ) or 0,
        total_requests_today=session.scalar(
            select(func.coalesce(func.sum(DailyUsage.request_count), 0)).where(
                DailyUsage.usage_date == today.date()
            )
        ) or 0,
        total_requests_this_month=session.scalar(
            select(func.coalesce(func.sum(MonthlyUsage.request_count), 0)).where(
                MonthlyUsage.period_start == usage_month
            )
        ) or 0,
        active_subscriptions=session.scalar(
            select(func.count()).select_from(Subscription).where(
                Subscription.plan_code.in_(["CREATOR", "STARTER", "GROWTH"]),
                Subscription.status.in_(["active", "trialing"]),
            )
        ) or 0,
        subscriptions_connected=True,
    )


def list_users(
    session: Session, *, search: str | None, limit: int, offset: int
) -> AdminUserList:
    filters = []
    if search and (term := search.strip()):
        pattern = f"%{term}%"
        filters.append(
            or_(
                User.display_name.ilike(pattern),
                User.email.ilike(pattern),
                User.organization.ilike(pattern),
            )
        )
    where = and_(*filters) if filters else None
    total_query = select(func.count()).select_from(User)
    if where is not None:
        total_query = total_query.where(where)
    total = session.scalar(total_query) or 0
    query = (
        select(User, ApiClient, Subscription)
        .outerjoin(ApiClient, ApiClient.owner_user_id == User.id)
        .outerjoin(Subscription, Subscription.user_id == User.id)
        .order_by(User.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if where is not None:
        query = query.where(where)
    rows = session.execute(query).unique().all()
    workspaces=workspace_usage(session,{user.id:subscription.plan_code if subscription else client.plan if client else "FREE" for user,client,subscription in rows})
    items = []
    for user, client, subscription in rows:
        active_keys = session.scalar(
            select(func.count()).select_from(ApiKey).where(
                ApiKey.owner_user_id == user.id, ApiKey.active.is_(True)
            )
        ) or 0
        total_keys = session.scalar(
            select(func.count()).select_from(ApiKey).where(ApiKey.owner_user_id == user.id)
        ) or 0
        key_status = "active" if active_keys else ("revoked" if total_keys else "none")
        items.append(
            AdminUserListItem(
                workspace_usage=workspaces[user.id],
                id=user.id,
                display_name=user.display_name,
                email=user.email,
                organization=user.organization,
                created_at=user.created_at,
                plan=subscription.plan_code if subscription else client.plan if client else "—",
                api_key_status=key_status,
                is_admin=user.is_admin,
                active=user.active,
                usage=allowances.used(subscription) if subscription else 0,
                usage_limit=allowances.limit(subscription) if subscription else 0,
                usage_percentage=(round(allowances.used(subscription) / allowances.limit(subscription) * 100, 1) if subscription and allowances.limit(subscription) else 0),
                subscription_status=subscription.status if subscription else "none",
                usage_period_start=allowances.start(subscription) if subscription else None,
                usage_period_end=allowances.end(subscription) if subscription else None,
            )
        )
    return AdminUserList(items=items, total=total, limit=limit, offset=offset)


def user_details(session: Session, user_id: str) -> AdminUserDetails:
    user = session.get(User, user_id)
    if user is None:
        raise _not_found()
    client = session.scalar(select(ApiClient).where(ApiClient.owner_user_id == user.id))
    keys = session.scalars(
        select(ApiKey)
        .where(ApiKey.owner_user_id == user.id)
        .order_by(ApiKey.created_at.desc())
    ).all()
    today = _start_of_today().date()
    period = current_period()
    key_ids = [key.id for key in keys]
    request_today = request_month = lookup_month = 0
    if key_ids:
        request_today = session.scalar(
            select(func.coalesce(func.sum(DailyUsage.request_count), 0)).where(
                DailyUsage.api_key_id.in_(key_ids), DailyUsage.usage_date == today
            )
        ) or 0
        request_month, lookup_month = session.execute(
            select(
                func.coalesce(func.sum(MonthlyUsage.request_count), 0),
                func.coalesce(func.sum(MonthlyUsage.lookup_count), 0),
            ).where(
                MonthlyUsage.api_key_id.in_(key_ids),
                MonthlyUsage.period_start == period,
            )
        ).one()
    subscription = session.scalar(
        select(Subscription)
        .where(Subscription.user_id == user.id)
        .order_by(Subscription.created_at.desc())
    )
    if subscription and subscription.plan_code == "ONE_TIME":
        from app.call_packs import sync
        sync(session, subscription)
    activity = [AdminActivity(kind="registered", label="Account registered", occurred_at=user.created_at)]
    if user.last_login_at:
        activity.append(AdminActivity(kind="login", label="Last signed in", occurred_at=user.last_login_at))
    for key in keys:
        activity.append(AdminActivity(kind="api_key", label=f"API key {key.key_prefix} created", occurred_at=key.created_at))
        if key.last_used_at:
            activity.append(AdminActivity(kind="request", label=f"API key {key.key_prefix} used", occurred_at=key.last_used_at))
    workspace=workspace_usage(session,{user.id:subscription.plan_code if subscription else client.plan if client else "FREE"})[user.id]
    for category,usage in workspace.tools.items():
        if usage.last_used_at:
            activity.append(AdminActivity(kind="tool_usage",label=f"{category.replace('_',' ').title()}: {usage.used} units this month (latest activity)",occurred_at=usage.last_used_at))
    if workspace.vault_last_updated_at:
        activity.append(AdminActivity(kind="vault",label="Saved product last created or edited",occurred_at=workspace.vault_last_updated_at))
    activity.sort(key=lambda item: item.occurred_at, reverse=True)
    return AdminUserDetails(
        workspace_usage=workspace,
        id=user.id,
        display_name=user.display_name,
        email=user.email,
        organization=user.organization,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        active=user.active,
        is_admin=user.is_admin,
        plan=client.plan if client else "—",
        api_keys=[AdminApiKey.model_validate(key, from_attributes=True) for key in keys],
        request_count_today=request_today,
        request_count_month=request_month,
        lookup_count_month=lookup_month,
        usage_period=period,
        subscription=(
            AdminSubscription(
                call_packs=pack_details(session, user_id),
                plan=subscription.plan_code,
                status=subscription.status,
                provider=subscription.provider,
                current_period_end=subscription.current_period_end,
                cancel_at_period_end=subscription.cancel_at_period_end,
                billing_interval=subscription.billing_interval,
                monthly_calls_used=allowances.used(subscription),
                monthly_call_limit=allowances.limit(subscription),
                usage_percentage=(round(allowances.used(subscription) / allowances.limit(subscription) * 100, 1) if allowances.limit(subscription) else 0),
                usage_period_start=allowances.start(subscription),
                usage_period_end=allowances.end(subscription),
            )
            if subscription else None
        ),
        recent_activity=activity[:12],
    )


def set_account_active(
    session: Session, *, actor_id: str, user_id: str, active: bool
) -> AdminUserDetails:
    user = session.get(User, user_id)
    if user is None:
        raise _not_found()
    if user.id == actor_id and not active:
        raise HTTPException(
            status_code=409,
            detail={"code": "self_disable_forbidden", "message": "Administrators cannot disable their own account"},
        )
    user.active = active
    session.execute(
        update(ApiClient).where(ApiClient.owner_user_id == user.id).values(active=active)
    )
    if not active:
        now = datetime.now(timezone.utc)
        session.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
    session.commit()
    return user_details(session, user.id)


def set_admin_role(
    session: Session, *, actor_id: str, user_id: str, is_admin: bool
) -> AdminUserDetails:
    user = session.get(User, user_id)
    if user is None:
        raise _not_found()
    if user.id == actor_id and not is_admin:
        raise HTTPException(
            status_code=409,
            detail={"code": "self_demotion_forbidden", "message": "Administrators cannot demote themselves"},
        )
    if user.is_admin and not is_admin:
        remaining = session.scalar(
            select(func.count()).select_from(User).where(
                User.is_admin.is_(True), User.active.is_(True), User.id != user.id
            )
        ) or 0
        if remaining == 0:
            raise HTTPException(
                status_code=409,
                detail={"code": "last_admin_required", "message": "At least one active administrator is required"},
            )
    user.is_admin = is_admin
    session.commit()
    return user_details(session, user.id)


def regenerate_user_key(
    session: Session,
    settings: Settings,
    *,
    user_id: str,
    key_id: str | None,
    name: str,
) -> AdminRegeneratedKey:
    user = session.get(User, user_id)
    if user is None:
        raise _not_found()
    client = session.scalar(select(ApiClient).where(ApiClient.owner_user_id == user.id))
    if client is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "account_not_provisioned", "message": "The user has no API client"},
        )
    old_key = None
    if key_id:
        old_key = session.scalar(
            select(ApiKey).where(ApiKey.id == key_id, ApiKey.owner_user_id == user.id).with_for_update()
        )
        if old_key is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "api_key_not_found", "message": "The API key was not found"},
            )
    else:
        old_key = session.scalar(
            select(ApiKey)
            .where(ApiKey.owner_user_id == user.id, ApiKey.active.is_(True))
            .order_by(ApiKey.created_at.desc())
            .with_for_update()
        )
    if old_key:
        old_key.active = False
    key, raw_key = issue_api_key(
        session, client, settings, name=(old_key.name if old_key and old_key.name else name), commit=False
    )
    key.owner_user_id = user.id
    session.commit()
    session.refresh(key)
    return AdminRegeneratedKey(
        id=key.id, key_prefix=key.key_prefix, api_key=raw_key, created_at=key.created_at
    )
