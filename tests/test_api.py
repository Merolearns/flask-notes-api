"""API tests — run with `pytest` from the project root."""

import os
import tempfile

import pytest

import db
from db import init_db
from app import app
from notes import list_tags


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    init_db(path)
    # point the data layer at the temp db by monkeypatching get_db's default
    import db as db_module
    import notes as notes_module

    orig_get_db = db_module.get_db
    db_module.get_db = lambda p=path: orig_get_db(p)
    notes_module.get_db = db_module.get_db
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    db_module.get_db = orig_get_db
    notes_module.get_db = orig_get_db
    os.unlink(path)


def create(client, title="Test note", body="hello", tags=None):
    payload = {"title": title, "body": body}
    if tags is not None:
        payload["tags"] = tags
    return client.post("/notes", json=payload)


def test_create_and_get_note(client):
    r = create(client, "Shopping", "milk and eggs", ["personal"])
    assert r.status_code == 201
    note = r.get_json()
    assert note["title"] == "Shopping"
    assert note["tags"] == ["personal"]
    assert "created_at" in note and "updated_at" in note

    r = client.get(f"/notes/{note['id']}")
    assert r.status_code == 200
    assert r.get_json()["body"] == "milk and eggs"


def test_update_note(client):
    note = create(client, "Old title").get_json()
    r = client.put(f"/notes/{note['id']}", json={"title": "New title", "tags": ["work"]})
    assert r.status_code == 200
    updated = r.get_json()
    assert updated["title"] == "New title"
    assert updated["tags"] == ["work"]

    # partial update leaves other fields alone
    r = client.put(f"/notes/{note['id']}", json={"body": "just the body"})
    assert r.get_json()["title"] == "New title"
    assert r.get_json()["body"] == "just the body"


def test_delete_note(client):
    note = create(client).get_json()
    r = client.delete(f"/notes/{note['id']}")
    assert r.status_code == 204
    assert client.get(f"/notes/{note['id']}").status_code == 404


def test_get_missing_note_404(client):
    r = client.get("/notes/99999")
    assert r.status_code == 404
    assert "error" in r.get_json()


def test_delete_missing_note_404(client):
    assert client.delete("/notes/99999").status_code == 404


def test_validation_errors(client):
    # missing title
    assert create(client, title="").status_code == 400
    r = client.post("/notes", json={"body": "no title"})
    assert r.status_code == 400
    assert r.get_json()["error"] == "title is required"

    # tags must be a list
    r = client.post("/notes", json={"title": "x", "tags": "notalist"})
    assert r.status_code == 400

    # title too long
    r = client.post("/notes", json={"title": "a" * 201})
    assert r.status_code == 400

    # non-string title is a 400, not a 500
    r = client.post("/notes", json={"title": 123})
    assert r.status_code == 400
    assert r.get_json()["error"] == "title must be a string"

    # non-string body is a 400, not a 500 (sqlite can't bind a dict/list)
    r = client.post("/notes", json={"title": "x", "body": 123})
    assert r.status_code == 400
    assert r.get_json()["error"] == "body must be a string"
    r = client.post("/notes", json={"title": "x", "body": {"a": 1}})
    assert r.status_code == 400
    assert r.get_json()["error"] == "body must be a string"

    # a non-object JSON body is a 400, not a 500 — a list has no .get,
    # so validation used to blow up with an AttributeError
    r = client.post("/notes", json=["title", "x"])
    assert r.status_code == 400
    assert r.get_json()["error"] == "request body must be a JSON object"
    r = client.post("/notes", json="just a string")
    assert r.status_code == 400
    assert r.get_json()["error"] == "request body must be a JSON object"
    r = client.put("/notes/1", json=["title", "x"])
    assert r.status_code == 400
    assert r.get_json()["error"] == "request body must be a JSON object"


def test_tag_length_checked_after_normalization(client):
    # tags are stored stripped/lowercased, so the 40-char limit applies
    # to that form: "İ" lowercases to two characters, so 40 of them
    # used to pass the check and store an 80-char tag, while a padded
    # 40-char tag was rejected for padding that gets stripped anyway
    r = client.post("/notes", json={"title": "x", "tags": ["İ" * 40]})
    assert r.status_code == 400
    r = client.post("/notes", json={"title": "x", "tags": ["  " + "a" * 40 + "  "]})
    assert r.status_code == 201
    assert r.get_json()["tags"] == ["a" * 40]


def test_title_length_checked_after_stripping(client):
    # titles are stored stripped, so padding shouldn't count toward
    # the 200-char limit — a padded title at the limit used to 400
    r = client.post("/notes", json={"title": "  " + "a" * 200 + "  "})
    assert r.status_code == 201
    assert r.get_json()["title"] == "a" * 200
    # the limit still bites on the stripped form, on POST and PUT
    assert client.post("/notes", json={"title": "a" * 201}).status_code == 400
    note = r.get_json()
    r = client.put(f"/notes/{note['id']}", json={"title": " " + "b" * 200})
    assert r.status_code == 200
    assert r.get_json()["title"] == "b" * 200


def test_null_body_is_treated_as_empty(client):
    # an explicit JSON null used to reach sqlite as None and blow up on
    # the NOT NULL constraint — a null body is just no body
    r = client.post("/notes", json={"title": "x", "body": None})
    assert r.status_code == 201
    assert r.get_json()["body"] == ""


def test_null_tags_is_treated_as_no_tags(client):
    # same idea as the null body: tags is optional, so an explicit
    # JSON null means "no tags", not a validation error
    r = client.post("/notes", json={"title": "x", "tags": None})
    assert r.status_code == 201
    assert r.get_json()["tags"] == []
    note = create(client, "A", tags=["work"]).get_json()
    r = client.put(f"/notes/{note['id']}", json={"tags": None})
    assert r.status_code == 200
    assert r.get_json()["tags"] == ["work"]


def test_search(client):
    create(client, "Python tricks", "generators are neat", ["study"])
    create(client, "Grocery list", "milk", ["personal"])
    r = client.get("/notes?q=python")
    data = r.get_json()
    assert data["total"] == 1
    assert data["notes"][0]["title"] == "Python tricks"


def test_search_case_insensitive_non_ascii(client):
    # SQLite LIKE only folds ASCII case, so CAFÉ used to match nothing
    create(client, "Café notes", "Résumé tips")
    for q in ("CAFÉ", "RÉSUMÉ"):
        r = client.get("/notes", query_string={"q": q})
        assert r.get_json()["total"] == 1


def test_tag_filter(client):
    create(client, "A", tags=["work"])
    create(client, "B", tags=["personal"])
    r = client.get("/notes?tag=work")
    data = r.get_json()
    assert data["total"] == 1
    assert data["notes"][0]["title"] == "A"


def test_tag_filter_case_insensitive(client):
    # tags are stored lowercase, so filtering should ignore case too
    create(client, "A", tags=["Work"])
    r = client.get("/notes?tag=Work")
    data = r.get_json()
    assert data["total"] == 1
    assert data["notes"][0]["title"] == "A"
    assert data["notes"][0]["tags"] == ["work"]


def test_tag_filter_casefolds_non_ascii(client):
    # search folds case with casefold(), but the tag filter and tag
    # storage used lower() — "straße" stayed "straße" while a filter
    # typed "STRASSE" could never fold down to it, so the note was
    # unfindable by that spelling of its own tag
    create(client, "A", tags=["straße"])
    r = client.get("/notes", query_string={"tag": "STRASSE"})
    assert r.get_json()["total"] == 1
    assert r.get_json()["notes"][0]["title"] == "A"
    # the stored form is the casefolded one
    assert r.get_json()["notes"][0]["tags"] == ["strasse"]


def test_blank_search_and_tag_are_no_filter(client):
    # a whitespace-only filter is the same as no filter at all — it used
    # to match everything for q and nothing for tag
    create(client, "A", tags=["work"])
    create(client, "B", tags=["personal"])
    r = client.get("/notes", query_string={"q": "   "})
    assert r.get_json()["total"] == 2
    r = client.get("/notes", query_string={"tag": "   "})
    assert r.get_json()["total"] == 2


def test_search_escapes_like_wildcards(client):
    # % and _ in the query are literal, not LIKE wildcards
    create(client, "Sale", "100% off everything")
    create(client, "Stats", "1000 pageviews today")
    r = client.get("/notes", query_string={"q": "100%"})
    titles = [n["title"] for n in r.get_json()["notes"]]
    assert titles == ["Sale"]

    create(client, "a_b note", "body with a_b in it")
    create(client, "axb note", "plain body")
    r = client.get("/notes", query_string={"q": "a_b"})
    titles = [n["title"] for n in r.get_json()["notes"]]
    assert titles == ["a_b note"]


def test_pagination(client):
    for i in range(5):
        create(client, f"Note {i}")
    r = client.get("/notes?per_page=2&page=2")
    data = r.get_json()
    assert data["total"] == 5
    assert data["page"] == 2
    assert len(data["notes"]) == 2

    # garbage page params -> 400
    assert client.get("/notes?page=abc").status_code == 400
    assert client.get("/notes?per_page=500").status_code == 400
    # int() accepts "1_0" as 10 and non-ASCII digits as numbers, so
    # these used to page somewhere the client never asked for
    assert client.get("/notes?page=1_0").status_code == 400
    assert client.get("/notes?per_page=1_0").status_code == 400
    assert client.get("/notes?page=١٢").status_code == 400


def test_sorting(client):
    create(client, "Banana")
    create(client, "Apple")
    create(client, "Cherry")

    titles = lambda sort: [
        n["title"] for n in client.get(f"/notes?sort={sort}").get_json()["notes"]
    ]
    assert titles("title") == ["Apple", "Banana", "Cherry"]
    assert titles("created") == ["Cherry", "Apple", "Banana"]  # newest first
    assert titles("updated") == ["Cherry", "Apple", "Banana"]  # default order
    assert titles("updated") == [
        n["title"] for n in client.get("/notes").get_json()["notes"]
    ]

    r = client.get("/notes?sort=nope")
    assert r.status_code == 400
    assert "sort must be one of" in r.get_json()["error"]


def test_tags_endpoint(client):
    create(client, "A", tags=["work", "urgent"])
    create(client, "B", tags=["work"])
    r = client.get("/tags")
    tags = {t["name"]: t["count"] for t in r.get_json()["tags"]}
    assert tags == {"work": 2, "urgent": 1}


def test_delete_note_removes_its_tags(client):
    note = create(client, "A", tags=["work", "urgent"]).get_json()
    assert client.delete(f"/notes/{note['id']}").status_code == 204

    assert list_tags() == []
    conn = db.get_db()
    count = conn.execute(
        "SELECT COUNT(*) FROM note_tags WHERE note_id = ?", (note["id"],)
    ).fetchone()[0]
    conn.close()
    assert count == 0


def test_delete_note_decrements_shared_tag_count(client):
    note = create(client, "A", tags=["work"]).get_json()
    create(client, "B", tags=["work"])
    assert client.delete(f"/notes/{note['id']}").status_code == 204

    assert list_tags() == [{"name": "work", "count": 1}]


def _tag_names():
    # raw tags table, not list_tags() — that joins on note_tags and would
    # hide orphaned tags either way
    conn = db.get_db()
    names = [r[0] for r in conn.execute("SELECT name FROM tags ORDER BY name")]
    conn.close()
    return names


def test_delete_note_removes_orphan_tags(client):
    note_a = create(client, "A", tags=["work", "urgent"]).get_json()
    create(client, "B", tags=["work"])
    assert client.delete(f"/notes/{note_a['id']}").status_code == 204

    # "urgent" belonged only to A, so it's gone from the tags table;
    # "work" is still used by B
    assert _tag_names() == ["work"]


def test_replacing_tags_removes_orphan_tags(client):
    note = create(client, "A", tags=["old"]).get_json()
    r = client.put(f"/notes/{note['id']}", json={"tags": ["new"]})
    assert r.status_code == 200
    assert r.get_json()["tags"] == ["new"]

    assert _tag_names() == ["new"]


def test_routing_errors_come_back_as_json(client):
    # the README promises "Errors come back as JSON", but Flask's own
    # routing errors slipped past the app's handlers: /notes/abc 404'd
    # and POST /tags 405'd with Flask's bare HTML pages, which an API
    # client can't parse
    resp = client.get("/notes/abc")
    assert resp.status_code == 404
    assert resp.is_json
    assert resp.get_json() == {"error": "not found"}

    resp = client.get("/nope")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "not found"}

    resp = client.post("/tags")
    assert resp.status_code == 405
    assert resp.is_json
    assert resp.get_json() == {"error": "method not allowed"}
    # the Allow header still tells the client what /tags does accept
    assert "GET" in resp.headers["Allow"]


def test_oversized_page_and_id_do_not_500(client):
    # page and note ids are unbounded Python ints from the URL, but
    # SQLite INTEGER stops at 2**63 - 1 — binding a bigger value
    # raised OverflowError and returned Flask's bare HTML 500 instead
    # of an empty page / the JSON 404 a missing note should get
    create(client, "A")

    r = client.get("/notes?page=99999999999999999999999999")
    assert r.status_code == 200
    assert r.get_json()["notes"] == [] and r.get_json()["total"] == 1

    huge = "/notes/99999999999999999999999999"
    assert client.get(huge).status_code == 404
    assert client.get(huge).is_json
    assert client.delete(huge).status_code == 404
    assert client.put(huge, json={"title": "x"}).status_code == 404


def test_surrogate_strings_are_400_not_500(client):
    # JSON "\ud800" is a lone surrogate: Python holds it, sqlite refuses
    # to bind it. It used to 500 — and a bad tag left the write
    # transaction open, locking the database for the next request.
    # Raw bodies, so the surrogate reaches the server as a client's would.
    note = create(client, "Real note").get_json()
    for payload in (rb'{"title": "bad \ud800 title"}',
                    rb'{"title": "ok", "body": "bad \ud800"}',
                    rb'{"title": "ok", "tags": ["bad\ud800"]}'):
        r = client.post("/notes", data=payload,
                        content_type="application/json")
        assert r.status_code == 400
        assert r.is_json
    r = client.put(f"/notes/{note['id']}", data=rb'{"body": "bad \ud800"}',
                   content_type="application/json")
    assert r.status_code == 400
    # the database is not locked and nothing half-written snuck in
    assert create(client, "Afterwards").status_code == 201
    assert client.get("/notes").get_json()["total"] == 2
