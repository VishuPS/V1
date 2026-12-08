import hashlib
import hmac
import json
import time
from urllib.parse import urlencode
from calendar import monthrange
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import ApiClient, StripeWebhookEvent, Subscription, current_month_end


def payment_link_checkout(settings: Settings, user_id: str, email: str, plan: str, billing_interval: str = "month") -> str | None:
    links = {
        ("STARTER", "month"): settings.stripe_starter_payment_link,
        ("GROWTH", "month"): settings.stripe_growth_payment_link,
    }
    link = links.get((plan, billing_interval))
    if not link:
        return None
    signature = hmac.new(settings.api_key_hash_secret.encode(), user_id.encode(), hashlib.sha256).hexdigest()
    query = urlencode({"client_reference_id": f"{user_id}_{signature}", "prefilled_email": email})
    return f"{link}{'&' if '?' in link else '?'}{query}"


def verified_reference(value: str | None, settings: Settings) -> str | None:
    if not value or "_" not in value:
        return None
    user_id, signature = value.rsplit("_", 1)
    expected = hmac.new(settings.api_key_hash_secret.encode(), user_id.encode(), hashlib.sha256).hexdigest()
    return user_id if hmac.compare_digest(expected, signature) else None


class StripeClient:
    base_url = "https://api.stripe.com/v1"

    def __init__(self, settings: Settings) -> None:
        if not settings.stripe_secret_key:
            raise HTTPException(503, detail={"code":"billing_unavailable","message":"Billing is not configured"})
        self.settings = settings
        self.headers = {"Authorization": f"Bearer {settings.stripe_secret_key}"}

    def _post(self, path: str, data: list[tuple[str, str]]) -> dict:
        response = httpx.post(f"{self.base_url}{path}", headers={**self.headers, "Content-Type": "application/x-www-form-urlencoded"}, content=urlencode(data), timeout=20)
        if response.status_code >= 400:
            raise HTTPException(502, detail={"code":"billing_provider_error","message":"Stripe could not complete the request"})
        return response.json()

    def _get(self, path: str) -> dict:
        response = httpx.get(f"{self.base_url}{path}", headers=self.headers, timeout=20)
        if response.status_code >= 400:
            raise HTTPException(502, detail={"code":"billing_provider_error","message":"Stripe could not complete the request"})
        return response.json()

    def checkout(self, user_id: str, email: str, plan: str, billing_interval: str, customer_id: str | None) -> str:
        prices = {
            ("CREATOR", "month"): self.settings.stripe_creator_price_id,
            ("STARTER", "month"): self.settings.stripe_starter_price_id,
            ("GROWTH", "month"): self.settings.stripe_growth_price_id,
            ("STARTER", "year"): self.settings.stripe_starter_annual_price_id,
            ("GROWTH", "year"): self.settings.stripe_growth_annual_price_id,
        }
        price = prices.get((plan, billing_interval))
        if not price:
            raise HTTPException(503, detail={"code":"billing_unavailable","message":"The selected Stripe price is not configured"})
        data = [("mode","subscription"),("line_items[0][price]",price),("line_items[0][quantity]","1"),("success_url",f"{self.settings.website_url.rstrip('/')}/billing/?checkout=success"),("cancel_url",f"{self.settings.website_url.rstrip('/')}/billing/?checkout=cancelled"),("client_reference_id",user_id),("metadata[user_id]",user_id),("metadata[plan]",plan),("metadata[billing_interval]",billing_interval),("subscription_data[metadata][user_id]",user_id),("subscription_data[metadata][plan]",plan),("subscription_data[metadata][billing_interval]",billing_interval)]
        data.append(("customer", customer_id) if customer_id else ("customer_email", email))
        if plan in {"CREATOR", "STARTER"} and billing_interval == "month":
            data.append(("allow_promotion_codes", "true"))
        return self._post("/checkout/sessions", data)["url"]

    def portal(self, customer_id: str) -> str:
        return self._post("/billing_portal/sessions", [("customer",customer_id),("return_url",f"{self.settings.website_url.rstrip('/')}/billing/")])["url"]

    def call_pack_checkout(self, user_id: str, email: str, customer_id: str | None) -> str:
        price = self.settings.stripe_one_time_price_id
        if not price: raise HTTPException(503, detail="One-time packs are not configured")
        data = [("mode","payment"),("payment_method_types[0]","card"),("line_items[0][price]",price),("line_items[0][quantity]","1"),("success_url",f"{self.settings.website_url.rstrip('/')}/billing/?checkout=success"),("cancel_url",f"{self.settings.website_url.rstrip('/')}/billing/?checkout=cancelled"),("client_reference_id",user_id),("metadata[user_id]",user_id),("metadata[plan]","ONE_TIME")]
        data.append(("customer",customer_id) if customer_id else ("customer_creation","always"))
        if not customer_id: data.append(("customer_email",email))
        return self._post("/checkout/sessions",data)["url"]

    def subscription(self, subscription_id: str) -> dict:
        return self._get(f"/subscriptions/{subscription_id}")

    def create_product(self, name: str, plan: str) -> str:
        return self._post("/products", [("name", name), ("metadata[service]", "barcodenest"), ("metadata[plan]", plan)])["id"]

    def create_recurring_price(self, product_id: str, amount_cents: int, plan: str, interval: str) -> str:
        return self._post("/prices", [("product", product_id), ("unit_amount", str(amount_cents)), ("currency", "usd"), ("recurring[interval]", interval), ("metadata[plan]", plan), ("metadata[billing_interval]", interval)])["id"]


def verify_stripe_event(payload: bytes, signature: str | None, secret: str | None, tolerance: int = 300) -> dict:
    if not signature or not secret:
        raise HTTPException(400, detail={"code":"invalid_webhook_signature","message":"Stripe webhook signature is invalid"})
    parts = [part.split("=", 1) for part in signature.split(",") if "=" in part]
    timestamp = next((value for key, value in parts if key == "t"), None)
    signatures = [value for key, value in parts if key == "v1"]
    if not timestamp or not signatures or abs(time.time() - int(timestamp)) > tolerance:
        raise HTTPException(400, detail={"code":"invalid_webhook_signature","message":"Stripe webhook signature is invalid"})
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise HTTPException(400, detail={"code":"invalid_webhook_signature","message":"Stripe webhook signature is invalid"})
    return json.loads(payload)


def _timestamp(value) -> datetime | None:
    return datetime.fromtimestamp(value, timezone.utc) if value else None


def _subscription_id(obj: dict) -> str | None:
    value = obj.get("subscription")
    if isinstance(value, str): return value
    return (obj.get("parent") or {}).get("subscription_details", {}).get("subscription")


def _next_month(value: datetime) -> datetime:
    year = value.year + (1 if value.month == 12 else 0)
    month = 1 if value.month == 12 else value.month + 1
    return value.replace(year=year, month=month, day=min(value.day, monthrange(year, month)[1]))


def _price_details(settings: Settings, price_id: str | None, price: dict, metadata: dict) -> tuple[str | None, str]:
    configured = {
        settings.stripe_creator_price_id: ("CREATOR", "month"),
        settings.stripe_starter_price_id: ("STARTER", "month"),
        settings.stripe_growth_price_id: ("GROWTH", "month"),
        settings.stripe_starter_annual_price_id: ("STARTER", "year"),
        settings.stripe_growth_annual_price_id: ("GROWTH", "year"),
    }
    if price_id and price_id in configured:
        return configured[price_id]
    interval = (price.get("recurring") or {}).get("interval") or metadata.get("billing_interval") or "month"
    amount_plan = None
    if price.get("currency") == "usd":
        amount_plan = {499: "CREATOR", 999: "STARTER", 1999: "GROWTH", 9590: "STARTER", 19190: "GROWTH"}.get(price.get("unit_amount"))
    # Portal plan changes can retain the original subscription metadata.
    plan = (price.get("metadata") or {}).get("plan") or amount_plan or metadata.get("plan")
    if plan not in {"CREATOR", "STARTER", "GROWTH"} or interval not in {"month", "year"}:
        return None, interval
    if plan == "CREATOR" and interval != "month":
        return None, interval
    return plan, interval


def _apply_subscription(session: Session, settings: Settings, obj: dict, fallback_user_id: str | None = None) -> None:
    metadata = obj.get("metadata") or {}
    user_id = metadata.get("user_id") or fallback_user_id
    if not user_id and obj.get("id"):
        user_id = session.scalar(select(Subscription.user_id).where(Subscription.provider_subscription_id == obj["id"]))
    if not user_id: return
    first_item = ((obj.get("items") or {}).get("data") or [{}])[0]
    price_id = (first_item.get("price") or {}).get("id") or obj.get("price_id")
    price = (first_item.get("price") or {})
    plan, billing_interval = _price_details(settings, price_id, price, metadata)
    if not plan: return
    period_start = _timestamp(obj.get("current_period_start")) or _timestamp(first_item.get("current_period_start")) or datetime.now(timezone.utc)
    period_end = _timestamp(obj.get("current_period_end")) or _timestamp((((obj.get("items") or {}).get("data") or [{}])[0]).get("current_period_end"))
    if not period_end: return
    record = session.scalar(select(Subscription).where(Subscription.user_id == user_id).order_by(Subscription.created_at.desc()).with_for_update())
    if not record: return
    was_active_paid=record.plan_code in {"CREATOR","STARTER","GROWTH"} and record.status=="active"
    if obj.get("status") not in {"active", "trialing", "past_due"}:
        # An incomplete checkout must not grant paid access.
        if record.provider_subscription_id == obj.get("id"):
            record.status = obj.get("status") or record.status
        return
    now = datetime.now(timezone.utc)
    previous_period = record.current_period_start
    if previous_period and previous_period.tzinfo is None:
        previous_period = previous_period.replace(tzinfo=timezone.utc)
    usage_end = record.usage_period_end
    if usage_end.tzinfo is None:
        usage_end = usage_end.replace(tzinfo=timezone.utc)
    reset_usage = (
        record.plan_code != plan
        or record.billing_interval != billing_interval
        or usage_end <= now
        or (billing_interval == "month" and previous_period is not None and period_start > previous_period)
    )
    record.plan_code = plan
    record.status = obj.get("status") or "active"
    if not was_active_paid and record.status=="active":
        from app.funnel import record_event_safely
        record_event_safely(session,"subscription_activated",user_id=user_id,tool="billing",dedupe_key="activated:"+str(obj.get("id")))
    record.provider = "stripe"
    record.provider_customer_id = obj.get("customer") or record.provider_customer_id
    record.provider_subscription_id = obj.get("id") or record.provider_subscription_id
    record.provider_price_id = price_id
    record.billing_interval = billing_interval
    record.current_period_start = period_start
    record.current_period_end = period_end
    record.monthly_call_limit = settings.plan_limits[plan].monthly_lookups
    record.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
    if reset_usage:
        usage_start = max(period_start, now)
        record.usage_period_start = usage_start
        record.usage_period_end = period_end if billing_interval == "month" else _next_month(usage_start)
        record.monthly_calls_used = 0
        record.usage_warning_sent_at = None
        record.usage_limit_email_sent_at = None
    session.execute(update(ApiClient).where(ApiClient.owner_user_id == user_id).values(plan=plan))


def process_stripe_event(session: Session, settings: Settings, event: dict, stripe: StripeClient | None = None) -> bool:
    event_id, event_type = event.get("id"), event.get("type")
    if not event_id or not event_type:
        raise HTTPException(400, detail={"code":"invalid_webhook_event","message":"Stripe event is incomplete"})
    session.add(StripeWebhookEvent(event_id=event_id, event_type=event_type))
    try: session.flush()
    except IntegrityError:
        session.rollback(); return False
    obj = ((event.get("data") or {}).get("object") or {})
    if event_type == "checkout.session.completed" and (obj.get("metadata") or {}).get("plan") == "ONE_TIME":
        from app.call_packs import activate
        activate(session, obj)
        session.commit()
        return True
    if event_type == "checkout.session.completed":
        subscription_id = _subscription_id(obj)
        subscription_obj = stripe.subscription(subscription_id) if subscription_id and stripe else obj.get("subscription_object")
        reference_user = verified_reference(obj.get("client_reference_id"), settings)
        if subscription_obj: _apply_subscription(session, settings, subscription_obj, reference_user or (obj.get("metadata") or {}).get("user_id"))
    elif event_type in {"customer.subscription.created", "customer.subscription.updated"}:
        current = stripe.subscription(obj["id"]) if stripe else obj
        _apply_subscription(session, settings, current)
    elif event_type in {"invoice.paid", "invoice.payment_succeeded", "invoice.payment_failed"}:
        subscription_id = _subscription_id(obj)
        record = session.scalar(select(Subscription).where(Subscription.provider_subscription_id == subscription_id)) if subscription_id else None
        if record:
            if stripe:
                _apply_subscription(session, settings, stripe.subscription(subscription_id), record.user_id)
            else:
                record.status = "active" if event_type != "invoice.payment_failed" else "past_due"
    elif event_type == "customer.subscription.deleted":
        record = session.scalar(select(Subscription).where(Subscription.provider_subscription_id == obj.get("id")))
        if record:
            now = datetime.now(timezone.utc)
            record.plan_code, record.status, record.cancel_at_period_end = "FREE", "active", False
            record.monthly_call_limit, record.monthly_calls_used = 250, 0
            record.usage_period_start = now
            record.usage_period_end = current_month_end()
            record.usage_warning_sent_at = None
            record.usage_limit_email_sent_at = None
            session.execute(update(ApiClient).where(ApiClient.owner_user_id == record.user_id).values(plan="FREE"))
    session.commit()
    return True
