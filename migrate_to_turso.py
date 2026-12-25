"""
Одноразовый перенос локальной базы (users.db) в удалённую Turso.

Использование:
1. Заполни в .env: TURSO_DATABASE_URL, TURSO_AUTH_TOKEN
   (и TURSO_DRIVER=libsql, если база создана как старая libSQL).
2. Запусти:  python migrate_to_turso.py [путь_к_локальной_бд]
   По умолчанию берётся users.db рядом с проектом.
"""

import asyncio
import os
import sqlite3
import sys

from dotenv import load_dotenv

import database

USER_COLUMNS = [
    "user_id",
    "username",
    "status",
    "premium_until",
    "generations_left",
    "last_reset",
    "subscription_until",
    "processed_charge_ids",
]
USER_DEFAULTS = {
    "status": "free",
    "premium_until": 0,
    "generations_left": 1,
    "last_reset": None,
    "subscription_until": 0,
    "processed_charge_ids": "[]",
}

POST_COLUMNS = [
    "id",
    "user_id",
    "prompt",
    "post_text",
    "edits_count",
    "created_at",
]
POST_DEFAULTS = {
    "edits_count": 0,
    "created_at": 0,
}


def _read_table(conn: sqlite3.Connection, table: str) -> list[dict]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not exists:
        return []
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]


async def main() -> int:
    load_dotenv()

    if not database._is_remote_db_configured():
        print("Заполни TURSO_DATABASE_URL и TURSO_AUTH_TOKEN в .env")
        return 2

    source_path = sys.argv[1] if len(sys.argv) > 1 else "users.db"
    if not os.path.exists(source_path):
        print(f"Локальная база не найдена: {source_path}")
        return 2

    await database.init_db()

    src = sqlite3.connect(source_path)
    users = _read_table(src, "users")
    posts = _read_table(src, "posts")
    src.close()

    async with database._connect_db() as db:
        user_sql = (
            f"INSERT OR REPLACE INTO users ({', '.join(USER_COLUMNS)}) "
            f"VALUES ({', '.join('?' * len(USER_COLUMNS))})"
        )
        for row in users:
            values = tuple(row.get(col, USER_DEFAULTS.get(col)) for col in USER_COLUMNS)
            await db.execute(user_sql, values)

        post_sql = (
            f"INSERT OR REPLACE INTO posts ({', '.join(POST_COLUMNS)}) "
            f"VALUES ({', '.join('?' * len(POST_COLUMNS))})"
        )
        for row in posts:
            values = tuple(row.get(col, POST_DEFAULTS.get(col)) for col in POST_COLUMNS)
            await db.execute(post_sql, values)

        await db.commit()

    print(f"Перенесено пользователей: {len(users)}, постов: {len(posts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))