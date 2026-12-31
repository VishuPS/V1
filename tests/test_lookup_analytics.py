from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, select

from app.config import get_settings
from app.models import ApiKey, LookupAnalytics, MonthlyUsage, Product, User
from tests.test_admin import auth_headers, create_user


def test_valid_lookup_outcomes_and_admin_hit_rate(
    client, unauthenticated_client, session_factory
):
    assert client.get("/v1/products/3017620422003").status_code == 200
    assert client.get("/v1/products/4006381333931").status_code == 404
    assert client.get("/v1/products/not-a-barcode").status_code == 400
    batch = client.post(
        "/v1/products/batch",
        json={"barcodes": ["3017620422003", "5449000000996", "123"]},
    )
    assert batch.status_code == 200

    with session_factory() as session:
        events = session.scalars(
            select(LookupAnalytics)
        ).all()
        assert len(events) == 4
        assert {
            (event.canonical_gtin, event.endpoint_type): event.found for event in events
        } == {
            ("03017620422003", "single"): True,
            ("04006381333931", "single"): False,
            ("03017620422003", "batch"): True,
            ("05449000000996", "batch"): False,
        }
        assert all(len(event.canonical_gtin) == 14 for event in events)

    create_user(
        session_factory, email="analytics-admin@example.com", name="Admin", is_admin=True
    )
    headers = auth_headers(unauthenticated_client, "analytics-admin@example.com")
    summary = unauthenticated_client.get(
        "/v1/admin/analytics/lookups?days=30", headers=headers
    )
    assert summary.status_code == 200
    assert summary.json() == {
        "period_days": 30,
        "valid_lookups": 4,
        "found_lookups": 2,
        "missed_lookups": 2,
        "hit_rate": 50.0,
        "unique_gtins": 3,
        "unique_missed_gtins": 2,
        "single_lookups": 2,
            "batch_lookups": 2,
            "local_hits": 2,
            "local_misses": 2,
            "fallback_attempts": 0,
            "fallback_hits": 0,
            "final_misses": 2,
            "currently_unresolved_gtins": 2,
            "resolved_after_miss_gtins": 0,
            "local_hit_rate": 50.0,
            "fallback_recovery_rate": 0.0,
            "effective_hit_rate": 50.0,
        }
    misses = unauthenticated_client.get(
        "/v1/admin/analytics/misses?days=30", headers=headers
    )
    assert misses.status_code == 200
    assert misses.json()["total"] == 2
    assert {item["canonical_gtin"] for item in misses.json()["items"]} == {
        "04006381333931", "05449000000996"
    }


def test_current_unresolved_count_drops_when_a_missed_product_is_added(
    client, unauthenticated_client, session_factory
):
    assert client.get("/v1/products/4006381333931").status_code == 404
    with session_factory() as session:
        session.add(Product(
            barcode="04006381333931", barcode_type="EAN-13",
            name="Manually recovered product", categories=[], allergens=[],
            nutrition={}, countries=[], source="MANUAL_VERIFIED", source_id="manual-1",
        ))
        session.commit()

    create_user(
        session_factory, email="recovery-admin@example.com", name="Admin",
        is_admin=True,
    )
    headers = auth_headers(unauthenticated_client, "recovery-admin@example.com")
    summary = unauthenticated_client.get(
        "/v1/admin/analytics/lookups?days=30", headers=headers
    ).json()
    misses = unauthenticated_client.get(
        "/v1/admin/analytics/misses?days=30", headers=headers
    ).json()

    assert summary["final_misses"] == 1
    assert summary["resolved_after_miss_gtins"] == 1
    assert summary["currently_unresolved_gtins"] == 0
    assert misses["total"] == 0
    assert misses["items"] == []


def test_analytics_routes_are_admin_only(unauthenticated_client, session_factory):
    create_user(session_factory, email="member-analytics@example.com", name="Member")
    assert unauthenticated_client.get("/v1/admin/analytics/lookups").status_code == 401
    assert unauthenticated_client.get("/v1/admin/analytics/lookup-activations").status_code == 401
    headers = auth_headers(unauthenticated_client, "member-analytics@example.com")
    assert unauthenticated_client.get(
        "/v1/admin/analytics/lookups", headers=headers
    ).status_code == 403
    assert unauthenticated_client.get(
        "/v1/admin/analytics/misses", headers=headers
    ).status_code == 403
    assert unauthenticated_client.get(
        "/v1/admin/analytics/lookup-activations", headers=headers
    ).status_code == 403


def test_homepage_demo_is_local_rate_limited_and_unmetered(
    unauthenticated_client, session_factory, monkeypatch,
):
    def reject_fallback(*args, **kwargs):
        raise AssertionError("The public demo must use the local database")

    monkeypatch.setattr(get_settings(), "fallback_lookups_enabled", True)
    monkeypatch.setattr("app.services.FallbackResolver", reject_fallback)
    demo = "/v1/public/demo/products/"
    assert unauthenticated_client.get(demo + "3017620422003", headers={"Origin": "https://other.example"}).status_code == 403
    match = unauthenticated_client.get(demo + "3017620422003", headers={"Origin": "http://localhost:3000"})
    assert match.status_code == 200
    assert match.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert match.json()["product"]["name"] == "Nutella"
    miss = unauthenticated_client.get(demo + "4006381333931")
    assert miss.status_code == 404
    assert miss.json()["error"]["code"] == "product_not_found"
    assert unauthenticated_client.get(demo + "invalid").status_code == 400
    assert unauthenticated_client.get(demo + "3017620422003").status_code == 429
    with session_factory() as session:
        assert session.scalar(select(LookupAnalytics)) is None
        assert session.scalar(select(MonthlyUsage)) is None


def test_weekly_lookup_activations_count_accounts_once(
    unauthenticated_client, session_factory, monkeypatch,
):
    monkeypatch.setattr(get_settings(), "registration_email_verification_required", False)
    signup = unauthenticated_client.post("/v1/auth/register", json={
        "email": "new-lookup@example.com",
        "name": "Lookup Test",
        "password": "a fixture passphrase",
    })
    assert signup.status_code == 201
    key = {"X-API-Key": signup.json()["api_key"]}
    assert unauthenticated_client.get("/v1/products/4006381333931", headers=key).status_code == 404
    with session_factory() as session:
        assert session.scalar(select(User.first_successful_lookup_at)) is None

    match = unauthenticated_client.post("/v1/products/batch", headers=key, json={
        "barcodes": ["3017620422003", "012345678905"],
    })
    assert match.status_code == 200
    assert all(result["found"] for result in match.json()["results"])
    with session_factory() as session:
        first_lookup_at = session.scalar(select(User.first_successful_lookup_at))
        assert first_lookup_at is not None
    assert unauthenticated_client.get("/v1/products/3017620422003", headers=key).status_code == 200

    admin_id = create_user(
        session_factory, email="activation-admin@example.com", name="Admin", is_admin=True,
    )
    with session_factory() as session:
        assert session.scalar(select(User.first_successful_lookup_at).where(User.email == "new-lookup@example.com")) == first_lookup_at
        session.get(User, admin_id).first_successful_lookup_at = first_lookup_at - timedelta(days=7)
        session.commit()
    headers = auth_headers(unauthenticated_client, "activation-admin@example.com")
    response = unauthenticated_client.get("/v1/admin/analytics/lookup-activations?weeks=3", headers=headers)
    assert response.status_code == 200
    monday = first_lookup_at.date() - timedelta(days=first_lookup_at.weekday())
    assert response.json() == [
        {"week_start": monday.isoformat(), "activated_accounts": 1},
        {"week_start": (monday - timedelta(days=7)).isoformat(), "activated_accounts": 1},
        {"week_start": (monday - timedelta(days=14)).isoformat(), "activated_accounts": 0},
    ]


def test_analytics_schema_omits_network_and_credential_data(session_factory):
    with session_factory() as session:
        columns = {column["name"] for column in inspect(session.bind).get_columns("lookup_analytics")}
    assert not columns.intersection(
        {"api_key", "key_hash", "ip", "ip_address", "user_agent", "headers", "response_body"}
    )


def test_expired_analytics_are_removed(client, session_factory):
    with session_factory() as session:
        key = session.scalar(select(ApiKey))
        session.add(
            LookupAnalytics(
                request_id="old-request",
                api_key_id=key.id,
                canonical_gtin="04006381333931",
                barcode_type="EAN-13",
                endpoint_type="single",
                found=False,
                plan_code="FREE",
                occurred_at=datetime.now(timezone.utc) - timedelta(days=181),
            )
        )
        session.commit()
    assert client.get("/v1/products/3017620422003").status_code == 200
    with session_factory() as session:
        assert session.scalar(
            select(LookupAnalytics).where(LookupAnalytics.request_id == "old-request")
        ) is None


def test_analytics_database_failure_does_not_fail_lookup(client, session_factory):
    with session_factory() as session:
        LookupAnalytics.__table__.drop(session.bind)
    response = client.get("/v1/products/3017620422003")
    assert response.status_code == 200
    assert response.json()["found"] is True
