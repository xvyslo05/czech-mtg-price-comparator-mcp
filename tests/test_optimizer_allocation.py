"""Stock-aware allocation, strict identity, min_condition, float money."""
from __future__ import annotations

import time
from typing import get_args

import pytest

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import Condition, Offer, ShopId
from cz_mtg_compare.optimizer import (
    _CONDITION_RANK,
    DecklistOptimizer,
    ResolvedName,
)
from cz_mtg_compare.service import CardCompareService

from ._factories import StubAdapter, make_offer


class LooseOffer(Offer):
    """Offer carrying what package BP adds to the model: `stock_exact` and a
    float `price_czk`."""

    price_czk: float
    stock_exact: bool = True


def _o(shop, name, price, *, qty=99, exact=True, cond=Condition.NM, edition="X", language=None):
    return LooseOffer(
        shop=shop, card_name=name, price_czk=price, stock_qty=qty, stock_exact=exact,
        condition=cond, edition=edition, language=language, url=f"https://example.com/{shop}",
    )


def _agg(**shops):
    return Aggregator([StubAdapter(s, table=t) for s, t in shops.items()])


async def _run(agg, text, **kw):
    return await DecklistOptimizer(agg).optimize(text, **kw)


async def test_stock_one_offer_allocates_one_and_rest_from_next_offer():
    agg = _agg(
        untap={"Counterspell": [_o("untap", "Counterspell", 49, qty=1)]},
        najada={"Counterspell": [_o("najada", "Counterspell", 60, qty=10)]},
    )
    result = await _run(agg, "4 Counterspell")
    pick = result.picks[0]
    assert [(a.offer.shop, a.quantity, a.subtotal_czk) for a in pick.allocations] == [
        ("untap", 1, 49), ("najada", 3, 180)]
    assert pick.missing_quantity == 0 and pick.missing is False
    assert pick.chosen.shop == "untap"
    assert pick.chosen_total_czk == 229
    assert result.cheapest_split_total_czk == 229
    assert result.cheapest_split_missing == []


async def test_missing_quantity_when_stock_runs_out():
    agg = _agg(untap={"Counterspell": [_o("untap", "Counterspell", 49, qty=1)]})
    result = await _run(agg, "4 Counterspell")
    pick = result.picks[0]
    assert pick.quantity == 4
    assert [(a.quantity) for a in pick.allocations] == [1]
    assert pick.missing_quantity == 3
    assert pick.missing is False  # something is allocated
    assert result.cheapest_split_missing == []
    assert result.cheapest_split_total_czk == 49


async def test_nothing_allocated_is_missing():
    agg = _agg(untap={"Counterspell": []})
    result = await _run(agg, "4 Counterspell")
    pick = result.picks[0]
    assert pick.missing and pick.chosen is None and pick.chosen_total_czk is None
    assert pick.allocations == [] and pick.missing_quantity == 4
    assert result.cheapest_split_missing == ["Counterspell"]


async def test_inexact_stock_supplies_whole_remainder():
    agg = _agg(
        untap={"Brainstorm": [_o("untap", "Brainstorm", 10, qty=1, exact=False)]},
        najada={"Brainstorm": [_o("najada", "Brainstorm", 20, qty=5)]},
    )
    result = await _run(agg, "4 Brainstorm")
    assert [(a.offer.shop, a.quantity) for a in result.picks[0].allocations] == [("untap", 4)]
    assert result.picks[0].missing_quantity == 0
    line = result.shopping_plan[0].lines[0]
    assert line.stock_exact is False and line.quantity == 4


async def test_out_of_stock_offers_uncapped_when_not_in_stock_only():
    agg = _agg(untap={"Sol Ring": [_o("untap", "Sol Ring", 30, qty=0)]})
    result = await _run(agg, "3 Sol Ring", in_stock_only=False)
    assert [(a.quantity) for a in result.picks[0].allocations] == [3]
    # in_stock_only keeps ignoring exact-zero offers
    result = await _run(agg, "3 Sol Ring", in_stock_only=True)
    assert result.picks[0].missing


async def test_shopping_plan_one_line_per_allocation():
    agg = _agg(
        untap={"Counterspell": [_o("untap", "Counterspell", 49, qty=1, language="EN", edition="A")]},
        najada={"Counterspell": [
            _o("najada", "Counterspell", 60, qty=1, edition="B"),
            _o("najada", "Counterspell", 70, qty=5, edition="C", language="DE"),
        ]},
    )
    result = await _run(agg, "4 Counterspell")
    by_shop = {g.shop: g for g in result.shopping_plan}
    assert by_shop["untap"].lines[0].language == "EN"
    najada = by_shop["najada"]
    assert [(l.edition, l.quantity, l.unit_price_czk, l.subtotal_czk) for l in najada.lines] == [
        ("B", 1, 60, 60), ("C", 2, 70, 140)]
    assert najada.items_count == 2 and najada.cards_count == 3
    assert najada.subtotal_czk == 200
    assert sum(g.subtotal_czk for g in result.shopping_plan) == result.cheapest_split_total_czk == 249


async def test_shop_bundle_counts_only_fully_covered_cards():
    agg = _agg(
        untap={"A": [_o("untap", "A", 10, qty=1)], "B": [_o("untap", "B", 5, qty=4)]},
        najada={"A": [_o("najada", "A", 30, qty=4)]},
    )
    result = await _run(agg, "4 A\n2 B")
    bundles = {b.shop: b for b in result.per_shop_bundles}
    assert bundles["untap"].covered_cards == 1
    assert bundles["untap"].missing_cards == ["A"]
    assert bundles["untap"].total_czk == 10  # B: 2 * 5
    assert bundles["najada"].covered_cards == 1
    assert bundles["najada"].missing_cards == ["B"]
    assert bundles["najada"].total_czk == 120


async def test_fewest_shops_respects_stock():
    # untap is cheapest for A but holds 1 of 2; najada has everything.
    agg = _agg(
        untap={"A": [_o("untap", "A", 10, qty=1)]},
        najada={"A": [_o("najada", "A", 11, qty=5)], "B": [_o("najada", "B", 10, qty=5)]},
    )
    result = await _run(agg, "2 A\n1 B", strategy="fewest_shops")
    assert result.cheapest_split_total_czk == 10 + 11 + 10
    assert {g.shop for g in result.shopping_plan} == {"najada"}
    assert result.consolidated_total_czk == 22 + 10
    pick_a = result.picks[0]
    assert [(a.offer.shop, a.quantity) for a in pick_a.allocations] == [("najada", 2)]


async def test_fewest_shops_overflow_takes_remainder_from_other_shop():
    agg = _agg(
        untap={"A": [_o("untap", "A", 10, qty=1)], "B": [_o("untap", "B", 10, qty=5)]},
        najada={"A": [_o("najada", "A", 11, qty=5)]},
    )
    result = await _run(agg, "3 A\n1 B", strategy="fewest_shops")
    pick_a = result.picks[0]
    assert pick_a.missing_quantity == 0
    assert sum(a.quantity for a in pick_a.allocations) == 3
    assert sum(g.cards_count for g in result.shopping_plan) == 4
    assert result.consolidated_total_czk == sum(g.subtotal_czk for g in result.shopping_plan)


async def test_money_is_float_rounded_to_two_places():
    agg = _agg(untap={"A": [_o("untap", "A", 0.1 + 0.2, qty=9)]})
    result = await _run(agg, "3 A")
    assert result.picks[0].allocations[0].subtotal_czk == 0.9
    assert result.cheapest_split_total_czk == 0.9
    assert isinstance(result.shopping_plan[0].subtotal_czk, float)
    assert result.per_shop_bundles[0].total_czk == 0.9


async def test_fewest_shops_budget_does_not_truncate():
    # budget 10% over 9.99 is 10.989; a plan costing 10.99 must be rejected.
    agg = _agg(
        najada={"A": [_o("najada", "A", 4.99)]},
        untap={"A": [_o("untap", "A", 5.5)], "B": [_o("untap", "B", 5.49)]},
        tolarie={"B": [_o("tolarie", "B", 5.0)]},
    )
    result = await _run(agg, "1 A\n1 B", strategy="fewest_shops")
    assert result.cheapest_split_total_czk == 9.99
    assert result.consolidated_total_czk == 9.99


async def test_condition_rank_order():
    order = sorted(_CONDITION_RANK, key=_CONDITION_RANK.get)
    assert order == [Condition.NM, Condition.EX, Condition.GD, Condition.LP,
                     Condition.PL, Condition.HP, Condition.UNKNOWN]


async def test_equal_price_prefers_good_over_lightly_played():
    agg = _agg(
        untap={"A": [_o("untap", "A", 10, cond=Condition.LP)]},
        najada={"A": [_o("najada", "A", 10, cond=Condition.GD)]},
    )
    assert (await _run(agg, "1 A")).picks[0].chosen.shop == "najada"


async def test_min_condition_filters_worse_and_unknown():
    agg = _agg(
        untap={"X": [_o("untap", "X", 10, cond=Condition.HP)]},
        najada={"X": [_o("najada", "X", 20, cond=Condition.UNKNOWN)]},
        tolarie={"X": [_o("tolarie", "X", 30, cond=Condition.GD)]},
        rishada={"X": [_o("rishada", "X", 40, cond=Condition.NM)]},
    )
    assert (await _run(agg, "1 X")).picks[0].chosen.shop == "untap"
    assert (await _run(agg, "1 X", min_condition=Condition.PL)).picks[0].chosen.shop == "tolarie"
    assert (await _run(agg, "1 X", min_condition=Condition.GD)).picks[0].chosen.shop == "tolarie"
    assert (await _run(agg, "1 X", min_condition=Condition.EX)).picks[0].chosen.shop == "rishada"
    assert (await _run(agg, "1 X", min_condition="NM")).picks[0].chosen.shop == "rishada"
    only_hp = _agg(untap={"X": [_o("untap", "X", 10, cond=Condition.UNKNOWN)]})
    assert (await _run(only_hp, "1 X", min_condition=Condition.HP)).picks[0].missing


async def test_min_condition_unknown_rejected():
    with pytest.raises(ValueError):
        await _run(_agg(a={}), "1 X", min_condition=Condition.UNKNOWN)


# --- strict card identity ----------------------------------------------------

def _resolver(mapping):
    calls = []

    async def resolve(names):
        calls.append(list(names))
        return {n.lower(): mapping[n.lower()] for n in names if n.lower() in mapping}

    resolve.calls = calls
    return resolve


async def test_resolved_name_filters_loose_substring_matches():
    agg = _agg(untap={"Lightning Bolt": [
        _o("untap", "Emeritus of Conflict // Lightning Bolt", 5),
        _o("untap", "Lightning Bolt", 12),
    ]})
    resolve = _resolver({"lightning bolt": ResolvedName("Lightning Bolt", ["Lightning Bolt"])})
    result = await _run(agg, "1 Lightning Bolt", resolve_names=resolve)
    assert resolve.calls == [["Lightning Bolt"]]
    assert result.picks[0].chosen.card_name == "Lightning Bolt"
    assert result.cheapest_split_total_czk == 12
    # without a resolver nothing is filtered (old behaviour)
    result = await _run(agg, "1 Lightning Bolt")
    assert result.picks[0].chosen.price_czk == 5


async def test_resolved_name_all_offers_foreign_card_means_missing():
    agg = _agg(untap={"Lightning Bolt": [_o("untap", "Emeritus of Conflict // Lightning Bolt", 5)]})
    resolve = _resolver({"lightning bolt": ResolvedName("Lightning Bolt", ["Lightning Bolt"])})
    result = await _run(agg, "1 Lightning Bolt", resolve_names=resolve)
    assert result.picks[0].missing


async def test_unresolved_names_fall_back_to_raw_search_unfiltered():
    agg = _agg(untap={"Mystery Card": [_o("untap", "Mystery Card (Promo)", 5)]})
    result = await _run(agg, "1 Mystery Card", resolve_names=_resolver({}))
    assert result.picks[0].chosen.card_name == "Mystery Card (Promo)"


async def test_resolved_search_name_is_used_and_progress_keeps_entry_name():
    agg = _agg(untap={"Aether Vial": [_o("untap", "Aether Vial", 40)]})
    resolve = _resolver({"æther vial": ResolvedName("Aether Vial", ["Aether Vial"])})
    seen = []
    result = await _run(agg, "2 Æther Vial", resolve_names=resolve,
                        on_progress=lambda *a: seen.append(a))
    assert result.picks[0].name == "Æther Vial"
    assert result.picks[0].chosen.card_name == "Aether Vial"
    assert seen == [(1, 1, "Æther Vial", 1)]


async def test_extra_names_are_searched():
    agg = _agg(untap={
        "Delver of Secrets": [_o("untap", "Delver of Secrets", 5)],
        "Delver of Secrets // Insectile Aberration": [
            _o("untap", "Delver of Secrets // Insectile Aberration", 6)],
    })
    resolve = _resolver({"delver of secrets": ResolvedName(
        "Delver of Secrets",
        ["Delver of Secrets // Insectile Aberration", "Delver of Secrets"],
        ("Delver of Secrets // Insectile Aberration",),
    )})
    result = await _run(agg, "1 Delver of Secrets", resolve_names=resolve)
    assert result.picks[0].chosen.price_czk == 5
    assert result.picks[0].alternatives and len(result.picks[0].alternatives) == 2


# --- service resolver --------------------------------------------------------

class _FakeScryfall:
    def __init__(self, exact=None, resolvable=None, fail_collection=False):
        from cz_mtg_compare.scryfall import CardInfo
        self.CardInfo = CardInfo
        self.exact = exact or {}
        self.resolvable = resolvable or {}
        self.fail_collection = fail_collection
        self.resolve_calls = []

    async def exact_many(self, names):
        if self.fail_collection:
            raise RuntimeError("down")
        return {n.lower(): self.exact[n.lower()] for n in names if n.lower() in self.exact}

    async def resolve(self, name, *, exact=False):
        assert exact is True
        self.resolve_calls.append(name)
        return self.resolvable.get(name.lower())

    async def printed_names(self, name):
        return {"Blesk"} if name == "Lightning Bolt" else set()


def _card(name, layout="normal"):
    from cz_mtg_compare.scryfall import CardInfo
    return CardInfo(name=name, layout=layout)


async def test_service_resolver_collection_then_exact_fallback():
    scry = _FakeScryfall(
        exact={"lightning bolt": _card("Lightning Bolt")},
        resolvable={"æther vial": _card("Aether Vial"),
                    "delver of secrets": _card("Delver of Secrets // Insectile Aberration", "transform")},
    )
    svc = CardCompareService(aggregator=_agg(untap={}), scryfall=scry)
    out = await svc._resolve_decklist_names(["Lightning Bolt", "Æther Vial", "Delver of Secrets", "Nope"])
    assert set(out) == {"lightning bolt", "æther vial", "delver of secrets"}
    assert out["æther vial"].search_name == "Aether Vial"
    assert out["delver of secrets"].search_name == "Delver of Secrets"
    assert "Delver of Secrets // Insectile Aberration" in out["delver of secrets"].targets
    assert "Blesk" in out["lightning bolt"].targets
    assert scry.resolve_calls == ["Æther Vial", "Delver of Secrets", "Nope"]


async def test_service_resolver_scryfall_down_means_unresolved():
    scry = _FakeScryfall(fail_collection=True)
    svc = CardCompareService(aggregator=_agg(untap={}), scryfall=scry)
    assert await svc._resolve_decklist_names(["Lightning Bolt"]) == {}
    assert scry.resolve_calls == []


async def test_service_optimize_rejects_foreign_card_end_to_end():
    scry = _FakeScryfall(exact={"lightning bolt": _card("Lightning Bolt")})
    agg = _agg(untap={"Lightning Bolt": [
        _o("untap", "Emeritus of Conflict // Lightning Bolt", 5),
        _o("untap", "Lightning Bolt", 12),
    ]})
    svc = CardCompareService(aggregator=agg, scryfall=scry)
    result = await svc.optimize_decklist("1 Lightning Bolt", min_condition=Condition.NM)
    assert result.picks[0].chosen.price_czk == 12


# --- performance -------------------------------------------------------------

async def test_fewest_shops_scales_to_many_shops_and_cards():
    shops = list(get_args(ShopId))[:18]
    n_cards = 100
    tables = {s: {} for s in shops}
    for c in range(n_cards):
        for i, s in enumerate(shops):
            if (c + i) % 3 == 0:
                tables[s][f"Card{c}"] = [_o(s, f"Card{c}", 10 + (c * 7 + i * 3) % 17, qty=2 + i % 3)]
    agg = Aggregator([StubAdapter(s, table=t) for s, t in tables.items()])
    deck = "\n".join(f"3 Card{c}" for c in range(n_cards))
    start = time.perf_counter()
    result = await DecklistOptimizer(agg).optimize(deck, strategy="fewest_shops")
    elapsed = time.perf_counter() - start
    assert elapsed < 20, f"fewest_shops took {elapsed:.1f}s"
    assert result.consolidated_total_czk is not None
    assert sum(g.subtotal_czk for g in result.shopping_plan) == pytest.approx(
        result.consolidated_total_czk)
