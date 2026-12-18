import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    chat_id   INTEGER NOT NULL,
    full_name TEXT    NOT NULL,          -- owner/repo
    added_at  TEXT    NOT NULL,
    PRIMARY KEY (chat_id, full_name)
);

CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    author     TEXT    NOT NULL,
    text       TEXT    NOT NULL,
    created_at TEXT    NOT NULL           -- дата в UTC
);

CREATE TABLE IF NOT EXISTS subscriptions (
    chat_id     INTEGER PRIMARY KEY,     -- у чата один автоотчёт
    day_of_week TEXT    NOT NULL,        -- mon..sun
    hour        INTEGER NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Storage:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # репозитории

    def add_repo(self, chat_id: int, full_name: str) -> bool:
        # вернёт False если такой репозиторий уже был
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO repos (chat_id, full_name, added_at) VALUES (?, ?, ?)",
            (chat_id, full_name, _now()),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def remove_repo(self, chat_id: int, full_name: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM repos WHERE chat_id = ? AND full_name = ?", (chat_id, full_name)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_repos(self, chat_id: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT full_name FROM repos WHERE chat_id = ? ORDER BY added_at", (chat_id,)
        )
        return [r["full_name"] for r in rows]

    # заметки (часть работы, которая не идёт в гите, тип созвон, продакт и тд)

    def add_note(self, chat_id: int, author: str, text: str) -> None:
        self.conn.execute(
            "INSERT INTO notes (chat_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, author, text, _now()),
        )
        self.conn.commit()

    def get_notes(self, chat_id: int, since: datetime | None = None, limit: int = 50) -> list[dict]:
        query = "SELECT author, text, created_at FROM notes WHERE chat_id = ?"
        params: list = [chat_id]
        if since:
            query += " AND created_at >= ?"
            params.append(since.isoformat())
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.conn.execute(query, params)]

    #хранит еже.... отчёт

    def set_subscription(self, chat_id: int, day_of_week: str, hour: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO subscriptions (chat_id, day_of_week, hour) VALUES (?, ?, ?)",
            (chat_id, day_of_week, hour),
        )
        self.conn.commit()

    def delete_subscription(self, chat_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM subscriptions WHERE chat_id = ?", (chat_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def list_subscriptions(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT chat_id, day_of_week, hour FROM subscriptions")]
