from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
import database as db

# Replace with your Telegram numeric user ID(s)
ADMIN_IDS = {123456789}

# Conversation states
WAIT_USER_ID_30D, WAIT_USER_ID_60D, WAIT_USER_ID_REMOVE, WAIT_USER_ID_INFO = range(4)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Bot Stats", callback_data="adm_stats")],
        [
            InlineKeyboardButton("⭐ Add 30d Premium", callback_data="adm_add_30"),
            InlineKeyboardButton("👑 Add 60d Premium", callback_data="adm_add_60"),
        ],
        [
            InlineKeyboardButton("❌ Remove Premium", callback_data="adm_remove"),
            InlineKeyboardButton("🔍 User Info", callback_data="adm_info"),
        ],
    ])


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return

    s = db.get_stats()
    text = (
        "📊 **Bot Statistics**\n\n"
        f"👥 **Total Users:** `{s['total_users']}`\n"
        f"🔥 **Active Today:** `{s['active_today']}`\n"
        f"⭐ **Active Premium:** `{s['premium_users']}`\n"
        f"🖼 **Total Files Processed:** `{s['total_files']}`"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(
        "🛠 **Admin Control Panel**\nSelect an action below:",
        reply_markup=admin_keyboard(),
        parse_mode="Markdown",
    )


async def admin_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("Unauthorized", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data

    if data == "adm_stats":
        s = db.get_stats()
        text = (
            "📊 **Bot Statistics**\n\n"
            f"👥 **Total Users:** `{s['total_users']}`\n"
            f"🔥 **Active Today:** `{s['active_today']}`\n"
            f"⭐ **Active Premium:** `{s['premium_users']}`\n"
            f"🖼 **Total Files Processed:** `{s['total_files']}`"
        )
        await query.edit_message_text(text, reply_markup=admin_keyboard(), parse_mode="Markdown")
        return ConversationHandler.END

    prompts = {
        "adm_add_30": ("Send the **User ID** to grant **30 days** of Premium (or /cancel):", WAIT_USER_ID_30D),
        "adm_add_60": ("Send the **User ID** to grant **60 days** of Premium (or /cancel):", WAIT_USER_ID_60D),
        "adm_remove": ("Send the **User ID** to revoke Premium from (or /cancel):", WAIT_USER_ID_REMOVE),
        "adm_info": ("Send the **User ID** to inspect (or /cancel):", WAIT_USER_ID_INFO),
    }

    if data in prompts:
        msg, next_state = prompts[data]
        await query.edit_message_text(msg, parse_mode="Markdown")
        return next_state

    return ConversationHandler.END


async def process_admin_user_id(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    if not is_admin(update.effective_user.id):
        return ConversationHandler.END

    raw = update.message.text.strip()
    if not raw.isdigit():
        await update.message.reply_text("⚠️ Invalid ID. Please send a numeric Telegram User ID (or /cancel):")
        return None  # Stay in current state

    target_id = int(raw)

    if action in ("add_30", "add_60"):
        days = 30 if action == "add_30" else 60
        expiry = db.add_premium(target_id, days)
        await update.message.reply_text(
            f"✅ Granted **{days} days** of Premium to `{target_id}`.\n"
            f"Expires: `{expiry.strftime('%Y-%m-%d %H:%M UTC')}`",
            reply_markup=admin_keyboard(),
            parse_mode="Markdown",
        )
    elif action == "remove":
        db.remove_premium(target_id)
        await update.message.reply_text(
            f"❌ Removed Premium from `{target_id}`.",
            reply_markup=admin_keyboard(),
            parse_mode="Markdown",
        )
    elif action == "info":
        info = db.get_user_info(target_id)
        if not info:
            await update.message.reply_text("User not found in database.", reply_markup=admin_keyboard())
        else:
            prem, exp = db.is_premium(target_id)
            status = f"⭐ Active until `{exp.strftime('%Y-%m-%d')}`" if prem else "Free tier"
            await update.message.reply_text(
                f"👤 **User `{target_id}`**\n"
                f"• Status: {status}\n"
                f"• Used Today: `{info['daily_count']}/{db.FREE_DAILY_LIMIT}`\n"
                f"• Total Watermarked: `{info['total_processed']}`",
                reply_markup=admin_keyboard(),
                parse_mode="Markdown",
            )

    return ConversationHandler.END


async def handle_30d(u, c):
    res = await process_admin_user_id(u, c, "add_30")
    return WAIT_USER_ID_30D if res is None else res


async def handle_60d(u, c):
    res = await process_admin_user_id(u, c, "add_60")
    return WAIT_USER_ID_60D if res is None else res


async def handle_remove(u, c):
    res = await process_admin_user_id(u, c, "remove")
    return WAIT_USER_ID_REMOVE if res is None else res


async def handle_info(u, c):
    res = await process_admin_user_id(u, c, "info")
    return WAIT_USER_ID_INFO if res is None else res


async def cancel_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.", reply_markup=admin_keyboard())
    return ConversationHandler.END


def register_admin_handlers(app):
    conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(admin_button_handler, pattern="^adm_")],
        states={
            WAIT_USER_ID_30D: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_30d)],
            WAIT_USER_ID_60D: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_60d)],
            WAIT_USER_ID_REMOVE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_remove)],
            WAIT_USER_ID_INFO: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_info)],
        },
        fallbacks=[CommandHandler("cancel", cancel_admin)],
    )
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(conv)
