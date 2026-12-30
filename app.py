"""Flask routes for the notes API."""

from flask import Flask, jsonify, render_template, request

from db import DB_PATH, init_db
from notes import (
    NotFoundError,
    create_note,
    delete_note,
    get_note,
    list_notes,
    list_tags,
    update_note,
)

app = Flask(__name__)

TITLE_MAX = 200
BODY_MAX = 10000
TAG_MAX = 40
PER_PAGE_MAX = 100


@app.errorhandler(NotFoundError)
def handle_not_found(e):
    return jsonify({"error": str(e)}), 404


@app.errorhandler(400)
def handle_bad_request(e):
    # generic fallback, most validation returns its own message below
    return jsonify({"error": "bad request"}), 400


@app.errorhandler(404)
def handle_route_not_found(e):
    # routing 404s (a mistyped URL, /notes/abc) used to fall through
    # to Flask's bare HTML page — the README promises JSON errors, and
    # an API client can't parse HTML. Missing notes still get their
    # specific message from the NotFoundError handler above.
    return jsonify({"error": "not found"}), 404


@app.errorhandler(405)
def handle_method_not_allowed(e):
    resp = jsonify({"error": "method not allowed"})
    resp.status_code = 405
    # keep the Allow header Flask computed, so clients can see which
    # methods the route does accept
    if e.valid_methods:
        resp.headers["Allow"] = ", ".join(e.valid_methods)
    return resp


@app.route("/", methods=["GET"])
def index():
    # the page is static; it talks to the JSON API below with fetch()
    return render_template("index.html")


@app.route("/notes", methods=["POST"])
def post_note():
    data = request.get_json(silent=True) or {}
    err = _validate_note(data, partial=False)
    if err:
        return jsonify({"error": err}), 400
    note = create_note(
        data["title"].strip(),
        # .get("body", "") isn't enough: an explicit JSON null comes back
        # as None, not the default, and sqlite rejects NULL for body
        data.get("body") or "",
        data.get("tags", []),
    )
    return jsonify(note), 201


def _parse_page_param(raw):
    """Strict int for page/per_page: bare int() also accepts "1_0"
    (as 10) and non-ASCII digits like "١٢" (as 12), so a typo'd or
    pasted value silently paged somewhere the client never asked for.
    Only plain ASCII digits with an optional sign count as an integer
    here; the range check below rejects the negatives."""
    text = str(raw).strip()
    digits = text[1:] if text[:1] in ("+", "-") else text
    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError(f"not an integer: {raw!r}")
    return int(text)


@app.route("/notes", methods=["GET"])
def get_notes():
    try:
        page = _parse_page_param(request.args.get("page", 1))
        per_page = _parse_page_param(request.args.get("per_page", 20))
    except ValueError:
        return jsonify({"error": "page and per_page must be integers"}), 400
    if page < 1 or per_page < 1 or per_page > PER_PAGE_MAX:
        return jsonify({"error": f"page >= 1 and 1 <= per_page <= {PER_PAGE_MAX}"}), 400

    sort = request.args.get("sort", "updated")
    if sort not in ("updated", "created", "title"):
        return jsonify({"error": "sort must be one of: updated, created, title"}), 400

    result = list_notes(
        q=request.args.get("q"),
        tag=request.args.get("tag"),
        page=page,
        per_page=per_page,
        sort=sort,
    )
    return jsonify(result)


@app.route("/notes/<int:note_id>", methods=["GET"])
def get_one_note(note_id):
    return jsonify(get_note(note_id))


@app.route("/notes/<int:note_id>", methods=["PUT"])
def put_note(note_id):
    data = request.get_json(silent=True) or {}
    err = _validate_note(data, partial=True)
    if err:
        return jsonify({"error": err}), 400
    note = update_note(
        note_id,
        title=data["title"].strip() if "title" in data else None,
        body=data.get("body"),
        tags=data.get("tags"),
    )
    return jsonify(note)


@app.route("/notes/<int:note_id>", methods=["DELETE"])
def delete_one_note(note_id):
    delete_note(note_id)
    return "", 204


@app.route("/tags", methods=["GET"])
def get_tags():
    return jsonify({"tags": list_tags()})


def _is_valid_text(s):
    # JSON can carry lone surrogates ("\ud800") that Python strings hold
    # fine but sqlite refuses to bind as UTF-8 — without this check the
    # insert blew up with a bare HTML 500, and a bad tag left the write
    # transaction open, locking the database for the next request
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_note(data, partial):
    """Returns an error string or None."""
    if not isinstance(data, dict):
        # a JSON list/string/number is truthy, so `or {}` in the routes
        # doesn't save us — data.get() below would blow up with a 500
        return "request body must be a JSON object"
    if not partial or "title" in data:
        title = data.get("title")
        if title is not None and not isinstance(title, str):
            # used to slip through to len() and blow up with a 500
            return "title must be a string"
        if not title or not title.strip():
            return "title is required"
        # titles are stored stripped (see the routes), so the limit
        # applies to that form — padding that gets stripped shouldn't
        # count against it, same as the tag check below
        if len(title.strip()) > TITLE_MAX:
            return f"title must be at most {TITLE_MAX} characters"
        if not _is_valid_text(title):
            return "title must be valid text"
    if "body" in data and data["body"] is not None:
        if not isinstance(data["body"], str):
            # same class of bug as the title one: a dict/list body slipped
            # through to sqlite and blew up with a 500 on bind
            return "body must be a string"
        if len(data["body"]) > BODY_MAX:
            return f"body must be at most {BODY_MAX} characters"
        if not _is_valid_text(data["body"]):
            return "body must be valid text"
    if "tags" in data and data["tags"] is not None:
        tags = data["tags"]
        if not isinstance(tags, list):
            return "tags must be a list of strings"
        # tags are stored stripped and casefolded (see notes._set_tags),
        # so the limit has to be checked against that form: casefolding
        # can expand a tag ("İ" becomes two characters, "ß" becomes
        # "ss"), and padding that gets stripped shouldn't count against
        # the limit either
        if any(
            not isinstance(t, str) or len(t.strip().casefold()) > TAG_MAX
            for t in tags
        ):
            return f"each tag must be a string of at most {TAG_MAX} characters"
        if any(not _is_valid_text(t) for t in tags):
            return "each tag must be valid text"
    return None


if __name__ == "__main__":
    init_db(DB_PATH)
    app.run(debug=True)
