"""Web contract: partial failures stay visible and account data stays private."""

import pytest
import sqlalchemy
from fastapi.testclient import TestClient

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.models import Base
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.oauth_config import GoogleOAuthSettings

from ._factories import StubAdapter, make_offer


def test_compare_preserves_partial_results_and_reports_failed_shop():
    service = CardCompareService(aggregator=Aggregator(adapters=[
        StubAdapter("najada", offers=[make_offer(shop="najada", price=35)]),
        StubAdapter("tolarie", raise_exc=RuntimeError("secret-token-in-upstream-url")),
    ]))
    with TestClient(create_app(service)) as client:
        response = client.get("/v1/cards/compare", params={"name": "Lightning Bolt"})
    assert response.status_code == 200
    data = response.json()
    assert data["query"]["name"] == "Lightning Bolt"
    assert [row["price_czk"] for row in data["offers"]] == [35]
    statuses = {row["shop"]: row for row in data["shops"]}
    assert statuses["najada"]["status"] == "success"
    assert statuses["tolarie"]["status"] == "error"
    assert statuses["tolarie"]["error"]["code"] == "adapter_error"
    assert "secret-token" not in response.text


def test_compare_all_errors_is_distinct_from_no_stock():
    service = CardCompareService(aggregator=Aggregator(adapters=[
        StubAdapter("tolarie", raise_exc=TimeoutError()),
    ]))
    with TestClient(create_app(service)) as client:
        failed = client.get("/v1/cards/compare", params={"name": "Counterspell"}).json()
        excluded = client.get("/v1/cards/compare", params={
            "name": "Counterspell", "exclude_shops": "tolarie",
        }).json()
    assert failed["offers"] == excluded["offers"] == []
    assert failed["shops"][0]["error"]["code"] == "timeout"
    assert excluded["shops"] == []


@pytest.mark.parametrize("name", ["", " " * 4, "a" * 201])
def test_compare_rejects_invalid_name_before_upstream_search(name):
    adapter = StubAdapter("tolarie", offers=[])
    service = CardCompareService(aggregator=Aggregator(adapters=[adapter]))
    with TestClient(create_app(service)) as client:
        response = client.get("/v1/cards/compare", params={"name": name})
    assert response.status_code in {400, 422}
    assert adapter.call_count == 0


def test_catalog_describes_configuration_without_claiming_shop_health():
    service = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("tolarie")]))
    with TestClient(create_app(service)) as client:
        catalog = client.get("/v1/shops/catalog").json()
    rows = {row["shop"]: row for row in catalog}
    assert rows["tolarie"]["enabled"] is True
    assert rows["cardmarket"]["enabled"] is False
    assert rows["tolarie"]["country"] == "CZ"
    assert "ok" not in rows["tolarie"]


def test_public_config_does_not_advertise_unconfigured_google_or_billing():
    app = create_app(google_oauth_settings=GoogleOAuthSettings(
        client_id=None, client_secret=None,
        redirect_uri="http://localhost/v1/auth/oauth/google/callback",
    ))
    with TestClient(app) as client:
        data = client.get("/v1/config").json()
    assert data["auth"]["google"] is False
    assert data["billing"] == {"enabled": False, "provider": None}
    assert data["search"] == {"free": True, "quota_enabled": False, "max_name_length": 120}
    assert "client_secret" not in str(data)


def test_profile_requires_session_and_returns_only_current_user(tmp_path):
    path = tmp_path / "profile.sqlite"
    engine = sqlalchemy.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    app = create_app(
        db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{path}"),
        auth_settings=AuthCookieSettings(secure=False),
    )
    with TestClient(app) as client:
        assert client.get("/v1/auth/me").status_code == 401
        csrf = client.get("/v1/auth/csrf").json()["csrf_token"]
        created = client.post("/v1/auth/signup", headers={"X-CSRF-Token": csrf}, json={
            "email": "profile@example.com", "password": "a-long-test-password",
        })
        assert created.status_code == 201
        profile = client.get("/v1/auth/me")
        assert {k: profile.json()[k] for k in created.json()} == created.json()
        assert profile.headers["cache-control"] == "no-store"
        assert set(profile.json()) == {
            "email", "email_verified", "user_id", "has_password", "google_linked", "created_at",
        }
        csrf = client.get("/v1/auth/csrf").json()["csrf_token"]
        assert client.post("/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204
        assert client.get("/v1/auth/me").status_code == 401
