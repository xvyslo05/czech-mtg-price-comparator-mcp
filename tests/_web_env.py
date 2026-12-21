"""Shared helpers for quota/billing web tests: tmp sqlite app, mutable clock,
verified users with a logged-in TestClient."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import sqlalchemy

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.models import Base, User
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.quota import QuotaSettings
from cz_mtg_compare.web.rate_limit import RateLimitSettings

from ._factories import StubAdapter, make_offer

PASSWORD = "longpassword"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


class _Mailer:
    async def send_verification_email(self, *, to: str, verification_url: str, lang: str = "cs") -> None:
        pass

    async def send_password_reset_email(self, *, to: str, reset_url: str, lang: str = "cs") -> None:
        pass


class _EchoAdapter(StubAdapter):
    """One offer carrying the searched name: Scryfall is not reachable in tests, and
    unresolved names keep only offers that carry the typed name."""

    def __init__(self, shop_id, price: int = 50) -> None:
        super().__init__(shop_id)
        self.price = price

    async def search(self, query):
        self.call_count += 1
        return [make_offer(shop=self.shop_id, name=query.name, price=self.price)]


class Env:
    def __init__(self, tmp_path, *, service=None, quota: QuotaSettings | None = None,
                 billing_provider=None, clock: Clock | None = None, adapter=None) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        path = tmp_path / "web.sqlite"
        self.engine = sqlalchemy.create_engine(f"sqlite:///{path}")
        Base.metadata.create_all(self.engine)
        self.adapter = adapter or _EchoAdapter("cernyrytir")
        self.service = service or CardCompareService(aggregator=Aggregator(adapters=[self.adapter]))
        self.clock = clock or Clock(utc(2026, 12, 1, 10, 0))
        self.app = create_app(
            self.service,
            db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{path}"),
            auth_settings=AuthCookieSettings(secure=False, samesite="lax", session_ttl=timedelta(hours=1)),
            mailer=_Mailer(),
            rate_limit_settings=RateLimitSettings(auth_per_minute=1000, search_per_minute=1000, optimize_per_minute=1000,
                                              lists_per_minute=1000),
            quota_settings=quota or QuotaSettings(enabled=True, hash_secret="test-secret"),
            billing_provider=billing_provider,
            clock=self.clock,
        )

    async def __aenter__(self) -> Env:
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self._clients: list[httpx.AsyncClient] = []
        return self

    async def __aexit__(self, *exc) -> None:
        for c in self._clients:
            await c.aclose()
        await self._lifespan.__aexit__(*exc)
        self.engine.dispose()

    def client(self, ip: str = "203.0.113.5") -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app, client=(ip, 4000))
        c = httpx.AsyncClient(transport=transport, base_url="http://test")
        self._clients.append(c)
        return c

    async def user(self, email="user@example.com", *, verified=True,
                   ip: str = "203.0.113.5") -> tuple[httpx.AsyncClient, str]:
        """Sign a user up through the API, set verification directly, return
        a client holding the session (CSRF header preset) and the user id."""
        c = self.client(ip)
        token = (await c.get("/v1/auth/csrf")).json()["csrf_token"]
        r = await c.post("/v1/auth/signup", json={"email": email, "password": PASSWORD},
                         headers={"X-CSRF-Token": token})
        assert r.status_code == 201, r.text
        user_id = r.json()["user_id"]
        with self.engine.begin() as conn:
            conn.execute(sqlalchemy.update(User.__table__).where(User.__table__.c.id == user_id)
                         .values(email_verified=verified))
        c.headers["X-CSRF-Token"] = c.cookies.get("cz_csrf") or ""
        return c, user_id

    def rows(self, table, **where):
        with self.engine.connect() as conn:
            q = sqlalchemy.select(table)
            for k, v in where.items():
                q = q.where(table.c[k] == v)
            return conn.execute(q).all()

    def set_subscription(self, user_id: str, *, plan="premium", status="active",
                         period_end=None, sub_id=None, customer_id=None) -> None:
        from cz_mtg_compare.db.models import Subscription

        with self.engine.begin() as conn:
            conn.execute(sqlalchemy.delete(Subscription.__table__).where(
                Subscription.__table__.c.user_id == user_id))
            conn.execute(sqlalchemy.insert(Subscription.__table__).values(
                id=f"sub-row-{user_id[:8]}", user_id=user_id, plan=plan, status=status,
                current_period_end=period_end or (self.clock.now + timedelta(days=20)),
                stripe_subscription_id=sub_id, stripe_customer_id=customer_id,
                cancel_at_period_end=False, created_at=self.clock.now, updated_at=self.clock.now))
