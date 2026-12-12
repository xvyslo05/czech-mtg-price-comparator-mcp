"""/v1/lists: CRUD, auth, ownership, limits, validation, CSRF, rate bucket,
deletion with the account, export."""
from __future__ import annotations

import asyncio

import sqlalchemy

from cz_mtg_compare.db.models import SavedList, User
from cz_mtg_compare.web.schemas import MAX_DECKLIST_LENGTH

from ._web_env import Env

LISTS = "/v1/lists"
TEXT = "4 Lightning Bolt\n2 Sol Ring\n1 lightning bolt\ngarbage ((\n"


async def _create(c, name="Burn", text=TEXT):
    r = await c.post(LISTS, json={"name": name, "text": text})
    assert r.status_code == 201, r.text
    return r.json()


async def test_crud_happy_path(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        assert (await c.get(LISTS)).json() == {"lists": [], "max_lists": 20}

        made = await _create(c, name="  Burn  ")
        assert set(made) == {"id", "name", "text", "cards", "pieces", "created_at", "updated_at"}
        assert made["name"] == "Burn"
        assert made["text"] == TEXT  # stored exactly as sent
        assert made["created_at"] == made["updated_at"] == "2026-12-01T10:00:00Z"
        assert len(made["id"]) == 36

        r = await c.get(f"{LISTS}/{made['id']}")
        assert r.status_code == 200 and r.json() == made
        assert (await c.get(LISTS)).json() == {
            "lists": [{"id": made["id"], "name": "Burn", "cards": 2, "pieces": 7,
                       "updated_at": "2026-12-01T10:00:00Z"}],
            "max_lists": 20,
        }

        env.clock.advance(minutes=5)
        r = await c.patch(f"{LISTS}/{made['id']}", json={"name": "Red"})
        assert r.status_code == 200
        assert r.json()["name"] == "Red" and r.json()["text"] == TEXT
        assert r.json()["created_at"] == "2026-12-01T10:00:00Z"
        assert r.json()["updated_at"] == "2026-12-01T10:05:00Z"

        r = await c.patch(f"{LISTS}/{made['id']}", json={"text": "3 Island"})
        assert (r.json()["cards"], r.json()["pieces"], r.json()["text"]) == (1, 3, "3 Island")

        assert (await c.delete(f"{LISTS}/{made['id']}")).status_code == 204
        assert (await c.get(f"{LISTS}/{made['id']}")).status_code == 404
        assert (await c.get(LISTS)).json()["lists"] == []


async def test_counts_use_parser_merge_rules(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        made = await _create(c, text="2 Sol Ring\nSideboard\n3 sol ring\n1 Island\ngarbage ((")
        assert (made["cards"], made["pieces"]) == (2, 6)


async def test_reads_do_not_parse(tmp_path, monkeypatch):
    from cz_mtg_compare.web import saved_lists

    async with Env(tmp_path) as env:
        c, _ = await env.user()
        made = await _create(c)

        def boom(*_a, **_k):
            raise AssertionError("parsed on read")

        monkeypatch.setattr(saved_lists, "count_list", boom)
        monkeypatch.setattr(saved_lists, "parse_decklist", boom)
        assert (await c.get(f"{LISTS}/{made['id']}")).json() == made
        row = (await c.get(LISTS)).json()["lists"][0]
        assert (row["cards"], row["pieces"]) == (made["cards"], made["pieces"])
        # A rename does not re-parse either.
        assert (await c.patch(f"{LISTS}/{made['id']}", json={"name": "z"})).status_code == 200


async def test_requires_signed_in_session(tmp_path):
    async with Env(tmp_path) as env:
        anon = env.client()
        for call in (anon.get(LISTS), anon.get(f"{LISTS}/x")):
            r = await call
            assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        token = (await anon.get("/v1/auth/csrf")).json()["csrf_token"]
        r = await anon.post(LISTS, json={"name": "a", "text": "1 Island"},
                            headers={"X-CSRF-Token": token})
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}


async def test_unverified_user_is_403(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user("new@example.com", verified=False)
        expected = {"detail": "email not verified", "code": "email_unverified"}
        for r in (
            await c.get(LISTS),
            await c.post(LISTS, json={"name": "a", "text": "1 Island"}),
            await c.get(f"{LISTS}/x"),
            await c.patch(f"{LISTS}/x", json={"name": "b"}),
            await c.delete(f"{LISTS}/x"),
        ):
            assert r.status_code == 403 and r.json() == expected


async def test_other_users_list_is_404_for_every_method(tmp_path):
    async with Env(tmp_path) as env:
        owner, _ = await env.user("owner@example.com")
        other, _ = await env.user("other@example.com", ip="203.0.113.9")
        made = await _create(owner)
        url = f"{LISTS}/{made['id']}"
        gone = {"detail": "not found"}
        for r in (await other.get(url), await other.patch(url, json={"name": "x"}),
                  await other.delete(url), await other.get(f"{LISTS}/missing")):
            assert r.status_code == 404 and r.json() == gone
        assert (await other.get(LISTS)).json()["lists"] == []
        assert (await owner.get(url)).json()["name"] == "Burn"


async def test_limit_of_20_lists_is_per_user(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        for n in range(20):
            await _create(c, name=f"l{n}")
        r = await c.post(LISTS, json={"name": "21", "text": "1 Island"})
        assert r.status_code == 409 and r.json() == {"detail": "list_limit"}
        other, _ = await env.user("other@example.com", ip="203.0.113.9")
        await _create(other)


async def test_validation_errors(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        ok = "1 Island"
        for body in (
            {"name": "", "text": ok},
            {"name": "   ", "text": ok},
            {"name": "x" * 81, "text": ok},
            {"name": "a", "text": ""},
            {"name": "a", "text": "x" * (MAX_DECKLIST_LENGTH + 1)},
            {"name": "a"},
            {"text": ok},
        ):
            r = await c.post(LISTS, json=body)
            assert r.status_code == 422, body
        assert (await _create(c, name="x" * 80))["name"] == "x" * 80
        for text in ("just ((( junk", "// only a comment\n\n", " \n "):
            r = await c.post(LISTS, json={"name": "a", "text": text})
            assert r.status_code == 422 and r.json() == {"detail": "no_cards"}, text
        assert len((await c.get(LISTS)).json()["lists"]) == 1


async def test_patch_validation(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        url = f"{LISTS}/{(await _create(c))['id']}"
        for body in ({}, {"name": ""}, {"name": "x" * 81}, {"text": ""},
                     {"text": "x" * (MAX_DECKLIST_LENGTH + 1)}):
            assert (await c.patch(url, json=body)).status_code == 422, body
        r = await c.patch(url, json={"text": "(((("})
        assert r.status_code == 422 and r.json() == {"detail": "no_cards"}
        assert (await c.get(url)).json()["text"] == TEXT


async def test_writes_need_csrf(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        made = await _create(c)
        url = f"{LISTS}/{made['id']}"
        token = c.headers.pop("X-CSRF-Token")
        for call in (
            lambda h: c.post(LISTS, json={"name": "a", "text": "1 Island"}, headers=h),
            lambda h: c.patch(url, json={"name": "z"}, headers=h),
            lambda h: c.delete(url, headers=h),
        ):
            r = await call({})
            assert r.status_code == 403 and r.json() == {"detail": "csrf token missing"}
            r = await call({"X-CSRF-Token": "not-the-token"})
            assert r.status_code == 403 and r.json() == {"detail": "csrf token mismatch"}
        assert (await c.get(url)).json()["name"] == "Burn"
        assert (await c.delete(url, headers={"X-CSRF-Token": token})).status_code == 204


async def test_responses_are_no_store(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        made = await _create(c)
        url = f"{LISTS}/{made['id']}"
        responses = [
            await c.get(LISTS), await c.get(url), await c.get(f"{LISTS}/missing"),
            await c.post(LISTS, json={"name": "b", "text": "1 Island"}),
            await c.patch(url, json={"name": "z"}), await c.delete(url),
            await env.client("198.51.100.1").get(LISTS),
        ]
        assert len(responses) == 7
        for r in responses:
            assert r.headers["cache-control"] == "no-store", r.status_code


async def test_total_card_cap_and_unique_card_cap(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        r = await c.post(LISTS, json={"name": "a", "text": "1001 Island"})
        assert r.status_code == 422 and r.json() == {"detail": "too_many_cards"}
        many = "\n".join(f"1 Card {i}" for i in range(101))
        r = await c.post(LISTS, json={"name": "a", "text": many})
        assert r.status_code == 422 and r.json() == {"detail": "too_many_unique_cards"}
        ok = "\n".join(f"1 Card {i}" for i in range(100))
        made = await _create(c, text=ok)
        assert made["cards"] == 100
        r = await c.patch(f"{LISTS}/{made['id']}", json={"text": many})
        assert r.status_code == 422 and r.json() == {"detail": "too_many_unique_cards"}
        r = await c.patch(f"{LISTS}/{made['id']}", json={"text": "1001 Island"})
        assert r.json() == {"detail": "too_many_cards"}


async def test_control_characters_are_rejected(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        for name in ("a\x00b", "a\nb", "a\tb", "a\x1bb", "a\x7fb", "a\u202eb", "a\u202ab",
                     "a\u2066b", "a\u2069b"):
            r = await c.post(LISTS, json={"name": name, "text": "1 Island"})
            assert r.status_code == 422, repr(name)
            assert isinstance(r.json()["detail"], list)
        r = await c.post(LISTS, json={"name": "ok", "text": "1 Island\x00"})
        assert r.status_code == 422
        made = await _create(c, name="Zeit \u00e4\u00f6 \u65e5\u672c", text="1 Island\n\t2 Sol Ring\r\n")
        r = await c.patch(f"{LISTS}/{made['id']}", json={"name": "x\u202ey"})
        assert r.status_code == 422
        r = await c.patch(f"{LISTS}/{made['id']}", json={"text": "1 Island\x00"})
        assert r.status_code == 422


async def test_timestamps_match_the_export(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        env.clock.now = env.clock.now.replace(microsecond=123456)
        made = await _create(c)
        assert made["created_at"] == "2026-12-01T10:00:00.123456Z"
        export = (await c.get("/v1/auth/account/export")).json()["saved_lists"][0]
        assert export["created_at"] == made["created_at"]
        assert export["updated_at"] == made["updated_at"]
        assert (await c.get(LISTS)).json()["lists"][0]["updated_at"] == made["updated_at"]


async def test_ordered_by_most_recently_updated(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        a = await _create(c, name="a")
        env.clock.advance(minutes=1)
        b = await _create(c, name="b")
        env.clock.advance(minutes=1)
        cc = await _create(c, name="c")
        assert [x["name"] for x in (await c.get(LISTS)).json()["lists"]] == ["c", "b", "a"]
        env.clock.advance(minutes=1)
        await c.patch(f"{LISTS}/{a['id']}", json={"name": "a2"})
        assert [x["id"] for x in (await c.get(LISTS)).json()["lists"]] == [a["id"], cc["id"], b["id"]]


async def test_list_writes_have_their_own_bucket():
    from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings

    mw = RateLimitMiddleware(None, settings=RateLimitSettings(meta_per_minute=2, lists_per_minute=3))
    for method in ("POST", "PATCH"):
        assert mw._classify(method, "/v1/lists") == ("lists", 3)
        assert mw._classify(method, "/v1/lists/abc/") == ("lists", 3)
    for method in ("GET", "DELETE"):
        assert mw._classify(method, "/v1/lists") == ("meta", 2)
        assert mw._classify(method, "/v1/lists/abc") == ("meta", 2)
    assert mw._classify("GET", "/v1/lists/a/b") is None


async def test_list_write_bucket_limits_posts_and_patches_through_the_middleware():
    import httpx
    from starlette.responses import PlainTextResponse

    from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings

    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    mw = RateLimitMiddleware(app, settings=RateLimitSettings(meta_per_minute=50, lists_per_minute=2),
                             clock=lambda: 100.0)
    transport = httpx.ASGITransport(app=mw, client=("203.0.113.5", 4000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.post("/v1/lists")).status_code == 200
        assert (await c.patch("/v1/lists/abc")).status_code == 200
        for r in (await c.post("/v1/lists"), await c.patch("/v1/lists/abc")):
            assert r.status_code == 429 and r.headers["retry-after"] == "60"
        assert (await c.get("/v1/lists")).status_code == 200
        assert (await c.delete("/v1/lists/abc")).status_code == 200


def test_lists_bucket_setting(monkeypatch):
    import pytest

    from cz_mtg_compare.web.rate_limit import RateLimitSettings

    monkeypatch.delenv("CZ_MTG_RATE_LISTS_PER_MINUTE", raising=False)
    assert RateLimitSettings.from_env().lists_per_minute == 10
    monkeypatch.setenv("CZ_MTG_RATE_LISTS_PER_MINUTE", "4")
    assert RateLimitSettings.from_env().lists_per_minute == 4
    monkeypatch.setenv("CZ_MTG_RATE_LISTS_PER_MINUTE", "0")
    with pytest.raises(ValueError, match="CZ_MTG_RATE_LISTS_PER_MINUTE"):
        RateLimitSettings.from_env()


async def test_concurrent_creates_cannot_exceed_the_cap(tmp_path, monkeypatch):
    from cz_mtg_compare.web import saved_lists

    real = saved_lists._count
    # An asyncio barrier around the (threaded) parse step, not a thread barrier:
    # the default executor has only min(32, cpus + 4) threads, so ten parties
    # would never meet on a two-core CI runner.
    barrier = asyncio.Barrier(10)
    armed = {"on": False}

    async def synced(text):
        out = await real(text)
        if armed["on"]:
            # all ten pass the early count before any insert
            await asyncio.wait_for(barrier.wait(), 10)
        return out

    monkeypatch.setattr(saved_lists, "_count", synced)
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        for n in range(19):
            await _create(c, name=f"l{n}")
        armed["on"] = True
        rs = await asyncio.gather(*[
            c.post(LISTS, json={"name": f"r{n}", "text": "1 Island"}) for n in range(10)])
        assert sorted(r.status_code for r in rs) == [201] + [409] * 9
        assert len(env.rows(SavedList.__table__, user_id=uid)) == 20


async def test_no_connection_is_held_while_parsing(tmp_path, monkeypatch):
    from cz_mtg_compare.web import saved_lists

    real = saved_lists.count_list
    seen = []

    def spy(text):
        seen.append(env.app.state.session_factory.kw["bind"].sync_engine.pool.checkedout())
        return real(text)

    monkeypatch.setattr(saved_lists, "count_list", spy)
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        made = await _create(c)
        await c.patch(f"{LISTS}/{made['id']}", json={"text": "2 Island"})
        assert seen == [0, 0]


async def test_cap_is_checked_before_parsing(tmp_path, monkeypatch):
    from cz_mtg_compare.web import saved_lists

    async with Env(tmp_path) as env:
        c, _ = await env.user()
        for n in range(20):
            await _create(c, name=f"l{n}")

        def boom(_text):
            raise AssertionError("parsed although the cap is reached")

        monkeypatch.setattr(saved_lists, "count_list", boom)
        r = await c.post(LISTS, json={"name": "x", "text": "1 Island"})
        assert r.status_code == 409


def _gate(monkeypatch):
    """Make the next ``count_list`` call wait until released."""
    import threading

    from cz_mtg_compare.web import saved_lists

    real = saved_lists.count_list
    entered, release = threading.Event(), threading.Event()

    def slow(text):
        entered.set()
        release.wait(10)
        return real(text)

    monkeypatch.setattr(saved_lists, "count_list", slow)
    return entered, release


async def _wait(event):
    while not event.is_set():
        await asyncio.sleep(0.01)


async def test_session_deleted_during_a_slow_post_plants_nothing(tmp_path, monkeypatch):
    """The Google take-over deletes the squatter's sessions and verifies the
    account; a POST that was already parsing must not write into it."""
    from cz_mtg_compare.db.models import Session

    async with Env(tmp_path) as env:
        c, uid = await env.user("victim@example.com", verified=True)
        entered, release = _gate(monkeypatch)
        task = asyncio.create_task(c.post(LISTS, json={"name": "Planted", "text": "1 Island"}))
        await _wait(entered)
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.delete(Session.__table__).where(Session.__table__.c.user_id == uid))
        release.set()
        r = await task
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        assert env.rows(SavedList.__table__, user_id=uid) == []


async def test_user_unverified_during_a_slow_post_is_refused(tmp_path, monkeypatch):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        entered, release = _gate(monkeypatch)
        task = asyncio.create_task(c.post(LISTS, json={"name": "x", "text": "1 Island"}))
        await _wait(entered)
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(User.__table__).where(User.__table__.c.id == uid)
                         .values(email_verified=False))
        release.set()
        assert (await task).status_code == 403
        assert env.rows(SavedList.__table__, user_id=uid) == []


async def test_post_racing_account_deletion_leaves_no_orphan(tmp_path, monkeypatch):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        entered, release = _gate(monkeypatch)
        task = asyncio.create_task(c.post(LISTS, json={"name": "x", "text": "1 Island"}))
        await _wait(entered)
        r = await c.post("/v1/auth/account/delete", json={"password": "longpassword"})
        assert r.status_code == 204
        release.set()
        assert (await task).status_code == 401
        assert env.rows(SavedList.__table__, user_id=uid) == []
        assert env.rows(User.__table__, id=uid) == []


async def test_patch_racing_delete_is_404(tmp_path, monkeypatch):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        made = await _create(c)
        entered, release = _gate(monkeypatch)
        task = asyncio.create_task(c.patch(f"{LISTS}/{made['id']}", json={"text": "2 Island"}))
        await _wait(entered)
        assert (await c.delete(f"{LISTS}/{made['id']}")).status_code == 204
        release.set()
        r = await task
        assert r.status_code == 404 and r.json() == {"detail": "not found"}
        assert env.rows(SavedList.__table__, user_id=uid) == []


async def test_deleted_with_the_account_and_exported(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        other, other_uid = await env.user("other@example.com", ip="203.0.113.9")
        await _create(c, name="Mine", text="1 Island")
        await _create(other, name="Theirs")

        data = (await c.get("/v1/auth/account/export")).json()
        assert [(x["name"], x["text"]) for x in data["saved_lists"]] == [("Mine", "1 Island")]
        assert set(data["saved_lists"][0]) == {"name", "text", "created_at", "updated_at"}
        assert "Theirs" not in str(data)

        r = await c.post("/v1/auth/account/delete", json={"password": "longpassword"})
        assert r.status_code == 204, r.text
        rows = env.rows(SavedList.__table__)
        assert [row.user_id for row in rows] == [other_uid]
        with env.engine.connect() as conn:
            assert conn.execute(sqlalchemy.select(User.__table__.c.id)
                                .where(User.__table__.c.id == uid)).first() is None
