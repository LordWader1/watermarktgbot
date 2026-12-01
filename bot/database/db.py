"""Async database abstraction supporting MongoDB (Motor) with an aiosqlite fallback."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import aiosqlite
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from bot.config import settings

logger = logging.getLogger(__name__)

VALID_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "center")
VALID_COLORS = ("white", "yellow", "red", "cyan", "green", "black")
VALID_FONT_SIZES = (18, 24, 32, 48, 64)
VALID_OPACITIES = (0.3, 0.5, 0.75, 1.0)

FREE_DAILY_LIMIT = 3


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@dataclass
class UserSettings:
    """Per-user watermark and account state."""

    user_id: int
    watermark_text: str = "Sample Watermark"
    position: str = "bottom-right"
    font_size: int = 28
    color: str = "white"
    opacity: float = 0.75
    moving: bool = False
    banned: bool = False
    created_at: float = 0.0
    premium_until: float = 0.0
    daily_count: int = 0
    last_reset_date: str = ""
    total_processed: int = 0

    @property
    def is_premium(self) -> bool:
        return self.premium_until > time.time()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not data["created_at"]:
            data["created_at"] = time.time()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserSettings:
        return cls(
            user_id=int(data["user_id"]),
            watermark_text=str(data.get("watermark_text", "Sample Watermark")),
            position=str(data.get("position", "bottom-right")),
            font_size=int(data.get("font_size", 28)),
            color=str(data.get("color", "white")),
            opacity=float(data.get("opacity", 0.75)),
            moving=bool(data.get("moving", False)),
            banned=bool(data.get("banned", False)),
            created_at=float(data.get("created_at", time.time())),
            premium_until=float(data.get("premium_until", 0.0)),
            daily_count=int(data.get("daily_count", 0)),
            last_reset_date=str(data.get("last_reset_date", "")),
            total_processed=int(data.get("total_processed", 0)),
        )


class Database:
    """Unified async repository using Motor when MONGO_URI is set, else SQLite."""

    def __init__(self) -> None:
        self._mongo_client: AsyncIOMotorClient | None = None
        self._mongo_db: AsyncIOMotorDatabase | None = None
        self._sqlite_conn: aiosqlite.Connection | None = None
        self._using_mongo: bool = bool(settings.MONGO_URI)

    async def connect(self) -> None:
        """Initialize the underlying database connection and indexes."""
        if self._using_mongo:
            logger.info("Connecting to MongoDB...")
            self._mongo_client = AsyncIOMotorClient(
                settings.MONGO_URI, serverSelectionTimeoutMS=5000
            )
            self._mongo_db = self._mongo_client[settings.DB_NAME]
            await self._mongo_db.users.create_index("user_id", unique=True)
            logger.info("Connected to MongoDB database '%s'.", settings.DB_NAME)
        else:
            logger.warning(
                "MONGO_URI not set. Falling back to local SQLite at '%s'.",
                settings.SQLITE_PATH,
            )
            self._sqlite_conn = await aiosqlite.connect(settings.SQLITE_PATH)
            await self._sqlite_conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL
                )
                """
            )
            await self._sqlite_conn.commit()

    async def close(self) -> None:
        """Close open database connections cleanly."""
        if self._mongo_client is not None:
            self._mongo_client.close()
            logger.info("Closed MongoDB connection.")
        if self._sqlite_conn is not None:
            await self._sqlite_conn.close()
            logger.info("Closed SQLite connection.")

    async def get_user(self, user_id: int) -> UserSettings:
        """Fetch user settings or create default settings if the user is new."""
        if self._using_mongo and self._mongo_db is not None:
            doc = await self._mongo_db.users.find_one({"user_id": user_id})
            if doc:
                return UserSettings.from_dict(doc)
            user = UserSettings(user_id=user_id, created_at=time.time())
            await self._mongo_db.users.insert_one(user.to_dict())
            return user

        assert self._sqlite_conn is not None
        async with self._sqlite_conn.execute(
            "SELECT payload FROM users WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return UserSettings.from_dict(json.loads(row[0]))

        user = UserSettings(user_id=user_id, created_at=time.time())
        await self._sqlite_conn.execute(
            "INSERT INTO users (user_id, payload) VALUES (?, ?)",
            (user_id, json.dumps(user.to_dict())),
        )
        await self._sqlite_conn.commit()
        return user

    async def update_user(self, user_id: int, **updates: Any) -> UserSettings:
        """Update specific fields for a user and return the updated UserSettings."""
        user = await self.get_user(user_id)
        data = user.to_dict()
        data.update(updates)
        updated = UserSettings.from_dict(data)

        if self._using_mongo and self._mongo_db is not None:
            await self._mongo_db.users.update_one(
                {"user_id": user_id}, {"$set": updated.to_dict()}, upsert=True
            )
            return updated

        assert self._sqlite_conn is not None
        await self._sqlite_conn.execute(
            "INSERT OR REPLACE INTO users (user_id, payload) VALUES (?, ?)",
            (user_id, json.dumps(updated.to_dict())),
        )
        await self._sqlite_conn.commit()
        return updated

    async def add_premium(self, user_id: int, days: int) -> float:
        """Grant or extend premium access by `days` and return expiry timestamp."""
        user = await self.get_user(user_id)
        now = time.time()
        base = user.premium_until if user.premium_until > now else now
        new_expiry = base + (days * 86400)
        await self.update_user(user_id, premium_until=new_expiry)
        return new_expiry

    async def remove_premium(self, user_id: int) -> None:
        """Revoke premium access immediately."""
        await self.update_user(user_id, premium_until=0.0)

    async def can_process_file(self, user_id: int) -> tuple[bool, int, bool]:
        """
        Check if a user can watermark a file right now.
        Returns: (allowed, remaining_today, is_premium)
        """
        if user_id == settings.OWNER_ID:
            return True, -1, True

        user = await self.get_user(user_id)
        if user.is_premium:
            return True, -1, True

        today = _today_utc()
        if user.last_reset_date != today:
            user = await self.update_user(user_id, daily_count=0, last_reset_date=today)

        remaining = max(0, FREE_DAILY_LIMIT - user.daily_count)
        return remaining > 0, remaining, False

    async def record_usage(self, user_id: int) -> int:
        """
        Increment daily and total processed counters after a file succeeds.
        Returns remaining free quota today (-1 for premium/owner).
        """
        user = await self.get_user(user_id)
        today = _today_utc()
        new_daily = (user.daily_count + 1) if user.last_reset_date == today else 1
        updated = await self.update_user(
            user_id,
            daily_count=new_daily,
            last_reset_date=today,
            total_processed=user.total_processed + 1,
        )
        if user_id == settings.OWNER_ID or updated.is_premium:
            return -1
        return max(0, FREE_DAILY_LIMIT - updated.daily_count)

    async def get_stats(self) -> tuple[int, int]:
        """Return (total_users, banned_users)."""
        if self._using_mongo and self._mongo_db is not None:
            total = await self._mongo_db.users.count_documents({})
            banned = await self._mongo_db.users.count_documents({"banned": True})
            return total, banned

        assert self._sqlite_conn is not None
        total = 0
        banned = 0
        async with self._sqlite_conn.execute("SELECT payload FROM users") as cursor:
            async for (payload_str,) in cursor:
                total += 1
                if json.loads(payload_str).get("banned"):
                    banned += 1
        return total, banned

    async def get_premium_count(self) -> int:
        """Return count of users with active premium subscriptions."""
        now = time.time()
        if self._using_mongo and self._mongo_db is not None:
            return await self._mongo_db.users.count_documents(
                {"premium_until": {"$gt": now}}
            )

        assert self._sqlite_conn is not None
        count = 0
        async with self._sqlite_conn.execute("SELECT payload FROM users") as cursor:
            async for (payload_str,) in cursor:
                if float(json.loads(payload_str).get("premium_until", 0.0)) > now:
                    count += 1
        return count

    async def iter_user_ids(self) -> AsyncIterator[int]:
        """Yield all registered user IDs for broadcasting."""
        if self._using_mongo and self._mongo_db is not None:
            async for doc in self._mongo_db.users.find({}, {"user_id": 1}):
                yield int(doc["user_id"])
            return

        assert self._sqlite_conn is not None
        async with self._sqlite_conn.execute("SELECT user_id FROM users") as cursor:
            async for (uid,) in cursor:
                yield int(uid)


db = Database()
