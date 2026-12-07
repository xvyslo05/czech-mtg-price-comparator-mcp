"""``POST /v1/feedback``: store feedback in the app DB, optionally mirror it
as a GitHub issue in a background task. The DB row is the source of truth;
a GitHub failure never fails the request."""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from pydantic import BaseModel, EmailStr, Field, field_validator
from starlette.background import BackgroundTask

from ..db.models import Feedback
from ..http_client import get_client
from .client_ip import client_ip
from .quota import DailyCounter, canonical_ip, positive_int_env

log = logging.getLogger(__name__)

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_API = "https://api.github.com"
TITLE_MESSAGE_CHARS = 60
# Daily caps (UTC day, all senders together) against unauthenticated spam.
MAX_FEEDBACK_PER_DAY = 200
MAX_ISSUES_PER_DAY = 20


@dataclass(frozen=True)
class FeedbackSettings:
    github_token: str | None = None
    github_repo: str | None = None
    per_sender_per_day: int = 5

    def __post_init__(self) -> None:
        if self.github_repo is not None and not REPO_PATTERN.fullmatch(self.github_repo):
            raise ValueError("CZ_MTG_FEEDBACK_GITHUB_REPO must look like owner/repo")

    @property
    def mirror_enabled(self) -> bool:
        return bool(self.github_token and self.github_repo)

    @classmethod
    def from_env(cls) -> FeedbackSettings:
        token = (os.environ.get("CZ_MTG_FEEDBACK_GITHUB_TOKEN") or "").strip() or None
        repo = (os.environ.get("CZ_MTG_FEEDBACK_GITHUB_REPO") or "").strip() or None
        return cls(
            github_token=token,
            github_repo=repo,
            per_sender_per_day=positive_int_env("CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY", 5),
        )


class FeedbackRequest(BaseModel):
    category: Literal["bug", "idea", "shop", "other"]
    message: str
    email: EmailStr | None = Field(default=None, max_length=254)
    page: str | None = Field(default=None, max_length=300)
    website: str | None = Field(default=None, max_length=1000)

    @field_validator("message")
    @classmethod
    def _message_length(cls, value: str) -> str:
        value = value.strip()
        if not 10 <= len(value) <= 4000:
            raise ValueError("message must be 10 to 4000 characters")
        return value

    @field_validator("email", "page", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


def _fence_for(text: str, minimum: int) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(minimum, longest + 1)


def build_issue(
    *, category: str, message: str, page: str | None, logged_in: bool, feedback_id: str
) -> dict:
    title_text = " ".join(message.split())[:TITLE_MESSAGE_CHARS]
    fence = _fence_for(message, 3)
    parts = [f"{fence}\n{message}\n{fence}", ""]
    if page:
        page_line = " ".join(page.split())
        tick = _fence_for(page_line, 1)
        pad = " " if page_line.startswith("`") or page_line.endswith("`") else ""
        parts.append(f"Page: {tick}{pad}{page_line}{pad}{tick}")
    parts.append(f"Logged in: {'yes' if logged_in else 'no'}")
    parts.append(f"Feedback id: {feedback_id}")
    return {
        "title": f"[{category}] {title_text}",
        "body": "\n".join(parts),
        "labels": ["feedback"],
    }


async def _mirror_to_github(
    settings: FeedbackSettings, app: FastAPI, issue: dict, feedback_id: str
) -> None:
    try:
        client = await get_client()
        response = await client.post(
            f"{GITHUB_API}/repos/{settings.github_repo}/issues",
            json=issue,
            headers={
                "Authorization": f"Bearer {settings.github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response.raise_for_status()
        url = response.json()["html_url"]
        async with app.state.session_factory() as db:
            row = await db.get(Feedback, feedback_id)
            if row is not None:
                row.github_issue_url = str(url)[:300]
                await db.commit()
    except Exception as exc:  # noqa: BLE001 - mirror is best effort
        log.warning("feedback github mirror failed: %s", type(exc).__name__)


def register_feedback_routes(
    app: FastAPI,
    settings: FeedbackSettings | None = None,
    clock: Callable[[], datetime] | None = None,
    sender_subject: Callable[[Request], str] | None = None,
) -> None:
    cfg = settings or FeedbackSettings.from_env()
    now_fn = clock or (lambda: datetime.now(timezone.utc))
    # Per sender (user id, else the address subject); in memory, reset on restart.
    sender_counter = DailyCounter()
    ip_subject = sender_subject or (lambda r: f"ip:{canonical_ip(client_ip(r))}")

    @app.post("/v1/feedback", status_code=201, tags=["feedback"])
    async def submit_feedback(body: FeedbackRequest, request: Request) -> JSONResponse:
        if body.website and body.website.strip():
            return JSONResponse({"ok": True}, status_code=201)
        session = getattr(request.state, "session", None)
        user_id = session.user_id if session is not None else None
        now = now_fn()
        day_start = datetime.combine(now.astimezone(timezone.utc).date(), time.min, timezone.utc)
        sender = f"user:{user_id}" if user_id is not None else ip_subject(request)
        if not sender_counter.hit(sender, day_start.date(), cfg.per_sender_per_day):
            retry = max(1, math.ceil((day_start + timedelta(days=1) - now).total_seconds()))
            return JSONResponse(
                {"detail": "too many feedback messages today"},
                status_code=429,
                headers={"Retry-After": str(retry)},
            )
        async with request.app.state.session_factory() as db:
            today = (
                await db.execute(
                    select(func.count()).select_from(Feedback).where(Feedback.created_at >= day_start)
                )
            ).scalar_one()
        if today >= MAX_FEEDBACK_PER_DAY:
            return JSONResponse({"detail": "feedback temporarily unavailable"}, status_code=429)
        row = Feedback(
            created_at=now,
            user_id=user_id,
            email=str(body.email) if body.email else None,
            category=body.category,
            message=body.message,
            page=body.page,
        )
        async with request.app.state.session_factory() as db:
            db.add(row)
            await db.commit()
            feedback_id = row.id
        task = None
        if cfg.mirror_enabled and today < MAX_ISSUES_PER_DAY:
            issue = build_issue(
                category=body.category,
                message=body.message,
                page=body.page,
                logged_in=user_id is not None,
                feedback_id=feedback_id,
            )
            task = BackgroundTask(_mirror_to_github, cfg, request.app, issue, feedback_id)
        return JSONResponse({"ok": True}, status_code=201, background=task)
