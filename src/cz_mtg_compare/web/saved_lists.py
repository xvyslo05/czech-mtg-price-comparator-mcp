"""Saved lists: ``/v1/lists``. A verified user keeps named card lists (the
bulk-search text, stored as sent) and opens them again later.

Writes parse the text (up to 100 000 characters) in a worker thread and never
while a database connection is checked out. The final check and the write run
under a per-user lock (one web process, like the other in-memory limits), and
re-verify the session and the user inside the write transaction."""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from ..db.models import SavedList, User
from ..db.models import Session as SessionRow
from ..decklist import DecklistError, parse_decklist
from ..optimizer import _max_unique_cards
from .account_export import _ts
from .schemas import MAX_DECKLIST_LENGTH

MAX_SAVED_LISTS = 20
MAX_LIST_NAME_LENGTH = 80

# C0 controls and DEL, plus the bidi embedding/override/isolate controls.
_BAD_NAME_CHARS = frozenset(
    [chr(c) for c in range(0x20)] + ["\x7f"]
    + [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
)


def _clean_name(value: str) -> str:
    if any(ch in _BAD_NAME_CHARS for ch in value):
        raise ValueError("name must not contain control characters")
    return value


def _clean_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("text must not contain NUL characters")
    return value


ListName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_LIST_NAME_LENGTH),
    AfterValidator(_clean_name),
]
ListText = Annotated[
    str, Field(min_length=1, max_length=MAX_DECKLIST_LENGTH), AfterValidator(_clean_text)
]


class CreateListRequest(BaseModel):
    name: ListName
    text: ListText


class UpdateListRequest(BaseModel):
    name: ListName | None = None
    text: ListText | None = None

    @model_validator(mode="after")
    def _needs_a_field(self) -> UpdateListRequest:
        if self.name is None and self.text is None:
            raise ValueError("name or text is required")
        return self


def count_list(text: str) -> tuple[int, int]:
    """(distinct cards, total pieces) with the bulk search's merge rules
    (names equal case-insensitively are one card). Raises ``DecklistError``
    over the total-card cap; (0, 0) when no card parses."""
    entries = parse_decklist(text).entries
    return len({e.name.lower() for e in entries}), sum(e.quantity for e in entries)


def _summary(row: SavedList) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "cards": row.cards,
        "pieces": row.pieces,
        "updated_at": _ts(row.updated_at),
    }


def _full(row: SavedList) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "text": row.text,
        "cards": row.cards,
        "pieces": row.pieces,
        "created_at": _ts(row.created_at),
        "updated_at": _ts(row.updated_at),
    }


def _json(status: int, content: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


_UNAUTHENTICATED = {"detail": "authentication required"}
_UNVERIFIED = {"detail": "email not verified", "code": "email_unverified"}
_NOT_FOUND = {"detail": "not found"}
_LIMIT = {"detail": "list_limit"}


async def _count(text: str) -> tuple[int, int] | JSONResponse:
    """Counts of ``text`` (parsed in a worker thread), or the 422 to answer."""
    try:
        cards, pieces = await asyncio.to_thread(count_list, text)
    except DecklistError:
        return _json(422, {"detail": "too_many_cards"})
    if cards == 0:
        return _json(422, {"detail": "no_cards"})
    if cards > _max_unique_cards():  # the bulk search refuses such a list
        return _json(422, {"detail": "too_many_unique_cards"})
    return cards, pieces


def register_saved_list_routes(
    app: FastAPI, *, clock: Callable[[], datetime] | None = None
) -> None:
    now_fn = clock or (lambda: datetime.now(UTC))
    # One lock per user with a write in flight; entries vanish with their last
    # holder. Valid because production runs exactly one web process.
    locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def user_lock(user_id: str) -> asyncio.Lock:
        lock = locks.get(user_id)
        if lock is None:
            lock = locks[user_id] = asyncio.Lock()
        return lock

    async def verified_user(
        request: Request, db: AsyncSession, *, fresh: bool = False
    ) -> User | JSONResponse:
        """The caller. ``fresh`` re-reads the session row (it may have been
        deleted, e.g. by a Google take-over, since the middleware loaded it)."""
        session = getattr(request.state, "session", None)
        if session is None or session.user_id is None:
            return _json(401, _UNAUTHENTICATED)
        if fresh:
            row = await db.get(SessionRow, session.id)
            if row is None or row.user_id != session.user_id:
                return _json(401, _UNAUTHENTICATED)
        user = await db.get(User, session.user_id)
        if user is None:
            return _json(401, _UNAUTHENTICATED)
        if not user.email_verified:
            return _json(403, _UNVERIFIED)
        return user

    async def owned(db: AsyncSession, user_id: str, list_id: str) -> SavedList | None:
        row = await db.get(SavedList, list_id)
        return row if row is not None and row.user_id == user_id else None

    async def count_for(db: AsyncSession, user_id: str) -> int:
        return (
            await db.execute(
                select(func.count()).select_from(SavedList).where(SavedList.user_id == user_id)
            )
        ).scalar_one()

    @app.get("/v1/lists", tags=["lists"])
    async def list_saved(request: Request) -> JSONResponse:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            rows = (
                await db.execute(
                    select(SavedList)
                    .where(SavedList.user_id == user.id)
                    .order_by(SavedList.updated_at.desc(), SavedList.created_at.desc())
                )
            ).scalars().all()
            return _json(
                200, {"lists": [_summary(r) for r in rows], "max_lists": MAX_SAVED_LISTS}
            )

    @app.post("/v1/lists", status_code=201, tags=["lists"])
    async def create_saved(payload: CreateListRequest, request: Request) -> JSONResponse:
        # 1. Short session: who is asking, and the cheap early 409.
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            user_id = user.id
            if await count_for(db, user_id) >= MAX_SAVED_LISTS:
                return _json(409, _LIMIT)
        # 2. Parse with no connection held.
        counts = await _count(payload.text)
        if isinstance(counts, JSONResponse):
            return counts
        # 3. Locked write: re-verify, re-count, insert, commit.
        async with user_lock(user_id), request.app.state.session_factory() as db:
            user = await verified_user(request, db, fresh=True)
            if isinstance(user, JSONResponse):
                return user
            if await count_for(db, user_id) >= MAX_SAVED_LISTS:
                return _json(409, _LIMIT)
            now = now_fn()
            row = SavedList(
                user_id=user_id,
                name=payload.name,
                text=payload.text,
                cards=counts[0],
                pieces=counts[1],
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            await db.commit()
            return _json(201, _full(row))

    @app.get("/v1/lists/{list_id}", tags=["lists"])
    async def get_saved(list_id: str, request: Request) -> JSONResponse:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            row = await owned(db, user.id, list_id)
            return _json(404, _NOT_FOUND) if row is None else _json(200, _full(row))

    @app.patch("/v1/lists/{list_id}", tags=["lists"])
    async def update_saved(
        list_id: str, payload: UpdateListRequest, request: Request
    ) -> JSONResponse:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            user_id = user.id
            if await owned(db, user_id, list_id) is None:
                return _json(404, _NOT_FOUND)
        counts = None
        if payload.text is not None:
            counts = await _count(payload.text)
            if isinstance(counts, JSONResponse):
                return counts
        async with user_lock(user_id), request.app.state.session_factory() as db:
            user = await verified_user(request, db, fresh=True)
            if isinstance(user, JSONResponse):
                return user
            row = await owned(db, user_id, list_id)  # may be gone since step 1
            if row is None:
                return _json(404, _NOT_FOUND)
            if counts is not None:
                row.text = payload.text
                row.cards, row.pieces = counts
            if payload.name is not None:
                row.name = payload.name
            row.updated_at = now_fn()
            try:
                await db.commit()
            except StaleDataError:  # deleted between the read and the commit
                await db.rollback()
                return _json(404, _NOT_FOUND)
            return _json(200, _full(row))

    @app.delete("/v1/lists/{list_id}", status_code=204, tags=["lists"])
    async def delete_saved(list_id: str, request: Request) -> Response:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            row = await owned(db, user.id, list_id)
            if row is None:
                return _json(404, _NOT_FOUND)
            await db.delete(row)
            try:
                await db.commit()
            except StaleDataError:  # a concurrent delete won
                await db.rollback()
                return _json(404, _NOT_FOUND)
            return Response(status_code=204)
