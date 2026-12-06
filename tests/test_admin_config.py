"""Unit tests for dynamic BotSettings, Force-Sub management, and normal user limits."""

import asyncio
from dataclasses import replace
from pathlib import Path

from bot.config import settings
from bot.database.db import BotSettings, Database
from bot.handlers.admin import _normalize_channel_input
from bot.utils.decorators import parse_chat_ref


def test_bot_settings_serialization_roundtrip() -> None:
    cfg = BotSettings(
        force_sub_channels=["@TestChannel", "-1001234567890"],
        force_sub_premium_bypass=True,
        free_daily_limit=5,
        free_max_file_mb=500,
        free_max_queue=1,
    )
    restored = BotSettings.from_dict(cfg.to_dict())
    assert restored == cfg


def test_channel_normalization_and_parse_ref() -> None:
    assert _normalize_channel_input("@MyChan") == "@MyChan"
    assert _normalize_channel_input("https://t.me/MyChan/") == "@MyChan"
    assert _normalize_channel_input("t.me/MyChan") == "@MyChan"
    assert _normalize_channel_input("-1001999888777") == "-1001999888777"
    assert _normalize_channel_input("bad") is None

    assert parse_chat_ref("-1001999888777") == -1001999888777
    assert parse_chat_ref("@MyChan") == "@MyChan"


def test_sqlite_bot_settings_and_limits(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "test_bot.sqlite3"
    test_settings = replace(
        settings,
        MONGO_URI="",
        SQLITE_PATH=str(db_file),
        FORCE_SUB_CHANNEL="@InitialChan",
        OWNER_ID=99999,
    )
    monkeypatch.setattr("bot.database.db.settings", test_settings)

    async def scenario() -> None:
        repo = Database()
        await repo.connect()
        try:
            # Seeded from FORCE_SUB_CHANNEL on first fetch
            cfg = await repo.get_bot_settings()
            assert cfg.force_sub_channels == ["@InitialChan"]
            assert cfg.free_daily_limit == 3

            # Add / deduplicate / remove Force-Sub channels
            added, cfg = await repo.add_force_sub_channel("@SecondChan")
            assert added is True
            assert cfg.force_sub_channels == ["@InitialChan", "@SecondChan"]

            dup_added, _ = await repo.add_force_sub_channel("@secondchan")
            assert dup_added is False

            removed, cfg = await repo.remove_force_sub_channel("@InitialChan")
            assert removed is True
            assert cfg.force_sub_channels == ["@SecondChan"]

            cfg = await repo.clear_force_sub_channels()
            assert cfg.force_sub_channels == []

            # Control normal user daily limit
            await repo.update_bot_settings(
                free_daily_limit=2, free_max_file_mb=250, free_max_queue=1
            )
            allowed, remaining, is_prem = await repo.can_process_file(1001)
            assert (allowed, remaining, is_prem) == (True, 2, False)

            rem = await repo.record_usage(1001)
            assert rem == 1
            rem = await repo.record_usage(1001)
            assert rem == 0

            allowed, remaining, is_prem = await repo.can_process_file(1001)
            assert (allowed, remaining, is_prem) == (False, 0, False)

            # Reset user quota
            await repo.reset_daily_quota(1001)
            allowed, remaining, _ = await repo.can_process_file(1001)
            assert (allowed, remaining) == (True, 2)

            # Premium user bypasses daily limit and appears in get_premium_users
            await repo.add_premium(1001, 30)
            allowed, remaining, is_prem = await repo.can_process_file(1001)
            assert (allowed, remaining, is_prem) == (True, -1, True)

            prem_list = await repo.get_premium_users()
            assert [u.user_id for u in prem_list] == [1001]

            await repo.remove_premium(1001)
            prem_list = await repo.get_premium_users()
            assert prem_list == []
        finally:
            await repo.close()

    asyncio.run(scenario())
