"""POST /v1/decklists/optimize/stream: NDJSON progress, shared quota gate."""
from __future__ import annotations

import asyncio
import json

import httpx

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import StubAdapter, make_offer
from ._web_env import Env

U = SearchUsage.__table__
OPTIMIZE = "/v1/decklists/optimize"
STREAM = "/v1/decklists/optimize/stream"
DECK = "4 Lightning Bolt\n2 Counterspell"


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


def events(response: httpx.Response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line]


class BlockingAdapter(StubAdapter):
    """Never answers; records starts and cancellations."""

    def __init__(self) -> None:
        super().__init__("cernyrytir", offers=[])
        self.started = asyncio.Event()
        self.cancelled = 0

    async def search(self, query: SearchQuery):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


async def test_stream_happy_path_matches_non_stream_and_charges_once(tmp_path):
    shop = StubAdapter("cernyrytir", table={
        "Lightning Bolt": [
            make_offer(shop="cernyrytir", name="Lightning Bolt", shop_ref="uid-bolt")
        ],
        "Counterspell": [make_offer(shop="cernyrytir", name="Counterspell")],
    })
    async with Env(tmp_path, quota=settings(), adapter=shop) as env:
        free, _ = await env.user()
        r = await free.post(STREAM, json={"decklist": DECK})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/x-ndjson")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-accel-buffering"] == "no"
        evs = events(r)
        assert [e["event"] for e in evs] == ["start", "card", "card", "result"]
        assert evs[0] == {"event": "start", "total": 2, "cards": ["Lightning Bolt", "Counterspell"]}
        assert [(e["done"], e["total"]) for e in evs[1:3]] == [(1, 2), (2, 2)]
        assert {e["name"] for e in evs[1:3]} == {"Lightning Bolt", "Counterspell"}
        assert all(e["offers"] == 1 for e in evs[1:3])
        result = evs[3]
        plan_refs = {
            ln["name"]: ln["shop_ref"] for ln in result["data"]["shopping_plan"][0]["lines"]
        }
        assert plan_refs == {"Lightning Bolt": "uid-bolt", "Counterspell": None}
        assert result["data"]["shop_status"] == [
            {"shop": "cernyrytir", "status": "success", "failed_cards": 0}
        ]
        assert result["charged"] is True
        assert result["quota"]["charged"] is True and result["quota"]["used"] == 1
        assert result["quota"]["plan"] == "free"
        assert len(env.rows(U, kind="decklist")) == 1

        # Same list again (non-stream and stream): free repeat, same data.
        plain = await free.post(OPTIMIZE, json={"decklist": DECK})
        assert plain.status_code == 200
        assert plain.json() == result["data"]
        again = events(await free.post(STREAM, json={"decklist": DECK}))[-1]
        assert again["event"] == "result" and again["charged"] is False
        assert again["quota"]["used"] == 1
        assert len(env.rows(U, kind="decklist")) == 1


async def test_denials_are_plain_json_before_streaming(tmp_path):
    async with Env(tmp_path, quota=settings(free_per_day=1)) as env:
        anon = env.client("198.51.100.9")
        r = await anon.post(STREAM, json={"decklist": DECK})
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        assert r.headers["content-type"].startswith("application/json")
        assert (await anon.post(STREAM, json={"decklist": "2000 Lightning Bolt"})).status_code == 401
        assert (await anon.post(STREAM, json={})).status_code == 422

        unverified, _ = await env.user("u@example.com", verified=False, ip="198.51.100.10")
        r = await unverified.post(STREAM, json={"decklist": DECK})
        assert r.status_code == 402 and r.json()["code"] == "plan_required"

        free, _ = await env.user("f@example.com", ip="198.51.100.11")
        too_big = "\n".join(f"1 Card{i}" for i in range(11))
        r = await free.post(STREAM, json={"decklist": too_big})
        assert r.status_code == 402 and r.json()["code"] == "bulk_too_large"
        assert r.json()["max_cards"] == 10

        assert events(await free.post(STREAM, json={"decklist": "1 Island"}))[-1]["event"] == "result"
        r = await free.post(STREAM, json={"decklist": "1 Forest"})
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
        assert r.headers["content-type"].startswith("application/json")
        assert len(env.rows(U, kind="decklist")) == 1


async def test_optimizer_error_emits_error_event_and_charges_nothing(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")])
    service = CardCompareService(aggregator=Aggregator(adapters=[adapter]))

    async def boom(*args, **kwargs):
        raise RuntimeError("secret internals")

    service.optimizer.optimize = boom  # type: ignore[method-assign]
    async with Env(tmp_path, service=service, quota=settings()) as env:
        free, _ = await env.user()
        r = await free.post(STREAM, json={"decklist": DECK})
        assert r.status_code == 200
        evs = events(r)
        assert [e["event"] for e in evs] == ["start", "error"]
        assert evs[-1] == {"event": "error", "detail": "search failed"}
        assert "secret" not in r.text
        assert env.rows(U) == []


async def test_disconnect_cancels_searches_and_charges_nothing(tmp_path):
    adapter = BlockingAdapter()
    service = CardCompareService(aggregator=Aggregator(adapters=[adapter]))
    async with Env(tmp_path, service=service, quota=settings()) as env:
        free, _ = await env.user()
        request = asyncio.create_task(free.post(STREAM, json={"decklist": DECK}))
        await asyncio.wait_for(adapter.started.wait(), 5)
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        for _ in range(50):
            if adapter.cancelled >= 2:
                break
            await asyncio.sleep(0.02)
        assert adapter.cancelled == 2
        assert env.rows(U) == []


async def test_http_disconnect_cancels_searches_and_leaves_no_charge(tmp_path):
    adapter = BlockingAdapter()
    service = CardCompareService(aggregator=Aggregator(adapters=[adapter]))
    async with Env(tmp_path, service=service, quota=settings()) as env:
        free, _ = await env.user()
        cookie = "; ".join(f"{k}={v}" for k, v in free.cookies.items())
        body = json.dumps({"decklist": DECK}).encode()
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": STREAM, "raw_path": STREAM.encode(), "query_string": b"",
            "root_path": "", "server": ("test", 80), "client": ("203.0.113.5", 4000),
            "headers": [
                (b"host", b"test"), (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()), (b"cookie", cookie.encode()),
                (b"x-csrf-token", free.headers["X-CSRF-Token"].encode()),
            ],
        }
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            # The client leaves once the shop searches are in flight.
            await adapter.started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        await asyncio.wait_for(env.app(scope, receive, send), 5)
        for _ in range(50):
            if adapter.cancelled >= 2:
                break
            await asyncio.sleep(0.02)
        assert adapter.cancelled == 2
        assert env.rows(U) == []


async def test_duplicate_names_are_deduped_case_insensitively(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        evs = events(await free.post(STREAM, json={"decklist": "1 Sol Ring\n1 sol ring"}))
        assert [e["event"] for e in evs] == ["start", "card", "result"]
        assert evs[0] == {"event": "start", "total": 1, "cards": ["Sol Ring"]}
        assert evs[1]["total"] == 1


async def test_card_cap_is_400_before_streaming(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_MAX_UNIQUE_CARDS", "3")
    big = "\n".join(f"1 Card{i}" for i in range(4))
    async with Env(tmp_path, quota=QuotaSettings(enabled=False, hash_secret="x")) as env:
        free, _ = await env.user()
        r = await free.post(STREAM, json={"decklist": big})
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/json")
        assert "search limit" in r.json()["detail"]

    async with Env(tmp_path / "b", quota=settings()) as env:
        free, _ = await env.user()
        r = await free.post(STREAM, json={"decklist": "1 A\n1 B\n1 C\n1 D"})
        assert r.status_code == 400
        assert r.headers["content-type"].startswith("application/json")
        assert env.rows(U) == []


async def test_quota_exceeded_race_at_charge_step_emits_error_event(tmp_path):
    async with Env(tmp_path, quota=settings(free_per_day=1)) as env:
        free, uid = await env.user()
        original = env.service.optimizer.optimize

        async def racing(*args, **kwargs):
            result = await original(*args, **kwargs)
            # Another request uses up the budget while this one is running.
            import sqlalchemy

            from cz_mtg_compare.db.models import SearchUsage as Row

            with env.engine.begin() as conn:
                conn.execute(sqlalchemy.insert(Row.__table__).values(
                    id="race", subject=f"user:{uid}", user_id=uid, day=env.clock.now.date(),
                    kind="card", key="other", label="other"))
            return result

        env.service.optimizer.optimize = racing  # type: ignore[method-assign]
        evs = events(await free.post(STREAM, json={"decklist": DECK}))
        assert evs[-1]["event"] == "error" and evs[-1]["code"] == "quota_exceeded"
        assert evs[-1]["quota"]["used"] == 1
        assert len(env.rows(U, kind="decklist")) == 0


async def test_stream_without_quota_has_null_quota(tmp_path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False, hash_secret="x")) as env:
        free, _ = await env.user()
        evs = events(await free.post(STREAM, json={"decklist": DECK}))
        assert evs[-1]["event"] == "result"
        assert evs[-1]["quota"] is None and evs[-1]["charged"] is False


async def test_stream_history_label_counts_cards_and_pieces(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        r = await free.post(STREAM, json={"decklist": "4 Lightning Bolt\n1 Counterspell\n3 Sol Ring\n2 Island\n4 Swamp"})
        assert events(r)[-1]["event"] == "result"
        assert [row.label for row in env.rows(U, kind="decklist")] == ["Seznam: 5 karet, 14 kusů"]


async def test_min_condition_is_forwarded_and_validated(tmp_path):
    seen = {}
    service = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]))
    original = service.optimizer.optimize

    async def spy(*args, **kwargs):
        seen["min_condition"] = kwargs.get("min_condition")
        return await original(*args, **kwargs)

    service.optimizer.optimize = spy  # type: ignore[method-assign]
    async with Env(tmp_path, service=service, quota=settings(free_per_day=10)) as env:
        c, _ = await env.user()
        assert (await c.post(OPTIMIZE, json={"decklist": DECK, "min_condition": "EX"})).status_code == 200
        assert seen["min_condition"] == "EX"
        seen.clear()
        assert events(await c.post(STREAM, json={"decklist": DECK, "min_condition": "GD"}))[-1]["event"] == "result"
        assert seen["min_condition"] == "GD"
        assert (await c.post(OPTIMIZE, json={"decklist": DECK, "min_condition": "?"})).status_code == 422
        seen.clear()
        assert (await c.post(OPTIMIZE, json={"decklist": DECK})).status_code == 200
        assert seen["min_condition"] is None


async def test_stream_and_optimize_need_verified_login_without_quota(tmp_path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False, hash_secret="x")) as env:
        unverified, _ = await env.user("u@example.com", verified=False)
        for path in (STREAM, OPTIMIZE):
            assert (await env.client().post(path, json={"decklist": DECK})).status_code == 401
            r = await unverified.post(path, json={"decklist": DECK})
            assert r.status_code == 402 and r.json()["code"] == "plan_required"
        assert env.rows(U) == []
