"""Saved lists: ``/v1/lists``. A verified user keeps named card lists (the
bulk-search text, stored as sent) and opens them again later."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import SavedList, User
from ..decklist import DecklistError, parse_decklist
from .schemas import MAX_DECKLIST_LENGTH

MAX_SAVED_LISTS = 20
MAX_LIST_NAME_LENGTH = 80

ListName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_LIST_NAME_LENGTH)
]
ListText = Annotated[str, Field(min_length=1, max_length=MAX_DECKLIST_LENGTH)]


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


def _iso(value: datetime) -> str:
    if value.tzinfo is None:  # SQLite drops the offset; stored values are UTC
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        "updated_at": _iso(row.updated_at),
    }


def _full(row: SavedList) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "text": row.text,
        "cards": row.cards,
        "pieces": row.pieces,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _json(status: int, content: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status, content=content)


_UNAUTHENTICATED = {"detail": "authentication required"}
_UNVERIFIED = {"detail": "email not verified", "code": "email_unverified"}
_NOT_FOUND = {"detail": "not found"}


async def _count(text: str) -> tuple[int, int] | JSONResponse:
    """Counts of ``text`` (parsed in a worker thread: it can be 100 000
    characters), or the 422 to answer."""
    try:
        cards, pieces = await asyncio.to_thread(count_list, text)
    except DecklistError:
        return _json(422, {"detail": "too_many_cards"})
    if cards == 0:
        return _json(422, {"detail": "no_cards"})
    return cards, pieces


def register_saved_list_routes(
    app: FastAPI, *, clock: Callable[[], datetime] | None = None
) -> None:
    now_fn = clock or (lambda: datetime.now(UTC))

    async def verified_user(request: Request, db: AsyncSession) -> User | JSONResponse:
        session = getattr(request.state, "session", None)
        user = await db.get(User, session.user_id) if session and session.user_id else None
        if user is None:
            return _json(401, _UNAUTHENTICATED)
        if not user.email_verified:
            return _json(403, _UNVERIFIED)
        return user

    async def owned(db: AsyncSession, user: User, list_id: str) -> SavedList | None:
        row = await db.get(SavedList, list_id)
        return row if row is not None and row.user_id == user.id else None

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
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            counts = await _count(payload.text)
            if isinstance(counts, JSONResponse):
                return counts
            count = (
                await db.execute(
                    select(func.count()).select_from(SavedList).where(SavedList.user_id == user.id)
                )
            ).scalar_one()
            if count >= MAX_SAVED_LISTS:
                return _json(409, {"detail": "list_limit"})
            now = now_fn()
            row = SavedList(
                user_id=user.id,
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
            row = await owned(db, user, list_id)
            return _json(404, _NOT_FOUND) if row is None else _json(200, _full(row))

    @app.patch("/v1/lists/{list_id}", tags=["lists"])
    async def update_saved(
        list_id: str, payload: UpdateListRequest, request: Request
    ) -> JSONResponse:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            row = await owned(db, user, list_id)
            if row is None:
                return _json(404, _NOT_FOUND)
            if payload.text is not None:
                counts = await _count(payload.text)
                if isinstance(counts, JSONResponse):
                    return counts
                row.text = payload.text
                row.cards, row.pieces = counts
            if payload.name is not None:
                row.name = payload.name
            row.updated_at = now_fn()
            await db.commit()
            return _json(200, _full(row))

    @app.delete("/v1/lists/{list_id}", status_code=204, tags=["lists"])
    async def delete_saved(list_id: str, request: Request) -> Response:
        async with request.app.state.session_factory() as db:
            user = await verified_user(request, db)
            if isinstance(user, JSONResponse):
                return user
            row = await owned(db, user, list_id)
            if row is None:
                return _json(404, _NOT_FOUND)
            await db.delete(row)
            await db.commit()
            return Response(status_code=204)
