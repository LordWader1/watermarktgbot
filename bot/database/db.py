"""Async database abstraction supporting MongoDB (Motor) with an aiosqlite fallback."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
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
BOT_CONFIG_KEY = "global"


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


def _default_force_sub_channels() -> list[str]:
    raw = settings.FORCE_SUB_CHANNEL.strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass
class BotSettings:
    """Global bot-level settings manageable by the admin after deployment."""

    force_sub_channels: list[str] = field(default_factory=list)
    force_sub_premium_bypass: bool = False
    free_daily_limit: int = FREE_DAILY_LIMIT
    free_max_file_mb: int = 0  # 0 = use global settings.MAX_FILE_SIZE
    free_max_queue: int = 0  # 0 = use global settings.MAX_USER_QUEUE

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotSettings:
        raw_channels = data.get("force_sub_channels", [])
        channels = [str(ch).strip() for ch in raw_channels if str(ch).strip()]
        return cls(
            force_sub_channels=channels,
            force_sub_premium_bypass=bool(data.get("force_sub_premium_bypass", False)),
            free_daily_limit=max(0, int(data.get("free_daily_limit", FREE_DAILY_LIMIT))),
            free_max_file_mb=max(0, int(data.get("free_max_file_mb", 0))),
            free_max_queue=max(0, int(data.get("free_max_queue", 0))),
        )


class Database:
    """Unified async repository using Motor when MONGO_URI is set, else SQLite."""

    def __init__(self) -> None:
        self._mongo_client: AsyncIOMotorClient | None = None
        self._mongo_db: AsyncIOMotorDatabase | None = None
        self._sqlite_conn: aiosqlite.Connection | None = None
        self._using_mongo: bool = bool(settings.MONGO_URI)
        self._bot_settings_cache: BotSettings | None = None

    async def connect(self) -> None:
        """Initialize the underlying database connection and indexes."""
        if self._using_mongo:
            logger.info("Connecting to MongoDB...")
            self._mongo_client = AsyncIOMotorClient(
                settings.MONGO_URI, serverSelectionTimeoutMS=5000
            )
            self._mongo_db = self._mongo_client[settings.DB_NAME]
            await self._mongo_db.users.create_index("user_id", unique=True)
            await self._mongo_db.bot_config.create_index("key", unique=True)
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
            await self._sqlite_conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_config (
                    key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                )
                """
            )
            await self._sqlite_conn.commit()
        self._bot_settings_cache = None

    async def close(self) -> None:
        """Close open database connections cleanly."""
        self._bot_settings_cache = None
        if self._mongo_client is not None:
            self._mongo_client.close()
            logger.info("Closed MongoDB connection.")
        if self._sqlite_conn is not None:
            await self._sqlite_conn.close()
            logger.info("Closed SQLite connection.")

    async def get_bot_settings(self) -> BotSettings:
        """Fetch global bot configuration, seeding from env defaults on first run."""
        if self._bot_settings_cache is not None:
            return self._bot_settings_cache

        if self._using_mongo and self._mongo_db is not None:
            doc = await self._mongo_db.bot_config.find_one({"key": BOT_CONFIG_KEY})
            if doc:
                cfg = BotSettings.from_dict(doc)
            else:
                cfg = BotSettings(force_sub_channels=_default_force_sub_channels())
                payload = {"key": BOT_CONFIG_KEY, **cfg.to_dict()}
                await self._mongo_db.bot_config.insert_one(payload)
            self._bot_settings_cache = cfg
            return cfg

        assert self._sqlite_conn is not None
        async with self._sqlite_conn.execute(
            "SELECT payload FROM bot_config WHERE key = ?", (BOT_CONFIG_KEY,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                cfg = BotSettings.from_dict(json.loads(row[0]))
            else:
                cfg = BotSettings(force_sub_channels=_default_force_sub_channels())
                await self._sqlite_conn.execute(
                    "INSERT INTO bot_config (key, payload) VALUES (?, ?)",
                    (BOT_CONFIG_KEY, json.dumps(cfg.to_dict())),
                )
                await self._sqlite_conn.commit()
        self._bot_settings_cache = cfg
        return cfg

    async def update_bot_settings(self, **updates: Any) -> BotSettings:
        """Update global bot configuration fields and persist to database."""
        current = await self.get_bot_settings()
        data = current.to_dict()
        data.update(updates)
        updated = BotSettings.from_dict(data)

        if self._using_mongo and self._mongo_db is not None:
            await self._mongo_db.bot_config.update_one(
                {"key": BOT_CONFIG_KEY},
                {"$set": {"key": BOT_CONFIG_KEY, **updated.to_dict()}},
                upsert=True,
            )
            self._bot_settings_cache = updated
            return updated

        assert self._sqlite_conn is not None
        await self._sqlite_conn.execute(
            "INSERT OR REPLACE INTO bot_config (key, payload) VALUES (?, ?)",
            (BOT_CONFIG_KEY, json.dumps(updated.to_dict())),
        )
        await self._sqlite_conn.commit()
        self._bot_settings_cache = updated
        return updated

    async def add_force_sub_channel(self, channel: str) -> tuple[bool, BotSettings]:
        """Add a channel to the Force-Sub list. Returns (added, updated_settings)."""
        normalized = channel.strip()
        cfg = await self.get_bot_settings()
        existing_lower = {ch.lower() for ch in cfg.force_sub_channels}
        if normalized.lower() in existing_lower:
            return False, cfg
        new_list = [*cfg.force_sub_channels, normalized]
        updated = await self.update_bot_settings(force_sub_channels=new_list)
        return True, updated

    async def remove_force_sub_channel(self, channel: str) -> tuple[bool, BotSettings]:
        """Remove a channel from the Force-Sub list. Returns (removed, updated_settings)."""
        target = channel.strip().lower()
        cfg = await self.get_bot_settings()
        new_list = [ch for ch in cfg.force_sub_channels if ch.lower() != target]
        if len(new_list) == len(cfg.force_sub_channels):
            return False, cfg
        updated = await self.update_bot_settings(force_sub_channels=new_list)
        return True, updated

    async def clear_force_sub_channels(self) -> BotSettings:
        """Remove all Force-Sub channels."""
        return await self.update_bot_settings(force_sub_channels=[])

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

    async def reset_daily_quota(self, user_id: int) -> UserSettings:
        """Reset a user's daily processed count to 0 for today."""
        return await self.update_user(
            user_id, daily_count=0, last_reset_date=_today_utc()
        )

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

        bot_cfg = await self.get_bot_settings()
        daily_limit = max(0, bot_cfg.free_daily_limit)
        remaining = max(0, daily_limit - user.daily_count)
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
        bot_cfg = await self.get_bot_settings()
        daily_limit = max(0, bot_cfg.free_daily_limit)
        return max(0, daily_limit - updated.daily_count)

    async def get_premium_users(self, limit: int = 50) -> list[UserSettings]:
        """Return active premium users sorted by expiry descending."""
        now = time.time()
        users: list[UserSettings] = []
        if self._using_mongo and self._mongo_db is not None:
            cursor = (
                self._mongo_db.users.find({"premium_until": {"$gt": now}})
                .sort("premium_until", -1)
                .limit(limit)
            )
            async for doc in cursor:
                users.append(UserSettings.from_dict(doc))
            return users

        assert self._sqlite_conn is not None
        async with self._sqlite_conn.execute("SELECT payload FROM users") as cursor:
            async for (payload_str,) in cursor:
                data = json.loads(payload_str)
                if float(data.get("premium_until", 0.0)) > now:
                    users.append(UserSettings.from_dict(data))
        users.sort(key=lambda u: u.premium_until, reverse=True)
        return users[:limit]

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
