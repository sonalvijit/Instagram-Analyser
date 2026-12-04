"""Local Instagram export viewer with persistent, named report sessions."""

from __future__ import annotations

import json
import os
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from flask import Flask, abort, jsonify, render_template, request, url_for

app = Flask(__name__)

ARCHIVE = Path(os.environ.get("INSTAGRAM_ARCHIVE", Path(__file__).with_name("instagram-archiveslogs-2026-12-02-cOUpDHNs.zip")))
DATABASE_PATH = Path(os.environ.get("INSTAGRAM_DATABASE", Path(__file__).with_name("instagram_sessions.sqlite3")))
FOLLOWERS_PATH = "connections/followers_and_following/followers_1.json"
FOLLOWING_PATH = "connections/followers_and_following/following.json"
PENDING_REQUESTS_PATH = "connections/followers_and_following/pending_follow_requests.json"
ACTIVITY_PATHS = {
    "liked_posts": "your_instagram_activity/likes/liked_posts.json",
    "saved_posts": "your_instagram_activity/saved/saved_posts.json",
    "saved_collections": "your_instagram_activity/saved/saved_collections.json",
    "story_likes": "your_instagram_activity/story_interactions/story_likes.json",
}
ACTIVITY_KINDS = {"liked_posts", "saved_posts", "collection_posts", "story_likes"}


def repair_export_text(value: str) -> str:
    """Undo common UTF-8-as-Latin-1 text corruption in export labels."""
    if not any(marker in value for marker in ("Ã", "Â", "â")):
        return value
    try:
        repaired = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value
    return repaired if repaired.count("�") <= value.count("�") else value
LEGACY_CLASSIFICATIONS_PATH = Path(__file__).with_name("classifications.json")
CATEGORIES = {"unclassified", "want", "dont_want", "not_found", "later"}


def connect_db() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def extract_report(source: Path | BinaryIO) -> tuple[list[dict[str, object]], list[dict[str, object]], list[str], int, int]:
    """Extract account rows and counts from an Instagram export ZIP."""
    with zipfile.ZipFile(source) as archive:
        followers_raw = json.loads(archive.read(FOLLOWERS_PATH))
        following_raw = json.loads(archive.read(FOLLOWING_PATH))["relationships_following"]
        try:
            pending_raw = json.loads(archive.read(PENDING_REQUESTS_PATH))
        except KeyError:
            pending_raw = []

    follower_usernames = {
        entry.get("value", "").strip().casefold()
        for item in followers_raw
        for entry in item.get("string_list_data", [])
        if entry.get("value", "").strip()
    }
    follower_names = sorted(
        {entry.get("value", "").strip() for item in followers_raw for entry in item.get("string_list_data", []) if entry.get("value", "").strip()},
        key=str.casefold,
    )

    accounts: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in following_raw:
        username = item.get("title", "").strip()
        if username and username.casefold() not in seen:
            seen.add(username.casefold())
            accounts.append({
                "username": username,
                "profile_url": f"https://www.instagram.com/{username}/",
                "follows_you": username.casefold() in follower_usernames,
                "followed_at": (item.get("string_list_data") or [{}])[0].get("timestamp"),
            })
    following_usernames = {str(account["username"]).casefold() for account in accounts}
    pending_requests: list[dict[str, object]] = []
    seen_pending: set[str] = set()
    for item in pending_raw:
        fields = {entry.get("label", "").casefold(): entry.get("value", "") for entry in item.get("label_values", [])}
        username = str(fields.get("username", "")).strip().lstrip("@")
        if username and username.casefold() not in seen_pending and username.casefold() not in following_usernames:
            seen_pending.add(username.casefold())
            pending_requests.append({
                "username": username,
                "profile_url": f"https://www.instagram.com/{username}/",
                "full_name": repair_export_text(str(fields.get("name", "")).strip()),
                "requested_at": item.get("timestamp"),
            })
    return accounts, pending_requests, follower_names, len(follower_usernames), len(following_raw)


def extract_activity(source: Path | BinaryIO) -> list[dict[str, object]]:
    """Read liked, saved, collection, and story-like links from an export."""
    with zipfile.ZipFile(source) as archive:
        files = {}
        for kind, path in ACTIVITY_PATHS.items():
            try:
                files[kind] = json.loads(archive.read(path))
            except KeyError:
                files[kind] = []

    rows: list[dict[str, object]] = []

    def direct_value(record: dict[str, object], label: str) -> str:
        for field in record.get("label_values", []):
            if field.get("label", "").casefold() == label.casefold():
                return repair_export_text(str(field.get("value", "")).strip())
        return ""

    def owner_values(record: dict[str, object]) -> tuple[str, str]:
        owner = next((field for field in record.get("label_values", []) if field.get("title", "").casefold() == "owner"), {})
        values: dict[str, str] = {}
        def visit(node: object) -> None:
            if isinstance(node, dict):
                if "label" in node:
                    values[str(node["label"]).casefold()] = str(node.get("value", "")).strip()
                for child in node.values():
                    visit(child)
            elif isinstance(node, list):
                for child in node:
                    visit(child)
        visit(owner)
        return values.get("username", ""), repair_export_text(values.get("name", ""))

    def add_record(record: dict[str, object], kind: str, collection: str = "") -> None:
        url = direct_value(record, "URL")
        if not url.startswith("https://www.instagram.com/"):
            return
        username, display_name = owner_values(record)
        rows.append({
            "kind": kind,
            "collection_name": collection,
            "username": username,
            "display_name": display_name,
            "url": url,
            "caption": direct_value(record, "Caption"),
            "saved_at": record.get("timestamp"),
        })

    for kind, mapped_kind in (("liked_posts", "liked_posts"), ("saved_posts", "saved_posts"), ("story_likes", "story_likes")):
        for item in files[kind]:
            add_record(item, mapped_kind)

    def visit_collection(node: object, collection_name: str) -> None:
        if isinstance(node, dict):
            if "label_values" in node and direct_value(node, "URL"):
                add_record(node, "collection_posts", collection_name)
                return
            nested_fields = node.get("dict", [])
            if isinstance(nested_fields, list) and any(field.get("label", "").casefold() == "url" and field.get("value") for field in nested_fields if isinstance(field, dict)):
                add_record({"label_values": nested_fields, "timestamp": node.get("timestamp")}, "collection_posts", collection_name)
                return
            for child in node.values():
                visit_collection(child, collection_name)
        elif isinstance(node, list):
            for child in node:
                visit_collection(child, collection_name)

    for collection in files["saved_collections"]:
        name = direct_value(collection, "Name") or "Saved collection"
        for field in collection.get("label_values", []):
            if field.get("title", "").casefold() == "media":
                visit_collection(field, name)
    return rows


def load_legacy_classifications() -> dict[str, str]:
    """Migrate decisions made before the SQLite database existed."""
    if not LEGACY_CLASSIFICATIONS_PATH.exists():
        return {}
    try:
        raw = json.loads(LEGACY_CLASSIFICATIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        str(username): category
        for username, category in raw.items()
        if isinstance(category, str) and category in CATEGORIES - {"unclassified"}
    } if isinstance(raw, dict) else {}


def create_session(
    source: Path | BinaryIO,
    source_name: str,
    session_name: str,
    classifications: dict[str, str] | None = None,
) -> int:
    accounts, pending_requests, follower_names, follower_count, following_count = extract_report(source)
    activity_rows = extract_activity(source)
    session_name = session_name.strip()[:80] or "Instagram export"
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    classifications = classifications or {}

    with connect_db() as db:
        cursor = db.execute(
            "INSERT INTO sessions (name, source_filename, created_at, follower_count, following_count) VALUES (?, ?, ?, ?, ?)",
            (session_name, source_name, created_at, follower_count, following_count),
        )
        session_id = cursor.lastrowid
        db.executemany(
            "INSERT INTO accounts (session_id, username, profile_url, follows_you, followed_at, category, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    session_id,
                    account["username"],
                    account["profile_url"],
                    int(bool(account["follows_you"])),
                    account["followed_at"],
                    classifications.get(str(account["username"]), "unclassified"),
                    position,
                )
                for position, account in enumerate(accounts)
            ],
        )
        db.executemany(
            "INSERT INTO follower_snapshots (session_id, username) VALUES (?, ?)",
            [(session_id, username) for username in follower_names],
        )
        db.executemany(
            "INSERT INTO activity_items (session_id, kind, collection_name, username, display_name, url, caption, saved_at, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (session_id, item["kind"], item["collection_name"], item["username"], item["display_name"], item["url"], item["caption"], item["saved_at"], position)
                for position, item in enumerate(activity_rows)
            ],
        )
        db.executemany(
            "INSERT INTO pending_requests (session_id, username, profile_url, full_name, requested_at, position) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (session_id, item["username"], item["profile_url"], item["full_name"], item["requested_at"], position)
                for position, item in enumerate(pending_requests)
            ],
        )
    return int(session_id)


def initialize_database() -> None:
    with connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_filename TEXT NOT NULL,
                created_at TEXT NOT NULL,
                follower_count INTEGER NOT NULL,
                following_count INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS accounts (
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                profile_url TEXT NOT NULL,
                follows_you INTEGER NOT NULL,
                followed_at INTEGER,
                note TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'unclassified',
                position INTEGER NOT NULL,
                PRIMARY KEY (session_id, username)
            );
            CREATE TABLE IF NOT EXISTS account_notes (
                username_key TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS pending_requests (
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                profile_url TEXT NOT NULL,
                full_name TEXT NOT NULL DEFAULT '',
                requested_at INTEGER,
                position INTEGER NOT NULL,
                PRIMARY KEY (session_id, username)
            );
            CREATE TABLE IF NOT EXISTS follower_snapshots (
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                PRIMARY KEY (session_id, username)
            );
            CREATE TABLE IF NOT EXISTS activity_items (
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                collection_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                saved_at INTEGER,
                position INTEGER NOT NULL,
                PRIMARY KEY (session_id, kind, position)
            );
            CREATE INDEX IF NOT EXISTS activity_items_session_kind ON activity_items(session_id, kind, position);
            """
        )
        account_columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
        if "note" not in account_columns:
            db.execute("ALTER TABLE accounts ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if db.execute("SELECT COUNT(*) FROM account_notes").fetchone()[0] == 0:
            legacy_notes = db.execute(
                "SELECT username, note FROM accounts WHERE trim(note) <> '' ORDER BY session_id, position"
            ).fetchall()
            for row in legacy_notes:
                db.execute(
                    "INSERT INTO account_notes (username_key, username, note) VALUES (?, ?, ?) "
                    "ON CONFLICT(username_key) DO UPDATE SET username = excluded.username, note = excluded.note",
                    (row["username"].casefold(), row["username"], row["note"].strip()),
                )
        needs_follow_date_migration = "followed_at" not in account_columns
        if needs_follow_date_migration:
            db.execute("ALTER TABLE accounts ADD COLUMN followed_at INTEGER")
        if needs_follow_date_migration and ARCHIVE.is_file():
            archived_accounts, _, _, _, _ = extract_report(ARCHIVE)
            followed_dates = [
                (account["followed_at"], account["username"])
                for account in archived_accounts
                if account["followed_at"] is not None
            ]
            db.executemany(
                "UPDATE accounts SET followed_at = ? WHERE username = ? AND followed_at IS NULL "
                "AND session_id IN (SELECT id FROM sessions WHERE source_filename = ?)",
                [(timestamp, username, ARCHIVE.name) for timestamp, username in followed_dates],
            )
        # Existing sessions predate pending-request support; fill them from
        # their original ZIP once, without replacing any saved request rows.
        pending_sessions = db.execute(
            "SELECT id, source_filename FROM sessions WHERE NOT EXISTS "
            "(SELECT 1 FROM pending_requests WHERE pending_requests.session_id = sessions.id)"
        ).fetchall()
        for session in pending_sessions:
            source = ARCHIVE if session["source_filename"] == ARCHIVE.name else None
            if source is None or not source.is_file():
                continue
            _, requests, _, _, _ = extract_report(source)
            db.executemany(
                "INSERT OR IGNORE INTO pending_requests (session_id, username, profile_url, full_name, requested_at, position) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (session["id"], item["username"], item["profile_url"], item["full_name"], item["requested_at"], position)
                    for position, item in enumerate(requests)
                ],
            )
        follower_sessions = db.execute(
            "SELECT id, source_filename FROM sessions WHERE NOT EXISTS "
            "(SELECT 1 FROM follower_snapshots WHERE follower_snapshots.session_id = sessions.id)"
        ).fetchall()
        for session in follower_sessions:
            if session["source_filename"] == ARCHIVE.name and ARCHIVE.is_file():
                _, _, follower_names, _, _ = extract_report(ARCHIVE)
                db.executemany(
                    "INSERT OR IGNORE INTO follower_snapshots (session_id, username) VALUES (?, ?)",
                    [(session["id"], username) for username in follower_names],
                )
        activity_sessions = db.execute(
            "SELECT id, source_filename FROM sessions WHERE NOT EXISTS "
            "(SELECT 1 FROM activity_items WHERE activity_items.session_id = sessions.id)"
        ).fetchall()
        for session in activity_sessions:
            if session["source_filename"] == ARCHIVE.name and ARCHIVE.is_file():
                activity_rows = extract_activity(ARCHIVE)
                db.executemany(
                    "INSERT OR IGNORE INTO activity_items (session_id, kind, collection_name, username, display_name, url, caption, saved_at, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (session["id"], item["kind"], item["collection_name"], item["username"], item["display_name"], item["url"], item["caption"], item["saved_at"], position)
                        for position, item in enumerate(activity_rows)
                    ],
                )
        collection_sessions = db.execute(
            "SELECT id, source_filename FROM sessions WHERE NOT EXISTS "
            "(SELECT 1 FROM activity_items WHERE activity_items.session_id = sessions.id AND activity_items.kind = 'collection_posts')"
        ).fetchall()
        for session in collection_sessions:
            if session["source_filename"] == ARCHIVE.name and ARCHIVE.is_file():
                collection_rows = [item for item in extract_activity(ARCHIVE) if item["kind"] == "collection_posts"]
                db.executemany(
                    "INSERT OR IGNORE INTO activity_items (session_id, kind, collection_name, username, display_name, url, caption, saved_at, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (session["id"], item["kind"], item["collection_name"], item["username"], item["display_name"], item["url"], item["caption"], item["saved_at"], position)
                        for position, item in enumerate(collection_rows)
                    ],
                )
        count = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    # Import the bundled ZIP only when the database has no report yet.
    if count == 0 and ARCHIVE.is_file():
        create_session(
            ARCHIVE,
            ARCHIVE.name,
            ARCHIVE.stem,
            load_legacy_classifications(),
        )


def list_sessions() -> list[sqlite3.Row]:
    with connect_db() as db:
        return db.execute("SELECT * FROM sessions ORDER BY id DESC").fetchall()


initialize_database()


@app.route("/")
def index():
    sessions = list_sessions()
    requested_id = request.args.get("session_id", type=int)
    selected = next((row for row in sessions if row["id"] == requested_id), None)
    if selected is None and sessions:
        selected = sessions[0]

    grouped = {category: [] for category in CATEGORIES}
    pending_requests = []
    if selected:
        with connect_db() as db:
            account_rows = db.execute(
                "SELECT * FROM accounts WHERE session_id = ? ORDER BY position",
                (selected["id"],),
            ).fetchall()
            shared_notes = {
                row["username_key"]: row["note"]
                for row in db.execute("SELECT username_key, note FROM account_notes")
            }
            pending_requests = [{
                **dict(row),
                "full_name": repair_export_text(row["full_name"]),
                "requested_at_label": datetime.fromtimestamp(row["requested_at"], timezone.utc).strftime("%d %b %Y")
                if row["requested_at"] else "",
            } for row in db.execute(
                "SELECT * FROM pending_requests WHERE session_id = ? ORDER BY position",
                (selected["id"],),
            ).fetchall()]
        for row in account_rows:
            category = row["category"] if row["category"] in grouped else "unclassified"
            grouped[category].append({
                "username": row["username"],
                "url": row["profile_url"],
                "follows_you": bool(row["follows_you"]),
                "followed_at": row["followed_at"],
                "note": shared_notes.get(row["username"].casefold(), row["note"]),
            })

    ordered_sessions = sorted(sessions, key=lambda row: row["id"])
    compare_older = request.args.get("compare_older", type=int)
    compare_newer = request.args.get("compare_newer", type=int)
    session_ids = {row["id"] for row in sessions}
    comparison = None
    if len(ordered_sessions) >= 2:
        if compare_older not in session_ids or compare_newer not in session_ids or compare_older == compare_newer:
            compare_older, compare_newer = ordered_sessions[-2]["id"], ordered_sessions[-1]["id"]
        with connect_db() as db:
            older_following = {row["username"].casefold(): row["username"] for row in db.execute("SELECT username FROM accounts WHERE session_id = ?", (compare_older,))}
            newer_following = {row["username"].casefold(): row["username"] for row in db.execute("SELECT username FROM accounts WHERE session_id = ?", (compare_newer,))}
            older_followers = {row["username"].casefold(): row["username"] for row in db.execute("SELECT username FROM follower_snapshots WHERE session_id = ?", (compare_older,))}
            newer_followers = {row["username"].casefold(): row["username"] for row in db.execute("SELECT username FROM follower_snapshots WHERE session_id = ?", (compare_newer,))}
        session_by_id = {row["id"]: row for row in sessions}
        make_changes = lambda old, new: {
            "added": sorted(({"username": new[key], "url": f"https://www.instagram.com/{new[key]}/"} for key in new.keys() - old.keys()), key=lambda item: item["username"].casefold()),
            "removed": sorted(({"username": old[key], "url": f"https://www.instagram.com/{old[key]}/"} for key in old.keys() - new.keys()), key=lambda item: item["username"].casefold()),
        }
        comparison = {
            "older": session_by_id[compare_older],
            "newer": session_by_id[compare_newer],
            "following": make_changes(older_following, newer_following),
            "followers": make_changes(older_followers, newer_followers),
        }

    return render_template(
        "index.html",
        sessions=sessions,
        selected=selected,
        grouped=grouped,
        follower_count=selected["follower_count"] if selected else 0,
        following_count=selected["following_count"] if selected else 0,
        pending_requests=pending_requests,
        comparison=comparison,
    )


@app.post("/classify")
def classify_account():
    body = request.get_json(silent=True) or {}
    username = body.get("username", "")
    category = body.get("category", "")
    session_id = body.get("session_id")
    if (
        not isinstance(username, str)
        or not isinstance(category, str)
        or category not in CATEGORIES
        or not isinstance(session_id, int)
    ):
        return jsonify(error="Invalid username, category, or session."), 400
    with connect_db() as db:
        cursor = db.execute(
            "UPDATE accounts SET category = ? WHERE session_id = ? AND username = ?",
            (category, session_id, username),
        )
        if cursor.rowcount == 0:
            return jsonify(error="Account not found in this session."), 404
    return jsonify(ok=True)


@app.post("/sessions/<int:session_id>/accounts/<path:username>/note")
def save_account_note(session_id: int, username: str):
    body = request.get_json(silent=True) or {}
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > 1200:
        return jsonify(error="Notes must be 1,200 characters or fewer."), 400
    with connect_db() as db:
        session_accounts = db.execute(
            "SELECT username FROM accounts WHERE session_id = ?", (session_id,)
        ).fetchall()
        account = next((row for row in session_accounts if row["username"].casefold() == username.casefold()), None)
        if account is None:
            return jsonify(error="Account not found in this session."), 404
        canonical_username = account["username"]
        username_key = canonical_username.casefold()
        saved_note = note.strip()
        db.execute(
            "INSERT INTO account_notes (username_key, username, note) VALUES (?, ?, ?) "
            "ON CONFLICT(username_key) DO UPDATE SET username = excluded.username, note = excluded.note",
            (username_key, canonical_username, saved_note),
        )
        matching_usernames = [
            row["username"] for row in db.execute("SELECT DISTINCT username FROM accounts")
            if row["username"].casefold() == username_key
        ]
        db.executemany(
            "UPDATE accounts SET note = ? WHERE username = ?",
            [(saved_note, matching_username) for matching_username in matching_usernames],
        )
    return jsonify(ok=True)


@app.post("/sessions/<int:session_id>/rename")
def rename_session(session_id: int):
    body = request.get_json(silent=True) or {}
    name = body.get("name", "")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        return jsonify(error="Enter a session name between 1 and 80 characters."), 400
    with connect_db() as db:
        cursor = db.execute("UPDATE sessions SET name = ? WHERE id = ?", (name.strip(), session_id))
        if cursor.rowcount == 0:
            return jsonify(error="Session not found."), 404
    return jsonify(ok=True)


@app.post("/sessions/import")
def import_session():
    uploaded = request.files.get("archive")
    if not uploaded or not uploaded.filename:
        return jsonify(error="Choose an Instagram ZIP file first."), 400
    filename = Path(uploaded.filename).name
    if Path(filename).suffix.casefold() != ".zip":
        return jsonify(error="Choose a .zip Instagram export."), 400
    default_name = Path(filename).stem
    try:
        session_id = create_session(uploaded.stream, filename, default_name)
    except (KeyError, json.JSONDecodeError, zipfile.BadZipFile, OSError) as exc:
        return jsonify(error=f"Could not import this Instagram ZIP: {exc}"), 400
    return jsonify(ok=True, redirect=url_for("index", session_id=session_id))


@app.get("/sessions/<int:session_id>/activity")
def session_activity(session_id: int):
    kind = request.args.get("kind", "liked_posts")
    if kind not in ACTIVITY_KINDS:
        return jsonify(error="Choose a supported activity list."), 400
    query = request.args.get("q", "").strip()[:120]
    offset = max(request.args.get("offset", 0, type=int) or 0, 0)
    limit = min(max(request.args.get("limit", 40, type=int) or 40, 1), 100)
    with connect_db() as db:
        if not db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
            return jsonify(error="Session not found."), 404
        where = "session_id = ? AND kind = ?"
        params: list[object] = [session_id, kind]
        if query:
            where += " AND (username LIKE ? OR display_name LIKE ? OR caption LIKE ? OR collection_name LIKE ?)"
            match = f"%{query}%"
            params.extend([match, match, match, match])
        total = db.execute(f"SELECT COUNT(*) FROM activity_items WHERE {where}", params).fetchone()[0]
        rows = db.execute(
            f"SELECT kind, collection_name, username, display_name, url, caption, saved_at FROM activity_items WHERE {where} ORDER BY position LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    items = [
        {**dict(row), "display_name": repair_export_text(row["display_name"]), "caption": repair_export_text(row["caption"]), "collection_name": repair_export_text(row["collection_name"])}
        for row in rows
    ]
    return jsonify(items=items, total=total, offset=offset, limit=limit)


if __name__ == "__main__":
    # The report stays on this computer; it is not exposed to the local network.
    app.run(host="127.0.0.1", port=5000, debug=True)
