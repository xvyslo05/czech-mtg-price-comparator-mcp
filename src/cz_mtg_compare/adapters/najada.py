from __future__ import annotations

import math
import asyncio
import json
import urllib.parse
from typing import Any

import httpx

from ..credentials import CredentialError, credentials_for
from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from ..normalize import normalize_condition
from .base import ShopAdapter

API_BASE = "https://wizardshop.cz/api/v1"
SHOP_BASE = "https://najada.games"
ENDPOINT = f"{API_BASE}/najada2/catalog/mtg-singles/"
PAGE_LIMIT = 100  # API supports up to 100; covers most queries.

AUTH_LOGIN_URL = f"{API_BASE}/auth/token/login/"
AUTH_LOGOUT_URL = f"{API_BASE}/auth/token/logout/"
CART_ITEMS_URL = f"{API_BASE}/najada2/own-cart-items/"


class NajadaAdapter(ShopAdapter):
    shop_id = "najada"
    base_url = SHOP_BASE
    supports_login = True
    supports_cart = True
    # Watchlist endpoint exists (own-wantlist-items / own-shopping-list-items)
    # but its full schema is gated behind authenticated OPTIONS, so we don't
    # ship a watchlist client yet — left for a follow-up PR.
    supports_watchlist = False

    def __init__(self) -> None:
        self._auth_token: str | None = None
        self._auth_lock = asyncio.Lock()

    def _request_url(self, query: SearchQuery) -> tuple[str, dict[str, Any]]:
        params: dict[str, Any] = {"q": query.name, "limit": PAGE_LIMIT}
        return ENDPOINT, params

    def _result_url(self, query: SearchQuery) -> str:
        return f"{SHOP_BASE}/vyhledavani?{urllib.parse.urlencode({'q': query.name})}"

    async def search(self, query: SearchQuery) -> list[Offer]:
        url, params = self._request_url(query)
        client = await get_client()
        async with host_slot("wizardshop.cz"):
            resp = await client.get(
                url,
                params=params,
                headers={
                    "Accept": "application/json",
                    "Origin": SHOP_BASE,
                    "Referer": f"{SHOP_BASE}/",
                },
            )
        resp.raise_for_status()
        return await self.parse(resp.text, query)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        # For tests using saved JSON fixture (we re-use the parse() ABC slot for any payload).
        if not html or not html.strip():
            return []
        try:
            payload = json.loads(html)
        except json.JSONDecodeError:
            return []
        return self._parse_payload(payload, query)

    def _parse_payload(self, payload: dict[str, Any], query: SearchQuery) -> list[Offer]:
        offers: list[Offer] = []
        results = payload.get("results", []) if isinstance(payload, dict) else []
        wanted = query.name.lower()
        edition_filter = (query.edition or "").lower().strip() or None
        url = self._result_url(query)

        for card in results:
            card_name = (
                card.get("localized_name")
                or card.get("name_cz")
                or card.get("name")
                or ""
            ).strip()
            if wanted not in card_name.lower():
                continue

            expansion = card.get("expansion") or {}
            edition = (
                expansion.get("localized_name")
                or expansion.get("name")
                or None
            )
            set_code = expansion.get("short_code") or None
            if edition_filter and (
                (not edition or edition_filter not in edition.lower())
                and (not set_code or edition_filter not in set_code.lower())
            ):
                continue

            for article in card.get("articles", []) or []:
                offer = self._article_to_offer(card_name, edition, set_code, article, url)
                if offer is None:
                    continue
                if query.in_stock_only and offer.stock_qty <= 0:
                    continue
                offers.append(offer)
        return offers

    def _article_to_offer(
        self,
        card_name: str,
        edition: str | None,
        set_code: str | None,
        article: dict[str, Any],
        url: str,
    ) -> Offer | None:
        price = article.get("effective_price_czk") or article.get("regular_price_czk")
        if price is None:
            return None
        try:
            price_czk = round(float(price), 2)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price_czk):
            return None

        cond_raw = (article.get("condition") or "").strip()
        condition = normalize_condition(cond_raw) if cond_raw else Condition.UNKNOWN
        # Najada uses our scheme directly (NM/EX/GD/LP/PL/HP); fall back to enum lookup.
        if condition is Condition.UNKNOWN and cond_raw:
            try:
                condition = Condition[cond_raw.upper()]
            except KeyError:
                condition = Condition.UNKNOWN

        props = article.get("additional_properties") or {}
        foil = bool(props.get("is_foil"))

        stock = article.get("total_availability")
        try:
            stock_qty = int(stock) if stock is not None else 0
        except (TypeError, ValueError):
            stock_qty = 0

        language = (article.get("language_code") or "").strip() or None

        article_id = article.get("id")
        shop_ref = str(article_id) if article_id is not None else None

        return Offer(
            shop="najada",
            card_name=card_name,
            edition=edition,
            set_code=set_code,
            condition=condition,
            language=language,
            foil=foil,
            price_czk=price_czk,
            stock_qty=stock_qty,
            url=url,
            shop_ref=shop_ref,
        )

    # --- Account features ---------------------------------------------------

    def _auth_headers(self, token: str) -> dict[str, str]:
        # najada.games' own SPA sends ``Authorization: Token <key>`` (legacy
        # DRF TokenAuthentication scheme). The unauthenticated WWW-Authenticate
        # header advertises ``Bearer`` but that scheme is not actually accepted
        # on the account endpoints — using it returns 401 even with a valid
        # token. Don't change this without re-verifying against the Nuxt bundle.
        return {
            "Accept": "application/json",
            "Authorization": f"Token {token}",
            "Origin": SHOP_BASE,
            "Referer": f"{SHOP_BASE}/",
        }

    async def _ensure_auth(self) -> str:
        if self._auth_token is not None:
            return self._auth_token
        async with self._auth_lock:
            if self._auth_token is not None:
                return self._auth_token
            await self._login_locked()
            assert self._auth_token is not None
            return self._auth_token

    async def login(self) -> None:
        async with self._auth_lock:
            await self._login_locked()

    async def _login_locked(self) -> None:
        # ``op read`` may shell out for seconds: keep it off the event loop.
        creds = await asyncio.to_thread(credentials_for, "najada")
        if creds is None:
            raise CredentialError(
                "najada credentials not configured "
                "(set CZ_MTG_NAJADA_USER and CZ_MTG_NAJADA_PASS)"
            )
        client = await get_client()
        async with host_slot("wizardshop.cz"):
            resp = await client.post(
                AUTH_LOGIN_URL,
                json={"email": creds.username, "password": creds.password},
                headers={"Accept": "application/json", "Origin": SHOP_BASE},
            )
        if resp.status_code == 400:
            self._auth_token = None
            raise CredentialError(
                "najada login rejected: invalid credentials"
            )
        resp.raise_for_status()
        token = (resp.json() or {}).get("auth_token")
        if not token:
            raise CredentialError("najada login response missing auth_token")
        self._auth_token = token

    async def logout(self) -> None:
        token = self._auth_token
        if token is None:
            return
        client = await get_client()
        async with host_slot("wizardshop.cz"):
            resp = await client.post(AUTH_LOGOUT_URL, headers=self._auth_headers(token))
        self._auth_token = None
        if resp.status_code not in (200, 204):
            resp.raise_for_status()

    async def _authed_request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> "httpx.Response":
        """Make an authenticated request. On 401, drop the cached token,
        re-login, and retry the request exactly once."""
        client = await get_client()
        for attempt in range(2):
            token = await self._ensure_auth()
            headers = self._auth_headers(token)
            async with host_slot("wizardshop.cz"):
                if method == "GET":
                    resp = await client.get(url, headers=headers)
                elif method == "POST":
                    resp = await client.post(url, json=json_body, headers=headers)
                elif method == "DELETE":
                    resp = await client.delete(url, headers=headers)
                else:
                    raise AssertionError(f"unsupported method {method!r}")
            if resp.status_code == 401 and attempt == 0:
                # Stale token (server-side expiry, restart, …) — drop it and
                # let _ensure_auth re-login on the next loop iteration.
                self._auth_token = None
                continue
            return resp
        return resp  # unreachable; satisfies type checker

    async def add_to_cart(self, shop_ref: str, count: int = 1) -> dict[str, Any]:
        """Add ``count`` of najada article ``shop_ref`` to the cart.

        ``shop_ref`` is najada's article UUID, populated on every ``Offer``
        returned by ``search_card`` / ``optimize_decklist``. Logs in on first
        use and transparently re-logs in if the cached token expires.
        """
        if not shop_ref:
            raise ValueError("shop_ref is required (najada article UUID)")
        if count < 1:
            raise ValueError("count must be >= 1")
        resp = await self._authed_request(
            "POST", CART_ITEMS_URL, json_body={"article": shop_ref, "count": count}
        )
        if resp.status_code == 401:
            raise CredentialError(
                f"najada cart rejected the token even after re-login "
                f"(status {resp.status_code}); check CZ_MTG_NAJADA_* credentials"
            )
        resp.raise_for_status()
        return resp.json()

    async def view_cart(self) -> dict[str, Any]:
        resp = await self._authed_request("GET", CART_ITEMS_URL)
        if resp.status_code == 401:
            raise CredentialError(
                f"najada cart rejected the token even after re-login "
                f"(status {resp.status_code}); check CZ_MTG_NAJADA_* credentials"
            )
        resp.raise_for_status()
        return resp.json()

    async def clear_cart(self) -> dict[str, Any]:
        cart = await self.view_cart()
        items = cart.get("items", []) if isinstance(cart, dict) else []
        removed = 0
        for item in items:
            item_id = item.get("id")
            if item_id is None:
                continue
            resp = await self._authed_request(
                "DELETE", f"{CART_ITEMS_URL}{item_id}/"
            )
            if resp.status_code in (200, 204):
                removed += 1
                continue
            if resp.status_code == 401:
                raise CredentialError(
                    f"najada cart rejected the token even after re-login "
                    f"(status {resp.status_code}); check CZ_MTG_NAJADA_* credentials"
                )
            resp.raise_for_status()
        return {"removed_items": removed}
