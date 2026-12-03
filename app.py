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
LEGACY_CLASSIFICATIONS_PATH = Path(__file__).with_name("classifications.json")
CATEGORIES = {"unclassified", "want", "dont_want", "not_found", "later"}


def connect_db() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def extract_report(source: Path | BinaryIO) -> tuple[list[dict[str, object]], int, int]:
    """Extract account rows and counts from an Instagram export ZIP."""
    with zipfile.ZipFile(source) as archive:
        followers_raw = json.loads(archive.read(FOLLOWERS_PATH))
        following_raw = json.loads(archive.read(FOLLOWING_PATH))["relationships_following"]

    follower_usernames = {
        entry.get("value", "").strip().casefold()
        for item in followers_raw
        for entry in item.get("string_list_data", [])
        if entry.get("value", "").strip()
    }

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
    return accounts, len(followers_raw), len(following_raw)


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
    accounts, follower_count, following_count = extract_report(source)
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
                category TEXT NOT NULL DEFAULT 'unclassified',
                position INTEGER NOT NULL,
                PRIMARY KEY (session_id, username)
            );
            """
        )
        account_columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
        needs_follow_date_migration = "followed_at" not in account_columns
        if needs_follow_date_migration:
            db.execute("ALTER TABLE accounts ADD COLUMN followed_at INTEGER")
        if needs_follow_date_migration and ARCHIVE.is_file():
            archived_accounts, _, _ = extract_report(ARCHIVE)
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
    if selected:
        with connect_db() as db:
            account_rows = db.execute(
                "SELECT * FROM accounts WHERE session_id = ? ORDER BY position",
                (selected["id"],),
            ).fetchall()
        for row in account_rows:
            category = row["category"] if row["category"] in grouped else "unclassified"
            grouped[category].append({
                "username": row["username"],
                "url": row["profile_url"],
                "follows_you": bool(row["follows_you"]),
                "followed_at": row["followed_at"],
            })

    return render_template(
        "index.html",
        sessions=sessions,
        selected=selected,
        grouped=grouped,
        follower_count=selected["follower_count"] if selected else 0,
        following_count=selected["following_count"] if selected else 0,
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


if __name__ == "__main__":
    # The report stays on this computer; it is not exposed to the local network.
    app.run(host="127.0.0.1", port=5000, debug=False)
