"""Trades, settings and the decision log in one SQLite file."""
import json
import sqlite3
import threading
from pathlib import Path


class Store:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, opened TEXT, active INT, data TEXT);
                CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS decisions (at TEXT, symbol TEXT, reason TEXT, score REAL);
                CREATE INDEX IF NOT EXISTS ix_decisions ON decisions (at);""")

    def save(self, t):
        """A trade stays active until it is closed and its real orders are finished."""
        live = t.get("live")
        active = int(t["status"] != "CLOSED" or bool(live and not live["done"]))
        with self.lock, self.db:
            if "id" not in t:
                t["id"] = self.db.execute("INSERT INTO trades (opened, active, data) VALUES (?, ?, '{}')",
                                          (t["opened"], active)).lastrowid
            self.db.execute("UPDATE trades SET active = ?, data = ? WHERE id = ?",
                            (active, json.dumps(t), t["id"]))

    def trades(self, active=None, since=""):
        q, a = "SELECT data FROM trades WHERE opened >= ?", [since]
        if active is not None:
            q, a = q + " AND active = ?", a + [int(active)]
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute(q + " ORDER BY id DESC", a)]

    def get(self, k, default=None):
        with self.lock:
            r = self.db.execute("SELECT v FROM settings WHERE k = ?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k, v):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (k, json.dumps(v)))

    def decide(self, at, symbol, reason, score=None):
        with self.lock, self.db:
            self.db.execute("INSERT INTO decisions VALUES (?, ?, ?, ?)",
                            (at.isoformat(timespec="seconds"), symbol, reason, score))

    def decisions(self, since, limit=200):
        with self.lock:
            rows = self.db.execute("SELECT at, symbol, reason, score FROM decisions WHERE at >= ? "
                                   "ORDER BY rowid DESC LIMIT ?", (since, limit)).fetchall()
        return [dict(zip(("at", "symbol", "reason", "score"), r)) for r in rows]
