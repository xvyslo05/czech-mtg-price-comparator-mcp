"""POST /v1/cards/images: images for a list of names, anonymous and never charged."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.web.rate_limit import RateLimitSettings

from .test_web_decklist_check import COLLECTION, card, env_for, settings

IMAGES = "/v1/cards/images"


@pytest.fixture(autouse=True)
def _no_scryfall_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)


def image(name: str) -> str:
    return f"https://cards.scryfall.io/normal/{name.replace(' ', '-')}.jpg"


def pictured(name: str, **extra) -> dict:
    return {**card(name), "image_uris": {"normal": image(name)}, **extra}


def answer(*cards: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": list(cards), "not_found": []})


def entry(name: str, listed: str | None = None) -> dict:
    return {"name": name, "card": listed or name, "image_url": image(listed or name)}


async def test_order_spelling_duplicates_and_omissions(tmp_path):
    dfc = {
        **card("Delver of Secrets // Insectile Aberration"),
        "layout": "transform",
        "card_faces": [
            {"image_uris": {"normal": image("Delver of Secrets")}},
            {"image_uris": {"normal": image("Insectile Aberration")}},
        ],
    }
    names = [
        "sol ring", "Zzzz", "Delver of Secrets // Insectile Aberration",
        "Goblin Token", "SOL RING", "No Picture", " Island ",
    ]
    async with env_for(tmp_path, quota=settings()) as env:
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(
                return_value=answer(
                    pictured("Island"), pictured("Goblin Token", layout="token"),
                    card("No Picture"), dfc, pictured("Sol Ring"),
                )
            )
            r = await env.client().post(IMAGES, json={"names": names})
        assert r.status_code == 200
        assert r.json() == {
            "images": [
                {"name": "sol ring", "card": "Sol Ring", "image_url": image("Sol Ring")},
                entry("Delver of Secrets // Insectile Aberration") | {
                    "card": "Delver of Secrets", "image_url": image("Delver of Secrets")
                },
                entry("Island"),
            ]
        }
        assert route.call_count == 1
        sent = json.loads(route.calls[0].request.content)["identifiers"]
        assert [i["name"] for i in sent].count("sol ring") == 1 and len(sent) == 6


async def test_name_of_one_face_finds_the_card(tmp_path):
    dfc = pictured("Delver of Secrets", layout="transform") | {"name": "Delver of Secrets // Insectile Aberration"}
    async with env_for(tmp_path, quota=settings()) as env:
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=answer(dfc, pictured("Sol Ring")))
            r = await env.client().post(IMAGES, json={"names": ["delver of secrets", "Sol Ring"]})
    assert r.json()["images"] == [entry("delver of secrets", "Delver of Secrets"), entry("Sol Ring")]


async def test_hundred_names_use_two_collection_calls(tmp_path):
    names = [f"Card {i}" for i in range(100)]
    async with env_for(tmp_path, quota=settings()) as env:
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(
                side_effect=lambda request: answer(
                    *(pictured(i["name"]) for i in json.loads(request.content)["identifiers"])
                )
            )
            r = await env.client().post(IMAGES, json={"names": names})
        assert [e["name"] for e in r.json()["images"]] == names
        assert route.call_count == 2


async def test_backing_off_answers_from_the_cache_without_requests(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        anon = env.client()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=answer(pictured("Sol Ring")))
            await anon.post(IMAGES, json={"names": ["Sol Ring"]})
        env.service.start_scryfall_backoff()
        with respx.mock() as mock:  # any request would be unmocked and fail
            r = await anon.post(IMAGES, json={"names": ["Island", "Sol Ring"]})
            assert not mock.calls
        assert (r.status_code, r.json()) == (200, {"images": [entry("Sol Ring")]})


@pytest.mark.parametrize("failure", [httpx.ConnectError("secret host down"), httpx.Response(500)])
async def test_scryfall_failure_keeps_what_was_found(tmp_path, failure, caplog):
    names = [f"Card {i}" for i in range(80)]
    first = answer(*(pictured(n) for n in names[:75]))
    async with env_for(tmp_path, quota=settings()) as env:
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(side_effect=[first, failure])
            r = await env.client().post(IMAGES, json={"names": names})
        assert r.status_code == 200
        assert [e["name"] for e in r.json()["images"]] == names[:75]
        assert env.service.scryfall_backing_off()
        assert "secret" not in r.text and "secret" not in caplog.text


async def test_slow_scryfall_times_out_to_200(tmp_path, monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.web.app.IMAGES_TIMEOUT_S", 0.01)

    async def hang(request):
        await asyncio.sleep(5)

    async with env_for(tmp_path, quota=settings()) as env:
        # A cancelled request is not recorded as a call by respx.
        with respx.mock(assert_all_called=False) as mock:
            mock.post(COLLECTION).mock(side_effect=hang)
            r = await env.client().post(IMAGES, json={"names": ["Sol Ring"]})
        assert (r.status_code, r.json()) == (200, {"images": []})
        assert env.service.scryfall_backing_off()


@pytest.mark.parametrize(
    "body",
    [{}, {"names": []}, {"names": ["Island"] * 101}, {"names": ["x" * 121]}, {"names": ["   "]}],
)
async def test_invalid_bodies_are_422(tmp_path, body):
    async with env_for(tmp_path, quota=settings()) as env:
        assert (await env.client().post(IMAGES, json=body)).status_code == 422


async def test_quota_is_untouched(tmp_path):
    async with env_for(tmp_path, quota=settings(free_per_day=1)) as env:
        free, _ = await env.user()
        before = (await free.get("/v1/quota")).json()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=answer(pictured("Sol Ring")))
            assert (await free.post(IMAGES, json={"names": ["Sol Ring"]})).status_code == 200
        assert env.rows(SearchUsage.__table__) == []
        assert (await free.get("/v1/quota")).json() == before


async def test_session_needs_csrf_token(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        del free.headers["X-CSRF-Token"]
        assert (await free.post(IMAGES, json={"names": ["Island"]})).status_code == 403


def test_images_limit_has_its_own_bucket_and_setting(monkeypatch):
    from cz_mtg_compare.web.rate_limit import RateLimitMiddleware

    limiter = RateLimitMiddleware(None, settings=RateLimitSettings(images_per_minute=7))
    assert limiter._classify("POST", IMAGES + "/") == ("images", 7)
    monkeypatch.delenv("CZ_MTG_RATE_IMAGES_PER_MINUTE", raising=False)
    assert RateLimitSettings.from_env().images_per_minute == 30
    monkeypatch.setenv("CZ_MTG_RATE_IMAGES_PER_MINUTE", "4")
    assert RateLimitSettings.from_env().images_per_minute == 4
    monkeypatch.setenv("CZ_MTG_RATE_IMAGES_PER_MINUTE", "0")
    with pytest.raises(ValueError, match="CZ_MTG_RATE_IMAGES_PER_MINUTE"):
        RateLimitSettings.from_env()
