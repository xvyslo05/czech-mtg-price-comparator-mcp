"""/v1/lists: CRUD, auth, ownership, limits, validation, CSRF, rate bucket,
deletion with the account, export."""
from __future__ import annotations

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
        assert (await c.post(LISTS, json={"name": "a", "text": "1 Island"})).status_code == 403
        assert (await c.patch(url, json={"name": "z"})).status_code == 403
        assert (await c.delete(url)).status_code == 403
        assert (await c.get(url)).json()["name"] == "Burn"
        assert (await c.delete(url, headers={"X-CSRF-Token": token})).status_code == 204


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


async def test_lists_share_the_meta_rate_bucket(tmp_path):
    from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings

    mw = RateLimitMiddleware(None, settings=RateLimitSettings(meta_per_minute=2))
    for method in ("GET", "POST", "PATCH", "DELETE"):
        assert mw._classify(method, "/v1/lists") == ("meta", 2)
        assert mw._classify(method, "/v1/lists/abc/") == ("meta", 2)
    assert mw._classify("GET", "/v1/lists/a/b") is None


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
