"""compare_card resolves typed names on Scryfall (exact, then guarded fuzzy)."""
from __future__ import annotations

import asyncio

import pytest

from cz_mtg_compare import service as service_mod
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.name_match import normalize_name
from cz_mtg_compare.scryfall import CardInfo
from cz_mtg_compare.service import (
    CardCompareService,
    is_game_card,
    is_plausible_suggestion,
)
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import StubAdapter, make_offer
from ._web_env import Env


class FakeScryfall:
    """exact: names it knows; fuzzy: always answers ``fuzzy`` (or raises)."""

    def __init__(self, exact=(), fuzzy=None, fail=False, layout="normal", hang=False) -> None:
        self.exact = {n.lower(): CardInfo(name=n, layout=layout) for n in exact}
        self.fuzzy = fuzzy
        self.layout = layout
        self.fail = fail
        self.hang = hang
        self.calls: list[bool] = []

    def cached(self, name):
        return None

    async def resolve(self, name, *, exact=False):
        self.calls.append(exact)
        if self.hang:
            await asyncio.sleep(10)
        if self.fail:
            raise RuntimeError("scryfall down")
        if exact:
            return self.exact.get(name.lower())
        return None if self.fuzzy is None else CardInfo(name=self.fuzzy, layout=self.layout)

    async def printed_names(self, name):
        return set()


def _shop(shop_id="tolarie") -> StubAdapter:
    bolt = make_offer(shop_id, "Lightning Bolt", 10)
    noise = make_offer(shop_id, "Lightning Bolt Token", 3, url="https://example.com/t")
    vial = make_offer(shop_id, "Aether Vial", 20, url="https://example.com/v")
    return StubAdapter(shop_id, table={"Lightning Bolt": [bolt, noise], "Aether Vial": [vial]})


def _service(scryfall, shop_id="tolarie") -> CardCompareService:
    return CardCompareService(aggregator=Aggregator([_shop(shop_id)]), scryfall=scryfall)


async def test_typo_resolved_by_fuzzy_is_searched_and_filtered_under_canonical_name():
    svc = _service(FakeScryfall(fuzzy="Lightning Bolt"))
    result = await svc.compare_card("lightnig bolt")
    assert result.requested_name == "lightnig bolt"
    assert result.query.name == "Lightning Bolt"
    assert [o.card_name for o in result.offers] == ["Lightning Bolt"]


async def test_unrelated_fuzzy_hit_is_not_used():
    svc = _service(FakeScryfall(fuzzy="Oathsworn Giant"))
    result = await svc.compare_card("sol rng")
    assert result.requested_name == "sol rng"
    assert result.query.name == "sol rng"
    assert await svc.resolve_card("sol rng") is None


async def test_scryfall_failure_falls_back_to_raw_name_filtered_by_typed_name():
    svc = _service(FakeScryfall(fail=True))
    result = await svc.compare_card("Lightning Bolt")
    assert result.query.name == "Lightning Bolt"
    assert sorted(o.card_name for o in result.offers) == ["Lightning Bolt"]  # token product dropped


async def test_ligature_name_resolves_to_ascii_canonical_name():
    svc = _service(FakeScryfall(fuzzy="Aether Vial"))
    result = await svc.compare_card("Æther Vial")
    assert result.requested_name == "Æther Vial"
    assert result.query.name == "Aether Vial"
    assert [o.price_czk for o in result.offers] == [20]


async def test_exact_name_keeps_typed_query_name():
    svc = _service(FakeScryfall(exact=["Lightning Bolt"]))
    result = await svc.compare_card("lightning bolt")
    assert result.query.name == "lightning bolt"
    assert result.requested_name == "lightning bolt"
    assert [o.card_name for o in result.offers] == ["Lightning Bolt"]


def test_plausible_suggestion_guard():
    assert is_plausible_suggestion("lightnig bolt", "Lightning Bolt")
    assert is_plausible_suggestion("Æther Vial", "Aether Vial")
    assert not is_plausible_suggestion("sol rng", "Oathsworn Giant")


def test_normalize_name_folds_ligatures():
    assert normalize_name("Æther Vial") == normalize_name("Aether Vial") == "aether vial"
    assert normalize_name("Œuvre") == "oeuvre"
    assert normalize_name("Ætherling") == "aetherling"


async def test_quota_key_and_label_use_canonical_name(tmp_path):
    from cz_mtg_compare.db.models import SearchUsage

    svc = _service(FakeScryfall(fuzzy="Lightning Bolt"), "cernyrytir")
    quota = QuotaSettings(enabled=True, hash_secret="test-secret")
    async with Env(tmp_path, service=svc, quota=quota) as env:
        c = env.client()
        first = (await c.get("/v1/cards/compare", params={"name": "lightnig bolt"})).json()
        assert first["requested_name"] == "lightnig bolt"
        assert first["quota"]["charged"] is True
        again = (await c.get("/v1/cards/compare", params={"name": "Lightning Bolt"})).json()
        assert again["quota"]["charged"] is False
        rows = env.rows(SearchUsage.__table__)
        assert len(rows) == 1
        assert rows[0].label == "Lightning Bolt" and rows[0].key == "lightning bolt"


async def test_failed_exact_lookup_skips_fuzzy_and_backs_off():
    fake = FakeScryfall(fail=True)
    svc = _service(fake)
    assert await svc.resolve_card("Lightning Bolt") is None
    assert fake.calls == [True]  # no fuzzy after an error
    assert await svc.resolve_card("Lightning Bolt") is None
    assert fake.calls == [True]  # backoff: Scryfall not asked again


async def test_exact_and_fuzzy_share_one_deadline(monkeypatch):
    monkeypatch.setattr(service_mod, "SCRYFALL_LOOKUP_TIMEOUT_S", 0.05)
    fake = FakeScryfall(hang=True)
    svc = _service(fake)
    started = asyncio.get_running_loop().time()
    assert await svc.resolve_card("Lightning Bolt") is None
    assert asyncio.get_running_loop().time() - started < 1
    assert fake.calls == [True]


async def test_compare_uses_given_card_without_resolving_again():
    fake = FakeScryfall(fuzzy="Lightning Bolt")
    svc = _service(fake)
    card = await svc.resolve_card("lightnig bolt")
    calls = len(fake.calls)
    result = await svc.compare_card("lightnig bolt", card=card)
    assert result.query.name == "Lightning Bolt"
    assert len(fake.calls) == calls
    unresolved = await svc.compare_card("lightnig bolt", card=None)
    assert unresolved.query.name == "lightnig bolt" and len(fake.calls) == calls


async def test_quota_path_resolves_once(tmp_path):
    fake = FakeScryfall(fuzzy="Lightning Bolt")
    svc = _service(fake, "cernyrytir")
    quota = QuotaSettings(enabled=True, hash_secret="test-secret")
    async with Env(tmp_path, service=svc, quota=quota) as env:
        await env.client().get("/v1/cards/compare", params={"name": "lightnig bolt"})
    assert fake.calls == [True, False]


@pytest.mark.parametrize("layout", ["token", "double_faced_token", "emblem", "vanguard", "planar", "front_card"])
async def test_non_game_layouts_are_unresolved(layout):
    svc = _service(FakeScryfall(exact=["Elf"], fuzzy="Sword", layout=layout))
    assert await svc.resolve_card("Elf") is None
    assert await svc.resolve_card("swords") is None
    assert not is_game_card(CardInfo(name="Sword", layout=layout))
    assert is_game_card(CardInfo(name="Sol Ring", layout="normal"))
    assert is_game_card(CardInfo(name="Sol Ring"))


async def test_accented_canonical_name_keeps_typed_query_name():
    svc = CardCompareService(
        aggregator=Aggregator([_shop()]), scryfall=FakeScryfall(exact=["Jötun Grunt"])
    )
    result = await svc.compare_card("jotun grunt")
    assert result.query.name == "jotun grunt"


async def test_typo_in_full_dfc_name_is_accepted_and_front_face_used():
    class Dfc(FakeScryfall):
        async def resolve(self, name, *, exact=False):
            if exact:
                return None
            return CardInfo(name="Delver of Secrets // Insectile Aberration", layout="transform")

    svc = CardCompareService(aggregator=Aggregator([_shop()]), scryfall=Dfc())
    result = await svc.compare_card("Delver of Secret // Insectile Aberration")
    assert result.query.name == "Delver of Secrets"


async def test_token_word_in_typed_name_keeps_token_products_in_single_search():
    goblin = make_offer("tolarie", "Goblin Token", 5, url="https://example.com/g")
    shop = StubAdapter("tolarie", table={"Goblin Token": [goblin]})
    svc = CardCompareService(aggregator=Aggregator([shop]), scryfall=FakeScryfall())
    result = await svc.compare_card("Goblin Token")
    assert [o.card_name for o in result.offers] == ["Goblin Token"]
