"""Owner-only administration handlers: interactive /admin panel, Force-Sub, Premium, Limits, and user management."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, MessageNotModified, UserIsBlocked
from pyrogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import settings
from bot.database import BotSettings, db
from bot.services.queue import job_queue
from bot.utils.decorators import parse_chat_ref
from bot.utils.disk import get_free_disk_bytes
from bot.utils.helpers import humanbytes, time_formatter

logger = logging.getLogger(__name__)
BOT_START_TIME = time.monotonic()

# Tracks pending interactive input from OWNER_ID
_pending_action: dict[int, str] = {}

USER_BOT_COMMANDS = [
    BotCommand("start", "Start the bot and view quick guide"),
    BotCommand("setwatermark", "Set your custom watermark text"),
    BotCommand("settings", "Customize position, size, color & opacity"),
    BotCommand("preview", "Generate a sample watermark preview"),
    BotCommand("cancel", "Cancel your active or queued video jobs"),
    BotCommand("help", "Show help and available commands"),
]

ADMIN_BOT_COMMANDS = USER_BOT_COMMANDS + [
    BotCommand("admin", "Open interactive Admin Control Panel"),
    BotCommand("stats", "View bot statistics and limits"),
    BotCommand("fsub", "View Force-Sub channels"),
    BotCommand("addfsub", "Add a Force-Sub channel"),
    BotCommand("delfsub", "Remove a Force-Sub channel"),
    BotCommand("addprem", "Grant premium to a user"),
    BotCommand("removeprem", "Revoke premium from a user"),
    BotCommand("premusers", "List active premium users"),
    BotCommand("setlimit", "Set normal users daily video limit"),
    BotCommand("setsize", "Set normal users max file size (MB)"),
    BotCommand("setqueue", "Set normal users max queue limit"),
    BotCommand("resetquota", "Reset a user's daily quota"),
    BotCommand("userinfo", "Inspect a user's plan and quota"),
    BotCommand("ban", "Ban a user"),
    BotCommand("unban", "Unban a user"),
    BotCommand("broadcast", "Broadcast replied message to all users"),
    BotCommand("adminhelp", "Show all admin commands"),
]

ADMIN_COMMANDS_TEXT = (
    "📜 **Admin Commands Reference**\n\n"
    "**Control Panel:**\n"
    "• `/admin` or `/panel` — Open interactive Admin Panel\n"
    "• `/stats` — Live bot & system statistics\n"
    "• `/adminhelp` — Show this command list\n\n"
    "**Force Subscribe:**\n"
    "• `/fsub` — View current Force-Sub channels\n"
    "• `/addfsub <@channel or -100ID>` — Add a Force-Sub channel\n"
    "• `/delfsub <@channel or -100ID or all>` — Remove channel(s)\n\n"
    "**Premium Users:**\n"
    "• `/addprem <user_id|@user> [days]` — Grant/extend premium (default 30d)\n"
    "• `/removeprem <user_id|@user>` — Revoke premium access\n"
    "• `/premusers` — List active premium users\n\n"
    "**Normal User Limits:**\n"
    "• `/setlimit <count>` — Daily videos per normal user (`0` = disabled)\n"
    "• `/setsize <mb>` — Max file size in MB for normal users (`0` = default)\n"
    "• `/setqueue <count>` — Max queued jobs for normal users (`0` = default)\n"
    "• `/resetquota <user_id|@user>` — Reset user's daily count to 0\n\n"
    "**Moderation & Broadcast:**\n"
    "• `/userinfo <user_id|@user>` — View user plan, quota & status\n"
    "• `/ban <user_id|@user>` — Ban user & cancel active jobs\n"
    "• `/unban <user_id|@user>` — Unban user\n"
    "• `/broadcast` — Reply to any message to send to all users"
)


async def sync_bot_commands(app: Client) -> None:
    """Register Telegram command menu for regular users and the owner."""
    try:
        await app.set_bot_commands(USER_BOT_COMMANDS, scope=BotCommandScopeDefault())
    except Exception as exc:
        logger.debug("Could not set default bot commands: %s", exc)

    if settings.OWNER_ID:
        try:
            await app.set_bot_commands(
                ADMIN_BOT_COMMANDS,
                scope=BotCommandScopeChat(chat_id=settings.OWNER_ID),
            )
        except Exception as exc:
            logger.debug("Could not set owner bot commands yet: %s", exc)


def _format_expiry(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _format_size_limit(cfg: BotSettings) -> str:
    if cfg.free_max_file_mb > 0:
        capped = min(settings.MAX_FILE_SIZE, cfg.free_max_file_mb * 1024 * 1024)
        return f"`{humanbytes(capped)}`"
    return f"`Default ({humanbytes(settings.MAX_FILE_SIZE)})`"


def _format_queue_limit(cfg: BotSettings) -> str:
    if cfg.free_max_queue > 0:
        return f"`{cfg.free_max_queue} jobs`"
    return f"`Default ({settings.MAX_USER_QUEUE} jobs)`"


def _normalize_channel_input(raw: str) -> str | None:
    """Normalize @username, t.me/username, or -100xxxx channel ID."""
    text = raw.strip()
    if not text:
        return None
    link_match = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{4,})/?$", text)
    if link_match:
        return f"@{link_match.group(1)}"
    if text.startswith("@") and len(text) >= 5:
        return text
    if text.lstrip("-").isdigit():
        return text
    return None


async def _resolve_user_id(
    client: Client, message: Message, arg: str | None = None
) -> int | None:
    """Resolve a target user ID from forwarded message, numeric ID, or @username."""
    if message.forward_from:
        return message.forward_from.id

    candidate = (arg if arg is not None else (message.text or "")).strip()
    if not candidate:
        return None
    if candidate.isdigit():
        return int(candidate)
    if candidate.startswith("@") and len(candidate) >= 5:
        try:
            user = await client.get_users(candidate)
            return int(user.id)
        except Exception:
            return None
    return None


async def _safe_edit(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.message.edit_text(text, reply_markup=markup)
    except MessageNotModified:
        pass


async def _build_home_view() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await db.get_bot_settings()
    total_users, banned_users = await db.get_stats()
    premium_users = await db.get_premium_count()
    fsub_status = (
        f"`{len(cfg.force_sub_channels)} channel(s)`"
        if cfg.force_sub_channels
        else "`Disabled`"
    )
    daily_label = (
        "`0 / day (Free Disabled)`"
        if cfg.free_daily_limit == 0
        else f"`{cfg.free_daily_limit} / day`"
    )

    text = (
        "🛠 **Admin Control Panel**\n\n"
        f"📢 **Force Sub:** {fsub_status}\n"
        f"📏 **Normal Daily Limit:** {daily_label}\n"
        f"📦 **Normal Max Size:** {_format_size_limit(cfg)}\n"
        f"⭐ **Active Premium:** `{premium_users}` | 👥 **Users:** `{total_users}` (`{banned_users}` banned)\n\n"
        "Select a category below to configure:"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📢 Force Sub", callback_data="adm:fsub"),
                InlineKeyboardButton("⭐ Premium Users", callback_data="adm:prem"),
            ],
            [
                InlineKeyboardButton("📏 Normal Limits", callback_data="adm:limits"),
                InlineKeyboardButton("👤 User Manager", callback_data="adm:users"),
            ],
            [
                InlineKeyboardButton("📊 Bot Stats", callback_data="adm:stats"),
                InlineKeyboardButton("📜 Commands", callback_data="adm:cmds"),
            ],
            [InlineKeyboardButton("✖ Close", callback_data="adm:close")],
        ]
    )
    return text, markup


async def _build_fsub_view() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await db.get_bot_settings()
    if cfg.force_sub_channels:
        channels_block = "\n".join(
            f"  {idx + 1}. `{ch}`" for idx, ch in enumerate(cfg.force_sub_channels)
        )
    else:
        channels_block = "  _No Force-Sub channels configured._"

    bypass_label = "ON (Premium skips Force-Sub)" if cfg.force_sub_premium_bypass else "OFF"
    text = (
        "📢 **Force Subscribe Settings**\n\n"
        f"**Active Channels:**\n{channels_block}\n\n"
        f"⭐ **Premium Bypass:** `{bypass_label}`\n\n"
        "_Make sure the bot is an Admin in every private or public Force-Sub channel._"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("➕ Add Channel", callback_data="adm:fsub_add"),
            InlineKeyboardButton("➖ Remove Channel", callback_data="adm:fsub_rem"),
        ],
        [
            InlineKeyboardButton(
                f"⭐ Premium Bypass: {'ON' if cfg.force_sub_premium_bypass else 'OFF'}",
                callback_data="adm:fsub_bypass",
            )
        ],
    ]
    if cfg.force_sub_channels:
        rows.append(
            [InlineKeyboardButton("🗑 Clear All Channels", callback_data="adm:fsub_clear")]
        )
    rows.append([InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


async def _build_prem_view() -> tuple[str, InlineKeyboardMarkup]:
    premium_count = await db.get_premium_count()
    text = (
        "⭐ **Premium User Management**\n\n"
        f"👑 **Currently Active Premium Users:** `{premium_count}`\n\n"
        "Choose an action below or use `/addprem <user_id> [days]`:"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Add 7d", callback_data="adm:prem_add:7"),
                InlineKeyboardButton("⭐ Add 30d", callback_data="adm:prem_add:30"),
            ],
            [
                InlineKeyboardButton("👑 Add 60d", callback_data="adm:prem_add:60"),
                InlineKeyboardButton("💎 Add 365d", callback_data="adm:prem_add:365"),
            ],
            [
                InlineKeyboardButton("🔢 Custom Days", callback_data="adm:prem_custom"),
                InlineKeyboardButton("❌ Remove Premium", callback_data="adm:prem_rem"),
            ],
            [InlineKeyboardButton("📋 List Premium Users", callback_data="adm:prem_list")],
            [InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")],
        ]
    )
    return text, markup


async def _build_limits_view() -> tuple[str, InlineKeyboardMarkup]:
    cfg = await db.get_bot_settings()
    daily_text = (
        "`0 (Free Disabled)`" if cfg.free_daily_limit == 0 else f"`{cfg.free_daily_limit} videos/day`"
    )
    text = (
        "📏 **Normal (Free) User Limits**\n\n"
        f"• **Daily Video Limit:** {daily_text}\n"
        f"• **Max File Size:** {_format_size_limit(cfg)}\n"
        f"• **Max Queue Limit:** {_format_queue_limit(cfg)}\n\n"
        "_Tap any preset below or choose Custom to enter an exact value._"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Daily: 0", callback_data="adm:lim_daily:0"),
                InlineKeyboardButton("1", callback_data="adm:lim_daily:1"),
                InlineKeyboardButton("3", callback_data="adm:lim_daily:3"),
                InlineKeyboardButton("5", callback_data="adm:lim_daily:5"),
                InlineKeyboardButton("10", callback_data="adm:lim_daily:10"),
                InlineKeyboardButton("✏", callback_data="adm:lim_daily_custom"),
            ],
            [
                InlineKeyboardButton("Size: Default", callback_data="adm:lim_size:0"),
                InlineKeyboardButton("200MB", callback_data="adm:lim_size:200"),
                InlineKeyboardButton("500MB", callback_data="adm:lim_size:500"),
                InlineKeyboardButton("1GB", callback_data="adm:lim_size:1024"),
                InlineKeyboardButton("✏", callback_data="adm:lim_size_custom"),
            ],
            [
                InlineKeyboardButton("Queue: Default", callback_data="adm:lim_queue:0"),
                InlineKeyboardButton("1", callback_data="adm:lim_queue:1"),
                InlineKeyboardButton("2", callback_data="adm:lim_queue:2"),
                InlineKeyboardButton("3", callback_data="adm:lim_queue:3"),
                InlineKeyboardButton("5", callback_data="adm:lim_queue:5"),
            ],
            [InlineKeyboardButton("🔄 Reset a User's Today Quota", callback_data="adm:reset_quota")],
            [InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")],
        ]
    )
    return text, markup


def _build_users_view() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "👤 **User Manager**\n\n"
        "Inspect user details, reset today's quota, or ban/unban users:"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔍 User Info", callback_data="adm:info"),
                InlineKeyboardButton("🔄 Reset Daily Quota", callback_data="adm:reset_quota"),
            ],
            [
                InlineKeyboardButton("🚫 Ban User", callback_data="adm:ban"),
                InlineKeyboardButton("✅ Unban User", callback_data="adm:unban"),
            ],
            [InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")],
        ]
    )
    return text, markup


async def _build_stats_text() -> str:
    cfg = await db.get_bot_settings()
    total_users, banned_users = await db.get_stats()
    premium_users = await db.get_premium_count()
    running_jobs, queued_jobs = job_queue.get_counts()
    free_disk = get_free_disk_bytes()
    uptime = time_formatter(time.monotonic() - BOT_START_TIME)
    fsub_label = ", ".join(f"`{c}`" for c in cfg.force_sub_channels) or "`Disabled`"

    return (
        "📊 **Bot System Statistics**\n\n"
        f"👥 **Total Users:** `{total_users}`\n"
        f"⭐ **Active Premium:** `{premium_users}`\n"
        f"🚫 **Banned Users:** `{banned_users}`\n"
        f"📢 **Force Sub:** {fsub_label}\n"
        f"📏 **Normal Daily Limit:** `{cfg.free_daily_limit}/day`\n"
        f"⚙️ **Running Jobs:** `{running_jobs} / {settings.MAX_CONCURRENT_JOBS}`\n"
        f"🕒 **Queued Jobs:** `{queued_jobs}`\n"
        f"💾 **Free Disk Space:** `{humanbytes(free_disk)}`\n"
        f"⏱ **Uptime:** `{uptime}`"
    )


async def _format_user_info_text(target_id: int) -> str:
    user = await db.get_user(target_id)
    cfg = await db.get_bot_settings()
    if user.is_premium:
        plan = f"⭐ Premium (expires `{_format_expiry(user.premium_until)}`)"
        quota = "Unlimited"
    else:
        plan = "🆓 Free / Normal Tier"
        quota = f"`{user.daily_count} / {cfg.free_daily_limit}` used today"

    return (
        f"👤 **User `{target_id}`**\n\n"
        f"• **Plan:** {plan}\n"
        f"• **Daily Quota:** {quota}\n"
        f"• **Total Processed:** `{user.total_processed}`\n"
        f"• **Banned:** `{'Yes' if user.banned else 'No'}`"
    )


async def _validate_force_sub_channel(client: Client, raw_channel: str) -> tuple[bool, str]:
    """Normalize and verify the bot can inspect the target Force-Sub channel."""
    normalized = _normalize_channel_input(raw_channel)
    if not normalized:
        return False, (
            "⚠️ Invalid channel format.\n"
            "Send a `@ChannelUsername`, `https://t.me/ChannelUsername`, "
            "numeric ID (e.g. `-1001234567890`), or forward a post from the channel."
        )

    chat_ref = parse_chat_ref(normalized)
    try:
        chat = await client.get_chat(chat_ref)
    except Exception as exc:
        return False, (
            f"❌ Could not access `{normalized}` (`{exc}`).\n"
            "Make sure the channel exists and the bot is added as an **Admin** there."
        )

    if not normalized.startswith("@"):
        invite_ok = bool(getattr(chat, "invite_link", None))
        if not invite_ok:
            try:
                await client.export_chat_invite_link(chat_ref)
            except Exception:
                return False, (
                    f"⚠️ Bot can see `{chat.title or normalized}`, but cannot get an invite link.\n"
                    "Please make the bot an **Admin with Invite Users permission** in that channel."
                )

    return True, normalized


def register_admin_handlers(app: Client) -> None:
    """Register owner-only commands and admin panel callbacks."""
    owner_filter = filters.user(settings.OWNER_ID) & filters.private
    pending_filter = filters.create(
        lambda _, __, m: bool(m.from_user and m.from_user.id in _pending_action)
    )

    @app.on_message(filters.command("stats") & owner_filter)
    async def stats_handler(_: Client, message: Message) -> None:
        await message.reply_text(await _build_stats_text(), quote=True)

    @app.on_message(filters.command(["admin", "panel"]) & owner_filter)
    async def admin_panel_handler(client: Client, message: Message) -> None:
        _pending_action.pop(message.from_user.id, None)
        await sync_bot_commands(client)
        text, markup = await _build_home_view()
        await message.reply_text(text, reply_markup=markup, quote=True)

    @app.on_message(filters.command("adminhelp") & owner_filter)
    async def admin_help_handler(_: Client, message: Message) -> None:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🛠 Open Admin Panel", callback_data="adm:home")]]
        )
        await message.reply_text(ADMIN_COMMANDS_TEXT, reply_markup=markup, quote=True)

    # ── Force-Sub Commands ────────────────────────────────────────────────────

    @app.on_message(filters.command("fsub") & owner_filter)
    async def fsub_status_cmd(_: Client, message: Message) -> None:
        text, markup = await _build_fsub_view()
        await message.reply_text(text, reply_markup=markup, quote=True)

    @app.on_message(filters.command("addfsub") & owner_filter)
    async def addfsub_cmd(client: Client, message: Message) -> None:
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/addfsub <@channel or -100channel_id>`", quote=True
            )
            return

        ok, result = await _validate_force_sub_channel(client, parts[1])
        if not ok:
            await message.reply_text(result, quote=True)
            return

        added, cfg = await db.add_force_sub_channel(result)
        if not added:
            await message.reply_text(
                f"ℹ️ `{result}` is already in the Force-Sub list.", quote=True
            )
            return

        await message.reply_text(
            f"✅ Added `{result}` to Force-Sub channels.\n"
            f"📢 **Active Channels:** `{len(cfg.force_sub_channels)}`",
            quote=True,
        )

    @app.on_message(filters.command(["delfsub", "removefsub"]) & owner_filter)
    async def delfsub_cmd(_: Client, message: Message) -> None:
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/delfsub <@channel or -100channel_id or all>`", quote=True
            )
            return

        arg = parts[1].strip()
        if arg.lower() == "all":
            await db.clear_force_sub_channels()
            await message.reply_text("🗑 Cleared all Force-Sub channels.", quote=True)
            return

        normalized = _normalize_channel_input(arg) or arg
        removed, cfg = await db.remove_force_sub_channel(normalized)
        if not removed:
            await message.reply_text(
                f"⚠️ Channel `{normalized}` was not found in Force-Sub list.", quote=True
            )
            return

        await message.reply_text(
            f"❌ Removed `{normalized}` from Force-Sub.\n"
            f"📢 **Remaining Channels:** `{len(cfg.force_sub_channels)}`",
            quote=True,
        )

    # ── Premium Commands ──────────────────────────────────────────────────────

    @app.on_message(filters.command("addprem") & owner_filter)
    async def addprem_cmd(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/addprem <user_id|@username> [days]`", quote=True
            )
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text(
                "⚠️ Could not resolve user. Provide a valid numeric User ID or `@username`.",
                quote=True,
            )
            return
        days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) > 0 else 30
        expiry = await db.add_premium(target_id, days)
        await message.reply_text(
            f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
            f"📅 **Expires:** `{_format_expiry(expiry)}`",
            quote=True,
        )

    @app.on_message(filters.command("removeprem") & owner_filter)
    async def removeprem_cmd(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/removeprem <user_id|@username>`", quote=True
            )
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text(
                "⚠️ Could not resolve user. Provide a valid numeric User ID or `@username`.",
                quote=True,
            )
            return
        await db.remove_premium(target_id)
        await message.reply_text(
            f"❌ Removed Premium from `{target_id}`.", quote=True
        )

    @app.on_message(filters.command(["premusers", "premiumlist"]) & owner_filter)
    async def premusers_cmd(_: Client, message: Message) -> None:
        users = await db.get_premium_users(limit=30)
        if not users:
            await message.reply_text("ℹ️ No active Premium users right now.", quote=True)
            return
        lines = [
            f"• `{u.user_id}` — expires `{_format_expiry(u.premium_until)}`"
            for u in users
        ]
        await message.reply_text(
            f"⭐ **Active Premium Users ({len(users)})**\n\n" + "\n".join(lines),
            quote=True,
        )

    # ── Normal User Limits & User Info Commands ───────────────────────────────

    @app.on_message(filters.command("setlimit") & owner_filter)
    async def setlimit_cmd(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            cfg = await db.get_bot_settings()
            await message.reply_text(
                f"📏 **Current Normal Daily Limit:** `{cfg.free_daily_limit}/day`\n"
                "⚠️ **Usage:** `/setlimit <daily_count>` (use `0` to disable free tier)",
                quote=True,
            )
            return
        limit_val = int(parts[1])
        await db.update_bot_settings(free_daily_limit=limit_val)
        label = "0 (Free tier disabled)" if limit_val == 0 else f"{limit_val} videos/day"
        await message.reply_text(
            f"✅ Normal user daily limit set to **{label}**.", quote=True
        )

    @app.on_message(filters.command("setsize") & owner_filter)
    async def setsize_cmd(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            cfg = await db.get_bot_settings()
            await message.reply_text(
                f"📦 **Current Normal Max Size:** {_format_size_limit(cfg)}\n"
                "⚠️ **Usage:** `/setsize <megabytes>` (use `0` for default 2 GB)",
                quote=True,
            )
            return
        mb_val = int(parts[1])
        cfg = await db.update_bot_settings(free_max_file_mb=mb_val)
        await message.reply_text(
            f"✅ Normal user max file size set to {_format_size_limit(cfg)}.",
            quote=True,
        )

    @app.on_message(filters.command("setqueue") & owner_filter)
    async def setqueue_cmd(_: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            cfg = await db.get_bot_settings()
            await message.reply_text(
                f"🕒 **Current Normal Max Queue:** {_format_queue_limit(cfg)}\n"
                "⚠️ **Usage:** `/setqueue <count>` (use `0` for default)",
                quote=True,
            )
            return
        q_val = int(parts[1])
        cfg = await db.update_bot_settings(free_max_queue=q_val)
        await message.reply_text(
            f"✅ Normal user max queue set to {_format_queue_limit(cfg)}.",
            quote=True,
        )

    @app.on_message(filters.command("resetquota") & owner_filter)
    async def resetquota_cmd(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/resetquota <user_id|@username>`", quote=True
            )
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text("⚠️ Provide a valid User ID or `@username`.", quote=True)
            return
        await db.reset_daily_quota(target_id)
        await message.reply_text(
            f"🔄 Reset today's usage count to `0` for `{target_id}`.", quote=True
        )

    @app.on_message(filters.command("userinfo") & owner_filter)
    async def userinfo_cmd(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text(
                "⚠️ **Usage:** `/userinfo <user_id|@username>`", quote=True
            )
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text("⚠️ Provide a valid User ID or `@username`.", quote=True)
            return
        await message.reply_text(await _format_user_info_text(target_id), quote=True)

    # ── Interactive Admin Panel Callbacks ─────────────────────────────────────

    @app.on_callback_query(filters.regex(r"^adm:") & filters.user(settings.OWNER_ID))
    async def admin_callback_handler(_: Client, query: CallbackQuery) -> None:
        action = query.data.split(":", 1)[1]
        owner_id = query.from_user.id
        await query.answer()

        if action == "close":
            _pending_action.pop(owner_id, None)
            await query.message.delete()
            return

        if action in ("home", "cancel"):
            _pending_action.pop(owner_id, None)
            text, markup = await _build_home_view()
            await _safe_edit(query, text, markup)
            return

        if action == "stats":
            _pending_action.pop(owner_id, None)
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔄 Refresh", callback_data="adm:stats")],
                    [InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")],
                ]
            )
            await _safe_edit(query, await _build_stats_text(), markup)
            return

        if action == "cmds":
            _pending_action.pop(owner_id, None)
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 Back to Panel", callback_data="adm:home")]]
            )
            await _safe_edit(query, ADMIN_COMMANDS_TEXT, markup)
            return

        # Force-Sub navigation & actions
        if action == "fsub":
            _pending_action.pop(owner_id, None)
            text, markup = await _build_fsub_view()
            await _safe_edit(query, text, markup)
            return

        if action == "fsub_bypass":
            cfg = await db.get_bot_settings()
            await db.update_bot_settings(
                force_sub_premium_bypass=not cfg.force_sub_premium_bypass
            )
            text, markup = await _build_fsub_view()
            await _safe_edit(query, text, markup)
            return

        if action == "fsub_clear":
            await db.clear_force_sub_channels()
            text, markup = await _build_fsub_view()
            await _safe_edit(query, text, markup)
            return

        if action == "fsub_rem":
            cfg = await db.get_bot_settings()
            if not cfg.force_sub_channels:
                text, markup = await _build_fsub_view()
                await _safe_edit(query, text, markup)
                return
            rows = [
                [InlineKeyboardButton(f"❌ Remove {ch}", callback_data=f"adm:fsub_del:{idx}")]
                for idx, ch in enumerate(cfg.force_sub_channels)
            ]
            rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm:fsub")])
            await _safe_edit(
                query,
                "➖ **Remove Force-Sub Channel**\nTap a channel below to remove it:",
                InlineKeyboardMarkup(rows),
            )
            return

        if action.startswith("fsub_del:"):
            idx_str = action.split(":", 1)[1]
            cfg = await db.get_bot_settings()
            if idx_str.isdigit():
                idx = int(idx_str)
                if 0 <= idx < len(cfg.force_sub_channels):
                    target_ch = cfg.force_sub_channels[idx]
                    await db.remove_force_sub_channel(target_ch)
            text, markup = await _build_fsub_view()
            await _safe_edit(query, text, markup)
            return

        # Premium navigation & actions
        if action == "prem":
            _pending_action.pop(owner_id, None)
            text, markup = await _build_prem_view()
            await _safe_edit(query, text, markup)
            return

        if action == "prem_list":
            users = await db.get_premium_users(limit=25)
            if users:
                lines = [
                    f"• `{u.user_id}` — `{_format_expiry(u.premium_until)}`"
                    for u in users
                ]
                text = f"📋 **Active Premium Users ({len(users)})**\n\n" + "\n".join(lines)
            else:
                text = "📋 **Active Premium Users**\n\n_No active Premium users right now._"
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 Back to Premium", callback_data="adm:prem")]]
            )
            await _safe_edit(query, text, markup)
            return

        # Normal user limits navigation & preset actions
        if action == "limits":
            _pending_action.pop(owner_id, None)
            text, markup = await _build_limits_view()
            await _safe_edit(query, text, markup)
            return

        if action.startswith("lim_daily:"):
            val = int(action.split(":", 1)[1])
            await db.update_bot_settings(free_daily_limit=val)
            text, markup = await _build_limits_view()
            await _safe_edit(query, text, markup)
            return

        if action.startswith("lim_size:"):
            val = int(action.split(":", 1)[1])
            await db.update_bot_settings(free_max_file_mb=val)
            text, markup = await _build_limits_view()
            await _safe_edit(query, text, markup)
            return

        if action.startswith("lim_queue:"):
            val = int(action.split(":", 1)[1])
            await db.update_bot_settings(free_max_queue=val)
            text, markup = await _build_limits_view()
            await _safe_edit(query, text, markup)
            return

        # User manager submenu
        if action == "users":
            _pending_action.pop(owner_id, None)
            text, markup = _build_users_view()
            await _safe_edit(query, text, markup)
            return

        # Prompts that require next message input from admin
        prompts = {
            "fsub_add": (
                "📢 Send the **Force-Sub Channel** (`@username`, `https://t.me/...`, `-100ID`, "
                "or forward a post from the channel).\n\n"
                "_Make sure the bot is an Admin in that channel._"
            ),
            "prem_add:7": "➕ Send the **User ID**, `@username`, or forward a message to grant **7 days** of Premium:",
            "prem_add:30": "⭐ Send the **User ID**, `@username`, or forward a message to grant **30 days** of Premium:",
            "prem_add:60": "👑 Send the **User ID**, `@username`, or forward a message to grant **60 days** of Premium:",
            "prem_add:365": "💎 Send the **User ID**, `@username`, or forward a message to grant **365 days** of Premium:",
            "prem_custom": (
                "🔢 Send `<user_id or @username> <days>` (example: `123456789 15`):"
            ),
            "prem_rem": "❌ Send the **User ID**, `@username`, or forward a message to remove Premium:",
            "lim_daily_custom": "✏ Send the new **Daily Video Limit** for normal users (e.g. `5`, or `0` to disable free tier):",
            "lim_size_custom": "✏ Send the new **Max File Size in MB** for normal users (e.g. `500`, or `0` for default 2 GB):",
            "info": "🔍 Send the **User ID**, `@username`, or forward a message to view user info:",
            "reset_quota": "🔄 Send the **User ID**, `@username`, or forward a message to reset their daily quota to `0`:",
            "ban": "🚫 Send the **User ID**, `@username`, or forward a message to **Ban** the user:",
            "unban": "✅ Send the **User ID**, `@username`, or forward a message to **Unban** the user:",
        }
        if action in prompts:
            _pending_action[owner_id] = action
            cancel_kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 Cancel", callback_data="adm:cancel")]]
            )
            await _safe_edit(query, prompts[action], cancel_kb)

    @app.on_message(owner_filter & pending_filter & ~filters.regex(r"^/"))
    async def admin_input_handler(client: Client, message: Message) -> None:
        owner_id = message.from_user.id
        action = _pending_action.get(owner_id)
        if not action:
            return

        # 1. Force-Sub channel input
        if action == "fsub_add":
            raw_channel = ""
            if message.forward_from_chat:
                chat = message.forward_from_chat
                raw_channel = f"@{chat.username}" if chat.username else str(chat.id)
            elif message.text:
                raw_channel = message.text.strip()

            ok, result = await _validate_force_sub_channel(client, raw_channel)
            if not ok:
                await message.reply_text(result, quote=True)
                return

            _pending_action.pop(owner_id, None)
            added, _ = await db.add_force_sub_channel(result)
            text, markup = await _build_fsub_view()
            prefix = (
                f"✅ Added `{result}` to Force-Sub channels.\n\n"
                if added
                else f"ℹ️ `{result}` was already in the Force-Sub list.\n\n"
            )
            await message.reply_text(prefix + text, reply_markup=markup, quote=True)
            return

        # 2. Custom numeric limit inputs
        if action in ("lim_daily_custom", "lim_size_custom"):
            raw = (message.text or "").strip()
            if not raw.isdigit():
                await message.reply_text("⚠️ Please send a valid whole number (`0` or higher).", quote=True)
                return
            val = int(raw)
            _pending_action.pop(owner_id, None)
            if action == "lim_daily_custom":
                await db.update_bot_settings(free_daily_limit=val)
            else:
                await db.update_bot_settings(free_max_file_mb=val)
            text, markup = await _build_limits_view()
            await message.reply_text("✅ **Updated!**\n\n" + text, reply_markup=markup, quote=True)
            return

        # 3. Custom premium "<user> <days>" input
        if action == "prem_custom":
            parts = (message.text or "").split()
            if len(parts) < 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
                await message.reply_text(
                    "⚠️ Send `<user_id or @username> <days>` (example: `123456789 15`).",
                    quote=True,
                )
                return
            target_id = await _resolve_user_id(client, message, parts[0])
            if not target_id:
                await message.reply_text("⚠️ Could not find that user.", quote=True)
                return
            days = int(parts[1])
            _pending_action.pop(owner_id, None)
            expiry = await db.add_premium(target_id, days)
            _, prem_markup = await _build_prem_view()
            await message.reply_text(
                f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
                f"📅 **Expires:** `{_format_expiry(expiry)}`",
                reply_markup=prem_markup,
                quote=True,
            )
            return

        # 4. Single target-user actions
        target_id = await _resolve_user_id(client, message)
        if not target_id:
            await message.reply_text(
                "⚠️ Send a valid numeric **User ID**, `@username`, or forward a message from that user.",
                quote=True,
            )
            return

        _pending_action.pop(owner_id, None)

        if action.startswith("prem_add:"):
            days = int(action.split(":", 1)[1])
            expiry = await db.add_premium(target_id, days)
            _, prem_markup = await _build_prem_view()
            await message.reply_text(
                f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
                f"📅 **Expires:** `{_format_expiry(expiry)}`",
                reply_markup=prem_markup,
                quote=True,
            )
        elif action == "prem_rem":
            await db.remove_premium(target_id)
            _, prem_markup = await _build_prem_view()
            await message.reply_text(
                f"❌ Removed Premium from `{target_id}`.",
                reply_markup=prem_markup,
                quote=True,
            )
        elif action == "info":
            _, users_markup = _build_users_view()
            await message.reply_text(
                await _format_user_info_text(target_id),
                reply_markup=users_markup,
                quote=True,
            )
        elif action == "reset_quota":
            await db.reset_daily_quota(target_id)
            _, users_markup = _build_users_view()
            await message.reply_text(
                f"🔄 Reset today's usage count to `0` for `{target_id}`.",
                reply_markup=users_markup,
                quote=True,
            )
        elif action == "ban":
            await db.update_user(target_id, banned=True)
            job_queue.cancel_user_jobs(target_id)
            _, users_markup = _build_users_view()
            await message.reply_text(
                f"🚫 User `{target_id}` has been banned and active jobs cancelled.",
                reply_markup=users_markup,
                quote=True,
            )
        elif action == "unban":
            await db.update_user(target_id, banned=False)
            _, users_markup = _build_users_view()
            await message.reply_text(
                f"✅ User `{target_id}` has been unbanned.",
                reply_markup=users_markup,
                quote=True,
            )

    # ── Ban / Unban / Broadcast Commands ──────────────────────────────────────

    @app.on_message(filters.command("ban") & owner_filter)
    async def ban_handler(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text("⚠️ **Usage:** `/ban <user_id|@username>`", quote=True)
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text("⚠️ Provide a valid User ID or `@username`.", quote=True)
            return
        await db.update_user(target_id, banned=True)
        job_queue.cancel_user_jobs(target_id)
        await message.reply_text(f"🚫 User `{target_id}` has been banned.", quote=True)

    @app.on_message(filters.command("unban") & owner_filter)
    async def unban_handler(client: Client, message: Message) -> None:
        parts = message.text.split()
        if len(parts) < 2:
            await message.reply_text("⚠️ **Usage:** `/unban <user_id|@username>`", quote=True)
            return
        target_id = await _resolve_user_id(client, message, parts[1])
        if not target_id:
            await message.reply_text("⚠️ Provide a valid User ID or `@username`.", quote=True)
            return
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
