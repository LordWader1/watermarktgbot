"""Access-control decorators for ban checks and optional Force-Subscribe verification."""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable, Coroutine

from pyrogram import Client
from pyrogram.errors import UserNotParticipant
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import settings
from bot.database import db

logger = logging.getLogger(__name__)


def parse_chat_ref(channel: str) -> int | str:
    """Convert numeric channel ID strings to int for Pyrogram API calls."""
    cleaned = channel.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return cleaned


async def _get_join_button(client: Client, channel: str) -> InlineKeyboardButton | None:
    """Build an inline join button for a Force-Sub channel."""
    chat_ref = parse_chat_ref(channel)
    invite_link: str | None = (
        f"https://t.me/{channel.lstrip('@')}" if channel.startswith("@") else None
    )
    label = channel if channel.startswith("@") else "Channel"

    try:
        chat = await client.get_chat(chat_ref)
        if getattr(chat, "title", None):
            label = str(chat.title)[:28]
        if not invite_link:
            invite_link = chat.invite_link or await client.export_chat_invite_link(chat_ref)
    except Exception as exc:
        logger.warning("Could not fetch chat/invite link for %s: %s", channel, exc)

    if not invite_link:
        return None
    return InlineKeyboardButton(f"📢 Join {label}", url=invite_link)


async def get_missing_force_sub_markup(
    client: Client, user_id: int
) -> InlineKeyboardMarkup | None:
    """
    Check if `user_id` is missing any configured Force-Sub channels.
    Returns an InlineKeyboardMarkup with join buttons if not joined, else None.
    """
    if user_id == settings.OWNER_ID:
        return None

    bot_cfg = await db.get_bot_settings()
    if not bot_cfg.force_sub_channels:
        return None

    if bot_cfg.force_sub_premium_bypass:
        user_settings = await db.get_user(user_id)
        if user_settings.is_premium:
            return None

    missing_channels: list[str] = []
    for channel in bot_cfg.force_sub_channels:
        chat_ref = parse_chat_ref(channel)
        try:
            member = await client.get_chat_member(chat_ref, user_id)
            if member.status.name in ("LEFT", "BANNED"):
                missing_channels.append(channel)
        except UserNotParticipant:
            missing_channels.append(channel)
        except Exception as exc:
            logger.error("Force-sub check error for %s: %s", channel, exc)

    if not missing_channels:
        return None

    buttons: list[list[InlineKeyboardButton]] = []
    for channel in missing_channels:
        btn = await _get_join_button(client, channel)
        if btn:
            buttons.append([btn])
    buttons.append([InlineKeyboardButton("🔄 Try Again", callback_data="fsub:verify")])
    return InlineKeyboardMarkup(buttons)


def check_user_access(
    func: Callable[..., Coroutine[Any, Any, Any]],
) -> Callable[..., Coroutine[Any, Any, Any]]:
    """Verify the user is not banned and satisfies Force-Subscribe if configured."""

    @functools.wraps(func)
    async def wrapper(
        client: Client, update: Message | CallbackQuery, *args: Any, **kwargs: Any
    ) -> Any:
        user = update.from_user
        if not user:
            return None

        user_settings = await db.get_user(user.id)
        if user_settings.banned and user.id != settings.OWNER_ID:
            text = "🚫 You are banned from using this bot."
            if isinstance(update, CallbackQuery):
                await update.answer(text, show_alert=True)
            else:
                await update.reply_text(text, quote=True)
            return None

        markup = await get_missing_force_sub_markup(client, user.id)
        if markup is not None:
            msg = (
                "⚠️ **Please join our required channel(s) to use this bot**, "
                "then tap **Try Again** or resend your command."
            )
            if isinstance(update, CallbackQuery):
                await update.answer(
                    "⚠️ Please join our required channel(s) first, then try again.",
                    show_alert=True,
                )
                if update.message:
                    await update.message.reply_text(msg, reply_markup=markup)
            else:
                await update.reply_text(msg, reply_markup=markup, quote=True)
            return None

        return await func(client, update, *args, **kwargs)

    return wrapper
