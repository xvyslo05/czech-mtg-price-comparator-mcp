"""Transport-agnostic service layer.

All tool logic lives here. The MCP server (``server.py``) and any future
transport (FastAPI, hosted MCP, CLI) construct a ``CardCompareService`` and
forward calls. Keeping this module free of MCP/HTTP imports lets the same
implementation power multiple delivery surfaces without coupling.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Any

from .adapters.base import AccountFeatureNotSupported
from .aggregator import Aggregator
from .credentials import has_credentials
from .editions import edition_matches, edition_tokens
from .http_client import HostPaused, describe_error
from .models import Condition, Offer, SearchQuery, SearchResult, ShopId, ShopStatus
from .name_match import normalize_name, offer_matches, unresolved_offer_matches
from .optimizer import (
    DecklistOptimization,
    DecklistOptimizer,
    ProgressCallback,
    ResolvedName,
    Strategy,
)
from .scryfall import CardInfo, ScryfallClient

log = logging.getLogger(__name__)

# Scryfall layouts whose shops list the card under the front-face name only.
# Split and aftermath cards are listed under the full "A // B" name.
FRONT_FACE_LAYOUTS = frozenset(
    {"transform", "modal_dfc", "double_faced_token", "reversible_card", "flip", "adventure"}
)
SCRYFALL_LOOKUP_TIMEOUT_S = 5.0
# Printings lookup that maps an edition name to set codes; fails open to name matching.
EDITION_CODES_TIMEOUT_S = 3.0
# Bulk name resolution: how many collection misses get a per-name exact lookup
# (the rest are searched as typed), and the cap on the whole resolution.
DECKLIST_RESOLVE_FALLBACK_BUDGET = 25
MAX_CARD_NAME_LENGTH = 120  # SearchQuery.name limit; longer names are never sent to Scryfall
DECKLIST_RESOLVE_TIMEOUT_S = 45.0
# After a failed Scryfall lookup, skip lookups for this long (fail open at once).
SCRYFALL_BACKOFF_S = 45.0
# Layouts of objects that are not cards a shop sells; never used to resolve a name.
NON_GAME_LAYOUTS = frozenset(
    {"token", "double_faced_token", "emblem", "art_series", "planar", "scheme", "vanguard", "front_card"}
)
_UNSET: Any = object()  # "not resolved yet" marker for compare_card's ``card`` argument
FACE_SEPARATOR = " // "
# Scryfall's fuzzy match can return an unrelated card ("sol rng" -> "Oathsworn
# Giant"); a suggestion must contain the typed name or be at least this similar.
CHECK_SUGGESTION_MIN_RATIO = 0.7


def is_plausible_suggestion(typed: str, found: str) -> bool:
    """Whether a fuzzy Scryfall hit ``found`` is a believable fix of ``typed``."""
    typed_n, found_n = normalize_name(typed), normalize_name(found)
    return typed_n in found_n or SequenceMatcher(None, typed_n, found_n).ratio() >= CHECK_SUGGESTION_MIN_RATIO


AUTOCOMPLETE_CANDIDATES = 20  # Scryfall returns at most this many completions
BULK_SHORTHAND_BUDGET = 40  # Scryfall requests per bulk search for legend shorthand guesses
# Scryfall lookups one list has queued at once, so a few lists together stay
# within scryfall.QUEUE_WAIT_MAX_S and leave room for single searches.
LIST_LOOKUP_CONCURRENCY = 8
SUGGESTION_RESOLVE_TRIES = 3  # candidates resolved to a game card per typed name


class SuggestionUnavailable(Exception):
    """No suggestion could be looked up (budget spent, Scryfall failing or backing off):
    the name is unverified, not unknown."""


def _suggestion_candidates(typed: str, completions: list[str]) -> list[str]:
    """Completions worth suggesting for ``typed``, best first: the single legend
    shorthand ("Ragavan" -> "Ragavan, Nimble Pilferer"), names containing the typed
    text as whole words (word at the start first), then as a plain substring, then
    plausible near-misses by similarity. Several shorthands ("Jace") are ambiguous:
    no candidates at all."""
    typed_n = normalize_name(typed)
    normalized = [(c, normalize_name(c)) for c in completions]
    shorthand = [c for c, n in normalized if n.startswith(typed_n + ",")]
    if len(shorthand) > 1:
        return []
    word = re.compile(rf"(?<!\w){re.escape(typed_n)}(?!\w)")
    taken = set(shorthand)
    at_start, whole, substring = [], [], []
    for c, n in normalized:
        if c in taken or typed_n not in n:
            continue
        taken.add(c)
        if word.match(n):
            at_start.append(c)
        elif word.search(n):
            whole.append(c)
        else:
            substring.append(c)
    similar = sorted(
        (
            (SequenceMatcher(None, typed_n, n).ratio(), c)
            for c, n in normalized
            if c not in taken and is_plausible_suggestion(typed, c)
        ),
        reverse=True,
    )
    return [*shorthand, *at_start, *whole, *substring, *(c for _, c in similar)]


def is_game_card(card: CardInfo | None) -> bool:
    """False for tokens, emblems, vanguards, planes and other non-sold layouts."""
    return card is not None and card.layout not in NON_GAME_LAYOUTS


def _fold_accents(name: str) -> str:
    """Case- and accent-insensitive form (no ligature folding), whitespace collapsed."""
    text = unicodedata.normalize("NFKD", " ".join(name.split()).casefold())
    return "".join(c for c in text if not unicodedata.combining(c))


def shop_listed_name(card: CardInfo) -> str:
    """The name shops list the card under: the front face for double-faced,
    adventure and flip cards, the full "A // B" name otherwise."""
    if card.layout in FRONT_FACE_LAYOUTS and FACE_SEPARATOR in card.name:
        return card.name.split(FACE_SEPARATOR, 1)[0].strip()
    return card.name


def _is_confirmed_name(query_name: str, card: CardInfo | None) -> bool:
    """Whether the name sent to the shops is one Scryfall confirmed for ``card``."""
    return card is not None and _fold_accents(query_name) in {
        _fold_accents(card.name),
        _fold_accents(shop_listed_name(card)),
    }


class CardCompareService:
    def __init__(
        self,
        aggregator: Aggregator | None = None,
        optimizer: DecklistOptimizer | None = None,
        scryfall: ScryfallClient | None = None,
    ) -> None:
        self.aggregator = aggregator or Aggregator()
        self.optimizer = optimizer or DecklistOptimizer(self.aggregator)
        self.scryfall = scryfall or ScryfallClient()
        self._scryfall_down_until = 0.0

    def scryfall_backing_off(self) -> bool:
        """True while Scryfall lookups are skipped after a recent failure."""
        return time.monotonic() < self._scryfall_down_until

    def start_scryfall_backoff(self, exc: BaseException | None = None) -> None:
        """Skip Scryfall lookups for ``SCRYFALL_BACKOFF_S`` seconds. A full local
        queue or an earlier 429 pause (``HostPaused``, nothing was sent) says
        nothing new about Scryfall and is ignored."""
        if isinstance(exc, HostPaused):
            return
        self._scryfall_down_until = time.monotonic() + SCRYFALL_BACKOFF_S

    async def search_card(
        self,
        name: str,
        edition: str | None = None,
        in_stock_only: bool = True,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        include_non_playable: bool = False,
        card: CardInfo | None = _UNSET,
    ) -> list[Offer]:
        # An explicit empty list historically meant "all shops" on this path.
        edition = (edition or "").strip() or None  # blank means no edition
        result = await self.compare_card(
            name,
            card=card,
            edition=edition,
            in_stock_only=in_stock_only,
            shops=shops or None,
            exclude_shops=exclude_shops,
            include_non_playable=include_non_playable,
        )
        return result.offers

    async def compare_card(
        self,
        name: str,
        edition: str | None = None,
        in_stock_only: bool = True,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        include_non_playable: bool = False,
        card: CardInfo | None = _UNSET,
    ) -> SearchResult:
        """Return offers plus query-scoped per-shop status for web clients.

        When ``name`` resolves to a Scryfall card (exact, or a plausible fuzzy
        hit), shops are queried under the card's shop-listed name,
        ``requested_name`` keeps the typed one, and offers whose shop name is
        not that card (or a printed name of it) are dropped and the per-shop
        counts and overall status recomputed. An unresolved name keeps only
        offers that plainly carry the typed name. ``edition`` is not sent to
        the shops (their wording differs): offers are filtered centrally with
        :func:`edition_matches`.
        ``card`` is an already resolved result of :meth:`resolve_card` (``None``
        = unresolved); left out, the name is resolved here.
        """
        edition = (edition or "").strip() or None  # blank means no edition
        if card is _UNSET:
            card = await self.resolve_card(name)
        query_name = name
        if card is not None and _fold_accents(name) not in {
            _fold_accents(card.name),
            _fold_accents(shop_listed_name(card)),
        }:
            query_name = shop_listed_name(card)  # typo / ligature: use the confirmed name
        query = SearchQuery(
            name=query_name,
            edition=None,
            in_stock_only=in_stock_only,
            include_non_playable=include_non_playable,
        )
        extra_names: list[str] = []
        if (
            card is not None
            and query_name == name
            and FACE_SEPARATOR in name
            and card.layout in FRONT_FACE_LAYOUTS
        ):
            extra_names = [shop_listed_name(card)]
        targets_task = asyncio.ensure_future(self._name_targets(card))
        codes_task = asyncio.ensure_future(self._edition_codes(card, edition)) if edition else None
        try:
            # Scryfall printed-name lookups run alongside the shop searches.
            result = await self.aggregator.search_with_status(
                query,
                shops=shops,
                exclude_shops=exclude_shops,
                extra_names=extra_names,
                count_faults=_is_confirmed_name(query.name, card),
            )
            targets = await targets_task
            codes, other_codes = await codes_task if codes_task is not None else (frozenset(), frozenset())
        finally:
            targets_task.cancel()
            if codes_task is not None:
                codes_task.cancel()
        if card is None:
            result = _filter_offers(
                result, lambda o: unresolved_offer_matches(o.card_name, name, allow_token_names=True)
            )
        elif targets is not None:
            result = _filter_by_name(result, targets)
        if edition:
            result = _filter_offers(
                result, lambda o: edition_matches(o.edition, o.set_code, edition, codes, other_codes)
            )
        return result.model_copy(update={"requested_name": name})

    async def _edition_codes(
        self, card: CardInfo | None, edition: str
    ) -> tuple[frozenset[str], frozenset[str]]:
        """``(wanted, all)``: set codes of the card's printings whose set is
        ``edition`` (by name or code), and the codes of all its printings.
        Both empty on failure, timeout or while Scryfall is backing off (name matching only)."""
        if card is None or not card.name or time.monotonic() < self._scryfall_down_until:
            return frozenset(), frozenset()
        try:
            prints = await asyncio.wait_for(self.scryfall.prints(card.name), EDITION_CODES_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - Scryfall is best effort
            log.warning("scryfall prints lookup failed, matching edition by name only: %s", type(exc).__name__)
            return frozenset(), frozenset()
        wanted = edition_tokens(edition)
        return (
            frozenset(
                p.set_code
                for p in prints
                if p.set_code
                and (p.set_code.casefold() == edition.strip().casefold() or (wanted and edition_tokens(p.set_name) == wanted))
            ),
            frozenset(p.set_code for p in prints if p.set_code),
        )

    def _cached_card(self, name: str) -> CardInfo | None:
        """A usable card for ``name`` from the Scryfall cache alone."""
        card = self.scryfall.cached(name)
        if card is None or not card.name or not is_game_card(card):
            return None
        if not (is_plausible_suggestion(name, card.name) or is_plausible_suggestion(name, shop_listed_name(card))):
            return None
        return card

    async def resolve_card(self, name: str, *, cached_only: bool = False) -> CardInfo | None:
        """Scryfall card for a typed name: exact, else a plausible fuzzy hit.

        Both lookups share one ``SCRYFALL_LOOKUP_TIMEOUT_S`` deadline. ``None``
        when nothing was found, the fuzzy hit is unrelated, the hit is not a
        game card (token, vanguard, ...), or Scryfall failed (fail open:
        callers then use the typed name unfiltered). Our own deadline (queueing
        included) and a full queue fail open for this caller only; a failed
        request, or one over ``scryfall.REQUEST_TIMEOUT``, also skips lookups
        for ``SCRYFALL_BACKOFF_S`` seconds. The cache answers meanwhile, and
        is all that is asked with ``cached_only``.
        """
        if cached_only or self.scryfall_backing_off():
            return self._cached_card(name)
        fuzzy = False
        try:
            async with asyncio.timeout(SCRYFALL_LOOKUP_TIMEOUT_S) as budget:
                card = await self.scryfall.resolve(name, exact=True)
                if card is None:
                    fuzzy = True
                    card = await self.scryfall.resolve(name, exact=False)
        except Exception as exc:  # noqa: BLE001 - Scryfall is best effort
            if not budget.expired():
                self.start_scryfall_backoff(exc)
            log.warning("scryfall lookup failed, using typed name unfiltered: %s", describe_error(exc))
            return self._cached_card(name)
        if card is None or not card.name or not is_game_card(card):
            return None
        if fuzzy and not (
            is_plausible_suggestion(name, card.name)
            or is_plausible_suggestion(name, shop_listed_name(card))
        ):
            return None
        return card

    async def suggest_game_card(
        self, name: str, spend: Callable[[], bool], *, shorthand_only: bool = False
    ) -> CardInfo | None:
        """Game card to offer for a typed name Scryfall could not use as is.

        Looks at Scryfall autocomplete for the typed text and, when that is
        empty (typos), for its first ``max(4, len // 2)`` characters. Every
        Scryfall call first asks ``spend()``. Tokens and other non-game objects
        are never returned. ``None``: the search ran and nothing fits.
        Raises ``SuggestionUnavailable`` when it could not run: ``spend()`` said
        no, Scryfall is backing off, or a request failed (which also starts the
        backoff, so the rest of the check stops asking).

        ``shorthand_only`` (bulk search, where nobody confirms the guess) accepts
        only a single unambiguous legend shorthand ("Ragavan" -> "Ragavan, Nimble
        Pilferer") and skips the typo prefix lookup.
        """
        if time.monotonic() < self._scryfall_down_until:
            raise SuggestionUnavailable("scryfall backing off")

        def pay() -> None:
            if not spend():
                raise SuggestionUnavailable("suggestion budget spent")

        try:
            pay()
            completions = await self.scryfall.autocomplete(name, limit=AUTOCOMPLETE_CANDIDATES)
            prefix = name[: max(4, len(name) // 2)]
            if not completions and prefix != name and not shorthand_only:
                pay()
                completions = await self.scryfall.autocomplete(prefix, limit=AUTOCOMPLETE_CANDIDATES)
            candidates = _suggestion_candidates(name, completions)
            if shorthand_only:
                candidates = [c for c in candidates[:1] if normalize_name(c).startswith(normalize_name(name) + ",")]
            for candidate in candidates[:SUGGESTION_RESOLVE_TRIES]:
                pay()
                card = await self.scryfall.resolve(candidate, exact=True)
                if card is not None and card.name and is_game_card(card):
                    return card
        except SuggestionUnavailable:
            raise
        except Exception as exc:
            self.start_scryfall_backoff(exc)
            log.warning("scryfall suggestion lookup failed: %s", type(exc).__name__)
            raise SuggestionUnavailable("scryfall failed") from exc
        return None

    @staticmethod
    def _card_names(card: CardInfo) -> set[str]:
        """Names an offer may carry for ``card`` that Scryfall already gave us."""
        names = {card.name, *card.printed_names.values()}
        if card.layout in FRONT_FACE_LAYOUTS and FACE_SEPARATOR in card.name:
            names.add(card.name.split(FACE_SEPARATOR, 1)[0].strip())
        return names

    async def _name_targets(self, card: CardInfo | None) -> list[str] | None:
        """Names an offer may carry for the resolved card, or ``None`` to skip filtering."""
        if card is None or not card.name:
            return None
        return sorted(self._card_names(card) | await self._printed_names(card))

    async def _printed_names(self, card: CardInfo) -> set[str]:
        """Printed names of ``card`` in other languages; empty on failure or while Scryfall is backing off."""
        if time.monotonic() < self._scryfall_down_until:
            return set()
        try:
            return await self.scryfall.printed_names(card.name)
        except Exception as exc:  # noqa: BLE001 - Scryfall is best effort
            log.warning("scryfall printed-names lookup failed, using English names only: %s", describe_error(exc))
            return set()

    async def _exact_game_card(self, name: str) -> CardInfo | None:
        """Exact Scryfall lookup for the bulk resolver; ``None`` on a miss, a non-game object or any failure."""
        if time.monotonic() < self._scryfall_down_until:
            return None
        try:
            async with asyncio.timeout(SCRYFALL_LOOKUP_TIMEOUT_S) as budget:
                card = await self.scryfall.resolve(name, exact=True)
        except Exception as exc:  # noqa: BLE001 - Scryfall is best effort
            if not budget.expired():
                self.start_scryfall_backoff(exc)
            log.warning("scryfall exact lookup failed, name searched as typed: %s", type(exc).__name__)
            return None
        return card if is_game_card(card) else None

    def _resolved_names(self, cards: dict[str, CardInfo], lookups: list[str]) -> dict[str, ResolvedName]:
        """``ResolvedName`` per resolved game card, keyed by lowercased typed name."""
        typed = {n.lower(): n for n in reversed(lookups)}
        out: dict[str, ResolvedName] = {}
        for key, card in cards.items():
            if not card.name or not is_game_card(card):
                continue
            listed = shop_listed_name(card)
            out[key] = ResolvedName(
                search_name=listed,
                # An exact match proves the typed name is this card.
                targets=sorted(self._card_names(card) | {typed.get(key, listed)}),
                extra_names=(card.name,) if listed != card.name else (),
                more_targets=functools.partial(self._printed_names, card),
            )
        return out

    async def _shorthand_names(self, unresolved: list[str]) -> dict[str, ResolvedName]:
        """Resolve names Scryfall gave no game card for ("Ragavan" is a token) when
        autocomplete has exactly one legend shorthand ("Ragavan, Nimble Pilferer").
        Nothing else is guessed in bulk. Spends a bounded number of Scryfall
        requests; when they run out or Scryfall fails the names stay unresolved."""
        calls = BULK_SHORTHAND_BUDGET

        def spend() -> bool:
            nonlocal calls
            calls -= 1
            return calls >= 0

        slots = asyncio.Semaphore(LIST_LOOKUP_CONCURRENCY)

        async def one(name: str) -> tuple[str, CardInfo | None]:
            try:
                async with slots:
                    return name, await self.suggest_game_card(name, spend, shorthand_only=True)
            except SuggestionUnavailable:
                return name, None

        found = await asyncio.gather(*(one(n) for n in unresolved[:DECKLIST_RESOLVE_FALLBACK_BUDGET]))
        # No lookups: the typed name is not proven by the guess, only the card's own names count.
        return {
            n.lower(): rn
            for n, card in found
            if card is not None
            for rn in self._resolved_names({n.lower(): card}, []).values()
        }

    async def _resolve_decklist_names(self, names: list[str]) -> dict[str, ResolvedName]:
        """Resolve decklist names for the bulk search (exact only, never fuzzy).

        One Scryfall collection request, then a per-name exact lookup for the
        first ``DECKLIST_RESOLVE_FALLBACK_BUDGET`` misses. Only tokens and
        other non-game objects are refused. Result is keyed by lowercased
        name; names Scryfall does not know (or any failure, which also makes
        later lookups skip Scryfall for ``SCRYFALL_BACKOFF_S``) are absent and
        get searched as typed and keep only offers that plainly carry the typed name. Printed names in other languages
        are not fetched here: each card's ``more_targets`` does it while that
        card's shop search runs.
        """
        lookups = [n for n in names if len(n) <= MAX_CARD_NAME_LENGTH]
        if time.monotonic() < self._scryfall_down_until:
            # Backing off: no requests, but cached cards still resolve.
            try:
                return self._resolved_names(self.scryfall.exact_cached(lookups), lookups)
            except Exception as exc:  # noqa: BLE001 - cache read is best effort
                log.warning("scryfall cache read failed, names searched as typed: %s", type(exc).__name__)
                return {}

        # Filled by resolve() as results arrive, so a timeout keeps what is done.
        cards: dict[str, CardInfo] = {}
        resolved: dict[str, ResolvedName] = {}

        slots = asyncio.Semaphore(LIST_LOOKUP_CONCURRENCY)

        async def exact_into_cards(name: str) -> None:
            async with slots:
                card = await self._exact_game_card(name)
            if card is not None:
                cards[name.lower()] = card

        async def resolve() -> None:
            # Disk hits first, so a timeout during the collection request
            # still keeps them (a cancelled exact_many attaches no partial).
            cards.update(self.scryfall.exact_cached(lookups))
            try:
                cards.update(await self.scryfall.exact_many(lookups))
                collection_ok = True
            except Exception as exc:  # noqa: BLE001 - Scryfall is best effort; partial results kept
                # Keep what the cache and finished batches gave.
                cards.update(getattr(exc, "partial", {}))
                collection_ok = False
                self.start_scryfall_backoff(exc)
                log.warning("scryfall collection lookup failed, unresolved names searched as typed: %s", type(exc).__name__)
            if collection_ok:
                misses = [n for n in lookups if n.lower() not in cards][:DECKLIST_RESOLVE_FALLBACK_BUDGET]
                await asyncio.gather(*(exact_into_cards(n) for n in misses))

            resolved.update(self._resolved_names(cards, lookups))
            if collection_ok:
                resolved.update(await self._shorthand_names([n for n in lookups if n.lower() not in resolved]))

        try:
            await asyncio.wait_for(resolve(), DECKLIST_RESOLVE_TIMEOUT_S)
        except TimeoutError:
            self.start_scryfall_backoff()
            log.warning("decklist name resolution timed out, keeping the names resolved so far")
            return {**self._resolved_names(cards, lookups), **resolved}
        except Exception as exc:  # noqa: BLE001 - name resolution is best effort
            log.warning("decklist name resolution failed, searching names as typed: %s", type(exc).__name__)
            return {}
        return resolved

    def list_shops(self) -> list[ShopStatus]:
        return self.aggregator.status()

    async def lookup_card(self, name: str, exact: bool = False) -> CardInfo | None:
        return await self.scryfall.resolve(name, exact=exact)

    async def optimize_decklist(
        self,
        decklist: str,
        in_stock_only: bool = True,
        include_non_playable: bool = False,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        strategy: Strategy = "cheapest",
        on_progress: ProgressCallback | None = None,
        min_condition: Condition | None = None,
    ) -> DecklistOptimization:
        return await self.optimizer.optimize(
            decklist,
            in_stock_only=in_stock_only,
            include_non_playable=include_non_playable,
            shops=shops,
            exclude_shops=exclude_shops,
            strategy=strategy,
            on_progress=on_progress,
            min_condition=min_condition,
            resolve_names=self._resolve_decklist_names,
        )

    def shop_account_capabilities(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for adapter in self.aggregator.adapters:
            out.append(
                {
                    "shop": adapter.shop_id,
                    "supports_login": adapter.supports_login,
                    "supports_cart": adapter.supports_cart,
                    "supports_watchlist": adapter.supports_watchlist,
                    "credentials_configured": has_credentials(adapter.shop_id),
                }
            )
        return out

    async def shop_login(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_login(adapter)
        await adapter.login()
        return {"shop": shop, "ok": True}

    async def add_to_cart(self, shop: ShopId, shop_ref: str, count: int = 1) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.add_to_cart(shop_ref, count=count)

    async def view_cart(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.view_cart()

    async def clear_cart(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.clear_cart()

    async def add_to_watchlist(self, shop: ShopId, shop_ref: str) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "watchlist")
        return await adapter.add_to_watchlist(shop_ref)

    def _require_adapter(self, shop: ShopId):
        adapter = self.aggregator.get_adapter(shop)
        if adapter is None:
            raise ValueError(
                f"shop '{shop}' is not enabled "
                "(check `list_shops`; the shop may be disabled via CZ_MTG_DISABLED_SHOPS)"
            )
        return adapter


def _filter_by_name(result: SearchResult, targets: list[str]) -> SearchResult:
    """Drop offers whose name is not a target; see :func:`_filter_offers`."""
    return _filter_offers(result, lambda o: offer_matches(o.card_name, targets))


def _filter_offers(result: SearchResult, keep: Callable[[Offer], bool]) -> SearchResult:
    """Drop offers ``keep`` rejects; recompute counts and overall status.

    Per-shop ``status`` only knows success/error, so a shop emptied by the
    filter stays ``success`` with ``offer_count`` 0 (as for a shop with no
    hits). Only an overall ``success`` can degrade, to ``no_results``.
    """
    offers = [o for o in result.offers if keep(o)]
    counts = Counter(o.shop for o in offers)
    shops = [
        s if s.status == "error" else s.model_copy(update={"offer_count": counts[s.shop]})
        for s in result.shops
    ]
    status = result.status
    if status == "success" and not offers:
        status = "no_results"
    return result.model_copy(update={"offers": offers, "shops": shops, "status": status})


def require_capability(adapter, feature: str) -> None:
    """Refuse a cart/watchlist call when the adapter's capability flag is False,
    even if the underlying method happens to be implemented. The flag is the
    source of truth for what's exposed at the transport layer.
    """
    flag = f"supports_{feature}"
    if not getattr(adapter, flag, False):
        raise AccountFeatureNotSupported(adapter.shop_id, feature)


def require_login(adapter) -> None:
    if not getattr(adapter, "supports_login", False):
        raise AccountFeatureNotSupported(adapter.shop_id, "login")


default_service = CardCompareService()
