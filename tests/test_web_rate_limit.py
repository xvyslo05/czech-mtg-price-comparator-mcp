from __future__ import annotations

import httpx
import pytest
from starlette.responses import PlainTextResponse

from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def limiter():
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    clock = Clock()
    settings = RateLimitSettings(search_per_minute=2, auth_per_minute=1,
                                 optimize_per_minute=1, max_keys=4)
    return RateLimitMiddleware(app, settings=settings, clock=clock), clock


async def request(app, path, *, client="192.0.2.1", method="GET", headers=None):
    transport = httpx.ASGITransport(app=app, client=(client, 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as session:
        return await session.request(method, path, headers=headers)


@pytest.mark.asyncio
async def test_sliding_window_boundary_and_retry_after(limiter):
    app, clock = limiter
    assert (await request(app, "/v1/cards/search")).status_code == 200
    clock.now += 10
    assert (await request(app, "/v1/cards/lookup")).status_code == 200
    clock.now += 1
    rejected = await request(app, "/v1/cards/search")
    assert rejected.status_code == 429
    assert rejected.json() == {"detail": "Too many requests"}
    assert rejected.headers["retry-after"] == "49"
    clock.now = 160
    assert (await request(app, "/v1/cards/search")).status_code == 200
    assert (await request(app, "/v1/cards/search")).status_code == 429
    clock.now = 170
    assert (await request(app, "/v1/cards/search")).status_code == 200


@pytest.mark.asyncio
async def test_client_buckets_and_forwarding_header_spoofing(limiter):
    app, _ = limiter
    for spoof in ("1.1.1.1", "2.2.2.2"):
        assert (await request(app, "/v1/cards/search", headers={"X-Forwarded-For": spoof})).status_code == 200
    assert (await request(app, "/v1/cards/search", headers={"X-Forwarded-For": "3.3.3.3"})).status_code == 429
    assert (await request(app, "/v1/cards/search", client="192.0.2.2")).status_code == 200


@pytest.mark.asyncio
async def test_path_categories_and_unlimited_paths(limiter):
    app, _ = limiter
    for path, method in (("/v1/auth/login", "POST"), ("/v1/decklists/optimize", "POST")):
        assert (await request(app, path, method=method)).status_code == 200
        assert (await request(app, path, method=method)).status_code == 429
    assert (await request(app, "/v1/auth/signup", method="POST")).status_code == 429
    assert (await request(app, "/v1/cards/compare/")).status_code == 200
    for _ in range(3):
        assert (await request(app, "/v1/health")).status_code == 200
        assert (await request(app, "/v1/cards/search", method="OPTIONS")).status_code == 200


@pytest.mark.asyncio
async def test_key_capacity_evicts_least_recently_used_key(limiter):
    app, clock = limiter
    for index in range(4):
        assert (await request(app, "/v1/cards/search", client=f"192.0.2.{index}")).status_code == 200
    # Touch the oldest key: the second one becomes the least recently used.
    assert (await request(app, "/v1/cards/search", client="192.0.2.0")).status_code == 200
    assert (await request(app, "/v1/cards/search", client="192.0.2.10")).status_code == 200
    assert len(app._buckets) == 4
    assert ("search", "192.0.2.1") not in app._buckets
    assert ("search", "192.0.2.0") in app._buckets
    clock.now += 60
    assert (await request(app, "/v1/cards/search", client="192.0.2.11")).status_code == 200
    assert len(app._buckets) == 1


def test_environment_validation(monkeypatch):
    monkeypatch.setenv("CZ_MTG_RATE_AUTH_PER_MINUTE", "4")
    assert RateLimitSettings.from_env().auth_per_minute == 4
    monkeypatch.setenv("CZ_MTG_RATE_MAX_KEYS", "0")
    with pytest.raises(ValueError, match="CZ_MTG_RATE_MAX_KEYS"):
        RateLimitSettings.from_env()


@pytest.mark.asyncio
async def test_stream_path_shares_optimize_limit(limiter):
    app, _ = limiter
    path = "/v1/decklists/optimize/stream"
    assert (await request(app, path, method="POST")).status_code == 200
    assert (await request(app, path, method="POST")).status_code == 429
    assert (await request(app, "/v1/decklists/optimize", method="POST")).status_code == 429


@pytest.mark.asyncio
async def test_check_path_has_its_own_bucket(limiter):
    app, _ = limiter
    path = "/v1/decklists/check"
    assert (await request(app, path, method="POST")).status_code == 200
    assert (await request(app, path, method="POST")).status_code == 429  # optimize_per_minute=1
    # Neither the optimize nor the search budget was touched.
    assert (await request(app, "/v1/decklists/optimize", method="POST")).status_code == 200
    assert (await request(app, "/v1/cards/search")).status_code == 200


@pytest.mark.asyncio
async def test_images_path_has_its_own_bucket(limiter):
    app, _ = limiter
    app.settings = RateLimitSettings(images_per_minute=1, search_per_minute=2)
    path = "/v1/cards/images"
    assert (await request(app, path, method="POST")).status_code == 200
    rejected = await request(app, path, method="POST")
    assert rejected.status_code == 429 and rejected.headers["retry-after"] == "60"
    assert (await request(app, "/v1/cards/search")).status_code == 200


def test_user_window_limit_expires_and_evicts():
    from cz_mtg_compare.web.rate_limit import UserWindowLimit

    now = [0.0]
    lim = UserWindowLimit(2, 100, max_keys=2, clock=lambda: now[0])
    assert lim.hit("a") == 0
    now[0] = 10
    assert lim.hit("a") == 0
    assert lim.hit("a") == 90  # first hit leaves the window at t=100
    assert lim.hit("b") == 0  # other keys are independent
    now[0] = 100
    assert lim.hit("a") == 0  # the first hit expired
    # LRU: "b" is the least recently used of {a, b}; "c" evicts it and "b" starts fresh
    assert lim.hit("c") == 0
    assert lim.hit("b") == 0 and lim.hit("b") == 0 and lim.hit("b") == 100
