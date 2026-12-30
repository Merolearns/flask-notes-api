"""Data access layer — every function talks to sqlite3 directly.

Returns plain dicts, raises NotFoundError when an id doesn't exist.
Validation lives in app.py; this module assumes the input is already clean.
"""

from db import get_db, now, row_to_dict


class NotFoundError(Exception):
    pass


# SQLite INTEGER is signed 64-bit, and note ids are AUTOINCREMENT — an
# id past this bound can't exist, and binding it raises OverflowError
# (a bare HTML 500) instead of the JSON 404 a missing note should get
_MAX_SQLITE_INT = 2**63 - 1


def _require_plausible_id(note_id):
    if note_id > _MAX_SQLITE_INT:
        raise NotFoundError(f"note {note_id} not found")


# sort orders for list_notes — whitelisted so only these ORDER BY
# fragments ever reach the query
SORTS = {
    "updated": "n.updated_at DESC, n.id DESC",
    "created": "n.created_at DESC, n.id DESC",
    "title": "n.title COLLATE NOCASE ASC, n.id ASC",
}


def create_note(title, body="", tags=None, path=None):
    """Insert a note and its tags. Returns the note dict with id."""
    tags = tags or []
    conn = get_db(path) if path else get_db()
    ts = now()
    cur = conn.execute(
        "INSERT INTO notes (title, body, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (title, body, ts, ts),
    )
    note_id = cur.lastrowid
    _set_tags(conn, note_id, tags)
    conn.commit()
    note = get_note(note_id, path, _conn=conn)
    conn.close()
    return note


def get_note(note_id, path=None, _conn=None):
    _require_plausible_id(note_id)
    conn = _conn or (get_db(path) if path else get_db())
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        if _conn is None:
            conn.close()
        raise NotFoundError(f"note {note_id} not found")
    note = row_to_dict(row)
    note["tags"] = _tags_for_note(conn, note_id)
    if _conn is None:
        conn.close()
    return note


def list_notes(q=None, tag=None, page=1, per_page=20, path=None, sort="updated"):
    """Paginated note list with optional search and tag filter."""
    conn = get_db(path) if path else get_db()
    clauses, params = [], []

    # a blank filter ("?q=%20%20") means no filter — without this, a
    # whitespace-only q matched everything (LIKE '%%') while a
    # whitespace-only tag matched nothing, both surprising
    if isinstance(q, str):
        q = q.strip() or None
    if isinstance(tag, str):
        tag = tag.strip().casefold() or None

    if tag:
        # stored tags are normalized with casefold() (see _set_tags), so
        # match the filter the same way — "?tag=Work" should find tag
        # "work", and "?tag=STRASSE" the tag "straße", just as the
        # search above folds case with casefold() rather than lower()
        clauses.append(
            "n.id IN (SELECT note_id FROM note_tags nt JOIN tags t ON t.id = nt.tag_id WHERE t.name = ?)"
        )
        params.append(tag)

    if q:
        # escape LIKE wildcards so a query like "100%" matches literally,
        # not everything starting with "100"
        # LIKE only folds ASCII case, so fold both sides with casefold()
        clauses.append(r"(casefold(n.title) LIKE ? ESCAPE '\' OR casefold(n.body) LIKE ? ESCAPE '\')")
        like = f"%{_escape_like(q.casefold())}%"
        params += [like, like]

    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    total = conn.execute(f"SELECT COUNT(*) FROM notes n {where}", params).fetchone()[0]

    # sort comes from a whitelist, never raw user input — the id
    # tiebreaker keeps the order stable when two notes share a timestamp
    order = SORTS.get(sort, SORTS["updated"])
    # page has no upper bound at the API layer, and an offset past
    # SQLite's 64-bit INTEGER raises OverflowError on bind — clamp
    # both so a page past the end is just an empty page, as smaller
    # out-of-range pages already were
    offset = min((page - 1) * per_page, total)
    rows = conn.execute(
        f"SELECT n.* FROM notes n {where} ORDER BY {order} LIMIT ? OFFSET ?",
        params + [min(per_page, _MAX_SQLITE_INT), offset],
    ).fetchall()

    notes = []
    for row in rows:
        note = row_to_dict(row)
        note["tags"] = _tags_for_note(conn, note["id"])
        notes.append(note)

    conn.close()
    return {"notes": notes, "page": page, "per_page": per_page, "total": total}


def update_note(note_id, title=None, body=None, tags=None, path=None):
    """Partial update — only the fields passed get touched."""
    _require_plausible_id(note_id)
    conn = get_db(path) if path else get_db()
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        conn.close()
        raise NotFoundError(f"note {note_id} not found")

    fields, params = [], []
    if title is not None:
        fields.append("title = ?")
        params.append(title)
    if body is not None:
        fields.append("body = ?")
        params.append(body)
    if fields:
        fields.append("updated_at = ?")
        params.append(now())
        conn.execute(f"UPDATE notes SET {', '.join(fields)} WHERE id = ?", params + [note_id])

    if tags is not None:
        conn.execute("DELETE FROM note_tags WHERE note_id = ?", (note_id,))
        _set_tags(conn, note_id, tags)
        _delete_orphan_tags(conn)
        conn.execute("UPDATE notes SET updated_at = ? WHERE id = ?", (now(), note_id))

    conn.commit()
    note = get_note(note_id, path, _conn=conn)
    conn.close()
    return note


def delete_note(note_id, path=None):
    _require_plausible_id(note_id)
    conn = get_db(path) if path else get_db()
    cur = conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
    _delete_orphan_tags(conn)
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        raise NotFoundError(f"note {note_id} not found")


def list_tags(path=None):
    """All tag names currently in use, with counts. Ordered by count desc."""
    conn = get_db(path) if path else get_db()
    rows = conn.execute(
        """
        SELECT t.name, COUNT(nt.note_id) AS count
        FROM tags t
        JOIN note_tags nt ON nt.tag_id = t.id
        GROUP BY t.id
        ORDER BY count DESC, t.name
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _escape_like(q):
    """Escape LIKE wildcards (%, _) and the escape char itself."""
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _delete_orphan_tags(conn):
    # deleting a note cascades its note_tags rows, but the tag itself stays
    # in the tags table — without this, tags with no notes pile up forever
    # (list_tags() joins on note_tags, so it never shows them)
    conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM note_tags)")


def _set_tags(conn, note_id, tags):
    for name in tags:
        # casefold, not lower: lower() leaves "straße" untouched, so a
        # filter typed as "STRASSE" could never match it
        name = name.strip().casefold()
        if not name:
            continue
        conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO note_tags (note_id, tag_id) VALUES (?, ?)",
            (note_id, tag_id),
        )


def _tags_for_note(conn, note_id):
    rows = conn.execute(
        "SELECT t.name FROM tags t JOIN note_tags nt ON nt.tag_id = t.id "
        "WHERE nt.note_id = ? ORDER BY t.name",
        (note_id,),
    ).fetchall()
    return [r["name"] for r in rows]
