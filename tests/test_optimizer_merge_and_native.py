"""Name-variant merge in bulk lists (progress aliases) and native prices in plan lines."""
from __future__ import annotations

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import Offer
from cz_mtg_compare.optimizer import DecklistOptimizer, ResolvedName

from ._factories import StubAdapter, make_offer


def _resolver(mapping):
    async def resolve(names):
        return {n.lower(): mapping[n.lower()] for n in names if n.lower() in mapping}

    return resolve


async def _run(offers, text, mapping, **kw):
    agg = Aggregator([StubAdapter("tolarie", offers)])
    return await DecklistOptimizer(agg).optimize(text, resolve_names=_resolver(mapping), **kw)


async def test_delver_front_face_and_full_name_merge_into_one_pick():
    offers = [make_offer("tolarie", "Delver of Secrets", 10, stock_qty=5)]
    card = ResolvedName("Delver of Secrets", ["Delver of Secrets", "Delver of Secrets // Insectile Aberration"])
    calls = []
    result = await _run(
        offers,
        "1 Delver of Secrets // Insectile Aberration\n1 Delver of Secrets",
        {"delver of secrets // insectile aberration": card, "delver of secrets": card},
        on_progress=lambda *a: calls.append(a),
    )
    assert result.unique_cards == 1
    assert result.total_cards == 2
    assert len(result.picks) == 1
    assert result.picks[0].quantity == 2
    assert result.picks[0].name == "Delver of Secrets // Insectile Aberration"
    assert len(result.shopping_plan[0].lines) == 1
    assert [(d, t, n) for d, t, n, _ in calls] == [
        (1, 2, "Delver of Secrets // Insectile Aberration"),
        (2, 2, "Delver of Secrets"),
    ]


async def test_split_card_slash_variants_merge():
    offers = [make_offer("tolarie", "Fire // Ice", 10, stock_qty=5)]
    card = ResolvedName("Fire // Ice", ["Fire // Ice"])
    calls = []
    result = await _run(
        offers, "1 Fire // Ice\n2 Fire/Ice",
        {"fire // ice": card, "fire/ice": card},
        on_progress=lambda *a: calls.append(a),
    )
    assert result.unique_cards == 1
    assert [p.quantity for p in result.picks] == [3]
    assert sorted(n for _, _, n, _ in calls) == ["Fire // Ice", "Fire/Ice"]


async def test_different_cards_are_not_merged():
    offers = [make_offer("tolarie", "A", 10), make_offer("tolarie", "B", 10)]
    result = await _run(
        offers, "1 A\n1 B",
        {"a": ResolvedName("A", ["A"]), "b": ResolvedName("B", ["B"])},
    )
    assert result.unique_cards == 2


async def test_unresolved_names_are_not_merged():
    result = await _run([], "1 Foo\n1 Bar", {})
    assert result.unique_cards == 2


async def _plan_line(offer: Offer):
    agg = Aggregator([StubAdapter(offer.shop, [offer])])
    result = await DecklistOptimizer(agg).optimize(f"1 {offer.card_name}")
    return result.shopping_plan[0].lines[0]


async def test_plan_line_carries_native_price_for_foreign_shop():
    offer = make_offer("tolarie", "Lightning Bolt", 61).model_copy(
        update={"price_native": 2.5, "currency": "EUR"}
    )
    line = await _plan_line(offer)
    assert (line.unit_price_czk, line.unit_price_native, line.currency) == (61, 2.5, "EUR")


async def test_plan_line_czk_offer_has_no_native_price():
    line = await _plan_line(make_offer("tolarie", "Lightning Bolt", 61))
    assert (line.unit_price_native, line.currency) == (None, "CZK")
