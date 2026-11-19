"""Random per-user credentials and short-lived, scoped browser grants."""

import hashlib
import re
import secrets
import time
from pathlib import Path

from platform.errors import RunnerError
from platform.storage import connect_database


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, database: Path):
        self.database = database
        with connect_database(database) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE)")
            connection.execute("""CREATE TABLE IF NOT EXISTS grants (
                digest TEXT PRIMARY KEY, user TEXT NOT NULL, scope TEXT NOT NULL, expires REAL NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS tickets (
                digest TEXT PRIMARY KEY, user TEXT NOT NULL, scope TEXT NOT NULL, expires REAL NOT NULL)""")

    def create_user(self, name: str, *, rotate: bool = False) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name):
            raise RunnerError("Use a regular username of at most 64 characters.")
        token = secrets.token_urlsafe(32)
        with connect_database(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone() and not rotate:
                raise RunnerError("User already exists. Use --rotate to replace their credential.")
            connection.execute("INSERT OR REPLACE INTO users VALUES(?,?)", (name, token_hash(token)))
            for table in ("grants", "tickets"):
                connection.execute(f"DELETE FROM {table} WHERE user=?", (name,))
        return token

    def revoke_user(self, name: str) -> None:
        with connect_database(self.database) as connection:
            if not connection.execute("DELETE FROM users WHERE name=?", (name,)).rowcount:
                raise RunnerError("Unknown user.")
            for table in ("grants", "tickets"):
                connection.execute(f"DELETE FROM {table} WHERE user=?", (name,))

    def authenticate(self, token: str) -> str | None:
        if not isinstance(token, str) or not 20 <= len(token) <= 256:
            return None
        with connect_database(self.database) as connection:
            row = connection.execute("SELECT name FROM users WHERE digest=?", (token_hash(token),)).fetchone()
        return row["name"] if row else None

    def grant(self, user: str, scope: str, expires: float) -> str:
        token = secrets.token_urlsafe(32)
        with connect_database(self.database) as connection:
            connection.execute("DELETE FROM grants WHERE expires<=?", (time.time(),))
            connection.execute("INSERT INTO grants VALUES(?,?,?,?)", (token_hash(token), user, scope, expires))
        return token

    def resolve(self, token: str, scope: str) -> str | None:
        with connect_database(self.database) as connection:
            row = connection.execute(
                "SELECT g.user FROM grants g JOIN users u ON u.name=g.user WHERE g.digest=? AND g.scope=? AND g.expires>?",
                (token_hash(token), scope, time.time()),
            ).fetchone()
        return row["user"] if row else None

    def logout(self, token: str) -> None:
        with connect_database(self.database) as connection:
            connection.execute("DELETE FROM grants WHERE digest=?", (token_hash(token),))

    def ticket(self, user: str, scope: str) -> str:
        ticket = secrets.token_urlsafe(32)
        with connect_database(self.database) as connection:
            connection.execute("DELETE FROM tickets WHERE expires<=?", (time.time(),))
            connection.execute("INSERT INTO tickets VALUES(?,?,?,?)",
                               (token_hash(ticket), user, scope, time.time() + 60))
        return ticket

    def consume_ticket(self, token: str, scope: str) -> str | None:
        with connect_database(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT t.user FROM tickets t JOIN users u ON u.name=t.user WHERE t.digest=? AND t.scope=? AND t.expires>?",
                (token_hash(token), scope, time.time()),
            ).fetchone()
            connection.execute("DELETE FROM tickets WHERE digest=?", (token_hash(token),))
        return row["user"] if row else None
