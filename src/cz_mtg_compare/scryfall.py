from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from .http_client import HostPaused, get_client, host_slot, pause_remaining

log = logging.getLogger(__name__)

API_BASE = "https://api.scryfall.com"
# Scryfall asks API consumers to throttle to <= 10 rps. We sleep this many seconds
# between API calls per process, in addition to the per-host concurrency cap.
MIN_REQUEST_INTERVAL_S = 0.1
PRINTED_NAMES_MAX_PAGES = 3
PRINTED_NAMES_TIMEOUT_S = 8.0
COLLECTION_BATCH_SIZE = 75  # Scryfall's /cards/collection limit per request
PRINTS_MAX_PAGES = 3
PRINTS_TIMEOUT_S = 8.0
# Unlike other cache entries, printings go stale when a card is reprinted.
PRINTS_CACHE_TTL_S = 7 * 24 * 3600
# Card data and printed (foreign) names change when a card is reprinted, so
# these files expire too (judged by mtime). ``exact_cached`` ignores the limit.
EXACT_CACHE_TTL_S = 30 * 24 * 3600
PRINTED_NAMES_CACHE_TTL_S = 30 * 24 * 3600
# Legacy ``fuzzy-*`` files (older versions) are only removed by the prune.
LEGACY_CACHE_TTL_S = 30 * 24 * 3600
# The prune keeps ``exact-*`` far longer than they are read as fresh:
# ``exact_cached`` serves stale cards while Scryfall is down, so deleting them
# 30 days after the fetch would leave that fallback about a day of reach.
EXACT_PRUNE_AFTER_S = 365 * 24 * 3600
# Not-found results live in memory only: a disk file per distinct name would let
# anonymous clients grow the cache directory without bound.
MISS_CACHE_MAX = 5000
MISS_CACHE_TTL_S = 3600
# A failed printed-names lookup (up to PRINTED_NAMES_TIMEOUT_S long) is not
# retried on every search for this long.
FAILURE_MEMORY_TTL_S = 300
# Typed (misspelled) name -> canonical name of its fuzzy hit; memory only.
ALIAS_CACHE_MAX = 5000
ALIAS_CACHE_TTL_S = 3600
POPULAR_TIMEOUT_S = 8.0
# A request that would have to wait longer than this for its throttle slot is not sent.
QUEUE_WAIT_MAX_S = 3.0
# One request, timed by httpx from the moment it is sent, below the callers' 5 s
# budgets so a hung request is told apart from local queueing.
REQUEST_TIMEOUT = httpx.Timeout(4.0)


class ScryfallBusy(HostPaused):
    """Our own request queue is too long, the lookup was not sent. It is a
    ``HostPaused`` (an ``httpx.HTTPError``) so every caller that already degrades
    on a failed lookup handles it; it never starts the backoff."""


def _default_cache_dir() -> Path:
    if env := os.environ.get("CZ_MTG_SCRYFALL_CACHE"):
        return Path(env).expanduser()
    return Path.home() / ".cache" / "cz-mtg-compare" / "scryfall"


_PRUNE_AFTER_S = {
    "exact": EXACT_PRUNE_AFTER_S,
    "printed-names": PRINTED_NAMES_CACHE_TTL_S,
    "prints": PRINTS_CACHE_TTL_S,
    "fuzzy": LEGACY_CACHE_TTL_S,
}
# What _cache_path writes: ``{mode}-{safe}-{16 hex}.json``.
_CACHE_FILE_RE = re.compile(r"(exact|printed-names|prints|fuzzy)-.*-[0-9a-f]{16}\.json")


def prune_cache(cache_dir: Path | None = None) -> int:
    """Delete cache files past their prune age; returns how many went. That is
    the read max age, except ``exact-*`` (``EXACT_PRUNE_AFTER_S``).

    Only regular files in ``cache_dir`` (not subdirectories, not symlinks)
    whose names match the cache naming scheme are considered. Never raises:
    a file or directory that cannot be handled is logged and skipped.
    """
    directory = cache_dir or _default_cache_dir()
    now = time.time()
    removed = 0
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:  # nothing cached yet
        return 0
    except OSError as e:
        log.warning("scryfall cache prune skipped: %r", e)
        return 0
    for path in entries:
        match = _CACHE_FILE_RE.fullmatch(path.name)
        if match is None:
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if now - path.stat().st_mtime > _PRUNE_AFTER_S[match.group(1)]:
                path.unlink()
                removed += 1
        except OSError as e:
            log.warning("scryfall cache prune failed for one file: %r", e)
    return removed


def _key(name: str) -> str:
    h = hashlib.sha1(name.lower().strip().encode("utf-8")).hexdigest()[:16]
    safe = "".join(c if c.isalnum() else "-" for c in name.lower().strip())[:60]
    return f"{safe}-{h}"


class CardInfo(BaseModel):
    """Subset of Scryfall card data we surface through the MCP."""

    name: str
    oracle_id: str | None = None
    set_code: str | None = None
    set_name: str | None = None
    collector_number: str | None = None
    rarity: str | None = None
    mana_cost: str | None = None
    type_line: str | None = None
    oracle_text: str | None = None
    image_url: str | None = None
    scryfall_uri: str | None = None
    layout: str | None = None  # Scryfall layout: normal, split, transform, ...
    printed_names: dict[str, str] = {}  # locale_code -> printed_name when known


class CardPrint(BaseModel):
    """One printing of a card (one per set) for edition suggestions and images."""

    set_code: str
    set_name: str | None = None
    collector_number: str | None = None
    released_at: str | None = None
    image_url: str | None = None
    thumb_url: str | None = None


def _next_page(body: dict[str, Any]) -> str | None:
    """The next result page, only when it is on the Scryfall API."""
    url = body.get("next_page")
    return url if body.get("has_more") and isinstance(url, str) and url.startswith(f"{API_BASE}/") else None


def _to_card_print(payload: dict[str, Any]) -> CardPrint:
    images = payload.get("image_uris")
    if not isinstance(images, dict) or not images:
        # Double-faced cards put images on each face.
        faces = payload.get("card_faces") or []
        images = (faces[0].get("image_uris") if faces and isinstance(faces[0], dict) else None) or {}
    return CardPrint(
        set_code=(payload.get("set") or "").upper(),
        set_name=payload.get("set_name"),
        collector_number=payload.get("collector_number"),
        released_at=payload.get("released_at"),
        image_url=images.get("normal"),
        thumb_url=images.get("small"),
    )


def _collector_key(print_: CardPrint) -> tuple[float, str]:
    """Sort key for collector numbers: numeric ones first, ascending ("113" < "332" < "113p")."""
    number = print_.collector_number or ""
    return (int(number) if number.isdecimal() else float("inf"), number)


def _to_card_info(payload: dict[str, Any]) -> CardInfo:
    image_url: str | None = None
    images = payload.get("image_uris") or {}
    if isinstance(images, dict):
        image_url = images.get("normal") or images.get("large") or images.get("small")
    if not image_url:
        # Double-faced cards put images on each face.
        faces = payload.get("card_faces") or []
        if faces and isinstance(faces[0], dict):
            face_images = faces[0].get("image_uris") or {}
            image_url = face_images.get("normal") or face_images.get("large")

    printed_names: dict[str, str] = {}
    if printed := payload.get("printed_name"):
        lang = payload.get("lang") or "en"
        printed_names[lang] = printed

    return CardInfo(
        name=payload.get("name") or "",
        oracle_id=payload.get("oracle_id"),
        set_code=(payload.get("set") or "").upper() or None,
        set_name=payload.get("set_name"),
        collector_number=payload.get("collector_number"),
        rarity=payload.get("rarity"),
        mana_cost=payload.get("mana_cost"),
        type_line=payload.get("type_line"),
        oracle_text=payload.get("oracle_text"),
        image_url=image_url,
        scryfall_uri=payload.get("scryfall_uri"),
        layout=payload.get("layout"),
        printed_names=printed_names,
    )


class ScryfallClient:
    """Throttled Scryfall lookup with persistent on-disk JSON cache.

    Cache files expire by mtime: cards and printed names after 30 days, printings
    after 7 (``EXACT_CACHE_TTL_S``, ``PRINTED_NAMES_CACHE_TTL_S``,
    ``PRINTS_CACHE_TTL_S``); a stale file is a miss and is rewritten on refetch.
    :meth:`exact_cached` ignores the age. The directory is `CZ_MTG_SCRYFALL_CACHE`
    (defaults to `~/.cache/cz-mtg-compare/scryfall/`) and :func:`prune_cache`
    cleans it daily. If the directory
    cannot be created the client works without a disk cache. An unreadable or
    invalid cache file counts as a miss.
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._cache_dir = cache_dir or _default_cache_dir()
        self._disk = True
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self._disk = False
            log.warning("scryfall cache directory unusable, disk cache disabled: %r", e)
        self._next_request_at = 0.0  # earliest start of the next request (monotonic)
        self._misses: dict[tuple[str, str], float] = {}  # (mode, name) -> expiry (monotonic)
        # typed name -> (expiry, canonical name) of a fuzzy hit; the card itself
        # is on disk under its canonical name only.
        self._aliases: dict[str, tuple[float, str]] = {}

    def _is_miss(self, mode: str, name: str) -> bool:
        key = (mode, name.lower().strip())
        expires = self._misses.get(key)
        if expires is None:
            return False
        if expires <= time.monotonic():
            del self._misses[key]
            return False
        return True

    def _remember_miss(self, mode: str, name: str, ttl: float = MISS_CACHE_TTL_S) -> None:
        now = time.monotonic()
        if len(self._misses) >= MISS_CACHE_MAX:
            self._misses = {k: v for k, v in self._misses.items() if v > now}
            while len(self._misses) >= MISS_CACHE_MAX:
                del self._misses[next(iter(self._misses))]  # oldest insertion
        self._misses[(mode, name.lower().strip())] = now + ttl

    def _alias_for(self, name: str) -> str | None:
        key = name.lower().strip()
        entry = self._aliases.get(key)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            del self._aliases[key]
            return None
        return entry[1]

    def _remember_alias(self, name: str, canonical: str) -> None:
        now = time.monotonic()
        if len(self._aliases) >= ALIAS_CACHE_MAX:
            self._aliases = {k: v for k, v in self._aliases.items() if v[0] > now}
            while len(self._aliases) >= ALIAS_CACHE_MAX:
                del self._aliases[next(iter(self._aliases))]  # oldest insertion
        self._aliases[name.lower().strip()] = (now + ALIAS_CACHE_TTL_S, canonical)

    def _cache_path(self, mode: str, name: str) -> Path:
        return self._cache_dir / f"{mode}-{_key(name)}.json"

    def _read_cache(self, path: Path, max_age: float | None = None) -> dict[str, Any] | None:
        """The cached JSON object, or ``None`` (a miss) when disk caching is
        off or the file is missing, unreadable, not a JSON object or (with
        ``max_age``) older than that many seconds by mtime."""
        if not self._disk:
            return None
        try:
            if max_age is not None and time.time() - path.stat().st_mtime >= max_age:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # includes JSONDecodeError and bad UTF-8
            return None
        return data if isinstance(data, dict) else None

    def _read_card(self, path: Path, max_age: float | None = EXACT_CACHE_TTL_S) -> CardInfo | None:
        """The cached card at ``path``; ``None`` for a miss, a stale file or an invalid entry."""
        return self._card_from(self._read_cache(path, max_age))

    @staticmethod
    def _card_from(cached: dict[str, Any] | None) -> CardInfo | None:
        if cached is None or cached.get("__not_found__"):  # not found: legacy entry
            return None
        try:
            return _to_card_info(cached)
        except Exception:  # noqa: BLE001 - corrupt cache entry: treat as miss
            return None

    def _write_cache(self, path: Path, payload: dict[str, Any]) -> None:
        if not self._disk:
            return
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as e:
            log.warning("scryfall cache write failed: %r", e)

    async def _throttle(self) -> None:
        """Reserve the next request slot and wait for it. Raises ``ScryfallBusy``
        when the slot, or the end of a pause after a 429, is more than
        ``QUEUE_WAIT_MAX_S`` away."""
        if pause_remaining("api.scryfall.com") > QUEUE_WAIT_MAX_S:
            raise ScryfallBusy("Scryfall asked us to wait")
        now = time.monotonic()
        start = max(now, self._next_request_at)
        if start - now > QUEUE_WAIT_MAX_S:
            raise ScryfallBusy("Scryfall request queue is full")
        self._next_request_at = start + MIN_REQUEST_INTERVAL_S
        if start > now:
            await asyncio.sleep(start - now)

    async def resolve(self, name: str, *, exact: bool = False) -> CardInfo | None:
        mode = "exact" if exact else "fuzzy"
        cache_path = self._cache_path(mode, name)
        cached = self._read_cache(cache_path, EXACT_CACHE_TTL_S)
        if cached is not None and cached.get("__not_found__"):  # legacy entry from older versions
            return None
        if (card := self._card_from(cached)) is not None:
            return card  # a fuzzy file here is a legacy entry (written by older versions)
        if not exact:
            # A typed name with an exact entry on disk is its own canonical name:
            # answer from disk (fuzzy hits are stored under that name too).
            if (card := self._read_card(self._cache_path("exact", name))) is not None:
                return card
            if (canonical := self._alias_for(name)) and (
                card := self._read_card(self._cache_path("exact", canonical))
            ) is not None:
                return card
        if self._is_miss(mode, name):
            return None

        await self._throttle()
        client = await get_client()
        params = {("exact" if exact else "fuzzy"): name}
        async with host_slot("api.scryfall.com"):
            resp = await client.get(
                f"{API_BASE}/cards/named",
                params=params,
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
            )
        # 400 is a name Scryfall cannot use (a blank one): the query's fault, not
        # an outage, so it must not start the callers' backoff.
        if resp.status_code in (400, 404):
            self._remember_miss(mode, name)
            return None
        resp.raise_for_status()
        payload = resp.json()
        if exact:
            self._write_cache(cache_path, payload)
        elif isinstance(payload.get("name"), str) and payload["name"]:
            # Never a file per typed text (anonymous misspellings would grow the
            # directory): the card goes under its canonical name, the typo is
            # only remembered in memory.
            self._write_cache(self._cache_path("exact", payload["name"]), payload)
            self._remember_alias(name, payload["name"])
        return _to_card_info(payload)

    def _read_exact_cache(
        self, names: list[str], max_age: float | None = EXACT_CACHE_TTL_S
    ) -> tuple[dict[str, CardInfo], list[str]]:
        found: dict[str, CardInfo] = {}
        todo: list[str] = []
        for name in names:
            path = self._cache_path("exact", name)
            cached = self._read_cache(path, max_age)
            if cached is None:
                todo.append(name)
            elif not cached.get("__not_found__"):
                card = self._read_card(path, max_age)
                if card is None:
                    todo.append(name)  # invalid entry: ask Scryfall again
                else:
                    found[name.lower()] = card
        return found, todo

    def cached(self, name: str) -> CardInfo | None:
        """The card for a typed name from the cache alone (no request, stale
        files count): its own exact file, else the file of the canonical name an
        earlier fuzzy lookup found (in-memory alias)."""
        for key in (name, self._alias_for(name)):
            if key and (card := self._read_card(self._cache_path("exact", key), None)) is not None:
                return card
        return None

    def exact_cached(self, names: list[str]) -> dict[str, CardInfo]:
        """Like :meth:`exact_many` but from the on-disk cache only (no requests).

        Stale files are returned too: used while Scryfall is down, when old
        data beats none."""
        return self._read_exact_cache(names, None)[0]

    async def exact_many(self, names: list[str]) -> dict[str, CardInfo]:
        """Cards whose exact (case-insensitive) name is in ``names``, keyed by
        lowercased requested name; unknown names are missing.

        Reads the exact on-disk cache first, then asks Scryfall's collection
        endpoint in batches of ``COLLECTION_BATCH_SIZE`` and caches the hits
        like :meth:`resolve`, so later ``resolve(exact=True)`` calls reuse them.
        The name of one face finds the whole card, as in ``resolve(exact=True)``.
        Misses are not cached. Raises ``httpx.HTTPError`` on failure; the exception's
        ``partial`` attribute holds what was found until then.
        """
        found, todo = self._read_exact_cache(names)
        try:
            client = await get_client()
            for i in range(0, len(todo), COLLECTION_BATCH_SIZE):
                batch = todo[i : i + COLLECTION_BATCH_SIZE]
                await self._throttle()
                async with host_slot("api.scryfall.com"):
                    resp = await client.post(
                        f"{API_BASE}/cards/collection",
                        json={"identifiers": [{"name": n} for n in batch]},
                        headers={"Accept": "application/json"},
                        timeout=REQUEST_TIMEOUT,
                    )
                resp.raise_for_status()
                by_name = {
                    c["name"].lower(): c
                    for c in resp.json().get("data") or []
                    if isinstance(c, dict) and isinstance(c.get("name"), str)
                }
                # Scryfall also finds a card by the name of one face and answers with "A // B".
                for full_name, payload in list(by_name.items()):
                    for face in full_name.split(" // "):
                        by_name.setdefault(face, payload)
                for name in batch:
                    if payload := by_name.get(name.lower()):
                        self._write_cache(self._cache_path("exact", name), payload)
                        found[name.lower()] = _to_card_info(payload)
        except Exception as exc:
            # Cache hits and finished batches are not lost to a later failure.
            exc.partial = found  # type: ignore[attr-defined]
            raise
        return found

    async def printed_names(self, name: str) -> set[str]:
        """Printed names of the card ``name`` in every language, as listed on Scryfall.

        Multi-face cards yield both the joined "A // B" and the front-face
        printed name. Cached on disk and throttled like :meth:`resolve`; reads
        at most ``PRINTED_NAMES_MAX_PAGES`` result pages within
        ``PRINTED_NAMES_TIMEOUT_S`` seconds. Raises ``httpx.HTTPError`` or
        ``TimeoutError`` on failure. Neither a failure nor a 404 is written to
        disk: both are remembered in memory only (failure
        ``FAILURE_MEMORY_TTL_S``, 404 ``MISS_CACHE_TTL_S``) and meanwhile the
        lookup answers with an empty set without a request.
        """
        path = self._cache_path("printed-names", name)
        cached = self._read_cache(path, PRINTED_NAMES_CACHE_TTL_S)
        if cached is not None and isinstance(cached.get("names"), list):
            return {n for n in cached["names"] if isinstance(n, str)}
        if self._is_miss("printed-names", name) or self._is_miss("printed-names-failed", name):
            return set()
        try:
            names = await asyncio.wait_for(self._fetch_printed_names(name), PRINTED_NAMES_TIMEOUT_S)
        except HostPaused:
            raise  # nothing was sent: not a failure to remember
        except Exception:
            self._remember_miss("printed-names-failed", name, FAILURE_MEMORY_TTL_S)
            raise
        if names is None:  # 404
            self._remember_miss("printed-names", name)
            return set()
        self._write_cache(path, {"names": sorted(names)})
        return names

    async def _fetch_printed_names(self, name: str) -> set[str] | None:
        """The printed names, or ``None`` when Scryfall answers 404 (unknown card)."""
        names: set[str] = set()
        client = await get_client()
        url: str | None = f"{API_BASE}/cards/search"
        params: dict[str, str] | None = {"q": f'!"{name}" lang:any', "unique": "prints"}
        for _ in range(PRINTED_NAMES_MAX_PAGES):
            await self._throttle()
            async with host_slot("api.scryfall.com"):
                resp = await client.get(
                    url, params=params, headers={"Accept": "application/json"}, timeout=REQUEST_TIMEOUT
                )
            if resp.status_code == 404:
                if url == f"{API_BASE}/cards/search" and params is not None:
                    return None
                break
            resp.raise_for_status()
            body = resp.json()
            for card in body.get("data") or []:
                if printed := card.get("printed_name"):
                    names.add(printed)
                faces = [
                    f.get("printed_name")
                    for f in card.get("card_faces") or []
                    if isinstance(f, dict)
                ]
                if faces and all(faces):
                    names.add(" // ".join(faces))
                    names.add(faces[0])
            url, params = _next_page(body), None
            if not url:
                break
        return names

    async def prints(self, name: str) -> list[CardPrint]:
        """Paper printings of the card ``name``, newest first, one per set.

        Cached on disk for ``PRINTS_CACHE_TTL_S`` (judged by the cache file's
        mtime); an unknown card (empty result) is never written to disk, only
        remembered in the in-memory miss cache. A name containing ``"`` cannot
        go into the quoted search term: the card is resolved exactly first and
        its printings are queried by oracle id (``[]`` when it does not
        resolve). Reads at most
        ``PRINTS_MAX_PAGES`` result pages within ``PRINTS_TIMEOUT_S`` seconds.
        Raises ``httpx.HTTPError`` or ``TimeoutError`` on failure; failures are
        never cached.
        """
        if "\\" in name:
            return []  # would break out of the quoted Scryfall term
        path = self._cache_path("prints", name)
        try:
            fresh = time.time() - path.stat().st_mtime < PRINTS_CACHE_TTL_S
        except OSError:
            fresh = False
        cached = self._read_cache(path) if fresh else None
        if cached is not None and isinstance(cached.get("prints"), list):
            try:
                return [CardPrint(**p) for p in cached["prints"] if isinstance(p, dict)]
            except Exception:  # noqa: BLE001 - invalid entry: fetch again
                pass  # invalid entry: fetch again
        if self._is_miss("prints", name):
            return []
        if '"' in name:
            card = await self.resolve(name, exact=True)
            if card is None or not card.oracle_id:
                return []
            query = f"oracleid:{card.oracle_id} game:paper"
        else:
            query = f'!"{name}" game:paper'
        found = await asyncio.wait_for(self._fetch_prints(query), PRINTS_TIMEOUT_S)
        if found:
            self._write_cache(path, {"prints": [p.model_dump() for p in found]})
        else:
            self._remember_miss("prints", name)
        return found

    async def _fetch_prints(self, query: str) -> list[CardPrint]:
        found: dict[str, CardPrint] = {}
        client = await get_client()
        url: str | None = f"{API_BASE}/cards/search"
        params: dict[str, str] | None = {
            "q": query,
            "unique": "prints",
            "order": "released",
            "dir": "desc",
        }
        for _ in range(PRINTS_MAX_PAGES):
            await self._throttle()
            async with host_slot("api.scryfall.com"):
                resp = await client.get(
                    url, params=params, headers={"Accept": "application/json"}, timeout=REQUEST_TIMEOUT
                )
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            body = resp.json()
            for card in body.get("data") or []:
                if not isinstance(card, dict):
                    continue
                print_ = _to_card_print(card)
                if not print_.set_code:
                    continue
                # Variants (showcase, borderless, ...) carry higher collector
                # numbers than the regular printing, so keep the lowest per set.
                kept = found.get(print_.set_code)
                if kept is None or _collector_key(print_) < _collector_key(kept):
                    found[print_.set_code] = print_
            url, params = _next_page(body), None
            if not url:
                break
        return list(found.values())

    async def popular_containing(self, text: str) -> list[CardInfo]:
        """Paper cards whose name contains ``text``, most popular (EDHREC order)
        first; the caller filters them. Not cached. Raises ``httpx.HTTPError``
        on failure; a 404 from Scryfall means no results."""
        text = text.replace('"', "").replace("\\", "").strip()
        if not text:
            return []
        await self._throttle()
        client = await get_client()
        async with host_slot("api.scryfall.com"):
            resp = await client.get(
                f"{API_BASE}/cards/search",
                params={
                    "q": f'name:"{text}" game:paper',
                    "order": "edhrec",
                    "unique": "cards",
                },
                headers={"Accept": "application/json"},
                timeout=POPULAR_TIMEOUT_S,
            )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        return [
            _to_card_info(card)
            for card in resp.json().get("data") or []
            if isinstance(card, dict)
        ]

    async def autocomplete(self, query: str, *, limit: int = 10) -> list[str]:
        """Card-name suggestions for a partial name; not cached on disk.

        Scryfall returns up to 20 names; we cap at ``limit``. Raises
        ``httpx.HTTPError`` on transport or upstream failures so callers can
        surface a generic error.
        """
        await self._throttle()
        client = await get_client()
        async with host_slot("api.scryfall.com"):
            resp = await client.get(
                f"{API_BASE}/cards/autocomplete",
                params={"q": query},
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
            )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        return [name for name in data if isinstance(name, str)][:limit]
