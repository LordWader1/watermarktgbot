"""Video and video-document submission handler and job processing pipeline."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import settings
from bot.database import db
from bot.services.ffmpeg import burn_watermark, extract_thumbnail, probe_video
from bot.services.progress import CancelledError, ProgressTracker
from bot.services.queue import VideoJob, job_queue
from bot.utils.decorators import check_user_access
from bot.utils.disk import cleanup_path, create_job_dir, has_sufficient_disk_space
from bot.utils.helpers import (
    RenamedFilenames,
    build_default_output_names,
    build_renamed_filenames,
    extract_video_media,
    humanbytes,
    time_formatter,
)

logger = logging.getLogger(__name__)

PENDING_RENAME_TTL_SECONDS = 3600  # 1 hour


@dataclass
class PendingRename:
    """Tracks a submitted video waiting for a user-supplied filename."""

    user_id: int
    chat_id: int
    source_message: Message
    prompt_message: Message
    original_name: str
    file_size: int
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    created_at: float = field(default_factory=time.monotonic)


_pending_renames: dict[int, PendingRename] = {}


def _safe_md(text: str) -> str:
    """Avoid breaking inline code spans in Telegram Markdown captions."""
    return text.replace("`", "'")


def _prune_expired_renames() -> None:
    """Drop stale pending rename entries to prevent unbounded memory growth."""
    now = time.monotonic()
    expired_users = [
        uid
        for uid, entry in _pending_renames.items()
        if (now - entry.created_at) > PENDING_RENAME_TTL_SECONDS
    ]
    for uid in expired_users:
        _pending_renames.pop(uid, None)


def get_pending_rename(user_id: int) -> PendingRename | None:
    """Return the active (non-expired) pending rename for a user, if any."""
    _prune_expired_renames()
    return _pending_renames.get(user_id)


async def cancel_pending_rename(user_id: int) -> bool:
    """Cancel and clear a user's pending rename prompt, if one exists."""
    pending = _pending_renames.pop(user_id, None)
    if pending is None:
        return False
    try:
        await pending.prompt_message.edit_text(
            "🛑 **Cancelled.** No watermark job was queued."
        )
    except Exception:
        pass
    return True


async def _validate_can_enqueue(user_id: int, file_size: int) -> str | None:
    """
    Validate file size, daily quota, queue capacity, and disk space.
    Returns a formatted error message if rejected, or None if the job may proceed.
    """
    bot_cfg = await db.get_bot_settings()
    user_jobs = job_queue.get_user_jobs(user_id)
    allowed, remaining, is_prem = await db.can_process_file(user_id)

    max_file_bytes = settings.MAX_FILE_SIZE
    if not is_prem and bot_cfg.free_max_file_mb > 0:
        max_file_bytes = min(
            settings.MAX_FILE_SIZE, bot_cfg.free_max_file_mb * 1024 * 1024
        )

    if file_size <= 0 or file_size > max_file_bytes:
        extra_hint = (
            f"\n\n⭐ **Premium users** can upload up to `{humanbytes(settings.MAX_FILE_SIZE)}`."
            if not is_prem and max_file_bytes < settings.MAX_FILE_SIZE
            else ""
        )
        return (
            f"❌ **File too large!**\n"
            f"Maximum allowed size is `{humanbytes(max_file_bytes)}`, "
            f"but your file is `{humanbytes(file_size)}`.{extra_hint}"
        )

    if not allowed:
        daily_limit = bot_cfg.free_daily_limit
        if daily_limit == 0:
            return (
                "🚫 **Free Access Currently Disabled**\n\n"
                "Normal users cannot process videos right now (`0/day`).\n"
                "Upgrade to **Premium** to use the bot!"
            )
        return (
            f"🚫 **Daily Limit Reached ({daily_limit}/{daily_limit})**\n\n"
            f"Free users can process up to **{daily_limit} file(s) per day**.\n"
            "Upgrade to **Premium** for unlimited daily usage, or try again tomorrow!"
        )

    if not is_prem and len(user_jobs) >= remaining:
        return (
            f"⏳ **Daily Quota Reserved**\n\n"
            f"You have **{remaining}** free upload(s) left today and already have "
            f"**{len(user_jobs)}** video(s) currently processing in the queue."
        )

    max_queue = (
        bot_cfg.free_max_queue
        if (not is_prem and bot_cfg.free_max_queue > 0)
        else settings.MAX_USER_QUEUE
    )
    if len(user_jobs) >= max_queue:
        return (
            f"⏳ **Queue limit reached ({max_queue} jobs).**\n"
            "Please wait for your current videos to finish or use `/cancel`."
        )

    ok_disk, free_bytes, required_bytes = has_sufficient_disk_space(file_size)
    if not ok_disk:
        return (
            "⚠️ **Server disk is temporarily full.**\n\n"
            f"• **Required Free Space:** `{humanbytes(required_bytes)}`\n"
            f"• **Available Space:** `{humanbytes(free_bytes)}`\n\n"
            "Please wait a minute for active jobs to finish and try again."
        )

    return None


async def _send_video_with_retry(
    client: Client,
    chat_id: int,
    video_path: str,
    file_name: str,
    caption: str,
    duration: int,
    width: int,
    height: int,
    thumb_path: str | None,
    reply_to_message_id: int,
    progress_cb,
) -> Message | None:
    """Upload the processed video while automatically respecting Telegram FloodWait."""
    for attempt in range(3):
        try:
            return await client.send_video(
                chat_id=chat_id,
                video=video_path,
                file_name=file_name,
                caption=caption,
                duration=duration,
                width=width,
                height=height,
                thumb=thumb_path,
                supports_streaming=True,
                reply_to_message_id=reply_to_message_id,
                progress=progress_cb,
                progress_args=("📤 **Uploading Watermarked Video...**",),
            )
        except FloodWait as fw:
            logger.warning("FloodWait of %ss on send_video (attempt %d)", fw.value, attempt + 1)
            await asyncio.sleep(fw.value + 1)
    raise RuntimeError("Upload failed after multiple FloodWait retries.")


async def _enqueue_video_job(
    client: Client,
    pending: PendingRename,
    names: RenamedFilenames,
    status_msg: Message,
) -> None:
    """Create and enqueue a VideoJob using the resolved target filenames."""

    async def process_job(job: VideoJob) -> None:
        job_start = time.monotonic()
        job.temp_dir = create_job_dir(job.user_id)
        input_path = job.temp_dir / names.disk_input_name
        output_path = job.temp_dir / names.disk_output_name
        thumb_path = job.temp_dir / "thumb.jpg"

        tracker = ProgressTracker(
            client=client,
            status_message=job.status_message,
            job_id=job.job_id,
            cancel_event=job.cancel_event,
        )

        try:
            user_cfg = await db.get_user(job.user_id)

            # 1. Download via MTProto directly to the renamed input file
            tracker.reset_timer()
            downloaded = await client.download_media(
                job.source_message,
                file_name=str(input_path),
                progress=tracker.pyrogram_callback,
                progress_args=("📥 **Downloading Video...**",),
            )
            if job.cancel_event.is_set() or not downloaded:
                raise CancelledError("Download cancelled by user.")

            # 2. Probe metadata & burn watermark
            meta = await probe_video(input_path)
            tracker.reset_timer()
            await job.status_message.edit_text(
                "🎨 **Starting FFmpeg watermark encode...**",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("✖ Cancel Job", callback_data=f"cancel:{job.job_id}")]]
                ),
            )

            await burn_watermark(
                input_path=input_path,
                output_path=output_path,
                user_settings=user_cfg,
                duration=meta.duration,
                progress_cb=tracker.update_ffmpeg_progress,
                cancel_event=job.cancel_event,
                register_process=job.register_process,
            )

            # Free input file immediately to reclaim Heroku disk space before upload
            cleanup_path(input_path)

            # 3. Extract thumbnail & upload result
            extracted_thumb = await extract_thumbnail(
                output_path, thumb_path, timestamp=min(2.0, meta.duration / 2.0)
            )
            tracker.reset_timer()
            total_elapsed = time_formatter(time.monotonic() - job_start)
            out_size = output_path.stat().st_size

            caption = (
                f"✅ **Watermark Applied!**\n\n"
                f"📁 **File:** `{_safe_md(job.file_name)}`\n"
                f"🏷 **Text:** `{_safe_md(user_cfg.watermark_text)}`\n"
                f"📦 **Size:** `{humanbytes(out_size)}`\n"
                f"⏱ **Total Time:** `{total_elapsed}`"
            )
            if settings.AUTO_DELETE_TIME > 0:
                caption += f"\n\n_🗑 This message will be deleted in {settings.AUTO_DELETE_TIME // 60} minutes._"

            sent_msg = await _send_video_with_retry(
                client=client,
                chat_id=job.chat_id,
                video_path=str(output_path),
                file_name=job.file_name,
                caption=caption,
                duration=int(meta.duration),
                width=meta.width,
                height=meta.height,
                thumb_path=str(extracted_thumb) if extracted_thumb else None,
                reply_to_message_id=job.source_message.id,
                progress_cb=tracker.pyrogram_callback,
            )

            if job.cancel_event.is_set() or sent_msg is None:
                raise CancelledError("Upload cancelled by user.")

            # Record daily usage & total processed count only after successful upload
            await db.record_usage(job.user_id)

            # Assign the successful upload to the job so the queue manager deletes it later
            job.final_message = sent_msg

            await job.status_message.delete()

            if settings.LOG_CHANNEL:
                try:
                    await client.send_message(
                        settings.LOG_CHANNEL,
                        f"✅ **Job `{job.job_id}` Completed**\n"
                        f"• **User:** `{job.user_id}`\n"
                        f"• **File:** `{_safe_md(job.file_name)}` (`{humanbytes(job.file_size)}`)\n"
                        f"• **Watermark:** `{_safe_md(user_cfg.watermark_text)}`\n"
                        f"• **Elapsed:** `{total_elapsed}`",
                    )
                except Exception as log_exc:
                    logger.debug("Could not write to LOG_CHANNEL: %s", log_exc)

        except CancelledError:
            logger.info("Job %s cancelled by user %d", job.job_id, job.user_id)
            try:
                await job.status_message.edit_text(
                    f"🛑 **Job `{job.job_id}` cancelled.** Temporary files deleted."
                )
            except Exception:
                pass
        except Exception as exc:
            logger.exception("Job %s failed for user %d: %s", job.job_id, job.user_id, exc)
            try:
                await job.status_message.edit_text(
                    f"❌ **Processing Failed (`{job.job_id}`)**\n\n"
                    f"`{str(exc)[:300]}`"
                )
            except Exception:
                pass
        finally:
            cleanup_path(job.temp_dir)

    job = VideoJob(
        user_id=pending.user_id,
        chat_id=pending.chat_id,
        source_message=pending.source_message,
        status_message=status_msg,
        file_name=names.display_name,
        file_size=pending.file_size,
        processor=process_job,
    )
    position = await job_queue.enqueue(job)
    running, _ = job_queue.get_counts()

    if position > 1 or running > settings.MAX_CONCURRENT_JOBS:
        try:
            await status_msg.edit_text(
                f"🕒 **Added to Queue (Position #{position})**\n"
                f"🆔 **Job ID:** `{job.job_id}`\n"
                f"📁 **File:** `{_safe_md(names.display_name)}` (`{humanbytes(pending.file_size)}`)",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("✖ Cancel Job", callback_data=f"cancel:{job.job_id}")]]
                ),
            )
        except Exception:
            pass


def register_video_handlers(app: Client) -> None:
    """Register handlers for incoming videos, rename input, and rename buttons."""
    pending_rename_filter = filters.create(
        lambda _, __, m: bool(m.from_user and get_pending_rename(m.from_user.id) is not None)
    )

    @app.on_message((filters.video | filters.document) & filters.private)
    @check_user_access
    async def handle_incoming_video(_: Client, message: Message) -> None:
        user_id = message.from_user.id
        media, safe_filename, file_size = extract_video_media(message)

        if media is None:
            await message.reply_text(
                "⚠️ **Unsupported file format.**\n"
                "Please send a valid video file (`.mp4`, `.mkv`, `.mov`, `.webm`, `.avi`).",
                quote=True,
            )
            return

        error_text = await _validate_can_enqueue(user_id, file_size)
        if error_text is not None:
            await message.reply_text(error_text, quote=True)
            return

        previous = _pending_renames.pop(user_id, None)
        if previous is not None:
            try:
                await previous.prompt_message.edit_text(
                    "⚠️ **Replaced by your newer video.**\n"
                    "Resend the previous file if you still want to watermark it."
                )
            except Exception:
                pass

        token = uuid.uuid4().hex[:10]
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "⏭ Keep Original Name", callback_data=f"rename:skip:{token}"
                    )
                ],
                [InlineKeyboardButton("✖ Cancel", callback_data=f"rename:cancel:{token}")],
            ]
        )
        prompt_msg = await message.reply_text(
            "✏️ **Rename File Before Watermarking**\n\n"
            f"📄 **Original Name:** `{_safe_md(safe_filename)}`\n"
            f"📦 **Size:** `{humanbytes(file_size)}`\n\n"
            "Send the **new file name** now (extension is optional — output is saved as `.mp4`), "
            "or tap **Keep Original Name** to start immediately.",
            reply_markup=markup,
            quote=True,
        )

        _pending_renames[user_id] = PendingRename(
            user_id=user_id,
            chat_id=message.chat.id,
            source_message=message,
            prompt_message=prompt_msg,
            original_name=safe_filename,
            file_size=file_size,
            token=token,
        )

    @app.on_callback_query(filters.regex(r"^rename:(skip|cancel):([a-f0-9]+)$"))
    @check_user_access
    async def rename_action_callback(client: Client, query: CallbackQuery) -> None:
        action = query.matches[0].group(1)
        token = query.matches[0].group(2)
        user_id = query.from_user.id

        pending = get_pending_rename(user_id)
        if pending is None or pending.token != token:
            await query.answer(
                "⚠️ This rename prompt has expired or was replaced.", show_alert=True
            )
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        if action == "cancel":
            _pending_renames.pop(user_id, None)
            await query.answer("Cancelled.")
            try:
                await query.message.edit_text(
                    "🛑 **Cancelled.** No watermark job was queued."
                )
            except Exception:
                pass
            return

        # action == "skip": re-validate before enqueueing
        error_text = await _validate_can_enqueue(user_id, pending.file_size)
        if error_text is not None:
            _pending_renames.pop(user_id, None)
            await query.answer("Cannot start job.", show_alert=False)
            try:
                await query.message.edit_text(error_text)
            except Exception:
                pass
            return

        _pending_renames.pop(user_id, None)
        names = build_default_output_names(pending.original_name)
        await query.answer("Starting with original name...")
        try:
            await query.message.edit_text(
                f"🕒 **Queued for processing...**\n📁 **File:** `{_safe_md(names.display_name)}`"
            )
        except Exception:
            pass
        await _enqueue_video_job(client, pending, names, query.message)

    @app.on_message(
        filters.text & filters.private & ~filters.regex(r"^/") & pending_rename_filter
    )
    @check_user_access
    async def handle_rename_input(client: Client, message: Message) -> None:
        user_id = message.from_user.id
        pending = get_pending_rename(user_id)
        if pending is None:
            return

        names, error = build_renamed_filenames(message.text or "", pending.original_name)
        if error is not None or names is None:
            await message.reply_text(
                f"⚠️ **{error}**\n"
                "Please send another file name, or tap **Keep Original Name** / **Cancel** above.",
                quote=True,
            )
            return

        error_text = await _validate_can_enqueue(user_id, pending.file_size)
        if error_text is not None:
            _pending_renames.pop(user_id, None)
            try:
                await pending.prompt_message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await message.reply_text(error_text, quote=True)
            return

        _pending_renames.pop(user_id, None)
        try:
            await pending.prompt_message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        status_msg = await message.reply_text(
            f"✏️ **Renamed to:** `{_safe_md(names.display_name)}`\n"
            "🕒 **Queued for processing...**",
            quote=True,
        )
        await _enqueue_video_job(client, pending, names, status_msg)
