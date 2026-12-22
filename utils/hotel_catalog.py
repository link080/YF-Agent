"""官网批量补录的酒店与进度。SQLite 事务保证同一批写入一起生效。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parents[1] / "data" / "hotel_catalog.db"


def read_hotels(path):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT record FROM hotels ORDER BY hotel_id")]


def open_catalog(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS hotels (
                hotel_id TEXT PRIMARY KEY, record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS searches (
                city TEXT NOT NULL, keyword TEXT NOT NULL, checked_at INTEGER NOT NULL,
                PRIMARY KEY (city, keyword)
            );
            CREATE TABLE IF NOT EXISTS sync_state (
                key TEXT PRIMARY KEY, timestamp REAL NOT NULL
            );
        """)
    except Exception:
        db.close()
        raise
    return db


def save_search(db, city, keyword, hotels, checked_at):
    with db:
        inserted = db.executemany("INSERT OR IGNORE INTO hotels VALUES (?, ?)", (
            (hotel["酒店ID"], json.dumps(hotel, ensure_ascii=False)) for hotel in hotels
        )).rowcount
        db.execute("INSERT OR REPLACE INTO searches VALUES (?, ?, ?)", (city, keyword, checked_at))
    return inserted


def timestamp(db, key):
    row = db.execute("SELECT timestamp FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else 0


def remember(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO sync_state VALUES (?, ?)", (key, value))
