"""Daily search quota: settings, subject resolution and the
check -> search -> charge flow.

One unit = one distinct card, or one distinct bulk list, per subject per
quota day; both draw on the same ``daily_searches`` budget (see
``docs/billing.md``). A single card is charged only when it
returned at least one offer; a bulk list is charged on every successful run.
No DB session is ever held open while the shop search runs."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import secrets
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from typing import Any, ClassVar, Generic, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from ..db.models import SearchUsage, Subscription, User
from ..models import ALL_SHOPS
from ..name_match import normalize_name
from .billing import entitled_plan
from .client_ip import client_ip
from .plans import ANONYMOUS, ANONYMOUS_SHOPS, FREE, FREE_SHOPS, PREMIUM, Plan
from .schemas import CompareQuota, QuotaStatus

log = logging.getLogger(__name__)

T = TypeVar("T")

MAX_KEY_LENGTH = 160
MAX_LABEL_LENGTH = 200


def positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
        return value
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc


def _shops_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return _validated_shops(name, tuple(s.strip().lower() for s in raw.split(",") if s.strip()))


def _validated_shops(name: str, shops: tuple[str, ...]) -> tuple[str, ...]:
    if not shops:
        raise ValueError(f"{name} must list at least one shop id")
    unknown = [s for s in shops if s not in ALL_SHOPS]
    if unknown:
        raise ValueError(f"{name} has unknown shop id(s): {', '.join(unknown)}")
    return shops


MAX_COUNTER_SUBJECTS = 100_000
# A bulk-search slot not released after this long (a stream that never started)
# is treated as free, so a lost release cannot lock a subject out for good.
RUN_SLOT_MAX_AGE_S = 900.0
# List searches running at once in the whole process.
MAX_RUNNING_BULK = 3


class DailyCounter:
    """In-memory per-key counter that resets when the day changes. Bounded:
    past ``max_keys`` the oldest keys are dropped. Per process; reset on
    restart."""

    def __init__(self, max_keys: int = MAX_COUNTER_SUBJECTS) -> None:
        self.max_keys = max_keys
        self._day: date | None = None
        self._counts: OrderedDict[str, int] = OrderedDict()

    def hit(self, key: str, day: date, limit: int) -> bool:
        """Count one event for ``key``; False (nothing counted) when the
        key already reached ``limit`` today."""
        if self._day != day:
            self._day = day
            self._counts.clear()
        used = self._counts.get(key, 0)
        if used >= limit:
            return False
        self._counts[key] = used + 1
        while len(self._counts) > self.max_keys:
            self._counts.popitem(last=False)
        return True

    def unhit(self, key: str, day: date) -> None:
        """Give one counted event back (no-op for another day or an empty key)."""
        if self._day != day:
            return
        used = self._counts.get(key, 0)
        if used > 1:
            self._counts[key] = used - 1
        elif used == 1:
            del self._counts[key]

    def used(self, key: str, day: date) -> int:
        return self._counts.get(key, 0) if self._day == day else 0


class RunningGuard:
    """At most one running bulk search per subject and ``MAX_RUNNING_BULK`` in
    total (per process)."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self._slots: dict[str, tuple[float, int]] = {}
        self._serial = 0

    def acquire(self, subject: str) -> int | None:
        """A slot token, or None while the subject's search is still running or
        every slot is taken."""
        now = self.clock()
        for key, (since, _) in list(self._slots.items()):
            if now - since >= RUN_SLOT_MAX_AGE_S:
                del self._slots[key]
        if subject in self._slots or len(self._slots) >= MAX_RUNNING_BULK:
            return None
        self._serial += 1
        self._slots[subject] = (now, self._serial)
        return self._serial

    def holds(self, subject: str) -> bool:
        return subject in self._slots

    def release(self, subject: str, token: int) -> None:
        held = self._slots.get(subject)
        if held is not None and held[1] == token:
            del self._slots[subject]


@dataclass(frozen=True)
class QuotaSettings:
    enabled: bool = True
    anon_attempts_per_day: int = 20
    attempts_per_day: int = 300
    anon_per_day: int = ANONYMOUS.daily_searches
    free_per_day: int = FREE.daily_searches
    anon_shops: tuple[str, ...] = ANONYMOUS_SHOPS
    free_shops: tuple[str, ...] | None = FREE_SHOPS  # None = every shop (beta)
    free_bulk_max_cards: int = FREE.bulk_max_cards
    beta_free_premium: bool = False
    tz: ZoneInfo = ZoneInfo("Europe/Prague")
    hash_secret: str = field(default_factory=lambda: secrets.token_hex(32))

    def __post_init__(self) -> None:
        if min(self.anon_per_day, self.free_per_day,
               self.anon_attempts_per_day, self.attempts_per_day) < 1:
            raise ValueError("quota limits must be positive")
        _validated_shops("CZ_MTG_QUOTA_ANON_SHOPS", self.anon_shops)
        if self.free_shops is not None:
            _validated_shops("CZ_MTG_QUOTA_FREE_SHOPS", self.free_shops)

    @classmethod
    def from_env(cls) -> QuotaSettings:
        enabled = os.environ.get("CZ_MTG_QUOTA_ENABLED", "true").strip().lower() not in {
            "0", "false", "no", "off",
        }
        tz_name = os.environ.get("CZ_MTG_QUOTA_TZ", "Europe/Prague")
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("CZ_MTG_QUOTA_TZ must be an IANA time zone name") from exc
        # Open beta: the free tier gets Premium limits; explicit env overrides still win.
        beta = os.environ.get("CZ_MTG_BETA_FREE_PREMIUM", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        free_plan = PREMIUM if beta else FREE
        free_shops: tuple[str, ...] | None = free_plan.shops
        if "CZ_MTG_QUOTA_FREE_SHOPS" in os.environ:
            free_shops = _shops_env("CZ_MTG_QUOTA_FREE_SHOPS", FREE_SHOPS)
        secret = os.environ.get("CZ_MTG_QUOTA_HASH_SECRET")
        if not secret:
            secret = secrets.token_hex(32)
            if enabled:
                log.warning(
                    "CZ_MTG_QUOTA_HASH_SECRET is not set; anonymous quotas reset on "
                    "restart and differ per worker process"
                )
        return cls(
            enabled=enabled,
            anon_attempts_per_day=positive_int_env("CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY", 20),
            attempts_per_day=positive_int_env("CZ_MTG_QUOTA_ATTEMPTS_PER_DAY", 300),
            anon_per_day=positive_int_env("CZ_MTG_QUOTA_ANON_PER_DAY", ANONYMOUS.daily_searches),
            free_per_day=positive_int_env("CZ_MTG_QUOTA_FREE_PER_DAY", free_plan.daily_searches),
            anon_shops=_shops_env("CZ_MTG_QUOTA_ANON_SHOPS", ANONYMOUS_SHOPS),
            free_shops=free_shops,
            free_bulk_max_cards=free_plan.bulk_max_cards,
            beta_free_premium=beta,
            tz=tz,
            hash_secret=secret,
        )

    def effective(self, plan: Plan) -> Plan:
        """The plan with env-overridable free-tier limits and shop sets applied."""
        if plan.id == ANONYMOUS.id:
            return replace(plan, daily_searches=self.anon_per_day, shops=self.anon_shops)
        if plan.id == FREE.id:
            return replace(
                plan,
                daily_searches=self.free_per_day,
                shops=self.free_shops,
                bulk_max_cards=self.free_bulk_max_cards,
            )
        return plan


class QuotaUnavailable(Exception):
    """The quota store could not be reached; searches fail closed."""


@dataclass(frozen=True)
class Caller:
    subject: str
    plan: Plan  # effective: free-tier limits already applied
    user_id: str | None  # set only for ``user:`` subjects (verified users)
    authenticated: bool  # the session belongs to an existing user
    email_verified: bool | None
    day: date
    now: datetime

    def limit(self, kind: str) -> int:
        """One unified daily budget; ``kind`` is accepted for compatibility."""
        return self.plan.daily_searches


@dataclass(frozen=True)
class Gated(Generic[T]):
    result: T
    charged: bool
    status: QuotaStatus
    usage_id: str | None = None  # the inserted row, set only when charged


@dataclass(frozen=True)
class Reservation:
    """Outcome of the pre-run checks; input of the post-run ``charge``."""

    caller: Caller
    kind: str
    key: str
    limit: int
    used: int
    exists: bool  # already charged today: a free repeat
    effective_shops: list[str] | None


def canonical_ip(raw: str) -> str:
    """Quota identity of a client address: IPv6 collapses to its /64,
    IPv4-mapped IPv6 to the IPv4, unparsable values stay as they are."""
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def card_key(name: str) -> str:
    """Front face of the normalised name, so ``A // B`` and ``A`` are one card."""
    return normalize_name(name).split(" // ")[0][:MAX_KEY_LENGTH]


def _json_status(quota: QuotaStatus) -> dict[str, Any]:
    return quota.model_dump(mode="json")


class QuotaService:
    def __init__(self, settings: QuotaSettings, clock: Callable[[], datetime]) -> None:
        self.settings = settings
        self.clock = clock
        self._attempts = DailyCounter()
        self._running = RunningGuard()

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    # --- helpers -----------------------------------------------------

    @staticmethod
    def _factory(request: Request):
        factory = getattr(request.app.state, "session_factory", None)
        if factory is None:
            raise QuotaUnavailable("no session factory")
        return factory

    def _subject_for_ip(self, request: Request) -> str:
        digest = hmac.new(
            self.settings.hash_secret.encode(),
            canonical_ip(client_ip(request)).encode(),
            hashlib.sha256,
        ).hexdigest()
        return f"ip:{digest[:32]}"

    def ip_subject(self, request: Request) -> str:
        """The HMAC subject of the client address (shared with other caps)."""
        return self._subject_for_ip(request)

    def acquire_run(self, caller: Caller) -> int | None:
        return self._running.acquire(caller.subject)

    def release_run(self, caller: Caller, token: int) -> None:
        self._running.release(caller.subject, token)

    def running_response(self, reservation: Reservation | None = None) -> JSONResponse:
        """429 for a refused run slot: the subject's list search still runs, or
        too many run in total. The attempt counted by ``reserve`` is given back:
        a client retrying per ``Retry-After`` must not burn its daily attempts
        while waiting."""
        if reservation is not None:
            self._attempts.unhit(reservation.caller.subject, reservation.caller.day)
            if not self._running.holds(reservation.caller.subject):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "too many list searches are running"},
                    headers={"Retry-After": "15"},
                )
        return JSONResponse(
            status_code=429,
            content={"detail": "a list search is already running", "code": "optimize_running"},
            headers={"Retry-After": "5"},
        )

    def _attempts_exceeded(self, caller: Caller) -> JSONResponse:
        retry = max(1, math.ceil((self._resets_at(caller.day) - caller.now).total_seconds()))
        return JSONResponse(
            status_code=429,
            content={"detail": "too many searches today", "code": "attempts_exceeded"},
            headers={"Retry-After": str(retry)},
        )

    def _resets_at(self, day: date) -> datetime:
        midnight = datetime.combine(day + timedelta(days=1), time.min, tzinfo=self.settings.tz)
        return midnight.astimezone(UTC)

    def _status(self, caller: Caller, kind: str, used: int) -> QuotaStatus:
        limit = caller.limit(kind)
        return QuotaStatus(
            plan=caller.plan.id,
            authenticated=caller.authenticated,
            email_verified=caller.email_verified,
            limit=limit,
            used=used,
            remaining=max(limit - used, 0),
            resets_at=self._resets_at(caller.day),
            shops=None if caller.plan.shops is None else list(caller.plan.shops),
        )

    async def resolve(self, request: Request) -> Caller:
        now = self.clock()
        day = now.astimezone(self.settings.tz).date()
        session = getattr(request.state, "session", None)
        user: User | None = None
        sub: Subscription | None = None
        if session is not None and session.user_id is not None:
            try:
                async with self._factory(request)() as db:
                    user = await db.get(User, session.user_id)
                    if user is not None:
                        sub = (
                            await db.execute(
                                select(Subscription).where(Subscription.user_id == user.id)
                            )
                        ).scalar_one_or_none()
            except SQLAlchemyError as exc:
                raise QuotaUnavailable(type(exc).__name__) from exc
        if user is not None and user.email_verified:
            paid = entitled_plan(sub, now)
            return Caller(
                subject=f"user:{user.id}",
                plan=self.settings.effective(paid or FREE),
                user_id=user.id,
                authenticated=True,
                email_verified=True,
                day=day,
                now=now,
            )
        return Caller(
            subject=self._subject_for_ip(request),
            plan=self.settings.effective(ANONYMOUS),
            user_id=None,
            authenticated=user is not None,
            email_verified=None if user is None else False,
            day=day,
            now=now,
        )

    @staticmethod
    async def _used(db, caller: Caller, kind: str | None = None) -> int:
        """Units used today. ``kind=None`` (the quota) counts card and bulk uses."""
        query = (
            select(func.count())
            .select_from(SearchUsage)
            .where(SearchUsage.subject == caller.subject, SearchUsage.day == caller.day)
        )
        if kind is not None:
            query = query.where(SearchUsage.kind == kind)
        return (await db.execute(query)).scalar_one()

    @staticmethod
    async def _disconnected(request: Request) -> bool:
        try:
            return await request.is_disconnected()
        except Exception:  # noqa: BLE001 — best effort only
            return False

    @staticmethod
    def _unavailable() -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "search temporarily unavailable"})

    _DETAILS: ClassVar[dict[str, str]] = {
        "plan_required": "plan required",
        "quota_exceeded": "daily search limit reached",
        "shop_locked": "shop not available on this plan",
        "bulk_too_large": "bulk search too large for this plan",
    }

    def _denied(self, caller: Caller, kind: str, used: int, code: str) -> JSONResponse:
        body: dict[str, Any] = {"detail": self._DETAILS.get(code, "plan required")}
        # A locked shop is reported as ``plan_required`` (the client upsells).
        body["code"] = "plan_required" if code == "shop_locked" else code
        if code == "bulk_too_large":
            body["max_cards"] = caller.plan.bulk_max_cards
        body["quota"] = _json_status(self._status(caller, kind, used))
        return JSONResponse(status_code=402, content=body)

    @staticmethod
    def effective_shops(
        caller: Caller, requested: list[str] | None, *, empty_means_all: bool
    ) -> tuple[list[str] | None, bool]:
        """(shops to search, locked). ``None`` = no restriction, search every
        configured shop. ``locked``: shops were requested but none is allowed.
        Plan shops that are not configured simply drop out in the aggregator."""
        allowed = caller.plan.shops
        if allowed is None:
            return requested, False
        if requested is None or (empty_means_all and not requested):
            return list(allowed), False
        if not requested:
            return [], False
        permitted = [s for s in requested if s in allowed]
        return permitted, not permitted

    async def deny_bulk(self, request: Request) -> JSONResponse | None:
        """Bulk access rule for a disabled quota: the same 401 (anonymous) and
        402 ``plan_required`` (unverified e-mail) as ``reserve``, but nothing is
        counted and no plan card cap applies: any verified user may bulk-search.
        ``None`` means access is allowed."""
        try:
            caller = await self.resolve(request)
        except QuotaUnavailable as exc:
            log.warning("quota unavailable: %s", exc)
            return self._unavailable()
        if not caller.authenticated:
            return JSONResponse(status_code=401, content={"detail": "authentication required"})
        if caller.email_verified is not True:
            return self._denied(caller, "decklist", 0, "plan_required")
        return None

    async def bulk_precheck(self, request: Request) -> JSONResponse | None:
        """Denials that do not depend on the decklist (anonymous 401, no bulk
        plan / unverified 402 ``plan_required``, 503), so they can be answered
        before the list is parsed. List-dependent denials (cap, daily limit)
        stay with ``reserve``. ``None`` means the list may be parsed."""
        if not self.enabled:
            return await self.deny_bulk(request)
        result = await self.reserve(request, kind="decklist", key="")
        if not isinstance(result, JSONResponse):
            return None
        if result.status_code in (401, 503):
            return result
        try:
            code = json.loads(result.body).get("code")
        except (ValueError, AttributeError):
            return None
        return result if code == "plan_required" else None

    # --- check, search, charge -----------------------------------------

    def _attempts_cap(self, caller: Caller) -> int:
        if caller.user_id is not None:
            return self.settings.attempts_per_day
        return self.settings.anon_attempts_per_day

    async def may_lookup(self, request: Request) -> bool:
        """Whether a single-card search may spend a Scryfall lookup on its name:
        the subject has a unit and an attempt left today. Otherwise only a free
        repeat can pass ``reserve``, and that needs nothing but the cached card.
        False when the store is unreachable (``reserve`` answers the 503)."""
        try:
            caller = await self.resolve(request)
            async with self._factory(request)() as db:
                used = await self._used(db, caller)
        except (QuotaUnavailable, SQLAlchemyError):
            return False
        return used < caller.limit("card") and self._attempts.used(
            caller.subject, caller.day
        ) < self._attempts_cap(caller)

    async def reserve(
        self,
        request: Request,
        *,
        kind: str,
        key: str,
        shops: list[str] | None = None,
        empty_means_all: bool = False,
        cards: int | None = None,
        attempt: bool = False,
    ) -> Reservation | JSONResponse:
        """Pre-run checks. Returns a denial response or a ``Reservation`` to
        pass to ``charge`` once the search has finished. Nothing is written
        to the database. ``attempt`` counts the request against the in-memory
        daily attempts cap (set by every call that goes on to query shops)."""
        try:
            caller = await self.resolve(request)
        except QuotaUnavailable as exc:
            log.warning("quota unavailable: %s", exc)
            return self._unavailable()
        if kind == "decklist" and not caller.authenticated:
            return JSONResponse(status_code=401, content={"detail": "authentication required"})
        key = key[:MAX_KEY_LENGTH]
        limit = caller.limit(kind)

        try:
            async with self._factory(request)() as db:
                used = await self._used(db, caller)
                exists = (
                    await db.execute(
                        select(SearchUsage.id).where(
                            SearchUsage.subject == caller.subject,
                            SearchUsage.day == caller.day,
                            SearchUsage.kind == kind,
                            SearchUsage.key == key,
                        )
                    )
                ).first() is not None
        except (QuotaUnavailable, SQLAlchemyError) as exc:
            log.warning("quota check failed: %s", type(exc).__name__)
            return self._unavailable()

        if kind == "decklist" and caller.plan.bulk_max_cards == 0:
            return self._denied(caller, kind, used, "plan_required")
        if kind == "decklist" and cards is not None and cards > caller.plan.bulk_max_cards:
            return self._denied(caller, kind, used, "bulk_too_large")
        effective, locked = self.effective_shops(caller, shops, empty_means_all=empty_means_all)
        if locked:
            return self._denied(caller, kind, used, "shop_locked")
        if not exists and used >= limit:
            return self._denied(caller, kind, used, "quota_exceeded")
        if attempt and not self._attempts.hit(caller.subject, caller.day, self._attempts_cap(caller)):
            return self._attempts_exceeded(caller)
        return Reservation(caller, kind, key, limit, used, exists, effective)

    async def charge(
        self,
        request: Request,
        reservation: Reservation,
        *,
        label: str,
        chargeable: bool = True,
    ) -> Gated[None] | JSONResponse:
        """Post-run step: insert the usage row unless this is a free repeat,
        the result is not chargeable or the client is gone."""
        caller, kind, key = reservation.caller, reservation.kind, reservation.key
        limit, used = reservation.limit, reservation.used
        if reservation.exists or not chargeable or await self._disconnected(request):
            return Gated(None, False, self._status(caller, kind, used))

        usage_id = str(uuid.uuid4())
        usage = SearchUsage(
            id=usage_id,
            subject=caller.subject,
            user_id=caller.user_id,
            day=caller.day,
            kind=kind,
            key=key,
            label=label.strip()[:MAX_LABEL_LENGTH],
        )
        try:
            async with self._factory(request)() as db:
                db.add(usage)
                try:
                    await db.commit()
                except IntegrityError:
                    # A parallel request charged the same card: free repeat.
                    await db.rollback()
                    used = await self._used(db, caller)
                    return Gated(None, False, self._status(caller, kind, used))
                used = await self._used(db, caller)
                if used > limit:
                    await db.execute(delete(SearchUsage).where(SearchUsage.id == usage_id))
                    await db.commit()
                    return self._denied(caller, kind, used - 1, "quota_exceeded")
        except (QuotaUnavailable, SQLAlchemyError) as exc:
            log.warning("quota charge failed: %s", type(exc).__name__)
            await self._refund(request, usage_id)
            return self._unavailable()
        return Gated(None, True, self._status(caller, kind, used), usage_id)

    async def gate(
        self,
        request: Request,
        *,
        kind: str,
        key: str,
        label: str,
        run: Callable[[list[str] | None], Awaitable[T]],
        chargeable: Callable[[T], bool],
        shops: list[str] | None = None,
        empty_means_all: bool = False,
        cards: int | None = None,
        exclusive: bool = False,
    ) -> Gated[T] | JSONResponse:
        """``run`` receives the caller's effective shops (``None`` = all).
        ``shops`` is the requested list; ``cards`` the distinct card count of
        a bulk search; ``empty_means_all`` mirrors endpoints where an empty
        ``shops`` list already means all shops. ``exclusive``: one running
        search per subject (bulk)."""
        reservation = await self.reserve(
            request,
            kind=kind,
            key=key,
            shops=shops,
            empty_means_all=empty_means_all,
            cards=cards,
            attempt=True,
        )
        if isinstance(reservation, JSONResponse):
            return reservation
        token = None
        if exclusive:
            token = self.acquire_run(reservation.caller)
            if token is None:
                return self.running_response(reservation)
        try:
            result = await run(reservation.effective_shops)  # exceptions propagate, nothing is charged
        finally:
            if token is not None:
                self.release_run(reservation.caller, token)
        charged = await self.charge(
            request, reservation, label=label, chargeable=chargeable(result)
        )
        if isinstance(charged, JSONResponse):
            return charged
        return Gated(result, charged.charged, charged.status)

    async def _refund(self, request: Request, usage_id: str | None) -> None:
        """Best effort: never leave a charge behind when we answer 503."""
        if usage_id is None:
            return
        try:
            async with self._factory(request)() as db:
                await db.execute(delete(SearchUsage).where(SearchUsage.id == usage_id))
                await db.commit()
        except (QuotaUnavailable, SQLAlchemyError):
            log.warning("quota refund failed")

    async def cleanup_anonymous(self, factory) -> None:
        """Drop IP-keyed rows older than yesterday (user rows are history)."""
        today = self.clock().astimezone(self.settings.tz).date()
        try:
            async with factory() as db:
                await db.execute(
                    delete(SearchUsage).where(
                        SearchUsage.subject.like("ip:%"),
                        SearchUsage.day < today - timedelta(days=1),
                    )
                )
                await db.commit()
        except SQLAlchemyError as exc:
            log.warning("anonymous usage cleanup skipped: %s", type(exc).__name__)

    # --- read endpoints --------------------------------------------------

    def compare_quota(self, gated: Gated[Any]) -> CompareQuota:
        return CompareQuota(**gated.status.model_dump(), charged=gated.charged)


def register_quota_routes(app: FastAPI, quota: QuotaService) -> None:
    router = APIRouter()
    no_store = {"Cache-Control": "no-store"}

    @router.get("/v1/quota", tags=["quota"])
    async def get_quota(request: Request) -> JSONResponse:
        if not quota.enabled:
            try:
                caller = await quota.resolve(request)
            except QuotaUnavailable as exc:
                log.warning("quota status failed: %s", type(exc).__name__)
                return JSONResponse(
                    status_code=503,
                    content={"detail": "search temporarily unavailable"},
                    headers=no_store,
                )
            body = {
                "plan": caller.plan.id,
                "authenticated": caller.authenticated,
                "email_verified": caller.email_verified,
                "limit": None,
                "used": 0,
                "remaining": None,
                "resets_at": quota._resets_at(caller.day).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "shops": None,
                "decklists": {"limit": None, "used": 0, "remaining": None, "max_cards": None},
            }
            return JSONResponse(content=body, headers=no_store)
        try:
            caller = await quota.resolve(request)
            async with quota._factory(request)() as db:
                used = await quota._used(db, caller)
        except (QuotaUnavailable, SQLAlchemyError) as exc:
            log.warning("quota status failed: %s", type(exc).__name__)
            return JSONResponse(
                status_code=503,
                content={"detail": "search temporarily unavailable"},
                headers=no_store,
            )
        limit = caller.limit("card")
        body = _json_status(quota._status(caller, "card", used))
        # Legacy shape: mirrors the unified counter (bulk and card uses share it).
        # Plans without bulk search (max_cards 0) report no bulk allowance at all.
        bulk = caller.plan.bulk_max_cards > 0
        body["decklists"] = {
            "limit": limit if bulk else 0,
            "used": used if bulk else 0,
            "remaining": max(limit - used, 0) if bulk else 0,
            "max_cards": caller.plan.bulk_max_cards,
        }
        return JSONResponse(content=body, headers=no_store)

    @router.get("/v1/account/searches", tags=["account"])
    async def account_searches(
        request: Request, limit: int = Query(default=50, ge=1, le=200)
    ) -> JSONResponse:
        session = getattr(request.state, "session", None)
        if session is None or session.user_id is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "authentication required"},
                headers=no_store,
            )
        if not quota.enabled:
            return JSONResponse(content={"searches": []}, headers=no_store)
        try:
            async with quota._factory(request)() as db:
                rows = (
                    await db.execute(
                        select(SearchUsage.label, SearchUsage.created_at, SearchUsage.kind)
                        .where(SearchUsage.user_id == session.user_id)
                        .order_by(SearchUsage.created_at.desc())
                        .limit(limit)
                    )
                ).all()
        except (QuotaUnavailable, SQLAlchemyError) as exc:
            log.warning("search history failed: %s", type(exc).__name__)
            return JSONResponse(
                status_code=503,
                content={"detail": "search temporarily unavailable"},
                headers=no_store,
            )
        searches = []
        for label, created_at, kind in rows:
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            searches.append(
                {
                    "name": label,
                    "kind": kind,
                    "searched_at": created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                }
            )
        return JSONResponse(content={"searches": searches}, headers=no_store)

    app.include_router(router)
