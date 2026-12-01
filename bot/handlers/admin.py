"""Owner-only administration handlers: /admin panel, /stats, premium management, /broadcast, /ban, and /unban."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, UserIsBlocked
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import settings
from bot.database import db
from bot.database.db import FREE_DAILY_LIMIT
from bot.services.queue import job_queue
from bot.utils.disk import get_free_disk_bytes
from bot.utils.helpers import humanbytes, time_formatter

logger = logging.getLogger(__name__)
BOT_START_TIME = time.monotonic()

# Tracks pending interactive input from OWNER_ID: {"add30", "add60", "rem", "info"}
_pending_action: dict[int, str] = {}


def _admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⭐ Add 30d Premium", callback_data="adm:add30"),
                InlineKeyboardButton("👑 Add 60d Premium", callback_data="adm:add60"),
            ],
            [
                InlineKeyboardButton("❌ Remove Premium", callback_data="adm:rem"),
                InlineKeyboardButton("🔍 User Info", callback_data="adm:info"),
            ],
            [InlineKeyboardButton("📊 Refresh Stats", callback_data="adm:stats")],
        ]
    )


def _format_expiry(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


async def _build_stats_text() -> str:
    total_users, banned_users = await db.get_stats()
    premium_users = await db.get_premium_count()
    running_jobs, queued_jobs = job_queue.get_counts()
    free_disk = get_free_disk_bytes()
    uptime = time_formatter(time.monotonic() - BOT_START_TIME)

    return (
        "📊 **Bot System Statistics**\n\n"
        f"👥 **Total Users:** `{total_users}`\n"
        f"⭐ **Active Premium:** `{premium_users}`\n"
        f"🚫 **Banned Users:** `{banned_users}`\n"
        f"⚙️ **Running Jobs:** `{running_jobs} / {settings.MAX_CONCURRENT_JOBS}`\n"
        f"🕒 **Queued Jobs:** `{queued_jobs}`\n"
        f"💾 **Free Disk Space:** `{humanbytes(free_disk)}`\n"
        f"⏱ **Uptime:** `{uptime}`"
    )


def register_admin_handlers(app: Client) -> None:
    """Register owner-only commands and admin panel callbacks."""
    owner_filter = filters.user(settings.OWNER_ID) & filters.private
    pending_filter = filters.create(
        lambda _, __, m: bool(m.from_user and m.from_user.id in _pending_action)
    )

    @app.on_message(filters.command("stats") & owner_filter)
    async def stats_handler(_: Client, message: Message) -> None:
        await message.reply_text(await _build_stats_text(), quote=True)

    @app.on_message(filters.command("admin") & owner_filter)
    async def admin_panel_handler(_: Client, message: Message) -> None:
        _pending_action.pop(message.from_user.id, None)
        await message.reply_text(
            "🛠 **Admin Control Panel**\nSelect an action below:",
            reply_markup=_admin_keyboard(),
            quote=True,
        )

    @app.on_message(filters.command("addprem") & owner_filter)
    async def addprem_cmd(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await message.reply_text(
                "⚠️ **Usage:** `/addprem <user_id> [30|60]`", quote=True
            )
            return
        target_id = int(parts[1])
        days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
        expiry = await db.add_premium(target_id, days)
        await message.reply_text(
            f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
            f"📅 **Expires:** `{_format_expiry(expiry)}`",
            quote=True,
        )

    @app.on_message(filters.command("removeprem") & owner_filter)
    async def removeprem_cmd(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await message.reply_text(
                "⚠️ **Usage:** `/removeprem <user_id>`", quote=True
            )
            return
        target_id = int(parts[1])
        await db.remove_premium(target_id)
        await message.reply_text(
            f"❌ Removed Premium from `{target_id}`.", quote=True
        )

    @app.on_callback_query(filters.regex(r"^adm:") & filters.user(settings.OWNER_ID))
    async def admin_callback_handler(_: Client, query: CallbackQuery) -> None:
        action = query.data.split(":", 1)[1]
        owner_id = query.from_user.id
        await query.answer()

        if action == "stats":
            _pending_action.pop(owner_id, None)
            await query.message.edit_text(
                await _build_stats_text(), reply_markup=_admin_keyboard()
            )
            return

        if action == "cancel":
            _pending_action.pop(owner_id, None)
            await query.message.edit_text(
                "🛠 **Admin Control Panel**\nSelect an action below:",
                reply_markup=_admin_keyboard(),
            )
            return

        prompts = {
            "add30": "⭐ Send the **User ID** (or forward a message from them) to grant **30 days** of Premium:",
            "add60": "👑 Send the **User ID** (or forward a message from them) to grant **60 days** of Premium:",
            "rem": "❌ Send the **User ID** (or forward a message from them) to remove Premium:",
            "info": "🔍 Send the **User ID** (or forward a message from them) to view plan & daily quota:",
        }
        if action in prompts:
            _pending_action[owner_id] = action
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 Cancel", callback_data="adm:cancel")]]
            )
            await query.message.edit_text(prompts[action], reply_markup=cancel_kb)

    @app.on_message(owner_filter & pending_filter & ~filters.regex(r"^/"))
    async def admin_input_handler(_: Client, message: Message) -> None:
        owner_id = message.from_user.id
        action = _pending_action.get(owner_id)
        if not action:
            return

        target_id: int | None = None
        if message.forward_from:
            target_id = message.forward_from.id
        elif message.text and message.text.strip().isdigit():
            target_id = int(message.text.strip())

        if not target_id:
            await message.reply_text(
                "⚠️ Send a valid numeric **User ID** or forward a message from that user.",
                quote=True,
            )
            return

        _pending_action.pop(owner_id, None)

        if action in ("add30", "add60"):
            days = 30 if action == "add30" else 60
            expiry = await db.add_premium(target_id, days)
            await message.reply_text(
                f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
                f"📅 **Expires:** `{_format_expiry(expiry)}`",
                reply_markup=_admin_keyboard(),
                quote=True,
            )
        elif action == "rem":
            await db.remove_premium(target_id)
            await message.reply_text(
                f"❌ Removed Premium from `{target_id}`.",
                reply_markup=_admin_keyboard(),
                quote=True,
            )
        elif action == "info":
            user = await db.get_user(target_id)
            if user.is_premium:
                plan = f"⭐ Premium (expires `{_format_expiry(user.premium_until)}`)"
                quota = "Unlimited"
            else:
                plan = "🆓 Free Tier"
                quota = f"`{user.daily_count} / {FREE_DAILY_LIMIT}` used today"

            await message.reply_text(
                f"👤 **User `{target_id}`**\n\n"
                f"• **Plan:** {plan}\n"
                f"• **Daily Quota:** {quota}\n"
                f"• **Total Processed:** `{user.total_processed}`\n"
                f"• **Banned:** `{'Yes' if user.banned else 'No'}`",
                reply_markup=_admin_keyboard(),
                quote=True,
            )

    @app.on_message(filters.command("ban") & owner_filter)
    async def ban_handler(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await message.reply_text("⚠️ **Usage:** `/ban <user_id>`", quote=True)
            return
        target_id = int(parts[1])
        await db.update_user(target_id, banned=True)
        job_queue.cancel_user_jobs(target_id)
        await message.reply_text(f"🚫 User `{target_id}` has been banned.", quote=True)

    @app.on_message(filters.command("unban") & owner_filter)
    async def unban_handler(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await message.reply_text("⚠️ **Usage:** `/unban <user_id>`", quote=True)
            return
        target_id = int(parts[1])
        await db.update_user(target_id, banned=False)
        await message.reply_text(f"✅ User `{target_id}` has been unbanned.", quote=True)

    @app.on_message(filters.command("broadcast") & owner_filter)
    async def broadcast_handler(_: Client, message: Message) -> None:
        if not message.reply_to_message:
            await message.reply_text(
                "⚠️ Reply to any message with `/broadcast` to send it to all users.",
                quote=True,
            )
            return

        status = await message.reply_text("📣 **Starting broadcast...**", quote=True)
        sent = 0
        failed = 0

        async for uid in db.iter_user_ids():
            try:
                await message.reply_to_message.copy(chat_id=uid)
                sent += 1
                await asyncio.sleep(0.05)
            except FloodWait as fw:
                await asyncio.sleep(fw.value + 1)
                try:
                    await message.reply_to_message.copy(chat_id=uid)
                    sent += 1
                except Exception:
                    failed += 1
            except (UserIsBlocked, InputUserDeactivated):
                failed += 1
            except Exception as exc:
                logger.debug("Broadcast error for %d: %s", uid, exc)
                failed += 1

        await status.edit_text(
            f"✅ **Broadcast Complete**\n\n"
            f"• **Delivered:** `{sent}`\n"
            f"• **Failed / Blocked:** `{failed}`"
        )
