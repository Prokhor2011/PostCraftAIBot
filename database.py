import asyncio
import os

import aiosqlite
from datetime import date
import time
import json

DB_NAME = "users.db"

# ID администратора (без лимитов генераций)
# Admin - 5824668302
ADMIN_ID = 5824668302


def _remote_timeout() -> int:
    try:
        return max(1, int(os.getenv("TURSO_TIMEOUT_SECONDS") or 10))
    except ValueError:
        return 10


def _is_remote_db_configured() -> bool:
    url = os.getenv("TURSO_DATABASE_URL") or ""
    return bool(url and not url.startswith("your_"))


def _create_sync_connection():
    """Создаёт синхронное подключение к удалённой Turso/libSQL базе."""
    url = os.getenv("TURSO_DATABASE_URL") or ""
    token = os.getenv("TURSO_AUTH_TOKEN") or None
    driver = (os.getenv("TURSO_DRIVER") or "tursodb").lower()

    if driver == "sqlite":
        import sqlite3

        return sqlite3.connect(url.removeprefix("file:"), check_same_thread=False)

    if driver == "libsql":
        import libsql

        return libsql.connect(database=url, auth_token=token)

    import socket

    import turso_serverless

    # У turso_serverless нет таймаута в urlopen — ставим сокетный лимит,
    # чтобы зависший HTTP-запрос не держал поток бесконечно.
    socket.setdefaulttimeout(_remote_timeout())
    return turso_serverless.connect(url, auth_token=token)


def _sync_execute(conn, sql: str, params):
    cursor = conn.execute(sql, params)
    try:
        rows = cursor.fetchall()
    except Exception:
        rows = []
    lastrowid = getattr(cursor, "lastrowid", None)
    if lastrowid is None:
        lastrowid = getattr(cursor, "last_insert_rowid", None)
    try:
        cursor.close()
    except Exception:
        pass
    return rows, lastrowid


class _RemoteCursor:
    """Курсор-обёртка над уже материализованными строками удалённой БД."""

    def __init__(self, rows: list, lastrowid):
        self._rows = list(rows)
        self.lastrowid = lastrowid

    async def fetchone(self):
        if not self._rows:
            return None
        return self._rows.pop(0)

    async def fetchall(self):
        rows = self._rows
        self._rows = []
        return rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _RemoteExecute:
    """Awaitable + async-context-manager в одном объекте, как у aiosqlite."""

    def __init__(self, connection: "_RemoteConnection", sql: str, params):
        self._connection = connection
        self._sql = sql
        self._params = params
        self._cursor: _RemoteCursor | None = None

    def _run_sync(self):
        conn = self._connection._ensure_sync_conn()
        return _sync_execute(conn, self._sql, self._params)

    async def _run(self) -> _RemoteCursor:
        rows, lastrowid = await asyncio.wait_for(
            asyncio.to_thread(self._run_sync),
            timeout=_remote_timeout(),
        )
        self._cursor = _RemoteCursor(rows, lastrowid)
        return self._cursor

    def __await__(self):
        result = yield from self._run().__await__()
        return result

    async def __aenter__(self) -> _RemoteCursor:
        return await self._run()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _RemoteConnection:
    """Асинхронная обёртка над синхронным драйвером Turso/libSQL."""

    def __init__(self):
        self._sync_conn = None

    def _ensure_sync_conn(self):
        if self._sync_conn is None:
            self._sync_conn = _create_sync_connection()
        return self._sync_conn

    def execute(self, sql: str, params=()):
        return _RemoteExecute(self, sql, params)

    async def commit(self) -> None:
        await asyncio.wait_for(
            asyncio.to_thread(self._ensure_sync_conn().commit),
            timeout=_remote_timeout(),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._sync_conn is not None:
            conn = self._sync_conn
            self._sync_conn = None
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(conn.close),
                    timeout=min(5, _remote_timeout()),
                )
            except Exception:
                pass
        return False


def _connect_db():
    """Локальный aiosqlite или удалённая Turso — по env-переменным."""
    if _is_remote_db_configured():
        return _RemoteConnection()
    return aiosqlite.connect(DB_NAME)


async def init_db():
    """Создаёт таблицу users и выполняет миграцию если нужно."""
    async with _connect_db() as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                status TEXT DEFAULT 'free',
                premium_until INTEGER DEFAULT 0,
                generations_left INTEGER DEFAULT 1,
                last_reset TEXT,
                subscription_until INTEGER DEFAULT 0,
                processed_charge_ids TEXT DEFAULT '[]',
                referred_by BIGINT DEFAULT 0,
                referral_reward_claimed INTEGER DEFAULT 0
            )
            """
        )

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id BIGINT NOT NULL,
                prompt TEXT NOT NULL,
                post_text TEXT NOT NULL,
                edits_count INTEGER DEFAULT 0,
                created_at INTEGER DEFAULT 0
            )
            """
        )

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                days INTEGER NOT NULL,
                is_active INTEGER DEFAULT 1,
                activations_limit INTEGER DEFAULT 0,
                activations_count INTEGER DEFAULT 0,
                created_by BIGINT,
                created_at INTEGER DEFAULT 0
            )
            """
        )

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS promo_activations (
                user_id BIGINT NOT NULL,
                code TEXT NOT NULL,
                activated_at INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, code)
            )
            """
        )

        # Миграция: добавляемissing колонки если таблица уже существовала со старой структурой
        columns = await _get_table_columns(db)
        if "status" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN status TEXT DEFAULT 'free'")
        if "premium_until" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN premium_until INTEGER DEFAULT 0")
        if "generations_left" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN generations_left INTEGER DEFAULT 1")
        if "last_reset" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN last_reset TEXT")
        if "subscription_until" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN subscription_until INTEGER DEFAULT 0")
        if "processed_charge_ids" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN processed_charge_ids TEXT DEFAULT '[]'")
        if "referred_by" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN referred_by BIGINT DEFAULT 0")
        if "referral_reward_claimed" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN referral_reward_claimed INTEGER DEFAULT 0")

        await db.commit()


async def _get_table_columns(db) -> list:
    """Возвращает список имён колонок таблицы users."""
    async with db.execute("PRAGMA table_info(users)") as cursor:
        rows = await cursor.fetchall()
    return [row[1] for row in rows]


async def get_or_create_user(user_id: int, username: str | None) -> dict:
    """
    Возвращает данные пользователя. Если пользователя нет — создаёт его
    со статусом 'free' и 1 генерацией на день.
    """
    today = date.today().isoformat()
    now = int(time.time())

    async with _connect_db() as db:
        async with db.execute(
            "SELECT user_id, username, status, premium_until, generations_left, last_reset, subscription_until, processed_charge_ids, referred_by, referral_reward_claimed FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            await db.execute(
                "INSERT INTO users (user_id, username, status, premium_until, generations_left, last_reset, subscription_until, processed_charge_ids, referred_by, referral_reward_claimed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, username, 'free', 0, 1, today, 0, '[]', 0, 0),
            )
            await db.commit()
            return {
                "user_id": user_id,
                "username": username,
                "status": "free",
                "premium_until": 0,
                "generations_left": 1,
                "last_reset": today,
                "subscription_until": 0,
                "processed_charge_ids": [],
                "referred_by": 0,
                "referral_reward_claimed": 0,
            }

        (_, username_db, status, premium_until, generations_left,
         last_reset, subscription_until, processed_charge_ids_raw,
         referred_by, referral_reward_claimed) = row

        # Проверяем истёк ли платный статус (старый premium_until)
        is_premium_active = (premium_until or 0) > now or (subscription_until or 0) > now

        if status == 'blogger' and not is_premium_active:
            await db.execute(
                "UPDATE users SET status = 'free', premium_until = 0, subscription_until = 0, generations_left = 1 WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()
            status = 'free'
            premium_until = 0
            subscription_until = 0
            generations_left = 1
        elif status != 'blogger' and is_premium_active:
            generations_left = max(generations_left or 0, 10)
            await db.execute(
                "UPDATE users SET status = 'blogger', generations_left = ? WHERE user_id = ?",
                (generations_left, user_id),
            )
            await db.commit()
            status = 'blogger'

        try:
            processed_ids = json.loads(processed_charge_ids_raw) if processed_charge_ids_raw else []
        except json.JSONDecodeError:
            processed_ids = []

        return {
            "user_id": user_id,
            "username": username_db,
            "status": status,
            "premium_until": premium_until,
            "generations_left": generations_left,
            "last_reset": last_reset,
            "subscription_until": subscription_until,
            "processed_charge_ids": processed_ids,
            "referred_by": referred_by or 0,
            "referral_reward_claimed": referral_reward_claimed or 0,
        }


async def check_and_reset_daily_limits(user_id: int) -> None:
    """
    Проверяет, прошли ли сутки с последнего сброса.
    Если прошли — сбрасывает лимиты в зависимости от статуса.
    """
    today = date.today().isoformat()
    now = int(time.time())

    async with _connect_db() as db:
        async with db.execute(
            "SELECT status, premium_until, subscription_until, generations_left, last_reset FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return

        status, premium_until, subscription_until, generations_left, last_reset = row

        # Если сброса ещё не было сегодня — ничего не делаем
        if last_reset == today:
            return

        # Проверяем истёк ли премиум (старый или stars)
        is_premium_active = (
            (status == 'blogger' and premium_until > now) or
            (status == 'blogger' and subscription_until > now)
        )

        if is_premium_active:
            await db.execute(
                "UPDATE users SET generations_left = 10, last_reset = ? WHERE user_id = ?",
                (today, user_id),
            )
        else:
            await db.execute(
                "UPDATE users SET generations_left = 1, last_reset = ? WHERE user_id = ?",
                (today, user_id),
            )

        await db.commit()


async def reduce_generation(user_id: int) -> None:
    """Уменьшает generations_left на 1. Админу не уменьшает."""
    if user_id == ADMIN_ID:
        return

    async with _connect_db() as db:
        await db.execute(
            "UPDATE users SET generations_left = generations_left - 1 WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()


async def set_user_premium(user_id: int, days: int = 30) -> None:
    """
    Активирует премиум-подписку (старый способ через UAH).
    Меняет status на 'blogger', прибавляет дни к premium_until, ставит generations_left = 10.
    """
    now = int(time.time())
    premium_until = now + (days * 24 * 60 * 60)

    async with _connect_db() as db:
        await db.execute(
            "UPDATE users SET status = 'blogger', premium_until = ?, generations_left = 10 WHERE user_id = ?",
            (premium_until, user_id),
        )
        await db.commit()


async def set_user_subscription_stars(user_id: int, days: int) -> None:
    """
    Активирует или продлевает Stars-подписку.
    Если подписка уже активна — прибавляет срок к существующей дате истечения.
    """
    now = int(time.time())
    duration_seconds = days * 24 * 60 * 60

    async with _connect_db() as db:
        async with db.execute(
            "SELECT subscription_until FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        current_until = row[0] if row else 0

        # Если подписка ещё активна — прибавляем к текущей дате истечения
        if current_until > now:
            new_until = current_until + duration_seconds
        else:
            new_until = now + duration_seconds

        await db.execute(
            "UPDATE users SET status = 'blogger', subscription_until = ?, generations_left = 10 WHERE user_id = ?",
            (new_until, user_id),
        )
        await db.commit()


async def has_active_subscription(user_id: int) -> bool:
    """Проверяет, есть ли у пользователя активная подписка (любого типа)."""
    now = int(time.time())
    async with _connect_db() as db:
        async with db.execute(
            "SELECT status, premium_until, subscription_until FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
    if row is None:
        return False
    status, premium_until, subscription_until = row
    return status == 'blogger' and (premium_until > now or subscription_until > now)


async def is_charge_id_processed(charge_id: str) -> tuple[bool, int | None]:
    """Проверяет, был ли charge_id уже обработан. Возвращает (обработан, user_id)."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT user_id, processed_charge_ids FROM users",
        ) as cursor:
            rows = await cursor.fetchall()

    for user_id, ids_json in rows:
        try:
            ids = json.loads(ids_json) if ids_json else []
            if charge_id in ids:
                return True, user_id
        except (json.JSONDecodeError, TypeError):
            continue
    return False, None


async def mark_charge_id_processed(user_id: int, charge_id: str) -> None:
    """Добавляет charge_id в список обработанных для пользователя."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT processed_charge_ids FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        ids = []
        if row and row[0]:
            try:
                ids = json.loads(row[0])
            except json.JSONDecodeError:
                ids = []

        if charge_id not in ids:
            ids.append(charge_id)
            await db.execute(
                "UPDATE users SET processed_charge_ids = ? WHERE user_id = ?",
                (json.dumps(ids), user_id),
            )
            await db.commit()


async def save_post(user_id: int, prompt: str, post_text: str) -> int:
    """Сохраняет сгенерированный пост и возвращает его id."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "INSERT INTO posts (user_id, prompt, post_text, edits_count, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, prompt, post_text, 0, int(time.time())),
        )
        await db.commit()
        return cursor.lastrowid


async def get_post(post_id: int) -> dict | None:
    """Возвращает пост по id или None."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT id, user_id, prompt, post_text, edits_count, created_at FROM posts WHERE id = ?",
            (post_id,),
        ) as cursor:
            row = await cursor.fetchone()

    if row is None:
        return None

    return {
        "id": row[0],
        "user_id": row[1],
        "prompt": row[2],
        "post_text": row[3],
        "edits_count": row[4],
        "created_at": row[5],
    }


async def update_post_text(post_id: int, post_text: str) -> None:
    """Обновляет текст поста после правки и увеличивает счётчик правок."""
    async with _connect_db() as db:
        await db.execute(
            "UPDATE posts SET post_text = ?, edits_count = edits_count + 1 WHERE id = ?",
            (post_text, post_id),
        )
        await db.commit()


async def get_user_posts(user_id: int, limit: int = 10, offset: int = 0) -> list:
    """Возвращает посты пользователя, последние сверху."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT id, user_id, prompt, post_text, edits_count, created_at FROM posts WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ) as cursor:
            rows = await cursor.fetchall()

    return [
        {
            "id": row[0],
            "user_id": row[1],
            "prompt": row[2],
            "post_text": row[3],
            "edits_count": row[4],
            "created_at": row[5],
        }
        for row in rows
    ]


async def get_user_posts_count(user_id: int) -> int:
    """Считает количество сохранённых постов пользователя."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM posts WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

    return row[0] if row else 0


async def attach_referrer(user_id: int, referrer_id: int) -> bool:
    """Привязывает нового пользователя к пригласившему. Только один раз и не себя."""
    if user_id == referrer_id:
        return False

    async with _connect_db() as db:
        async with db.execute(
            "SELECT referred_by FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row[0]:
            return False

        async with db.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (referrer_id,),
        ) as cursor:
            referrer = await cursor.fetchone()
        if referrer is None:
            return False

        await db.execute(
            "UPDATE users SET referred_by = ? WHERE user_id = ?",
            (referrer_id, user_id),
        )
        await db.commit()
        return True


async def claim_referral_reward(user_id: int) -> int:
    """После первой генерации помечает награду выданной. Возвращает id пригласившего или 0."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT referred_by, referral_reward_claimed FROM users WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None or not row[0] or row[1]:
            return 0

        referrer_id = row[0]
        await db.execute(
            "UPDATE users SET referral_reward_claimed = 1 WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()
        return referrer_id


async def add_generations(user_id: int, amount: int) -> None:
    """Добавляет генерации сверх дневного лимита (реферальные бонусы)."""
    if amount <= 0:
        return

    async with _connect_db() as db:
        await db.execute(
            "UPDATE users SET generations_left = COALESCE(generations_left, 0) + ? WHERE user_id = ?",
            (amount, user_id),
        )
        await db.commit()


async def create_promo_code(
    code: str,
    days: int,
    created_by: int,
    activations_limit: int = 0,
) -> bool:
    """Создаёт промокод. False, если код уже существует."""
    code = code.strip().upper()

    async with _connect_db() as db:
        async with db.execute(
            "SELECT code FROM promo_codes WHERE code = ?",
            (code,),
        ) as cursor:
            if await cursor.fetchone() is not None:
                return False

        await db.execute(
            "INSERT INTO promo_codes (code, days, is_active, activations_limit, activations_count, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (code, days, 1, activations_limit, 0, created_by, int(time.time())),
        )
        await db.commit()
        return True


async def activate_promo_code(code: str, user_id: int) -> tuple[str, int]:
    """
    Активирует промокод пользователю.
    Возвращает (статус, дней): ok / not_found / inactive / already / exhausted.
    activations_limit=0 означает безлимитное количество активаций.
    """
    code = code.strip().upper()
    days = 0

    async with _connect_db() as db:
        async with db.execute(
            "SELECT days, is_active, activations_limit, activations_count FROM promo_codes WHERE code = ?",
            (code,),
        ) as cursor:
            promo = await cursor.fetchone()
        if promo is None:
            return "not_found", 0

        promo_days, is_active, activations_limit, activations_count = promo
        if not is_active:
            return "inactive", 0
        if activations_limit and activations_count >= activations_limit:
            return "exhausted", 0

        async with db.execute(
            "SELECT user_id FROM promo_activations WHERE user_id = ? AND code = ?",
            (user_id, code),
        ) as cursor:
            if await cursor.fetchone() is not None:
                return "already", 0

        await db.execute(
            "INSERT INTO promo_activations (user_id, code, activated_at) VALUES (?, ?, ?)",
            (user_id, code, int(time.time())),
        )
        await db.execute(
            "UPDATE promo_codes SET activations_count = activations_count + 1 WHERE code = ?",
            (code,),
        )
        await db.commit()
        days = promo_days

    await set_user_subscription_stars(user_id, days)
    return "ok", days


async def get_promo_codes(limit: int = 20) -> list:
    """Список промокодов для админа, свежие сверху."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT code, days, is_active, activations_limit, activations_count, created_by, created_at FROM promo_codes ORDER BY created_at DESC, code ASC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()

    return [
        {
            "code": row[0],
            "days": row[1],
            "is_active": row[2],
            "activations_limit": row[3],
            "activations_count": row[4],
            "created_by": row[5],
            "created_at": row[6],
        }
        for row in rows
    ]


async def get_all_users() -> list:
    """Возвращает список всех пользователей для админа."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT user_id, username, status, premium_until, generations_left, last_reset, subscription_until, processed_charge_ids, referred_by, referral_reward_claimed FROM users ORDER BY user_id"
        ) as cursor:
            rows = await cursor.fetchall()

    return [
        {
            "user_id": row[0],
            "username": row[1],
            "status": row[2],
            "premium_until": row[3],
            "generations_left": row[4],
            "last_reset": row[5],
            "subscription_until": row[6],
            "processed_charge_ids": json.loads(row[7]) if row[7] else [],
            "referred_by": row[8] or 0,
            "referral_reward_claimed": row[9] or 0,
        }
        for row in rows
    ]